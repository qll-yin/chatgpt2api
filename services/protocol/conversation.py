from __future__ import annotations

import base64
import io
import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

import tiktoken
from PIL import Image

from services.account_service import ImagePoolBusyError, account_service
from services.config import config
from services.image_error_classify import (
    classify_assistant_no_image_text,
    classify_upload_limit_error,
)
from services.image_storage_service import image_storage_service
from services.openai_backend_api import (
    ImageContentPolicyError,
    ImagePollTimeoutError,
    ImageStreamHardTimeoutError,
    OpenAIBackendAPI,
    TEXT_STREAM_TIMEOUT_SECS,
)
from utils.helper import (
    GIF_IMAGE_TIMEOUT_SECS,
    extract_image_from_message_content,
    is_codex_image_model,
    is_gif_bytes,
    is_supported_image_model,
    normalize_image_output,
    split_image_model,
    supported_image_models,
    UpstreamHTTPError,
)
from utils.image_tokens import count_image_content_tokens
from utils.log import logger
from utils.ui_markup import strip_ui_markup


class ImageGenerationError(Exception):
    def __init__(
        self,
        message: str,
        status_code: int = 502,
        error_type: str = "server_error",
        code: str | None = "upstream_error",
        param: str | None = None,
        account_email: str = "",
        conversation_id: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.param = param
        self.account_email = account_email
        self.conversation_id = conversation_id
        # 超时诊断：失败时由生图链路附上，日志管理详情里会展示摘要 + 结构化明细
        self.timeout_diagnostics: dict[str, Any] | None = None
        self.timeout_summary: str = ""

    def to_openai_error(self) -> dict[str, Any]:
        error_dict = {
            "error": {
                "message": public_image_error_message(str(self)),
                "type": self.error_type,
                "param": self.param,
                "code": self.code,
            }
        }
        if self.account_email:
            error_dict["error"]["account_email"] = self.account_email
        return error_dict


class ImageAssistantTextError(Exception):
    """上游 SSE 只返回了无图文本（配额/限流/内容政策/技术故障），已归类。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        cooldown_secs: float = 0.0,
        reason: str = "",
        account_email: str = "",
        conversation_id: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.cooldown_secs = float(cooldown_secs or 0.0)
        self.reason = reason
        self.account_email = account_email
        self.conversation_id = conversation_id


def _schedule_quota_calibration(access_token: str) -> None:
    """失败后异步校准一次账号额度（测试里可 patch 掉）。"""
    if not access_token:
        return
    try:
        account_service.calibrate_account_quota_async(access_token)
    except Exception:
        pass


# 生图超时对外的统一文案。
# ⚠️ 这是给终端用户看的，不能带内部细节（已等待多少秒、去改哪个配置项、
#    账号是否被限流）—— 这些只写服务端日志。状态码仍为 502。
IMAGE_TIMEOUT_MESSAGE = "Image generation timed out, please try again"

# 生图超时的文案特征。
# ⚠️ 有几种路径会把异常包成 ImageGenerationError 或直接转成字符串，
#    那时类型信息已经丢了，只能靠文案兜底。
_IMAGE_TIMEOUT_HINTS = (
    "生图超时",
    "图片生成流已超过硬上限",
    "image poll timeout",
    "image stream hard timeout",
    "image generation timed out",
)


def _exc_chain_value(exc: object, *names: str) -> Any:
    """沿异常链（__cause__ / __context__）找第一个非空属性值。"""
    seen: set[int] = set()
    cur: object | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        for name in names:
            value = getattr(cur, name, None)
            if value:
                return value
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return None


def resolve_timeout_diagnostics(exc: object) -> dict[str, Any] | None:
    """从异常（或其包装链）里取超时诊断。"""
    value = _exc_chain_value(exc, "timeout_diagnostics", "timeout_diag")
    return value if isinstance(value, dict) and value else None


def resolve_timeout_summary(exc: object) -> str:
    """从异常（或其包装链）里取一行超时原因摘要。"""
    value = _exc_chain_value(exc, "timeout_summary")
    if isinstance(value, str) and value.strip():
        return value.strip()
    diag = resolve_timeout_diagnostics(exc)
    return summarize_timeout_diagnostics(diag) if diag else ""


def summarize_timeout_diagnostics(diag: dict[str, Any]) -> str:
    """把结构化超时诊断压成一行中文，写进调用日志详情（页面「日志详情」可读）。"""
    if not isinstance(diag, dict):
        return ""
    parts: list[str] = []
    reason = str(diag.get("reason") or "").strip()
    reason_text = str(diag.get("reason_text") or "").strip()
    if reason:
        parts.append(f"原因={reason}({reason_text})" if reason_text else f"原因={reason}")
    if diag.get("budget_secs") is not None:
        parts.append(f"预算={diag.get('budget_secs')}s 实际={diag.get('elapsed_secs')}s")
    if diag.get("account_email"):
        parts.append(f"账号={diag.get('account_email')}")
    if diag.get("attempt_count"):
        parts.append(f"尝试={diag.get('attempt_count')}次")
    last = diag.get("last_attempt") if isinstance(diag.get("last_attempt"), dict) else {}
    timings = last.get("stage_timings_ms") if isinstance(last.get("stage_timings_ms"), dict) else {}
    if timings:
        timing_text = " ".join(f"{key}={value}ms" for key, value in timings.items() if value is not None)
        if timing_text:
            parts.append(f"阶段[{timing_text}]")
    stream_result = last.get("stream_result") if isinstance(last.get("stream_result"), dict) else {}
    if stream_result:
        stream_text = (
            f"SSE结束 file_ids={stream_result.get('file_ids', 0)} "
            f"sediment_ids={stream_result.get('sediment_ids', 0)} "
            f"文本回复={bool(stream_result.get('is_text_reply'))} "
            f"turn_use_case={stream_result.get('turn_use_case') or '-'}"
        )
        if stream_result.get("blocked"):
            stream_text += " blocked=True"
        parts.append(stream_text)
    poll = last.get("poll") if isinstance(last.get("poll"), dict) else {}
    if poll:
        poll_text = (
            f"轮询 {poll.get('elapsed_secs', 0)}s/{poll.get('attempts', 0)}次"
            f" 初始结果id={poll.get('initial_result_ids', 0)}"
            f" 最终结果id={poll.get('result_ids', 0)}"
        )
        retry_counts = poll.get("retry_counts")
        if isinstance(retry_counts, dict) and retry_counts:
            poll_text += " 重试[" + " ".join(f"{k}×{v}" for k, v in retry_counts.items()) + "]"
        if poll.get("last_http_status") is not None:
            poll_text += f" 末次HTTP={poll.get('last_http_status')}"
        if poll.get("initial_wait_exhausted_budget"):
            poll_text += " 首次等待耗尽预算"
        parts.append(poll_text)
        if poll.get("last_task_error"):
            parts.append(f"task_error={str(poll.get('last_task_error'))[:200]}")
        if poll.get("last_error"):
            parts.append(f"poll_error={str(poll.get('last_error'))[:160]}")
    if last.get("error") and not poll:
        parts.append(f"error={str(last.get('error'))[:200]}")
    if diag.get("conversation_id"):
        parts.append(f"conversation_id={diag.get('conversation_id')}")
    return "; ".join(parts)


def _round_secs(value: float) -> float:
    try:
        return round(max(0.0, float(value)), 2)
    except (TypeError, ValueError):
        return 0.0


def _round_ms(value: float) -> float:
    try:
        return round(max(0.0, float(value)) * 1000, 1)
    except (TypeError, ValueError):
        return 0.0


def _snapshot_backend_diag(backend: object) -> dict[str, Any]:
    """取出生图 backend 上记录的阶段耗时 / SSE 统计 / 会话结果快照。"""
    out: dict[str, Any] = {}
    if backend is None:
        return out
    timings = getattr(backend, "image_stage_timings", None)
    if isinstance(timings, dict) and timings:
        out["stage_timings_ms"] = {str(k): v for k, v in timings.items()}
    stats = getattr(backend, "image_stream_stats", None)
    if isinstance(stats, dict) and stats:
        out["stream_stats"] = dict(stats)
    result = getattr(backend, "image_stream_result", None)
    if isinstance(result, dict) and result:
        out["stream_result"] = dict(result)
    return out


def _classify_timeout_reason(attempt: dict[str, Any] | None, *, has_prior_attempts: bool = False) -> tuple[str, str]:
    """根据最后一次尝试的明细归类超时原因，返回 (reason, 中文说明)。"""
    attempt = attempt or {}
    outcome = str(attempt.get("outcome") or "")
    poll = attempt.get("poll") if isinstance(attempt.get("poll"), dict) else {}
    if outcome == "timeout_stream":
        return "sse_hard_timeout", "SSE 流超过生图预算仍未结束，被硬超时中断"
    if outcome == "timeout_poll" or poll:
        if poll.get("last_task_error"):
            return "poll_task_error", "轮询期间上游任务返回了错误（见 task_error）"
        if poll.get("initial_wait_exhausted_budget"):
            return "poll_initial_wait_exhausted", "首次等待（image_poll_initial_wait_secs）就耗尽了剩余预算"
        retry_counts = poll.get("retry_counts") if isinstance(poll.get("retry_counts"), dict) else {}
        throttled = sum(v for k, v in retry_counts.items() if k in {"http_429", "http_503"})
        if throttled:
            return "poll_upstream_throttled", "轮询期间上游反复 429/503（账号限流或生图队列拥堵）"
        upstream_errors = sum(v for k, v in retry_counts.items() if k.startswith("http_") and k not in {"http_429", "http_503"})
        if upstream_errors:
            return "poll_upstream_error", "轮询期间上游返回 5xx 错误"
        if retry_counts.get("network"):
            return "poll_network", "轮询期间网络/代理请求失败"
        return "poll_no_result", "轮询正常执行但一直没拿到图片结果（上游未完成、仍在排队或未触发图片工具）"
    if has_prior_attempts:
        return "retry_budget_exhausted", "前面的尝试失败/超时后，剩余预算不足再开下一轮"
    if outcome == "error":
        return "attempt_error", "生图准备/请求阶段失败且预算耗尽"
    return "timeout", "生图超时"


def _emit_timeout_diagnostics(
        exc: BaseException,
        *,
        request: "ConversationRequest",
        index: int,
        total: int,
        budget_secs: float,
        elapsed_secs: float,
        attempts: list[dict[str, Any]],
        reason_override: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """汇总并记录一次最终生图超时的诊断（服务端结构化日志 + 挂到异常供调用日志展示）。"""
    attempts = [item for item in attempts if isinstance(item, dict)]
    last = attempts[-1] if attempts else {}
    reason, reason_text = reason_override or _classify_timeout_reason(
        last, has_prior_attempts=len(attempts) > 1
    )
    diag: dict[str, Any] = {
        "reason": reason,
        "reason_text": reason_text,
        "budget_secs": round(float(budget_secs), 2),
        "elapsed_secs": _round_secs(elapsed_secs),
        "model": str(getattr(request, "model", "") or ""),
        "index": index,
        "total": total,
        "n": int(getattr(request, "n", 1) or 1),
        "output_format": str(getattr(request, "output_format", "") or ""),
        "images_count": len(getattr(request, "images", None) or []),
        "attempt_count": len(attempts),
        "account_email": str(last.get("email") or ""),
        "conversation_id": str(last.get("conversation_id") or ""),
        "last_attempt": last,
        "attempts": attempts,
    }
    exc.timeout_diagnostics = diag  # type: ignore[attr-defined]
    exc.timeout_summary = summarize_timeout_diagnostics(diag)  # type: ignore[attr-defined]
    if not getattr(exc, "account_email", ""):
        try:
            exc.account_email = diag["account_email"]  # type: ignore[attr-defined]
        except Exception:
            pass
    if not getattr(exc, "conversation_id", "") and diag["conversation_id"]:
        try:
            exc.conversation_id = diag["conversation_id"]  # type: ignore[attr-defined]
        except Exception:
            pass
    logger.warning({
        "event": "image_timeout_diagnostics",
        **diag,
    })
    return diag


def is_image_timeout_error(exc: object) -> bool:
    """这个异常/文案是不是「生图超时」。

    ⚠️ 只用于生图链路。文件下载超时（"ChatGPT 文件下载超时"）**不算** ——
    那是另一类问题，文案保留原样。
    """
    if isinstance(exc, (ImagePollTimeoutError, ImageStreamHardTimeoutError)):
        return True
    text = str(exc or "")
    if not text:
        return False
    lower = text.lower()
    return any(hint in text or hint in lower for hint in _IMAGE_TIMEOUT_HINTS)


def public_image_error_message(message: str) -> str:
    text = str(message or "").strip()
    if is_image_timeout_error(text):
        return IMAGE_TIMEOUT_MESSAGE
    lower = text.lower()
    if any(item in lower for item in ("backend-api/", "status=", "body=", "chatgpt.com", "upstreamhttperror")):
        return "The image generation request failed. Please try again later."
    return text or "The image generation request failed. Please try again later."


def is_token_invalid_error(message: str) -> bool:
    text = str(message or "").lower()
    return (
        "token_invalidated" in text
        or "token invalidated" in text
        or "token_revoked" in text
        or "authentication token has been invalidated" in text
        or "invalidated oauth token" in text
    )


def is_tls_connection_error(message: str) -> bool:
    """检测 TLS/SSL 连接错误，这类错误通常可以通过重试解决。"""
    text = str(message or "").lower()
    return (
        "curl: (35)" in text
        or "tls connect error" in text
        or "openssl_internal" in text
        or "ssl: wrong_version_number" in text
        or "ssl: certificate_verify_failed" in text
        or "connection aborted" in text
        or "remote disconnected" in text
        or "connection reset by peer" in text
        or "curl: (92)" in text
        or ("http/2 stream" in text and "internal_error" in text)
    )


def is_connection_timeout_error(message: str) -> bool:
    """检测连接超时错误（如 curl 28），这类错误可通过同账号短等待重试解决。"""
    text = str(message or "").lower()
    return (
        "curl: (28)" in text
        or "operation timed out" in text
        or "connection timed out" in text
        or "read timed out" in text
        or "connect timeout" in text
    )


def image_stream_error_message(message: str) -> str:
    text = str(message or "")
    if is_token_invalid_error(text):
        return "image generation failed"
    if is_tls_connection_error(text):
        return "upstream image connection failed, please retry later"
    if is_connection_timeout_error(text):
        return "upstream connection timed out, please retry later"
    return text or "image generation failed"


def is_image_concurrency_error(error: BaseException) -> bool:
    """识别文件服务返回的账号级并发限流错误。"""
    if not isinstance(error, UpstreamHTTPError) or error.status_code not in {429, 503}:
        return False
    body = error.body
    try:
        body_text = json.dumps(body, ensure_ascii=False) if isinstance(body, (dict, list)) else str(body)
    except (TypeError, ValueError):
        body_text = repr(body)
    text = body_text.lower()
    return "concurrency_limit" in text or "too many concurrent" in text or "throttled" in text


def _image_remaining_timeout_secs(backend: object) -> float:
    deadline = getattr(backend, "image_request_deadline", None)
    if deadline is not None:
        try:
            return max(0.0, float(deadline) - time.monotonic())
        except (TypeError, ValueError):
            pass
    return float(config.image_poll_timeout_secs)


def _sleep_image_retry(backend: object, seconds: float) -> None:
    sleep_for = min(max(0.0, seconds), _image_remaining_timeout_secs(backend))
    if sleep_for > 0:
        time.sleep(sleep_for)


def _sleep_until_deadline(deadline: float, seconds: float) -> None:
    sleep_for = min(max(0.0, seconds), max(0.0, deadline - time.monotonic()))
    if sleep_for > 0:
        time.sleep(sleep_for)


REFERENCED_IMAGE_IDS_RE = re.compile(r'"referenced_image_ids"\s*:\s*\[([^\]]+)\]')
# 检测模型返回的部分工具调用 JSON（如 {"size":"1920x1088","n":1}）
# 这些 JSON 包含图片生成工具的参数，但没有实际生成图片
TOOL_PARAMS_JSON_RE = re.compile(
    r'\{\s*"size"\s*:\s*"\d+x\d+"\s*,\s*"n"\s*:\s*\d+\s*\}'
)


def is_model_text_reply_instead_of_image(message: str) -> bool:
    """检测模型是否返回了文本回复（包含工具调用 JSON）而非实际生成图片。

    当上游 ChatGPT 未能触发图片生成工具时，会返回一段描述性文本，
    其中可能包含 JSON 参数（如 prompt、referenced_image_ids、size/n 等）。
    这种情况应被视为「上游未生成图片」而非「内容策略违规」。

    检测两种模式：
    1. 完整的工具调用 JSON（含 referenced_image_ids）
    2. 部分的工具参数 JSON（如 {"size":"1920x1088","n":1}）
    """
    if not message:
        return False
    if REFERENCED_IMAGE_IDS_RE.search(message):
        return True
    # 检测部分工具参数 JSON（模型返回了工具参数但未触发工具）
    if TOOL_PARAMS_JSON_RE.search(message):
        return True
    return False


def encode_images(images: Iterable[tuple[bytes, str, str]]) -> list[str]:
    return [base64.b64encode(data).decode("ascii") for data, _, _ in images if data]


def save_image_bytes(image_data: bytes, base_url: str | None = None) -> str:
    return image_storage_service.save(image_data, base_url).url


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and str(item.get("type") or "") in {"text", "input_text", "output_text"}:
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return ""


def needs_global_system(messages: list[dict[str, Any]]) -> bool:
    """normalize_messages also runs inside conversation_events, on messages the protocol
    layer already normalized. Adding the global system prompt a second time sends the same
    system turn twice, which models tend to mirror back as duplicated instructions."""
    prompt = str(config.global_system_prompt or "")
    if not prompt:
        return False
    if not messages:
        return True
    first = messages[0]
    if str(first.get("role") or "") != "system":
        return True
    return message_text(first.get("content")) != prompt


def normalize_messages(messages: object, system: Any = None) -> list[dict[str, Any]]:
    source = [message for message in messages if isinstance(message, dict)] if isinstance(messages, list) else []
    normalized = []
    if needs_global_system(source):
        normalized.append({"role": "system", "content": config.global_system_prompt})
    system_text = message_text(system)
    if system_text:
        normalized.append({"role": "system", "content": system_text})
    for message in source:
        role = message.get("role", "user")
        content = message.get("content", "")
        text = message_text(content)
        images: list[tuple[bytes, str]] = []
        if role == "user":
            images.extend(extract_image_from_message_content(content))
            if isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict) or part.get("type") != "image":
                        continue
                    data = part.get("data")
                    if isinstance(data, (bytes, bytearray)) and all(existing[0] != bytes(data) for existing in images):
                        images.append((bytes(data), str(part.get("mime") or "image/png")))
        if images:
            parts: list[Any] = []
            if text:
                parts.append({"type": "text", "text": text})
            for data, mime in images:
                parts.append({"type": "image", "data": data, "mime": mime})
            normalized.append({"role": role, "content": parts})
        else:
            normalized.append({"role": role, "content": text})
    return normalized


def prompt_with_global_system(prompt: str) -> str:
    return f"{config.global_system_prompt}\n\n{prompt}" if config.global_system_prompt else prompt


def assistant_history_text(messages: list[dict[str, Any]]) -> str:
    return "".join(str(item.get("content") or "") for item in messages if item.get("role") == "assistant")


def assistant_history_messages(messages: list[dict[str, Any]]) -> list[str]:
    return [str(item.get("content") or "") for item in messages if item.get("role") == "assistant" and item.get("content")]


# ── 网页生图的质量提示词 ────────────────────────────────────────────
#
# 为什么需要这么啰嗦：
#
# 网页生图链路（/backend-api/conversation + picture_v2）**没有** quality /
# size 这类结构化请求字段 —— 实抓确认上游请求体里只有 model、system_hints、
# partial_query，压根没有质量参数。唯一能影响上游的就是提示词本身。
#
# 而上游是「对话模型 + 图片工具」，它对提示词里 quality 一词的理解是**概率性**
# 的：同一个"输出图片质量为 medium"，有时按 medium 渲染、有时按 low 渲染。
# 这正是「同样的请求配置，有的图清晰有的图糊」的根因。
#
# 实测反推（1254×1254）：
#   low 档    → 425 output tokens，字节/像素 0.96  （糊）
#   medium 档 → 1650 output tokens，字节/像素 1.40 （清晰）
#
# 所以这里的提示词要做到三件事：
#   1. 把 quality 译成**具体的视觉描述**（而不是只丢一个英文枚举值）；
#   2. 显式**排除**低质量特征（模糊/像素感/涂抹感），给模型一个明确的反面锚点；
#   3. 补上尺寸与构图要求 —— 上游只能靠提示词控制输出。
#
# ⚠️ 措辞要避免踩坑：
#   - 不要写「低质量」「快速草稿」这类词 —— 哪怕是 low 档也要正向描述；
#   - 不要写「不要像素感」以外还要写「高清/锐利/真实细节」，正面要求比反面
#     排除更有效（模型更容易照着「要什么」画，而不是「不要什么」）。
_IMAGE_QUALITY_PROMPTS: dict[str, str] = {
    "low": (
        "以清晰度优先的最低成本档渲染：保持主体轮廓与光影结构完整、边缘干净可辨，"
        "确保画面不出现任何模糊、像素感或涂抹感。"
    ),
    "medium": (
        "以标准生产质量渲染：主体细节丰富且清晰锐利，皮肤与材质纹理真实可辨，"
        "边缘干净无锯齿，光影过渡自然。"
        "务必保证成品是高清图像 —— 画面中不能出现模糊、像素感、涂抹感、"
        "过度降噪或细节丢失。"
    ),
    "high": (
        "以最高生产质量渲染：呈现照片级真实细节，主体边缘与发丝级纹理清晰锐利，"
        "皮肤质感与材质纹理自然真实，光影层次丰富细腻。"
        "务必保证成品是高清图像 —— 画面中绝对不能出现模糊、像素感、涂抹感、"
        "过度降噪、锯齿或任何细节丢失。"
    ),
    "xhigh": (
        "以最高生产质量渲染：呈现照片级真实细节，主体边缘与发丝级纹理清晰锐利，"
        "皮肤质感与材质纹理自然真实，光影层次丰富细腻。"
        "务必保证成品是高清图像 —— 画面中绝对不能出现模糊、像素感、涂抹感、"
        "过度降噪、锯齿或任何细节丢失。"
    ),
    "max": (
        "以最高生产质量渲染：呈现照片级真实细节，主体边缘与发丝级纹理清晰锐利，"
        "皮肤质感与材质纹理自然真实，光影层次丰富细腻。"
        "务必保证成品是高清图像 —— 画面中绝对不能出现模糊、像素感、涂抹感、"
        "过度降噪、锯齿或任何细节丢失。"
    ),
    "auto": (
        "以标准或更高生产质量渲染：主体细节丰富且清晰锐利，材质纹理真实，"
        "边缘干净无锯齿。"
        "务必保证成品是高清图像 —— 画面中不能出现模糊、像素感、涂抹感或细节丢失。"
    ),
}


def _image_size_prompt(size: str | None) -> str:
    """把 size 参数译成上游能理解的构图要求。

    上游没有 size 字段，输出尺寸由模型依据提示词里的构图/比例描述自主决定
    （实抓：正方形描述 → 1254×1254，横版描述 → 1536×1024）。
    所以这里既给尺寸数字，也给构图描述，两边都写上提高命中率。
    """
    if not size:
        return ""
    text = str(size).lower().replace(" ", "")
    width = height = 0
    if "x" in text:
        left, _, right = text.partition("x")
        try:
            width, height = int(left), int(right)
        except ValueError:
            width = height = 0
    if width and height:
        if width == height:
            layout = "采用 1:1 正方形构图，主体居中，完整入画"
        elif width > height:
            layout = "采用横向构图，主体完整入画，背景横向延展"
        else:
            layout = "采用竖向构图，主体完整入画，背景纵向延展"
        return f"输出图片尺寸为 {width}x{height}，{layout}。"
    return f"输出图片尺寸为 {size}。"


def normalize_web_image_quality(quality: object) -> str:
    """网页生图链路的 quality 归一化：low 一律提升到 medium。

    背景
    ----
    网页链路（/backend-api/conversation + picture_v2）没有 quality 结构化
    请求字段，quality 只能靠提示词传达。而上游对「低质量」这个语义的理解
    是字面的 —— 实测 quality=low 会真的产出低清图：

        1254×1254 @ low    → 425 output tokens，字节/像素 0.96  （糊）
        1254×1254 @ medium → 1650 output tokens，字节/像素 1.40 （清晰）

    尺寸一样、细节密度差 25%，确认是「按 low 档渲染」而非下载过早。

    所以这里把 low 直接提升到 medium：拿到清晰图，且计费口径与实际渲染
    档位一致（否则会按 low 收 425 token、实际出 medium 的活）。

    ⚠️ 只作用于网页链路。codex 链路（codex-gpt-image-2）的 quality 是
    **真参数**，会原样传给上游 —— 那里 low 真实生效且上游按 low 计价
    （官方定价 low $0.006/张 vs medium $0.053/张），提升反而是白花钱。
    codex 路径不经过本函数（见 stream_codex_image_outputs）。
    """
    normalized = str(quality or "auto").strip().lower()
    return "medium" if normalized == "low" else normalized


def effective_image_quality(quality: object, model: object = None) -> str:
    """按模型区分的 quality 归一化 —— 计费口径必须跟实际渲染档位一致。

    网页链路：low → medium（见 normalize_web_image_quality）。
    codex 链路：quality 是真参数，原样保留。

    计费必须用这个函数的返回值，而不是用户传的原始值 —— 否则会出现
    「按 medium 渲染、按 low 收 token」的错配。
    """
    if model is not None and is_codex_image_model(model):
        return str(quality or "auto").strip().lower()
    return normalize_web_image_quality(quality)


def build_image_generation_settings(size: str | None) -> dict[str, Any]:
    """构造网页生图消息 metadata 里的 image_generation_settings。

    网页端原生支持 aspect_ratio / image_count，比只在提示词里写「1 张」
    更直接。我们每次调用只生成一张（n>1 也是并发多次单张调用），所以
    image_count 固定为 1。
    """
    settings: dict[str, Any] = {"image_count": 1}
    text = str(size or "").strip().lower().replace(" ", "")
    width = height = 0
    if "x" in text:
        left, _, right = text.partition("x")
        try:
            width, height = int(left), int(right)
        except ValueError:
            width = height = 0
    if width > 0 and height > 0:
        ratio = width / height
        options = (("1:1", 1.0), ("4:3", 4.0 / 3), ("3:4", 3.0 / 4), ("16:9", 16.0 / 9), ("9:16", 9.0 / 16))
        best_label = min(options, key=lambda item: abs(math.log(ratio / item[1])))[0]
        settings["aspect_ratio"] = best_label
    return settings


def build_image_prompt(
    prompt: str,
    size: str | None,
    quality: str = "auto",
    output_format: str = "png",
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    n: int = 1,
) -> str:
    hints = []
    # 网页生图没有 output_format 这类工具参数，只能靠提示词要求动图。
    if output_format == "gif":
        frames = f"{frame_count} 帧" if frame_count else "多帧"
        duration = f"，每帧 {frame_duration_ms} 毫秒" if frame_duration_ms else ""
        hints.append(f"输出可循环播放的动画 GIF（{frames}{duration}），不要输出静态图片。")
    size_hint = _image_size_prompt(size)
    if size_hint:
        hints.append(size_hint)
    # 质量提示放在最后 —— 它是这段里最重要的一句，紧邻生成指令更容易被遵守。
    quality_key = normalize_web_image_quality(quality)
    quality_hint = _IMAGE_QUALITY_PROMPTS.get(quality_key)
    if quality_hint is None:
        # 未知档位（如上游新增的枚举）：不猜，按 auto 处理并保留原词。
        quality_hint = _IMAGE_QUALITY_PROMPTS["auto"]
    if quality_hint:
        hints.append(quality_hint)
    # n=1 时追加固定提示词，尽量阻止模型自行生成对比图/多张图。
    # 仍然可能不听话，所以后端另有 single_image_hard_limit 硬截断兜底。
    if int(n or 1) <= 1 and config.single_image_prompt_enabled:
        suffix = config.single_image_prompt_suffix.strip()
        if suffix and suffix not in str(prompt or ""):
            hints.append(suffix)
    return f"{prompt.strip()}\n\n{''.join(hints)}" if hints else prompt


def encoding_for_model(model: str):
    try:
        return tiktoken.encoding_for_model(model)
    except KeyError:
        try:
            return tiktoken.get_encoding("o200k_base")
        except KeyError:
            return tiktoken.get_encoding("cl100k_base")


def count_message_image_tokens(messages: list[dict[str, Any]], model: str) -> int:
    return sum(count_image_content_tokens(message.get("content"), model) for message in messages)


def count_message_text_tokens(messages: list[dict[str, Any]], model: str) -> int:
    encoding = encoding_for_model(model)
    total = 0
    for message in messages:
        total += 3
        for key, value in message.items():
            if key == "content" and isinstance(value, list):
                total += len(encoding.encode(message_text(value)))
            elif isinstance(value, str):
                total += len(encoding.encode(value))
            else:
                continue
            if key == "name":
                total += 1
    return total + 3


def count_message_tokens(messages: list[dict[str, Any]], model: str) -> int:
    return count_message_text_tokens(messages, model) + count_message_image_tokens(messages, model)


def count_text_tokens(text: str, model: str) -> int:
    return len(encoding_for_model(model).encode(text))


def image_bytes_format(payload: bytes) -> tuple[str, bool]:
    """返回图片字节的真实 MIME 与是否动图，无法解析时按静态 PNG 处理。"""
    try:
        with Image.open(io.BytesIO(payload)) as image:
            mime_type = Image.MIME.get(image.format or "", "image/png")
            return mime_type, bool(getattr(image, "is_animated", False))
    except Exception:
        return "image/png", False


def format_image_result(
    items: list[dict[str, Any]],
    prompt: str,
    response_format: str,
    base_url: str | None = None,
    created: int | None = None,
    message: str = "",
    output_format: str = "png",
) -> dict[str, Any]:
    data: list[dict[str, Any]] = []
    for item in items:
        b64_json = str(item.get("b64_json") or "").strip()
        if not b64_json:
            continue
        image_bytes = base64.b64decode(b64_json)
        # 上游按提示词可能直接回一段动图字节，落盘前先把真实格式和是否动图记下来，
        # 客户端据此才能决定用 <img> 还是动图播放器。
        mime_type, animated = image_bytes_format(image_bytes)
        # 要 GIF 却拿到静态图时宁可报错，也不把 PNG 改名成 .gif 蒙混过去。
        if output_format == "gif" and not (is_gif_bytes(image_bytes) and animated):
            continue
        revised_prompt = str(item.get("revised_prompt") or prompt).strip() or prompt
        if response_format == "b64_json":
            data.append({
                "b64_json": b64_json,
                "url": save_image_bytes(image_bytes, base_url),
                "mime_type": mime_type,
                "animated": animated,
                "revised_prompt": revised_prompt,
            })
        else:
            data.append({
                "url": save_image_bytes(image_bytes, base_url),
                "mime_type": mime_type,
                "animated": animated,
                "revised_prompt": revised_prompt,
            })
    if output_format == "gif" and not data:
        raise ImageGenerationError(
            "上游没有返回动图（拿到的是静态图或单帧 GIF），请重试或改用 png",
            code="output_format_mismatch",
        )
    result: dict[str, Any] = {"created": created or int(time.time()), "data": data}
    if message and not data:
        result["message"] = message
    return result


@dataclass
class ConversationRequest:
    model: str = "auto"
    prompt: str = ""
    messages: list[dict[str, Any]] | None = None
    thinking_effort: str = ""
    images: list[str] | None = None
    n: int = 1
    size: str | None = None
    quality: str = "auto"
    output_format: str = "png"
    frame_count: int | None = None
    frame_duration_ms: int | None = None
    response_format: str = "b64_json"
    base_url: str | None = None
    message_as_error: bool = False
    progress_callback: Any = None  # Callable[[str], None] | None


@dataclass
class ConversationState:
    # `text` follows what the client has actually received: deltas are append-only, so it
    # only ever grows, even when upstream rewrites what it is generating.
    text: str = ""
    conversation_id: str = ""
    file_ids: list[str] = field(default_factory=list)
    sediment_ids: list[str] = field(default_factory=list)
    blocked: bool = False
    tool_invoked: bool | None = None
    turn_use_case: str = ""


@dataclass
class MessageStream:
    """上游单条 assistant 消息的快照状态。

    同一条消息的后续事件只会把文本变长，所以「新增部分 = 新快照减去旧快照」是精确的；
    只有消息被改写、或者换了另一条消息时，才需要和已发文本做对齐。

    `shadow` 用于并行变体：上游可能为同一轮同时生成两条内容几乎相同的消息（见
    `variant_purpose`）。本轮一旦锁定主消息，其余 id 整条忽略，否则两份答案会交替追加
    进同一个输出里。
    """

    message_id: str = ""
    raw: str = ""
    text: str = ""
    tail_confirmed: bool = False
    shadow: bool = False
    finished: bool = False


@dataclass
class ImageOutput:
    kind: str
    model: str
    index: int
    total: int
    created: int = field(default_factory=lambda: int(time.time()))
    text: str = ""
    upstream_event_type: str = ""
    data: list[dict[str, Any]] = field(default_factory=list)
    account_email: str = ""
    conversation_id: str = ""

    def to_chunk(self) -> dict[str, Any]:
        chunk: dict[str, Any] = {
            "object": "image.generation.chunk",
            "created": self.created,
            "model": self.model,
            "index": self.index,
            "total": self.total,
            "progress_text": self.text,
            "upstream_event_type": self.upstream_event_type,
            "data": [],
        }
        if self.account_email:
            chunk["_account_email"] = self.account_email
        if self.conversation_id:
            chunk["_conversation_id"] = self.conversation_id
        if self.kind == "message":
            chunk.update({
                "object": "image.generation.message",
                "message": self.text,
            })
            chunk.pop("progress_text", None)
            chunk.pop("upstream_event_type", None)
        elif self.kind == "result":
            chunk.update({
                "object": "image.generation.result",
                "data": self.data,
            })
            chunk.pop("progress_text", None)
            chunk.pop("upstream_event_type", None)
        return chunk


def assistant_message_text(message: dict[str, Any]) -> str:
    content = message.get("content") or {}
    parts = content.get("parts") or []
    if isinstance(parts, list) and parts:
        text = "".join(part for part in parts if isinstance(part, str))
        if text:
            return text
    # Fallback: content_type "code" stores text in the "text" field instead of "parts"
    text_field = str(content.get("text") or "")
    if text_field:
        return text_field
    return ""


def strip_history(text: str, history_text: str = "") -> str:
    text = str(text or "")
    history_text = str(history_text or "")
    while history_text and text.startswith(history_text):
        text = text[len(history_text):]
    return text


def common_prefix_length(left: str, right: str) -> int:
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


MIN_CONTAINED_LENGTH = 4
ANCHOR_PROBE_SIZES = (64, 32, 16, 8)
VARIANT_SWITCH_MARGIN = 32


def locate_snapshot_anchor(emitted: str, snapshot: str) -> int | None:
    """在已发文本里找快照开头的位置，用于对齐上游「重来」的那一段。"""
    for size in ANCHOR_PROBE_SIZES:
        if len(snapshot) < size:
            continue
        position = emitted.rfind(snapshot[:size])
        if position >= 0:
            return position
    return None


def emitted_prefix_length(emitted: str, snapshot: str) -> int:
    """How much of `snapshot`'s head the client has already received.

    Deltas are append-only, so anything the client already has must never be sent again.
    Upstream repeats text in three shapes, all of which show up as a snapshot that is not a
    plain extension of what was streamed:

    * the whole answer restarts from the greeting (regeneration / parallel variant),
    * the answer restarts at a section that was already streamed (`## 二、...`),
    * the earlier text is rewritten by sanitize_output_text, e.g. a collapsed space.

    The snapshot is compared with its leading whitespace removed: the first snapshot of a
    retake is often glued to the previous sentence while every later one starts with blank
    lines, and a byte-exact comparison made all of them look like brand new text. When the
    snapshot starts earlier than the end of the emitted text, the head is located inside it
    instead of only at the tail, which is what a section retake looks like.
    """
    if not snapshot:
        return 0
    stripped = snapshot.lstrip()
    if not stripped:
        # Only whitespace: let it through as the separator it is.
        return 0
    lead = len(snapshot) - len(stripped)
    body = stripped.rstrip()

    if len(body) >= MIN_CONTAINED_LENGTH and body in emitted:
        return len(snapshot)

    prefix = common_prefix_length(emitted, stripped)
    if prefix >= len(emitted) or prefix >= len(stripped):
        # 正常续写，或者快照本身就是已发文本的前缀。
        return min(len(snapshot), lead + prefix)

    # 上游从更早的位置重来：先在已发文本里定位快照开头，再按该位置算重叠长度。
    covered = prefix
    anchor = locate_snapshot_anchor(emitted, stripped)
    if anchor is not None:
        covered = max(covered, common_prefix_length(emitted[anchor:], stripped))
    if covered <= 0:
        return 0
    return lead + covered


def log_stream_join(state: ConversationState, stream: MessageStream, snapshot: str,
                    emitted: str, covered: int) -> None:
    """记录一次「新快照需要对已发文本做对齐」的拼接。

    单条消息从头流到尾只会在这里记一条（新消息的第一份快照）；如果同一条消息反复出现，
    说明上游在改写已经生成过的内容，日志里的 covered 就是两边的实际重合长度。
    """
    payload = {
        "event": "stream_text_join",
        "diverged": bool(stream.text),
        "message_id": stream.message_id,
        "conversation_id": state.conversation_id,
        "snapshot_length": len(snapshot),
        "emitted_length": len(emitted),
        "covered_length": covered,
        "appended_length": max(0, len(snapshot) - covered),
    }
    try:
        if stream.text:
            logger.info(payload)
        else:
            logger.debug(payload)
    except Exception:
        pass


def log_stream_switch(state: ConversationState, previous: MessageStream,
                      current: MessageStream, emitted_length: int) -> None:
    """记录一次「换一条消息继续输出」。

    `extend` 策略下，当前跟的那条停滞、另一条明显更长时切换过去；只补长度差额，
    所以既不会重复发送，也不会把后到的那份内容丢掉。
    """
    try:
        logger.info({
            "event": "stream_text_variant_switch",
            "conversation_id": state.conversation_id,
            "from_message_id": previous.message_id,
            "to_message_id": current.message_id,
            "from_length": len(previous.text),
            "to_length": len(current.text),
            "emitted_length": emitted_length,
        })
    except Exception:
        pass


def log_stream_variant(state: ConversationState, stream: MessageStream,
                       snapshot: str, emitted: str) -> None:
    """记录一条被忽略的并行变体。上游 `variant_purpose=comparison_implicit` 会同时生成两条。"""
    try:
        logger.info({
            "event": "stream_text_variant_shadowed",
            "message_id": stream.message_id,
            "conversation_id": state.conversation_id,
            "snapshot_length": len(snapshot),
            "emitted_length": len(emitted),
        })
    except Exception:
        pass


def sanitize_output_text(text: str) -> str:
    text = str(text or "")

    def is_internal_annotation_part(part: str) -> bool:
        value = part.strip()
        if not value:
            return True
        lower = value.lower()
        return bool(
            re.fullmatch(r"turn\d+[a-z]*\d*", lower)
            or re.fullmatch(r"turn\d+\w*", lower)
            or lower.startswith(("turn", "source", "sources"))
        )

    def readable_annotation_part(parts: list[str]) -> str:
        for part in parts:
            value = part.strip()
            if value and not is_internal_annotation_part(value):
                return value
        return ""

    def replace_annotation(match: re.Match[str]) -> str:
        payload = match.group(1)
        parts = [part.strip() for part in payload.split("\ue202")]
        kind = (parts[0] if parts else "").lower()
        data = parts[1:]
        if kind == "url":
            label = data[0] if data else ""
            url = data[1] if len(data) > 1 else ""
            if label and url.startswith(("http://", "https://")):
                return f"{label} ({url})"
            return label or url
        if kind == "cite":
            return readable_annotation_part(data)
        return readable_annotation_part(data)

    # ChatGPT web sometimes returns rich annotation markers using private-use
    # characters. API clients cannot render those. Preserve readable labels
    # from entity/link annotations, while removing internal citation pointers.
    text = re.sub(r"\ue200([^\ue201]*)\ue201", replace_annotation, text)
    text = re.sub(r"\ue200[^\ue201]*$", "", text)
    text = re.sub(r"\s+([.,;:!?])", r"\1", text)
    if config.strip_ui_markup:
        text = strip_ui_markup(text)
    return text


def assistant_raw_text(event: dict[str, Any], current_text: str = "", history_text: str = "") -> str:
    for candidate in (event, event.get("v")):
        if not isinstance(candidate, dict):
            continue
        message = candidate.get("message")
        if not isinstance(message, dict):
            continue
        role = str((message.get("author") or {}).get("role") or "").strip().lower()
        if role != "assistant":
            continue
        text = assistant_message_text(message)
        if text:
            return strip_history(text, history_text)
    return apply_text_patch(event, current_text, history_text)


def assistant_text(event: dict[str, Any], current_text: str = "", history_text: str = "") -> str:
    return sanitize_output_text(assistant_raw_text(event, current_text, history_text))


def event_assistant_text(event: dict[str, Any], history_text: str = "") -> str:
    for candidate in (event, event.get("v")):
        if not isinstance(candidate, dict):
            continue
        message = candidate.get("message")
        if isinstance(message, dict) and (message.get("author") or {}).get("role") == "assistant":
            return strip_history(assistant_message_text(message), history_text)
    return ""


def event_assistant_message_id(event: dict[str, Any]) -> str:
    for candidate in (event, event.get("v")):
        if not isinstance(candidate, dict):
            continue
        message = candidate.get("message")
        if not isinstance(message, dict):
            continue
        if str((message.get("author") or {}).get("role") or "").strip().lower() != "assistant":
            continue
        return str(message.get("id") or message.get("message_id") or "")
    return ""


def finished_message_id(event: dict[str, Any]) -> str | None:
    """上游标记「这条消息写完了」时返回它的 id（空串表示归属当前消息），否则返回 None。

    上游写完一条消息后会长时间保持连接（并行变体时尤其明显），只等 `[DONE]` 会让客户端
    在答案已经完整之后还干等，所以这里把完成信号拿出来用于主动收尾。
    """
    for candidate in (event, event.get("v")):
        if not isinstance(candidate, dict):
            continue
        message = candidate.get("message")
        if not isinstance(message, dict):
            continue
        if str((message.get("author") or {}).get("role") or "").strip().lower() != "assistant":
            continue
        if str(message.get("status") or "") == "finished_successfully" or message.get("end_turn") is True:
            return str(message.get("id") or message.get("message_id") or "")
    if event.get("p") == "/message/status" and event.get("v") == "finished_successfully":
        return ""
    return None


def apply_text_patch(event: dict[str, Any], current_text: str = "", history_text: str = "") -> str:
    if event.get("p") == "/message/content/parts/0":
        return apply_patch_op(event, current_text, history_text)

    operations = event.get("v")
    if isinstance(operations, str) and current_text and not event.get("p") and not event.get("o"):
        return current_text + operations

    if event.get("o") == "patch" and isinstance(operations, list):
        text = current_text
        for item in operations:
            if isinstance(item, dict):
                text = apply_text_patch(item, text, history_text)
        return text

    if not isinstance(operations, list):
        return current_text

    text = current_text
    for item in operations:
        if isinstance(item, dict):
            text = apply_text_patch(item, text, history_text)
    return text


def apply_patch_op(operation: dict[str, Any], current_text: str, history_text: str = "") -> str:
    op = operation.get("o")
    value = str(operation.get("v") or "")
    if op == "append":
        return current_text + value
    if op == "replace":
        return strip_history(value, history_text)
    return current_text


def add_unique(values: list[str], candidates: list[str]) -> None:
    for candidate in candidates:
        if candidate and candidate not in values:
            values.append(candidate)


FILE_SERVICE_ID_RE = re.compile(r"file-service://([A-Za-z0-9_-]+)")
FILE_ID_RE = re.compile(r"\b(file[-_](?!service\b)[A-Za-z0-9_-]+)\b")
# 真正的图片文件 ID 格式：file_00000000 + 24位十六进制字符（共32字符）
# 用于过滤非图片文件 ID（如 file_upload_business_upsell）
REAL_IMAGE_FILE_ID_RE = re.compile(r"\bfile_00000000[a-f0-9]{24}\b")
SEDIMENT_ID_RE = re.compile(r"sediment://([A-Za-z0-9_-]+)")


def extract_conversation_ids(payload: str) -> tuple[str, list[str], list[str]]:
    conversation_match = re.search(r'"conversation_id"\s*:\s*"([^"]+)"', payload)
    conversation_id = conversation_match.group(1) if conversation_match else ""
    file_ids: list[str] = []
    # Negative lookahead excludes "file-service" (URI prefix, not a real id).
    add_unique(file_ids, FILE_SERVICE_ID_RE.findall(payload))
    # 只提取真正的图片文件 ID（file_00000000... 格式），过滤非图片文件 ID（如 file_upload_business_upsell）
    add_unique(file_ids, REAL_IMAGE_FILE_ID_RE.findall(payload))
    sediment_ids = SEDIMENT_ID_RE.findall(payload)
    return conversation_id, file_ids, sediment_ids


def is_image_tool_event(event: dict[str, Any]) -> bool:
    value = event.get("v")
    message = event.get("message") or (value.get("message") if isinstance(value, dict) else None)
    if not isinstance(message, dict):
        return False
    metadata = message.get("metadata") or {}
    author = message.get("author") or {}
    content = message.get("content") or {}
    if author.get("role") != "tool":
        return False
    if metadata.get("async_task_type") == "image_gen":
        return True
    if content.get("content_type") != "multimodal_text":
        return False
    return any(
        isinstance(part, dict) and (
                part.get("content_type") == "image_asset_pointer"
                or str(part.get("asset_pointer") or "").startswith(("file-service://", "sediment://"))
        )
        for part in content.get("parts") or []
    )


def _is_user_message_event(event: dict[str, Any]) -> bool:
    """检查事件是否来自 user 角色消息。"""
    value = event.get("v")
    message = event.get("message") or (value.get("message") if isinstance(value, dict) else None)
    if isinstance(message, dict):
        author = message.get("author") or {}
        if str(author.get("role") or "").strip().lower() == "user":
            return True
    return False


def update_conversation_state(state: ConversationState, payload: str, event: dict[str, Any] | None = None) -> None:
    conversation_id, file_ids, sediment_ids = extract_conversation_ids(payload)
    if conversation_id and not state.conversation_id:
        state.conversation_id = conversation_id
    # Accept file_id / sediment_id when any of:
    #   1) event is a complete image_gen tool message
    #   2) prior server_ste_metadata already flipped tool_invoked True (in an image_gen turn),
    #      BUT only for non-user messages — user messages contain the uploaded input image
    #      which must NOT be treated as a generated output.
    #   3) patch event whose payload references asset_pointer / file-service://,
    #      BUT only when the event is not a user message.
    is_patch_event = isinstance(event, dict) and event.get("o") == "patch"
    is_user_msg = isinstance(event, dict) and _is_user_message_event(event)
    image_context = (
        (isinstance(event, dict) and is_image_tool_event(event))
        or (state.tool_invoked is True and not is_user_msg)
        or (is_patch_event and not is_user_msg and ("asset_pointer" in payload or "file-service://" in payload))
    )
    if image_context:
        add_unique(state.file_ids, file_ids)
        add_unique(state.sediment_ids, sediment_ids)
    if not isinstance(event, dict):
        return
    state.conversation_id = str(event.get("conversation_id") or state.conversation_id)
    value = event.get("v")
    if isinstance(value, dict):
        state.conversation_id = str(value.get("conversation_id") or state.conversation_id)
    if event.get("type") == "moderation":
        moderation = event.get("moderation_response")
        if isinstance(moderation, dict) and moderation.get("blocked") is True:
            state.blocked = True
    if event.get("type") == "server_ste_metadata":
        metadata = event.get("metadata")
        if isinstance(metadata, dict):
            if isinstance(metadata.get("tool_invoked"), bool):
                state.tool_invoked = metadata["tool_invoked"]
            state.turn_use_case = str(metadata.get("turn_use_case") or state.turn_use_case)


def conversation_base_event(event_type: str, state: ConversationState, **extra: Any) -> dict[str, Any]:
    return {
        "type": event_type,
        "text": state.text,
        "conversation_id": state.conversation_id,
        "file_ids": list(state.file_ids),
        "sediment_ids": list(state.sediment_ids),
        "blocked": state.blocked,
        "tool_invoked": state.tool_invoked,
        "turn_use_case": state.turn_use_case,
        **extra,
    }


def iter_conversation_payloads(payloads: Iterator[str], history_text: str = "",
                               history_messages: list[str] | None = None,
                               stop_on_finish: bool = False) -> Iterator[dict[str, Any]]:
    state = ConversationState()
    history_messages = history_messages or []
    history_index = 0
    streams: dict[str, MessageStream] = {}
    current_message = ""
    primary_message: str | None = None
    leader_message: str | None = None
    for payload in payloads:
        # print(f"[upstream_sse] {payload}", flush=True)
        if not payload:
            continue
        if payload == "[DONE]":
            yield conversation_base_event("conversation.done", state, done=True)
            break
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            update_conversation_state(state, payload)
            yield conversation_base_event("conversation.raw", state, payload=payload)
            continue
        if not isinstance(event, dict):
            yield conversation_base_event("conversation.event", state, raw=event)
            continue
        update_conversation_state(state, payload, event)
        if history_index < len(history_messages) and event_assistant_text(event, history_text) == history_messages[history_index]:
            history_index += 1
            streams.clear()
            current_message = ""
            primary_message = None
            leader_message = None
            state.text = ""
            continue
        message_id = event_assistant_message_id(event)
        if message_id:
            current_message = message_id
        stream_key = current_message
        stream = streams.get(stream_key)
        if stream is None:
            stream = MessageStream(message_id=stream_key)
            streams[stream_key] = stream
        next_raw_text = assistant_raw_text(event, stream.raw, history_text)
        next_text = sanitize_output_text(next_raw_text)
        stream.raw = next_raw_text
        finished_id = finished_message_id(event)
        if finished_id is not None:
            finished_stream = streams.get(finished_id or stream_key)
            if finished_stream is not None:
                finished_stream.finished = True

        delta = ""
        if not stream.shadow and next_text != stream.text:
            previous_text = stream.text
            stream.text = next_text
            emitted_text = state.text
            policy = config.stream_variant_policy
            skip = False
            if policy == "follow_first" and primary_message is not None and stream_key != primary_message:
                # 本轮已锁定一条消息，其他 id 是并行变体：整条忽略。
                stream.shadow = True
                log_stream_variant(state, stream, next_text, emitted_text)
                skip = True
            elif policy == "extend" and leader_message is not None and stream_key != leader_message:
                leader = streams.get(leader_message)
                if leader is None or len(next_text) <= len(leader.text) + VARIANT_SWITCH_MARGIN:
                    # 明显落后于当前跟的那条，先不发；等它真的更长再切过去。
                    skip = True
                else:
                    log_stream_switch(state, leader, stream, len(emitted_text))
                    leader_message = stream_key

            if not skip:
                if policy == "extend":
                    # 只补「已发长度」之后的差额：并行两条消息时既不会重复，也不会把后到的那份丢掉。
                    delta = next_text[len(emitted_text):] if len(next_text) > len(emitted_text) else ""
                elif stream.tail_confirmed and next_text.startswith(previous_text):
                    # 同一条消息在变长，而且客户端当前的结尾正是这条消息上一次的快照：
                    # 快照之间的前缀关系是协议保证的，直接取差额即可。
                    delta = next_text[len(previous_text):]
                else:
                    # 换了消息、这条消息被改写、或者上一次的内容并不是由这条消息追加的：
                    # 只发客户端还没有的部分。
                    covered = emitted_prefix_length(emitted_text, next_text)
                    delta = next_text[covered:]
                    log_stream_join(state, stream, next_text, emitted_text, covered)

                if delta:
                    if policy == "extend" and leader_message is None:
                        leader_message = stream_key
                    if policy == "follow_first" and primary_message is None:
                        # 第一条真正产出内容的消息就是本轮的主消息。
                        primary_message = stream_key
                    state.text = emitted_text + delta
                stream.tail_confirmed = state.text.endswith(next_text)

        if delta:
            yield conversation_base_event("conversation.delta", state, raw=event, delta=delta)
        else:
            yield conversation_base_event("conversation.event", state, raw=event)

        if stop_on_finish and streams and all(
            item.finished for item in streams.values() if not item.shadow
        ):
            # 上游已经把这条（或这些）消息标记为完成，不必再等它关连接。
            yield conversation_base_event("conversation.done", state, done=True)
            break


def conversation_events(
    backend: OpenAIBackendAPI,
    messages: list[dict[str, Any]] | None = None,
    model: str = "auto",
    prompt: str = "",
    images: list[str] | None = None,
    size: str | None = None,
    quality: str = "auto",
    thinking_effort: str = "",
    output_format: str = "png",
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    n: int = 1,
) -> Iterator[dict[str, Any]]:
    normalized = normalize_messages(messages or ([{"role": "user", "content": prompt}] if prompt else []))
    image_model = is_supported_image_model(model)
    history_text = "" if image_model else assistant_history_text(normalized)
    history_messages = [] if image_model else assistant_history_messages(normalized)
    final_prompt = (
        prompt_with_global_system(build_image_prompt(prompt, size, quality, output_format, frame_count, frame_duration_ms, n=n))
        if image_model
        else prompt
    )
    payloads = backend.stream_conversation(
        messages=normalized,
        model=model,
        prompt=final_prompt,
        images=images if image_model else None,
        system_hints=["picture_v2"] if image_model else None,
        thinking_effort=thinking_effort if not image_model else "",
        image_generation_settings=build_image_generation_settings(size) if image_model else None,
    )
    yield from iter_conversation_payloads(
        payloads, history_text, history_messages, stop_on_finish=not image_model
    )


def text_backend() -> OpenAIBackendAPI:
    return OpenAIBackendAPI(access_token=account_service.get_text_access_token())


def stream_text_deltas(backend: OpenAIBackendAPI, request: ConversationRequest) -> Iterator[str]:
    attempted_tokens: set[str] = set()
    token = getattr(backend, "access_token", "")
    emitted = False
    started_at = time.monotonic()
    last_delta_at = 0.0
    delta_count = 0
    had_deadline = hasattr(backend, "request_deadline")
    previous_deadline = getattr(backend, "request_deadline", None)
    try:
        request_deadline = float(previous_deadline) if previous_deadline is not None else time.monotonic() + TEXT_STREAM_TIMEOUT_SECS
    except (TypeError, ValueError):
        request_deadline = time.monotonic() + TEXT_STREAM_TIMEOUT_SECS
    backend.request_deadline = request_deadline
    try:
        while True:
            if token and token in attempted_tokens:
                raise RuntimeError("no available text account")
            if token:
                attempted_tokens.add(token)
            active_backend = None
            try:
                active_backend = OpenAIBackendAPI(access_token=token)
                active_backend.request_deadline = request_deadline
                for event in conversation_events(
                    active_backend,
                    messages=request.messages,
                    model=request.model,
                    prompt=request.prompt,
                    thinking_effort=request.thinking_effort,
                ):
                    if event.get("type") != "conversation.delta":
                        continue
                    delta = str(event.get("delta") or "")
                    if delta:
                        emitted = True
                        delta_count += 1
                        last_delta_at = time.monotonic()
                        yield delta
                account_service.mark_text_used(token)
                return
            except Exception as exc:
                error_message = str(exc)
                if token and not emitted and is_token_invalid_error(error_message):
                    refreshed_token = account_service.refresh_access_token(token, force=True, event="text_stream")
                    if refreshed_token and refreshed_token != token and refreshed_token not in attempted_tokens:
                        token = refreshed_token
                    else:
                        account_service.remove_invalid_token(token, "text_stream")
                        token = account_service.get_text_access_token(attempted_tokens)
                    if token:
                        continue
                raise
            finally:
                if active_backend is not None:
                    active_backend.close()
    finally:
        if emitted:
            # `tail_gap_ms` 是「最后一次吐出文本」到「流真正结束」之间的间隔，
            # 客户端感觉到的"卡着"就是这个值。
            try:
                logger.info({
                    "event": "text_stream_metrics",
                    "deltas": delta_count,
                    "total_ms": int((time.monotonic() - started_at) * 1000),
                    "tail_gap_ms": int((time.monotonic() - last_delta_at) * 1000) if last_delta_at else 0,
                })
            except Exception:
                pass
        if had_deadline:
            backend.request_deadline = previous_deadline
        elif hasattr(backend, "request_deadline"):
            delattr(backend, "request_deadline")


def collect_text(backend: OpenAIBackendAPI, request: ConversationRequest) -> str:
    return "".join(stream_text_deltas(backend, request))


def _get_detailed_error_from_tasks(
    backend: OpenAIBackendAPI,
    conversation_id: str,
    timeout_secs: float = 10.0,
    wait_secs: float = 2.0,
) -> str:
    """从 /backend-api/tasks/ 接口获取结构化错误信息。

    当 SSE 流检测到 moderation 拦截时，轮询 tasks 接口获取详细错误文本。
    使用结构化字段（metadata.is_error, author.role, content.content_type）判断，
    而非依赖易变的文本匹配。

    参数：
    - `backend`：OpenAIBackendAPI 实例。
    - `conversation_id`：会话 ID。
    - `timeout_secs`：请求超时秒数。
    - `wait_secs`：等待任务创建的秒数。设为 0 可跳过等待。

    返回：
    - 详细错误信息文本，如果未找到则返回空字符串。
    """
    import time as _time
    try:
        if wait_secs > 0:
            _time.sleep(wait_secs)
        tasks = backend._query_backend_tasks(conversation_id=conversation_id, timeout_secs=timeout_secs)
        if not tasks:
            return ""

        for task in tasks:
            is_error, error_msg, metadata = backend.check_task_error(task)
            if is_error and error_msg:
                logger.info({
                    "event": "image_task_structured_error",
                    "conversation_id": conversation_id,
                    "error_msg": error_msg,
                    "metadata": metadata,
                })
                return error_msg
        return ""
    except Exception as exc:
        logger.warning({
            "event": "image_task_error_query_failed",
            "conversation_id": conversation_id,
            "error": str(exc),
        })
        return ""


def _remove_image_conversation_later(backend: OpenAIBackendAPI, conversation_id: str) -> None:
    if not config.image_remove_conversation_after_result or not conversation_id:
        return

    def _run() -> None:
        try:
            backend.delete_conversation(conversation_id)
            logger.info({"event": "image_conversation_removed", "conversation_id": conversation_id})
        except Exception as exc:
            logger.warning({
                "event": "image_conversation_remove_failed",
                "conversation_id": conversation_id,
                "error": str(exc),
            })

    threading.Thread(target=_run, name=f"remove-image-conversation-{conversation_id}", daemon=True).start()


def _limit_image_urls_for_request(image_urls: Any, request: ConversationRequest) -> list[str]:
    """n=1 硬截断开启时，在下载/落盘前就只保留第一张图。"""
    urls = list(image_urls or [])
    if int(request.n or 1) <= 1 and config.single_image_hard_limit and len(urls) > 1:
        logger.info({
            "event": "image_single_urls_truncated",
            "returned": len(urls),
            "model": request.model,
        })
        return urls[:1]
    return urls


def stream_image_outputs(
        backend: OpenAIBackendAPI,
        request: ConversationRequest,
        index: int = 1,
        total: int = 1,
) -> Iterator[ImageOutput]:
    last: dict[str, Any] = {}
    for event in conversation_events(
            backend,
            prompt=request.prompt,
            model=request.model,
            images=request.images or [],
            size=request.size,
            quality=request.quality,
            output_format=request.output_format,
            frame_count=request.frame_count,
            frame_duration_ms=request.frame_duration_ms,
            n=request.n,
    ):
        last = event
        if event.get("type") == "conversation.delta":
            yield ImageOutput(
                kind="progress",
                model=request.model,
                index=index,
                total=total,
                text=str(event.get("delta") or ""),
                upstream_event_type="conversation.delta",
            )
            continue
        if event.get("type") == "conversation.event":
            raw = event.get("raw")
            raw_type = str(raw.get("type") or "") if isinstance(raw, dict) else ""
            yield ImageOutput(
                kind="progress",
                model=request.model,
                index=index,
                total=total,
                upstream_event_type=raw_type,
            )

    conversation_id = str(last.get("conversation_id") or "")
    file_ids = [str(item) for item in last.get("file_ids") or []]
    sediment_ids = [str(item) for item in last.get("sediment_ids") or []]
    message = str(last.get("text") or "").strip()
    is_text_reply = bool(message and is_model_text_reply_instead_of_image(message))
    logger.info({
        "event": "image_stream_resolve_start",
        "conversation_id": conversation_id,
        "file_ids": file_ids,
        "sediment_ids": sediment_ids,
        "tool_invoked": last.get("tool_invoked"),
        "turn_use_case": last.get("turn_use_case"),
    })
    if request.progress_callback:
        request.progress_callback("image_stream_resolve_start")
    if message and not file_ids and not sediment_ids and last.get("blocked"):
        # 尝试从 /backend-api/tasks/ 获取详细错误信息
        detailed_error = _get_detailed_error_from_tasks(backend, conversation_id)
        error_text = detailed_error or message or "Image generation was rejected by upstream policy."
        try:
            setattr(backend, "image_stream_decision", {
                "kind": "content_policy",
                "cooldown_secs": 0.0,
                "reason": "上游标记 blocked（内容政策/安全拦截）",
                "message_preview": str(error_text or "")[:200],
            })
        except Exception:
            pass
        yield ImageOutput(kind="message", model=request.model, index=index, total=total, text=error_text, conversation_id=conversation_id)
        return
    should_poll_for_image = bool(request.images) or last.get("turn_use_case") == "image gen"
    no_image_decision = None
    if message and not file_ids and not sediment_ids and not is_text_reply:
        # 只有明确命中配额/限流/内容政策/技术故障才提前返回；未知文本仍走原轮询
        no_image_decision = classify_assistant_no_image_text(message)
    try:
        setattr(backend, "image_stream_result", {
            "conversation_id": conversation_id,
            "file_ids": len(file_ids),
            "sediment_ids": len(sediment_ids),
            "message_len": len(message),
            "is_text_reply": is_text_reply,
            "blocked": bool(last.get("blocked")),
            "tool_invoked": last.get("tool_invoked"),
            "turn_use_case": last.get("turn_use_case"),
            "should_poll_for_image": should_poll_for_image,
            "no_image_kind": no_image_decision.kind if no_image_decision else "",
            "message_preview": message[:200] if (is_text_reply or no_image_decision) else "",
        })
    except Exception:
        pass
    if no_image_decision is not None and no_image_decision.kind != "unknown":
        try:
            setattr(backend, "image_stream_decision", {
                "kind": no_image_decision.kind,
                "cooldown_secs": no_image_decision.cooldown_secs,
                "reason": no_image_decision.reason,
                "message_preview": message[:200],
            })
        except Exception:
            pass
        logger.warning({
            "event": "image_stream_no_image_text",
            "conversation_id": conversation_id,
            "kind": no_image_decision.kind,
            "reason": no_image_decision.reason,
            "cooldown_secs": no_image_decision.cooldown_secs,
            "message_preview": message[:200],
        })
        yield ImageOutput(kind="message", model=request.model, index=index, total=total, text=message, conversation_id=conversation_id)
        return
    if message and not file_ids and not sediment_ids and not should_poll_for_image and not is_text_reply:
        yield ImageOutput(kind="message", model=request.model, index=index, total=total, text=message, conversation_id=conversation_id)
        return

    # 检测模型是否返回了文本描述（含 referenced_image_ids）而非实际生成图片
    # 这说明模型已发起图片生成工具调用，但 SSE 在工具完成前断开，
    # 图片可能正在异步生成中。需要使用更积极的轮询策略来获取结果。
    if is_text_reply:
        logger.info({
            "event": "image_detected_text_reply_with_ids",
            "conversation_id": conversation_id,
            "message_preview": message[:200],
        })

    # 当检测到文本回复但 conversation_id 丢失时，尝试从最近对话列表中恢复
    # SSE 流太短时（模型返回文本而非触发图片工具），conversation_id 可能未被捕获，
    # 但图片已在上游异步生成。通过列出最近对话来恢复 conversation_id。
    if is_text_reply and not conversation_id:
        try:
            import time as _time
            recovered_id = backend.find_conversation_by_prompt(
                request.prompt, _time.time(), timeout_secs=5.0,
            )
            if recovered_id:
                conversation_id = recovered_id
                logger.info({
                    "event": "image_conversation_id_recovered",
                    "conversation_id": conversation_id,
                    "message_preview": message[:200],
                })
        except Exception as exc:
            logger.warning({
                "event": "image_conversation_id_recovery_failed",
                "error": repr(exc)[:300],
            })

    # 在轮询图片之前，先检查 /backend-api/tasks/ 是否有 moderation 拦截
    # 这样可以避免不必要的长时间轮询超时
    # 注意：当 should_poll_for_image 为 True 或检测到文本回复时，
    # 即使 tasks 报告了"错误"，也不能直接返回——因为上游可能将工具调用的 JSON 参数
    # （如 {"size":"1792x1024","n":1}）标记为 is_error，而实际上图片正在异步生成中。
    # 此时应继续轮询图片。
    detailed_error = ""
    if not file_ids and not sediment_ids and conversation_id:
        detailed_error = _get_detailed_error_from_tasks(backend, conversation_id, timeout_secs=5.0, wait_secs=1.0)
        if detailed_error and not should_poll_for_image and not is_text_reply:
            logger.info({
                "event": "image_task_error_before_poll",
                "conversation_id": conversation_id,
                "error": detailed_error,
            })
            yield ImageOutput(kind="message", model=request.model, index=index, total=total, text=detailed_error, conversation_id=conversation_id)
            return
        if detailed_error and (should_poll_for_image or is_text_reply):
            logger.info({
                "event": "image_task_error_skipped_for_poll",
                "conversation_id": conversation_id,
                "error": detailed_error,
            })

    # 当检测到文本回复（含 referenced_image_ids）时，使用更长的超时来轮询图片结果。
    # 因为上游可能将图片生成作为异步任务执行，SSE 流在工具完成前就断开了，
    # 导致对话文档中尚未写入图片工具的响应记录。
    poll_timeout = _image_remaining_timeout_secs(backend)
    if is_text_reply and conversation_id:
        logger.info({
            "event": "image_text_reply_extended_poll",
            "conversation_id": conversation_id,
            "poll_timeout_secs": poll_timeout,
        })

    try:
        image_urls = backend.resolve_conversation_image_urls(
            conversation_id, file_ids, sediment_ids, poll_timeout_secs=poll_timeout,
        )
    except (ImageContentPolicyError, ImagePollTimeoutError) as exc:
        # 当检测到文本回复时，task error 不应直接判定为内容策略违规，
        # 因为图片可能仍在后台异步生成中
        if is_text_reply and isinstance(exc, ImageContentPolicyError):
            logger.warning({
                "event": "image_text_reply_task_error_ignored",
                "conversation_id": conversation_id,
                "error": str(exc),
            })
            image_urls = []
        else:
            raise
    except Exception as exc:
        # 当检测到文本回复时，首次轮询的临时网络错误不应直接中断，
        # 因为图片可能仍在后台异步生成中，后续 retry poll 会继续尝试。
        if is_text_reply and conversation_id:
            logger.warning({
                "event": "image_text_reply_first_poll_error_ignored",
                "conversation_id": conversation_id,
                "error": repr(exc)[:300],
            })
            image_urls = []
        else:
            raise

    if image_urls:
        if request.progress_callback:
            request.progress_callback("receiving_image")
        image_items = [
            {"b64_json": base64.b64encode(image_data).decode("ascii")}
            for image_data in backend.download_image_bytes(_limit_image_urls_for_request(image_urls, request))
        ]
        data = format_image_result(
            image_items,
            request.prompt,
            request.response_format,
            request.base_url,
            int(time.time()),
            output_format=request.output_format,
        )["data"]
        if data:
            _remove_image_conversation_later(backend, conversation_id)
            yield ImageOutput(kind="result", model=request.model, index=index, total=total, data=data, conversation_id=conversation_id)
        return

    if message:
        # 检测模型是否返回了文本描述（含 referenced_image_ids）而非实际生成图片
        # 这说明模型已发起图片生成工具调用，但 SSE 在工具完成前断开。
        # 此时应再尝试轮询图片结果，而不是直接把文本当作最终输出。
        # 当 is_text_reply 但 conversation_id 丢失时，尝试从最近对话列表恢复
        if is_text_reply and not conversation_id:
            try:
                import time as _time
                recovered_id = backend.find_conversation_by_prompt(
                    request.prompt, _time.time(), timeout_secs=5.0,
                )
                if recovered_id:
                    conversation_id = recovered_id
                    logger.info({
                        "event": "image_text_reply_conversation_id_recovered",
                        "conversation_id": conversation_id,
                        "message_preview": message[:200],
                    })
            except Exception as exc:
                logger.warning({
                    "event": "image_text_reply_conversation_id_recovery_failed",
                    "error": repr(exc)[:300],
                })
        if is_text_reply and conversation_id:
            logger.info({
                "event": "image_model_text_reply_retry_poll",
                "conversation_id": conversation_id,
                "message_preview": message[:200],
            })
            # 文本回复场景下，图片可能需要 4-5 分钟才能异步生成完成。
            # 使用配置的剩余总预算并允许短重试，避免因临时网络问题提前退出。
            MAX_POLL_RETRIES = 3
            for poll_attempt in range(1, MAX_POLL_RETRIES + 1):
                retry_poll_timeout = _image_remaining_timeout_secs(backend)
                if retry_poll_timeout <= 0:
                    break
                try:
                    polled_file_ids, polled_sediment_ids = backend._poll_image_results(
                        conversation_id,
                        retry_poll_timeout,
                        file_ids,
                        sediment_ids,
                    )
                    file_ids.extend(item for item in polled_file_ids if item and item not in file_ids)
                    sediment_ids.extend(item for item in polled_sediment_ids if item and item not in sediment_ids)
                    break  # 轮询成功，退出重试循环
                except Exception as exc:
                    error_str = str(exc)
                    is_transient = (
                        isinstance(exc, ImagePollTimeoutError)
                        or is_tls_connection_error(error_str)
                        or "upstream" in error_str.lower()
                        or "connection" in error_str.lower()
                        or "timeout" in error_str.lower()
                    )
                    logger.warning({
                        "event": "image_model_text_reply_poll_failed",
                        "conversation_id": conversation_id,
                        "poll_attempt": poll_attempt,
                        "error": repr(exc)[:300],
                        "is_transient": is_transient,
                    })
                    # 如果还有重试次数且不是超时/内容违规错误，继续重试
                    if poll_attempt < MAX_POLL_RETRIES and not isinstance(exc, (ImagePollTimeoutError, ImageContentPolicyError)):
                        # 递增退避：30s, 60s, 90s
                        backoff = 30.0 * poll_attempt
                        logger.info({
                            "event": "image_model_text_reply_poll_retry",
                            "conversation_id": conversation_id,
                            "poll_attempt": poll_attempt,
                            "backoff_secs": backoff,
                        })
                        _sleep_image_retry(backend, backoff)
                        continue
                    # 超时错误或重试次数用尽，停止重试
                    break

            if file_ids or sediment_ids:
                image_urls = backend.resolve_conversation_image_urls(
                    conversation_id, file_ids, sediment_ids, poll=False,
                )
                if image_urls:
                    if request.progress_callback:
                        request.progress_callback("receiving_image")
                    image_items = [
                        {"b64_json": base64.b64encode(image_data).decode("ascii")}
                        for image_data in backend.download_image_bytes(_limit_image_urls_for_request(image_urls, request))
                    ]
                    data = format_image_result(
                        image_items,
                        request.prompt,
                        request.response_format,
                        request.base_url,
                        int(time.time()),
                        output_format=request.output_format,
                    )["data"]
                    if data:
                        _remove_image_conversation_later(backend, conversation_id)
                        yield ImageOutput(kind="result", model=request.model, index=index, total=total, data=data, conversation_id=conversation_id)
                        return
        elif is_text_reply:
            logger.warning({
                "event": "image_model_text_reply_no_image",
                "conversation_id": conversation_id,
                "message_preview": message[:200],
            })
        yield ImageOutput(kind="message", model=request.model, index=index, total=total, text=message, conversation_id=conversation_id)
        return

    # 兜底：当 message 为空且图片 URL 解析失败时，先尝试一次短延迟重试轮询
    # 然后抛出明确错误而非让调用方得到 "upstream completed without generating images" 这种模糊报错
    logger.warning({
        "event": "image_stream_no_result_fallback",
        "conversation_id": conversation_id,
        "file_ids": file_ids,
        "sediment_ids": sediment_ids,
        "should_poll_for_image": should_poll_for_image,
    })
    # 当 should_poll_for_image 为 True 但 conversation_id 丢失时，尝试恢复
    if should_poll_for_image and not conversation_id:
        try:
            import time as _time
            recovered_id = backend.find_conversation_by_prompt(
                request.prompt, _time.time(), timeout_secs=5.0,
            )
            if recovered_id:
                conversation_id = recovered_id
                logger.info({
                    "event": "image_fallback_conversation_id_recovered",
                    "conversation_id": conversation_id,
                })
        except Exception as exc:
            logger.warning({
                "event": "image_fallback_conversation_id_recovery_failed",
                "error": repr(exc)[:300],
            })
    if should_poll_for_image and conversation_id:
        # 图片可能仍在异步处理中（上游 SSE 流在图片生成完成前就结束了）。
        # 使用配置的剩余总预算并允许短重试，避免因临时网络问题或图片尚未提交而提前退出。
        MAX_FALLBACK_POLL_RETRIES = 3
        for poll_attempt in range(1, MAX_FALLBACK_POLL_RETRIES + 1):
            retry_wait_secs = min(30.0 * poll_attempt, config.image_poll_initial_wait_secs * poll_attempt)
            logger.info({
                "event": "image_stream_retry_poll_after_wait",
                "conversation_id": conversation_id,
                "retry_wait_secs": retry_wait_secs,
                "poll_attempt": poll_attempt,
            })
            _sleep_image_retry(backend, retry_wait_secs)
            retry_poll_timeout = _image_remaining_timeout_secs(backend)
            if retry_poll_timeout <= 0:
                break
            try:
                polled_file_ids, polled_sediment_ids = backend._poll_image_results(
                    conversation_id,
                    retry_poll_timeout,
                    file_ids,
                    sediment_ids,
                )
                file_ids.extend(item for item in polled_file_ids if item and item not in file_ids)
                sediment_ids.extend(item for item in polled_sediment_ids if item and item not in sediment_ids)
                break  # 轮询成功，退出重试循环
            except Exception as exc:
                error_str = str(exc)
                is_transient = (
                    isinstance(exc, ImagePollTimeoutError)
                    or is_tls_connection_error(error_str)
                    or "upstream" in error_str.lower()
                    or "connection" in error_str.lower()
                    or "timeout" in error_str.lower()
                )
                logger.warning({
                    "event": "image_stream_retry_poll_failed",
                    "conversation_id": conversation_id,
                    "poll_attempt": poll_attempt,
                    "error": repr(exc)[:300],
                    "is_transient": is_transient,
                })
                # 如果还有重试次数且不是超时/内容违规错误，继续重试
                if poll_attempt < MAX_FALLBACK_POLL_RETRIES and not isinstance(exc, (ImagePollTimeoutError, ImageContentPolicyError)):
                    # 递增退避：30s, 60s
                    backoff = 30.0 * poll_attempt
                    logger.info({
                        "event": "image_stream_retry_poll_retry",
                        "conversation_id": conversation_id,
                        "poll_attempt": poll_attempt,
                        "backoff_secs": backoff,
                    })
                    _sleep_image_retry(backend, backoff)
                    continue
                # 超时错误或重试次数用尽，停止重试
                break
        
        if file_ids or sediment_ids:
            image_urls = backend.resolve_conversation_image_urls(
                conversation_id, file_ids, sediment_ids, poll=False,
            )
            if image_urls:
                if request.progress_callback:
                    request.progress_callback("receiving_image")
                image_items = [
                    {"b64_json": base64.b64encode(image_data).decode("ascii")}
                    for image_data in backend.download_image_bytes(_limit_image_urls_for_request(image_urls, request))
                ]
                data = format_image_result(
                    image_items,
                    request.prompt,
                    request.response_format,
                    request.base_url,
                    int(time.time()),
                    output_format=request.output_format,
                )["data"]
                if data:
                    _remove_image_conversation_later(backend, conversation_id)
                    yield ImageOutput(kind="result", model=request.model, index=index, total=total, data=data, conversation_id=conversation_id)
                    return
        
        # 重试后仍然失败，yield 错误消息
        yield ImageOutput(kind="message", model=request.model, index=index, total=total,
                          text="Image generation completed upstream but the result could not be retrieved. "
                               "The image may still be processing. Please try again in a moment.",
                          conversation_id=conversation_id)
    elif message:
        yield ImageOutput(kind="message", model=request.model, index=index, total=total, text=message, conversation_id=conversation_id)
    else:
        # conversation_id 也为空时（SSE 流极短、未捕获到会话 ID），
        # 仍然 yield 一条消息，避免 stream_image_outputs_with_pool 产生
        # "upstream completed without generating images" 模糊报错
        yield ImageOutput(kind="message", model=request.model, index=index, total=total,
                          text="Image generation started upstream but the response was incomplete. "
                               "Please try again.",
                          conversation_id=conversation_id)


def _codex_response_images(value: Any) -> list[str]:
    if isinstance(value, dict):
        if value.get("type") == "image_generation_call" and isinstance(value.get("result"), str):
            result = value["result"].strip()
            if result:
                return [result.split(",", 1)[1] if result.startswith("data:image/") else result]
        images: list[str] = []
        for item in value.values():
            images.extend(_codex_response_images(item))
        return images
    if isinstance(value, list):
        images: list[str] = []
        for item in value:
            images.extend(_codex_response_images(item))
        return images
    return []


def stream_codex_image_outputs(
        backend: OpenAIBackendAPI,
        request: ConversationRequest,
        index: int = 1,
        total: int = 1,
) -> Iterator[ImageOutput]:
    prompt = str(request.prompt or "")
    if request.n <= 1 and config.single_image_prompt_enabled:
        suffix = config.single_image_prompt_suffix.strip()
        if suffix and suffix not in prompt:
            prompt = f"{prompt.strip()}\n\n{suffix}"
    images = _codex_response_images(list(backend.iter_codex_image_response_events(
        prompt=prompt,
        images=request.images or [],
        size=request.size,
        quality=request.quality,
        output_format=request.output_format,
        frame_count=request.frame_count,
        frame_duration_ms=request.frame_duration_ms,
    )))
    if not images:
        raise ImageGenerationError("No image result found in response")
    if request.n <= 1 and config.single_image_hard_limit and len(images) > 1:
        logger.info({
            "event": "image_single_urls_truncated",
            "returned": len(images),
            "model": request.model,
        })
        images = images[:1]
    data = format_image_result(
        [{"b64_json": item, "revised_prompt": request.prompt} for item in images],
        request.prompt,
        request.response_format,
        request.base_url,
        int(time.time()),
        output_format=request.output_format,
    )["data"]
    if data:
        yield ImageOutput(kind="result", model=request.model, index=index, total=total, data=data)
        return
    raise ImageGenerationError("No image result found in response")


def _generate_single_image(
        request: ConversationRequest,
        index: int,
        total: int,
) -> list[ImageOutput]:
    """为单张图片执行生成逻辑（含重试），返回结果列表。

    该函数在独立线程中运行，每个线程使用不同的账号，
    实现并行生图，避免串行超时阻塞。
    """
    # 模型返回文本而非图片的最大重试次数
    MAX_TEXT_REPLY_RETRIES = 3
    # TLS 连接错误最大重试次数
    MAX_TLS_RETRIES = 3
    # 连接超时错误最大重试次数（同账号短等待重试）
    MAX_CONN_TIMEOUT_RETRIES = 3
    # 轮询超时错误最大重试次数（换账号重试）
    MAX_POLL_TIMEOUT_RETRIES = 4
    # 文件服务并发限流最大重试次数（换账号重试）
    MAX_CONCURRENCY_RETRIES = 3
    # 上游无图文本明确是额度/限流时，最多换几个账号快速重试
    MAX_LIMIT_RETRIES = 5
    # 带参考图上传文件 429（上传冷却）时，最多换几个账号快速重试
    MAX_UPLOAD_RETRIES = 5

    text_reply_retry_count = 0
    tls_retry_count = 0
    conn_timeout_retry_count = 0
    poll_timeout_retry_count = 0
    concurrency_retry_count = 0
    limit_retry_count = 0
    upload_retry_count = 0
    # codex 链路把参考图内联成 data URL 发到 /backend-api/codex/responses，不经过
    # /backend-api/files 上传，因此不能用「上传冷却」过滤/回写这类请求的账号。
    need_upload = bool(request.images) and not is_codex_image_model(request.model)
    # 本次请求已经用过的账号（超出额度的、或超时后换号重试时避开它们）
    tried_tokens: set[str] = set()
    # 当前请求的 plan/source 过滤条件（选号时写入，失败诊断用）
    pick_kwargs: dict[str, Any] = {}
    account_email = ""
    # 动图是逐帧生成，沿用静态图的 120 秒会在最后一帧前被掐断。
    image_timeout_secs = float(config.image_poll_timeout_secs)
    if request.output_format == "gif":
        image_timeout_secs = max(image_timeout_secs, GIF_IMAGE_TIMEOUT_SECS)
    request_deadline = time.monotonic() + image_timeout_secs
    diag_started = time.time()
    diag_attempts: list[dict[str, Any]] = []

    while True:
        remaining_before_attempt = request_deadline - time.monotonic()
        if remaining_before_attempt <= 0:
            exc = ImagePollTimeoutError(
                f"ChatGPT 生图超时（已等待 {image_timeout_secs:g} 秒）。"
                f"当前超时阈值可在 config.json 中调大 image_poll_timeout_secs，"
                f"也可能是账号被限流或生图队列拥堵导致。"
            )
            reason_override = (
                ("retry_budget_exhausted", "前面的尝试超时/失败后，剩余预算不足再开下一轮")
                if diag_attempts else
                ("budget_exhausted", "生图预算在开始请求前就已耗尽")
            )
            _emit_timeout_diagnostics(
                exc,
                request=request,
                index=index,
                total=total,
                budget_secs=image_timeout_secs,
                elapsed_secs=time.time() - diag_started,
                attempts=diag_attempts,
                reason_override=reason_override,
            )
            raise exc
        attempt_started = time.time()
        attempt_started_mono = time.monotonic()
        queue_started = time.time()
        try:
            if request.progress_callback:
                request.progress_callback("getting_account")
            plan_type, _ = split_image_model(request.model)
            codex_model = is_codex_image_model(request.model)
            pick_kwargs = {
                "plan_type": plan_type,
                "source_type": "codex" if codex_model else None,
                "plan_types": ("plus", "team", "pro") if codex_model and not plan_type else None,
                "need_upload": need_upload,
            }
            try:
                token = account_service.get_available_access_token(
                    excluded_tokens=set(tried_tokens),
                    **pick_kwargs,
                )
            except RuntimeError as exc:
                # ⚠️ 排除到「一个号都不剩」时（池里只有一两个号），不能当成
                #    「没额度」报给用户 —— 宁可重试刚超时那个号。
                #    但池里所有候选都在冷却/满载时，清空排除再取只会白等满
                #    image_quota_wait_secs 才报 busy，这里先快速判断有没有空槽。
                if not tried_tokens:
                    raise
                if isinstance(exc, ImagePoolBusyError) and not account_service.has_free_image_slot(
                    **pick_kwargs
                ):
                    raise
                tried_tokens.clear()
                token = account_service.get_available_access_token(**pick_kwargs)
        except RuntimeError as exc:
            if isinstance(exc, ImagePoolBusyError):
                # 号池里还有账号但当前全在冷却/在途占满 —— 暂时繁忙，503 可重试，
                # 不能当成 429 insufficient_quota（下游会直接停止调用）。
                busy_wrapped = ImageGenerationError(
                    str(exc) or "image quota is temporarily busy, please retry later",
                    status_code=503,
                    error_type="server_error",
                    code="image_pool_busy",
                    account_email=account_email,
                )
                busy_diag = getattr(exc, "pool_diagnostics", None)
                if isinstance(busy_diag, dict) and busy_diag:
                    try:
                        setattr(busy_wrapped, "pool_diagnostics", busy_diag)
                    except Exception:
                        pass
                raise busy_wrapped from exc
            pool_diag = getattr(exc, "pool_diagnostics", None)
            if isinstance(pool_diag, dict):
                logger.warning({
                    "event": "image_no_available_quota",
                    "model": request.model,
                    "index": index,
                    **pool_diag,
                })
            wrapped = ImageGenerationError(
                str(exc) or "image generation failed", account_email=account_email
            )
            if isinstance(pool_diag, dict):
                try:
                    setattr(wrapped, "pool_diagnostics", pool_diag)
                except Exception:
                    pass
            raise wrapped from exc
        queue_wait_ms = round(max(0.0, time.time() - queue_started) * 1000, 1)

        # 记住试过的号：超时/失败后重试时避开它（否则会反复挑回同一个号，
        # 把剩下的时间全烧在同一个出口上）
        tried_tokens.add(token)

        emitted_for_token = False
        returned_message = False
        returned_result = False
        account = account_service.get_account(token) or {}
        account_email = str(account.get("email") or "").strip()
        attempt_diag: dict[str, Any] = {
            "email": account_email,
            "queue_wait_ms": queue_wait_ms,
            "started_after_secs": round(max(0.0, time.time() - diag_started), 2),
        }
        logger.debug({
            "event": "image_account_lookup",
            "token_prefix": token[:12] + "..." if len(token) > 12 else token,
            "account_email": account_email,
            "account_found": bool(account),
            "index": index,
        })
        backend = None
        try:
            backend = OpenAIBackendAPI(access_token=token)
            backend.image_request_deadline = request_deadline
            backend.image_timeout_secs = image_timeout_secs
            if request.progress_callback:
                backend.progress_callback = request.progress_callback
            stream_fn = stream_codex_image_outputs if is_codex_image_model(request.model) else stream_image_outputs
            outputs: list[ImageOutput] = []
            for output in stream_fn(backend, request, index, total):
                if account_email and not output.account_email:
                    output.account_email = account_email
                if output.kind == "message":
                    decision = getattr(backend, "image_stream_decision", None)
                    if isinstance(decision, dict) and decision.get("kind"):
                        raise ImageAssistantTextError(
                            output.text or "Image generation was rejected by upstream policy.",
                            kind=str(decision.get("kind") or ""),
                            cooldown_secs=float(decision.get("cooldown_secs") or 0.0),
                            reason=str(decision.get("reason") or ""),
                            account_email=account_email,
                            conversation_id=output.conversation_id,
                        )
                    if request.message_as_error:
                        raise ImageGenerationError(
                            output.text or "Image generation was rejected by upstream policy.",
                            status_code=400,
                            error_type="invalid_request_error",
                            code="content_policy_violation",
                            account_email=account_email,
                            conversation_id=output.conversation_id,
                        )
                emitted_for_token = True
                returned_message = output.kind == "message"
                returned_result = returned_result or output.kind == "result"
                if (
                        output.kind == "result"
                        and request.n <= 1
                        and config.single_image_hard_limit
                        and isinstance(output.data, list)
                        and len(output.data) > 1
                ):
                    logger.info({
                        "event": "image_single_output_truncated",
                        "account_email": account_email,
                        "index": index,
                        "returned": len(output.data),
                    })
                    output.data = output.data[:1]
                outputs.append(output)
            if returned_message:
                account_service.mark_image_result(token, False, attempt_started=attempt_started_mono)
                return outputs
            if not returned_result:
                account_service.mark_image_result(token, False, attempt_started=attempt_started_mono)
                if emitted_for_token:
                    conv_id = outputs[-1].conversation_id if outputs else ""
                    raise ImageGenerationError(
                        "upstream completed without generating images",
                        status_code=400,
                        error_type="invalid_request_error",
                        code="no_image_generated",
                        account_email=account_email,
                        conversation_id=conv_id,
                    )
                return outputs
            account_service.mark_image_result(
                token, True, attempt_started=attempt_started_mono, used_upload=need_upload
            )
            return outputs
        except ImageAssistantTextError as exc:
            # 上游 SSE 只返回了可归类的无图文本：
            #   · 内容政策/用户提示词导致 → 不冷却、不记账号失败、不换号，直接 400
            #   · 技术故障 → 不冷却、不记账号失败，直接 502
            #   · 额度不足/限流 → 记账号级冷却（阶梯），快速换个账号再试
            logger.warning({
                "event": "image_assistant_text_error",
                "account_email": account_email,
                "index": index,
                "kind": exc.kind,
                "reason": exc.reason,
                "cooldown_secs": exc.cooldown_secs,
                "conversation_id": exc.conversation_id,
                "error": str(exc)[:300],
            })
            if exc.kind == "content_policy":
                # 内容政策/提示词问题与账号无关：不冷却、不记失败、不换号
                account_service.mark_image_result(
                    token, False, count_fail=False, attempt_started=attempt_started_mono
                )
                raise ImageGenerationError(
                    str(exc) or "Image generation was rejected by upstream policy.",
                    status_code=400,
                    error_type="invalid_request_error",
                    code="content_policy_violation",
                    account_email=account_email,
                    conversation_id=exc.conversation_id,
                ) from exc
            if exc.kind == "technical":
                account_service.mark_image_result(
                    token, False, count_fail=False, attempt_started=attempt_started_mono
                )
                raise ImageGenerationError(
                    str(exc) or "upstream image service temporarily unavailable",
                    status_code=502,
                    error_type="server_error",
                    code="upstream_error",
                    account_email=account_email,
                    conversation_id=exc.conversation_id,
                ) from exc
            # 额度不足 / 频率限流：账号级冷却（阶梯 + 文案里的恢复时间更优先）
            account_service.mark_image_result(
                token,
                False,
                kind=exc.kind,
                cooldown_secs=exc.cooldown_secs,
                reason=exc.reason or str(exc)[:120],
                attempt_started=attempt_started_mono,
            )
            _schedule_quota_calibration(token)
            limit_retry_count += 1
            # ⚠️ 不要因为「本轮已经产出过进度文本」就放弃换号重试：
            #    每次尝试的 outputs 都只存在本轮的局部列表里，重试时会被整个丢弃，
            #    失败尝试的 progress 文本不会先发给客户端，不存在重复文本问题。
            #    之前用 emitted_visible_text 拦住重试，导致额度文本刚流出几句 progress
            #    就只冷却一个号、直接失败（池里 40 多个正常号却报 no available quota）。
            if (
                limit_retry_count <= MAX_LIMIT_RETRIES
                and request_deadline > time.monotonic()
            ):
                logger.warning({
                    "event": "image_limit_account_retry",
                    "account_email": account_email,
                    "index": index,
                    "kind": exc.kind,
                    "retry_count": limit_retry_count,
                    "conversation_id": exc.conversation_id,
                })
                continue
            # ⚠️ 这里不能返回 429 insufficient_quota / "no available image quota"：
            #    这次只是连着几个账号返回了额度/限流文本（已逐个冷却），池里还有
            #    其它账号；返回 429 会让下游把它当额度永久耗尽直接停止调用。
            #    统一按「暂时没空槽位」返回 503 可重试，并附池状态快照便于排查。
            try:
                pool_diag = account_service.image_pool_diagnostics(
                    plan_type=pick_kwargs.get("plan_type"),
                    source_type=pick_kwargs.get("source_type"),
                    plan_types=pick_kwargs.get("plan_types"),
                    need_upload=need_upload,
                )
            except Exception:
                pool_diag = {}
            logger.warning({
                "event": "image_limit_retries_exhausted",
                "model": request.model,
                "index": index,
                "kind": exc.kind,
                "retry_count": limit_retry_count,
                "account_email": account_email,
                **pool_diag,
            })
            busy_exc = ImageGenerationError(
                "image quota is temporarily busy, please retry later",
                status_code=503,
                error_type="server_error",
                code="image_pool_busy",
                account_email=account_email,
                conversation_id=exc.conversation_id,
            )
            try:
                setattr(busy_exc, "pool_diagnostics", pool_diag)
            except Exception:
                pass
            raise busy_exc from exc
        except ImagePollTimeoutError as exc:
            account_service.mark_image_result(token, False, attempt_started=attempt_started_mono)
            account_service.record_image_timeout(
                token, attempt_started=attempt_started_mono, reason="生图轮询超时"
            )
            _schedule_quota_calibration(token)
            if account_email:
                setattr(exc, "account_email", account_email)
            attempt_diag["outcome"] = "timeout_poll"
            attempt_diag["elapsed_ms"] = round(max(0.0, time.time() - attempt_started) * 1000, 1)
            attempt_diag.update(_snapshot_backend_diag(backend))
            poll_diag = getattr(exc, "poll_diag", None)
            if isinstance(poll_diag, dict) and poll_diag:
                attempt_diag["poll"] = poll_diag
            conv_id = str(getattr(exc, "conversation_id", "") or "")
            if conv_id:
                attempt_diag["conversation_id"] = conv_id
            diag_attempts.append(attempt_diag)
            # 轮询超时：换账号重试（本轮已产出的 progress 会随重试丢弃，不会发给客户端）
            poll_timeout_retry_count += 1
            if poll_timeout_retry_count <= MAX_POLL_TIMEOUT_RETRIES and request_deadline > time.monotonic():
                logger.warning({
                    "event": "image_poll_timeout_retry",
                    "request_token": token,
                    "account_email": account_email,
                    "retry_count": poll_timeout_retry_count,
                    "index": index,
                    "error": str(exc)[:200],
                })
                continue
            logger.warning({
                "event": "image_poll_timeout_exhausted_retries",
                "request_token": token,
                "account_email": account_email,
                "retry_count": poll_timeout_retry_count,
                "index": index,
            })
            _emit_timeout_diagnostics(
                exc,
                request=request,
                index=index,
                total=total,
                budget_secs=image_timeout_secs,
                elapsed_secs=time.time() - diag_started,
                attempts=diag_attempts,
            )
            raise
        except ImageContentPolicyError as exc:
            # 内容政策/提示词拒绝：账号无辜，不记失败、不冷却
            account_service.mark_image_result(
                token, False, count_fail=False, attempt_started=attempt_started_mono
            )
            logger.warning({
                "event": "image_stream_content_policy_error",
                "request_token": token,
                "account_email": account_email,
                "error": str(exc),
                "index": index,
            })
            raise ImageGenerationError(
                str(exc) or "Image generation was rejected by upstream policy.",
                status_code=400,
                error_type="invalid_request_error",
                code="content_policy_violation",
                account_email=account_email,
                conversation_id=getattr(exc, "conversation_id", ""),
            ) from exc
        except ImageGenerationError as exc:
            is_policy_error = str(getattr(exc, "code", "") or "") == "content_policy_violation"
            account_service.mark_image_result(
                token,
                False,
                count_fail=not is_policy_error,
                attempt_started=attempt_started_mono,
            )
            if account_email and not getattr(exc, "account_email", ""):
                exc.account_email = account_email
            error_text = str(exc)
            # 如果是模型返回文本而非图片，尝试换账号重试
            if is_model_text_reply_instead_of_image(error_text):
                text_reply_retry_count += 1
                if text_reply_retry_count <= MAX_TEXT_REPLY_RETRIES:
                    logger.warning({
                        "event": "image_model_text_reply_retry",
                        "request_token": token,
                        "account_email": account_email,
                        "retry_count": text_reply_retry_count,
                        "index": index,
                        "error": error_text[:200],
                    })
                    continue
                logger.warning({
                    "event": "image_model_text_reply_exhausted_retries",
                    "request_token": token,
                    "account_email": account_email,
                    "retry_count": text_reply_retry_count,
                    "index": index,
                })
                raise ImageGenerationError(
                    "Image generation failed: the upstream model returned a text description "
                    "instead of generating an image. Please try again later.",
                    status_code=502,
                    error_type="server_error",
                    code="upstream_text_reply",
                    account_email=account_email,
                    conversation_id=getattr(exc, "conversation_id", ""),
                ) from exc
            logger.warning({
                "event": "image_stream_generation_error",
                "request_token": token,
                "account_email": account_email,
                "error": error_text,
                "index": index,
            })
            raise
        except Exception as exc:
            # 带参考图上传文件时的 429 单独走「上传冷却」，不能和生图对话限流混在一起：
            # 上传被限流的号纯文生图仍可用，下一次 edit 请求才会跳过它。
            upload_decision = classify_upload_limit_error(exc)
            if upload_decision.matched:
                # 上传保护限流不是生成失败：不计 fail（否则 fail_guard 会把仍能
                # 文生图的好号累计标成「异常」）。
                account_service.mark_image_result(
                    token, False, count_fail=False, attempt_started=attempt_started_mono
                )
                applied = account_service.record_upload_cooldown(
                    token,
                    cooldown_secs=upload_decision.cooldown_secs,
                    reason=upload_decision.reason,
                    attempt_started=attempt_started,
                )
                last_error = str(exc)
                attempt_diag["outcome"] = "upload_limit"
                attempt_diag["elapsed_ms"] = round(max(0.0, time.time() - attempt_started) * 1000, 1)
                attempt_diag["error"] = last_error[:300]
                diag_attempts.append(attempt_diag)
                logger.warning({
                    "event": "image_upload_limit_cooldown",
                    "request_token": token,
                    "account_email": account_email,
                    "index": index,
                    "cooldown_secs": round(applied, 1),
                    "error": last_error[:300],
                })
                upload_retry_count += 1
                try:
                    pool_diag = account_service.image_pool_diagnostics(**pick_kwargs)
                except Exception:
                    pool_diag = {}
                if (
                    upload_retry_count <= MAX_UPLOAD_RETRIES
                    and request_deadline > time.monotonic()
                    and account_service.has_free_image_slot(**pick_kwargs)
                ):
                    logger.warning({
                        "event": "image_upload_limit_retry",
                        "request_token": token,
                        "account_email": account_email,
                        "index": index,
                        "retry_count": upload_retry_count,
                        "error": last_error[:300],
                    })
                    continue
                logger.warning({
                    "event": "image_upload_limit_retries_exhausted",
                    "model": request.model,
                    "index": index,
                    "retry_count": upload_retry_count,
                    "account_email": account_email,
                    **pool_diag,
                })
                busy_exc = ImageGenerationError(
                    "image quota is temporarily busy, please retry later",
                    status_code=503,
                    error_type="server_error",
                    code="image_pool_busy",
                    account_email=account_email,
                )
                if isinstance(pool_diag, dict) and pool_diag:
                    try:
                        setattr(busy_exc, "pool_diagnostics", pool_diag)
                    except Exception:
                        pass
                raise busy_exc from exc
            cooldown_secs = float(config.image_timeout_retry_secs) if (
                isinstance(exc, ImageStreamHardTimeoutError) or is_image_concurrency_error(exc)
            ) else 0.0
            account_service.mark_image_result(
                token,
                False,
                cooldown_secs=cooldown_secs,
                attempt_started=attempt_started_mono,
            )
            last_error = str(exc)
            attempt_diag["outcome"] = (
                "timeout_stream" if isinstance(exc, ImageStreamHardTimeoutError)
                else ("timeout" if is_image_timeout_error(last_error) else "error")
            )
            attempt_diag["elapsed_ms"] = round(max(0.0, time.time() - attempt_started) * 1000, 1)
            attempt_diag["error"] = last_error[:300]
            attempt_diag.update(_snapshot_backend_diag(backend))
            diag_attempts.append(attempt_diag)
            logger.warning({
                "event": "image_stream_fail",
                "request_token": token,
                "account_email": account_email,
                "error": last_error,
                "index": index,
            })
            if is_image_concurrency_error(exc):
                concurrency_retry_count += 1
                if concurrency_retry_count <= MAX_CONCURRENCY_RETRIES and request_deadline > time.monotonic():
                    wait_secs = min(float(config.image_timeout_retry_secs), 10.0)
                    logger.warning({
                        "event": "image_stream_concurrency_retry",
                        "request_token": token,
                        "account_email": account_email,
                        "retry_count": concurrency_retry_count,
                        "index": index,
                        "wait_secs": wait_secs,
                        "error": last_error[:300],
                    })
                    _sleep_until_deadline(request_deadline, wait_secs)
                    continue
            if (
                    is_token_invalid_error(last_error)
                    or (isinstance(exc, UpstreamHTTPError) and exc.status_code == 401)
            ):
                refreshed_token = account_service.refresh_access_token(token, force=True, event="image_stream")
                if refreshed_token and refreshed_token != token:
                    token = refreshed_token
                    continue
                account_service.remove_invalid_token(token, "image_stream")
                continue
            # TLS/SSL 连接错误：自动重试
            if is_tls_connection_error(last_error):
                tls_retry_count += 1
                if tls_retry_count <= MAX_TLS_RETRIES and request_deadline > time.monotonic():
                    wait_secs = min(2.0 * tls_retry_count, 10.0)
                    logger.warning({
                        "event": "image_stream_tls_retry",
                        "request_token": token,
                        "account_email": account_email,
                        "retry_count": tls_retry_count,
                        "index": index,
                        "wait_secs": wait_secs,
                        "error": last_error[:200],
                    })
                    _sleep_until_deadline(request_deadline, wait_secs)
                    continue
            # 连接超时错误（curl 28）：同账号短等待重试，不切换账号
            if is_connection_timeout_error(last_error):
                conn_timeout_retry_count += 1
                if conn_timeout_retry_count <= MAX_CONN_TIMEOUT_RETRIES and request_deadline > time.monotonic():
                    wait_secs = min(3.0 * conn_timeout_retry_count, 9.0)
                    logger.warning({
                        "event": "image_stream_conn_timeout_retry",
                        "request_token": token,
                        "account_email": account_email,
                        "retry_count": conn_timeout_retry_count,
                        "index": index,
                        "wait_secs": wait_secs,
                        "error": last_error[:200],
                    })
                    _sleep_until_deadline(request_deadline, wait_secs)
                    continue
            wrapped = ImageGenerationError(
                image_stream_error_message(last_error),
                account_email=account_email,
                conversation_id="",
            )
            if isinstance(exc, ImageStreamHardTimeoutError) or is_image_timeout_error(last_error):
                _emit_timeout_diagnostics(
                    wrapped,
                    request=request,
                    index=index,
                    total=total,
                    budget_secs=image_timeout_secs,
                    elapsed_secs=time.time() - diag_started,
                    attempts=diag_attempts,
                )
            raise wrapped from exc
        finally:
            if backend is not None:
                backend.close()


def _wrap_failed_image_error(
        last_exc: Exception | None,
        last_error: str = "",
) -> ImageGenerationError:
    """多图生成全部失败时汇总成对外异常：保留原状态码/错误码（400/503 等），
    并带上超时诊断、账号邮箱、conversation_id 与池状态快照。"""
    if not last_error:
        last_error = str(last_exc or "") or (
            "no account in the pool could generate images — check account quota and rate-limit status"
        )
    if isinstance(last_exc, ImageGenerationError):
        status_code = int(getattr(last_exc, "status_code", 502) or 502)
        error_type = str(getattr(last_exc, "error_type", "") or "server_error")
        code = getattr(last_exc, "code", None) or "upstream_error"
        param = getattr(last_exc, "param", None)
    else:
        status_code, error_type, code, param = 502, "server_error", "upstream_error", None
    wrapped = ImageGenerationError(
        image_stream_error_message(last_error),
        status_code=status_code,
        error_type=error_type,
        code=code,
        param=param,
        conversation_id="",
    )
    if last_exc is not None:
        diag = resolve_timeout_diagnostics(last_exc)
        summary = resolve_timeout_summary(last_exc)
        if diag:
            wrapped.timeout_diagnostics = diag
        if summary:
            wrapped.timeout_summary = summary
        email = str(getattr(last_exc, "account_email", "") or "").strip()
        if email:
            wrapped.account_email = email
        conv_id = str(getattr(last_exc, "conversation_id", "") or "").strip()
        if conv_id:
            wrapped.conversation_id = conv_id
        pool_diag = getattr(last_exc, "pool_diagnostics", None)
        if isinstance(pool_diag, dict) and pool_diag:
            try:
                setattr(wrapped, "pool_diagnostics", pool_diag)
            except Exception:
                pass
    return wrapped


def stream_image_outputs_with_pool(request: ConversationRequest) -> Iterator[ImageOutput]:
    """并行生成多张图片，每张图片使用独立线程和账号，互不阻塞。"""
    try:
        request.output_format, request.frame_count, request.frame_duration_ms = normalize_image_output(
            request.output_format, request.frame_count, request.frame_duration_ms
        )
    except ValueError as exc:
        raise ImageGenerationError(
            str(exc), status_code=400, error_type="invalid_request_error", code="invalid_image_output"
        ) from exc
    if request.output_format == "gif" and request.images:
        raise ImageGenerationError(
            "图片编辑暂不支持 GIF 输出，请改用 png", status_code=400, code="invalid_image_output"
        )
    if not is_supported_image_model(request.model):
        raise ImageGenerationError("unsupported image model,supported models: " + ", ".join(sorted(supported_image_models())))

    if request.n <= 1:
        # 单张图片，直接执行（无需线程池开销）
        outputs = _generate_single_image(request, 1, 1)
        for output in outputs:
            yield output
        return

    # 多张图片：根据配置选择并行或串行执行
    if not config.image_parallel_generation:
        logger.info({
            "event": "image_serial_generation_start",
            "n": request.n,
            "model": request.model,
        })
        # 与并行模式保持一致：单张失败不丢弃其它已成功的图片，全部失败才抛错
        emitted = False
        serial_errors: list[Exception] = []
        for index in range(1, request.n + 1):
            try:
                outputs = _generate_single_image(request, index, request.n)
            except Exception as exc:
                serial_errors.append(exc)
                logger.warning({
                    "event": "image_serial_generation_error",
                    "index": index,
                    "error": str(exc)[:300],
                })
                continue
            for output in outputs:
                emitted = True
                yield output
        if emitted:
            for exc in serial_errors:
                logger.warning({
                    "event": "image_serial_partial_failure",
                    "error": str(exc)[:200],
                })
            return
        if serial_errors:
            raise _wrap_failed_image_error(serial_errors[-1])
        return

    logger.info({
        "event": "image_parallel_generation_start",
        "n": request.n,
        "model": request.model,
    })
    # 每张图片一个线程，同时启动
    futures = {}
    results: dict[int, list[ImageOutput]] = {}
    errors: dict[int, Exception] = {}
    with ThreadPoolExecutor(max_workers=request.n) as executor:
        for index in range(1, request.n + 1):
            future = executor.submit(_generate_single_image, request, index, request.n)
            futures[future] = index

        # 按完成顺序收集结果
        for future in as_completed(futures):
            index = futures[future]
            try:
                results[index] = future.result()
            except Exception as exc:
                errors[index] = exc
                logger.warning({
                    "event": "image_parallel_generation_error",
                    "index": index,
                    "error": str(exc)[:300],
                })

    # yield 结果：跳过索引顺序限制，不再让低索引失败阻塞高索引成功结果
    emitted = False
    last_error = ""
    last_exc: Exception | None = None
    # 先 yield 所有成功的结果
    for index in range(1, request.n + 1):
        if index in results:
            for output in results[index]:
                emitted = True
                yield output
        elif index in errors:
            last_exc = errors[index]
            last_error = str(last_exc)
            if not emitted:
                logger.warning({
                    "event": "image_parallel_failure_before_success",
                    "failed_index": index,
                    "error": last_error[:200],
                })

    # 如果有失败但也有成功，记录警告
    if emitted:
        for index in range(1, request.n + 1):
            if index in errors:
                logger.warning({
                    "event": "image_parallel_partial_failure",
                    "failed_index": index,
                    "error": str(errors[index])[:200],
                })
        return

    raise _wrap_failed_image_error(last_exc, last_error)


def stream_image_chunks(outputs: Iterable[ImageOutput]) -> Iterator[dict[str, Any]]:
    for output in outputs:
        yield output.to_chunk()


def collect_image_outputs(outputs: Iterable[ImageOutput]) -> dict[str, Any]:
    created = None
    data: list[dict[str, Any]] = []
    message = ""
    progress_parts: list[str] = []
    account_email = ""
    for output in outputs:
        created = created or output.created
        if output.account_email and not account_email:
            account_email = output.account_email
        if output.kind == "progress" and output.text:
            progress_parts.append(output.text)
        elif output.kind == "message":
            message = output.text
        elif output.kind == "result":
            data.extend(output.data)

    result: dict[str, Any] = {"created": created or int(time.time()), "data": data}
    if not data:
        text = message or "".join(progress_parts).strip()
        if text:
            result["message"] = text
    if account_email:
        result["_account_email"] = account_email
    return result
