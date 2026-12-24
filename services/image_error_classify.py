"""上游生图返回「无图助手文本」时的分类与冷却解析。

网页生图 SSE 结束时如果只有文本、没有图片 file_id，文本含义可能完全不同：
- 配额/套餐用尽 → 账号级冷却（不应该继续拿它出图）
- 频率限流 → 账号级冷却（短档）
- 内容政策/用户提示词导致 → 不能冷却、不能记账号失败
- 上游技术故障 → 不冷却
- 其它未知文本 → 不冷却，继续原轮询逻辑

只有明确命中前几类才返回对应 kind；未知一律 unknown，避免误伤正常账号。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

SHANGHAI_TZ = timezone(timedelta(hours=8))

# 优先级：内容政策 > 配额 > 频率限制 > 技术故障
_POLICY_PATTERNS = (
    re.compile(
        r"(内容政策|安全政策|使用政策|内容规范|內容規範|安全规范|安全規範|内容安全|內容安全|"
        r"违反.*政策|違反.*政策|不符合.*政策|不当内容|不當內容|版权|版權|未成年|"
        r"content\s+policy|usage\s+polic|safety\s+(?:polic|guideline)|"
        r"violat(?:es?|ing)\s+(?:our\s+)?(?:content|usage|safety)?\s*polic|copyright)",
        re.IGNORECASE,
    ),
)
_QUOTA_PATTERNS = (
    re.compile(
        r"((?:套餐.*?)?(?:额度|額度|配额|配額)(?:已)?(?:不足|用完|用盡|用尽|耗尽|耗盡|超限)|"
        r"(?:额度|額度|配额|配額)不足.*?(?:图像|圖像|图片|圖片)|"
        r"(?:会有|會有|将有|將有)更多(?:额度|額度|配额|配額)可用|"
        r"(?:已)?(?:达到|達到|超出|超过|超過).{0,30}?(?:(?:图像|圖像|图片|圖片|生图|生圖)(?:生成)?|生成|次数|次數)(?:的)?(?:次数|次數|数量|數量|张数|張數)?(?:的)?(?:上限|限额|限額)|"
        r"(?:图像|圖像|图片|圖片|生图|生圖)(?:生成)?(?:额度|額度|配额|配額)(?:已)?(?:用完|耗尽|耗盡|不足)|"
        r"plan\s+limit.*image|limit\s+for\s+(?:creating|generating)\s+images|"
        r"image\s+generation\s+limit|more\s+(?:images?\s+)?will\s+be\s+available\s+after|"
        r"reached.*image.*(?:limit|cap)|out\s+of\s+image\s+(?:generation\s+)?(?:credits|quota)|"
        r"you(?:'ve|\s+have)?\s+reached\s+(?:your\s+)?(?:[^.!?\n]{0,40}?\b(?:image|images|image\s+generation|daily|weekly|monthly)\b[^.!?\n]{0,40}?\b(?:limit|cap|quota)|"
        r"limit\s+for\s+(?:creating|generating|image)|(?:image|images|image\s+generation)\s+(?:limit|cap)))",
        re.IGNORECASE,
    ),
)
_RATE_LIMIT_PATTERNS = (
    re.compile(
        r"((?:频率|頻率)限制|(?:请求|請求)(?:过于|過於)(?:频繁|頻繁)|"
        r"(?:生成|生图|生圖|图片|圖片|图像|圖像|操作)(?:过于|過於)(?:频繁|頻繁)|"
        r"(?:已被?|账号|帳號)?限流|(?:触发|觸發)了.*?(?:系统|系統)?(?:频率|頻率)?(?:限制|限流)|"
        r"rate\s*limit|too\s+many\s+requests|generating\s+images?\s+too\s+quickly|"
        r"slow\s+down|try\s+again\s+in\s+\d+\s*(?:seconds?|secs?|minutes?|mins?))",
        re.IGNORECASE,
    ),
)
_TECHNICAL_PATTERNS = (
    re.compile(
        r"(遇到技[术術][错錯誤]|技[术術]故障|生[图圖]服[务務].*?(?:异常|異常|故障)|"
        r"technical\s+(?:error|issue)|something\s+went\s+wrong)",
        re.IGNORECASE,
    ),
)
# 纯拒绝文案（放在配额/限流/技术之后判断，避免把「因为额度不足无法生成」误判成内容政策）
_REFUSAL_PATTERNS = (
    re.compile(
        r"(不能生成|無法生成|无法生成|不能帮助|不能幫助|无法帮助|無法幫助|"
        r"抱歉.*不能|抱歉.*无法|cannot\s+generate|cannot\s+help|can't\s+help|unable\s+to\s+generate)",
        re.IGNORECASE,
    ),
)

_CN_DURATION_RE = re.compile(
    r"(?:约|約|等待约?|需要等待约?|请等待?|等|在|after|in|wait(?:\s+about)?)?\s*\*{0,2}\s*"
    r"(\d+)\s*\*{0,2}\s*(?:个)?\s*(小时|小時|分钟|分鐘|秒)"
    r"(?:\s*(?:零|又)?\s*(\d+)\s*\*{0,2}\s*(分钟|分鐘|秒))?",
    re.IGNORECASE,
)
_EN_DURATION_RE = re.compile(
    r"\*{0,2}\s*(\d+)\s*\*{0,2}\s*(hours?|hrs?|minutes?|mins?|seconds?|secs?)"
    r"(?:\s*(?:and\s*)?\*{0,2}\s*(\d+)\s*\*{0,2}\s*(minutes?|mins?|seconds?|secs?))?",
    re.IGNORECASE,
)
_UPLOAD_LIMIT_RE = re.compile(
    r"(upload_protection_limit_exceeded|文件上传上限|文件上傳上限|file\s+upload\s+limit)",
    re.IGNORECASE,
)
_CLOCK_TIME_RE = re.compile(
    r"(?:不过|不過|在|于|於|到|至|after|until|at)\s*\*{0,2}\s*(明天|次日|今天|今日)?\s*"
    r"(凌晨|早上|上午|中午|下午|傍晚|晚上)?\s*\*{0,2}\s*(\d{1,2})\s*[:：]\s*(\d{2})\s*(AM|PM)?\s*\*{0,2}",
    re.IGNORECASE,
)


@dataclass
class AssistantTextDecision:
    kind: str  # content_policy | quota | rate_limit | technical | unknown
    cooldown_secs: float = 0.0
    reason: str = ""


@dataclass
class UploadLimitDecision:
    matched: bool = False
    cooldown_secs: float = 0.0
    reason: str = ""


def _structured_reset_seconds(body: object, now: datetime) -> float | None:
    """从上游 429 body 的 JSON 结构化字段里提取重置秒数（resets_in_seconds / resets_at 等）。"""
    data: object = body
    if isinstance(data, str):
        raw = data.strip()
        if not raw.startswith("{"):
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(data, dict):
        return None
    candidates: list[dict] = [data]
    for key in ("detail", "error"):
        nested = data.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
    now_ts = now.timestamp()
    for obj in candidates:
        for key in ("resets_in_seconds", "clears_in", "retry_after", "retry_after_seconds"):
            value = obj.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return float(value)
        for key in ("resets_at", "reset_after", "reset_at"):
            value = obj.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if float(value) > now_ts:
                    return float(value) - now_ts
            elif isinstance(value, str) and value.strip():
                try:
                    target = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
                except ValueError:
                    continue
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                seconds = (target.astimezone(timezone.utc) - now).total_seconds()
                if seconds > 0:
                    return seconds
    return None


def classify_upload_limit_error(error: object, *, now: datetime | None = None) -> UploadLimitDecision:
    """识别「带参考图上传文件」时的 429（与生图对话限流分开冷却）。

    ⚠️ 只认 HTTP 429；上传接口的限流不代表账号不能文生图，调用方应只把它记到
       上传冷却维度，并在需要上传参考图时跳过该号。
    """
    try:
        status = int(getattr(error, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return UploadLimitDecision()
    if status != 429:
        return UploadLimitDecision()
    context = str(getattr(error, "context", "") or "")
    body = getattr(error, "body", None)
    try:
        body_text = json.dumps(body, ensure_ascii=False) if isinstance(body, (dict, list)) else str(body or "")
    except (TypeError, ValueError):
        body_text = repr(body)
    is_file_download = context.startswith("/backend-api/files/download") or (
        context.startswith("/backend-api/files/") and "/download" in context
    )
    if is_file_download:
        # 下载接口的 429 不是上传限流（哪怕 body 里带 upload 字样）
        return UploadLimitDecision()
    is_upload = (
        context.startswith("/backend-api/files")
        or context in {"image upload", "image_upload"}
        or bool(_UPLOAD_LIMIT_RE.search(body_text))
    )
    if not is_upload:
        return UploadLimitDecision()
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    seconds = _structured_reset_seconds(body, current)
    if seconds is None or seconds <= 0:
        retry_after = getattr(error, "retry_after", None)
        try:
            if retry_after is not None and float(retry_after) > 0:
                seconds = float(retry_after)
        except (TypeError, ValueError):
            seconds = None
    if seconds is None or seconds <= 0:
        seconds = parse_recovery_seconds(body_text, now=current)
    if seconds and seconds > 0:
        seconds = min(max(float(seconds), 30.0), 6 * 3600.0)
    else:
        seconds = 0.0
    return UploadLimitDecision(True, seconds, "文件上传限流")


def _parse_duration_seconds(text: str) -> float | None:
    """从文案里解析相对时长，例如 '2小时30分钟' / 'in 15 minutes'。"""
    if not text:
        return None
    # 中文
    match = _CN_DURATION_RE.search(text)
    if match:
        first = int(match.group(1) or 0)
        unit = match.group(2) or ""
        second = int(match.group(3) or 0)
        second_unit = match.group(4) or ""
        total = 0
        if "时" in unit or "時" in unit:
            total += first * 3600
        elif "分" in unit:
            total += first * 60
        else:
            total += first
        if second:
            total += second * 60 if "分" in second_unit else second
        if total > 0:
            return float(total)
    # 英文
    match = _EN_DURATION_RE.search(text)
    if match:
        first = int(match.group(1) or 0)
        unit = (match.group(2) or "").lower()
        second = int(match.group(3) or 0)
        second_unit = (match.group(4) or "").lower()
        total = 0
        if unit.startswith("h"):
            total += first * 3600
        elif unit.startswith("m"):
            total += first * 60
        else:
            total += first
        if second:
            total += second * 60 if second_unit.startswith("m") else second
        if total > 0:
            return float(total)
    return None


def _parse_clock_time_seconds(text: str, now: datetime | None = None) -> float | None:
    """解析 '不过 17:11 后'/'after 5:11 PM' 这类绝对时刻，返回距现在的秒数。"""
    match = _CLOCK_TIME_RE.search(text or "")
    if not match:
        return None
    try:
        current = (now or datetime.now(SHANGHAI_TZ)).astimezone(SHANGHAI_TZ)
        day_hint = match.group(1) or ""
        period = (match.group(2) or "").strip()
        hour = int(match.group(3))
        minute = int(match.group(4))
        ampm = (match.group(5) or "").upper()
        if ampm == "PM" and hour < 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        elif period in {"下午", "傍晚", "晚上"} and hour < 12:
            hour += 12
        elif period == "中午" and hour < 11:
            hour += 12
        elif period == "凌晨" and hour == 12:
            hour = 0
        day_offset = 0
        if day_hint in {"明天", "次日"}:
            day_offset = 1
        elif day_hint == "今天":
            day_offset = 0
        target_date = (current + timedelta(days=day_offset)).date()
        target = datetime.combine(target_date, time(hour=hour % 24, minute=minute), tzinfo=SHANGHAI_TZ)
        if target <= current:
            # 没写「明天」且时间已过，按次日同一时刻算
            target += timedelta(days=1)
        seconds = (target - current).total_seconds()
        return float(seconds) if seconds > 0 else None
    except Exception:
        return None


def parse_recovery_seconds(text: str, *, now: datetime | None = None) -> float | None:
    """从上游文案中解析冷却/恢复时长（相对时长或绝对时刻）。"""
    duration = _parse_duration_seconds(text)
    if duration:
        return duration
    return _parse_clock_time_seconds(text, now=now)


def classify_assistant_no_image_text(text: object, *, now: datetime | None = None) -> AssistantTextDecision:
    """对无图 assistant 文本做确定性分类。

    ⚠️ 只做保守匹配：未知文本一律返回 unknown（不冷却、不记失败），
       避免把用户的提示词或模型普通说明误判成账号问题。
    """
    message = str(text or "").strip()
    if not message:
        return AssistantTextDecision("unknown")

    # 1. 内容政策/用户提示词导致 —— 最高优先级，绝不冷却/不记账号失败
    if any(pattern.search(message) for pattern in _POLICY_PATTERNS):
        return AssistantTextDecision("content_policy", reason="内容政策拒绝")

    # 2. 套餐/生图额度用尽
    if any(pattern.search(message) for pattern in _QUOTA_PATTERNS):
        seconds = parse_recovery_seconds(message, now=now) or 0.0
        if seconds > 0:
            seconds = min(max(seconds, 60.0), 24 * 3600.0)
        return AssistantTextDecision("quota", cooldown_secs=seconds, reason="生图额度不足")

    # 3. 频率限制
    if any(pattern.search(message) for pattern in _RATE_LIMIT_PATTERNS):
        seconds = parse_recovery_seconds(message, now=now) or 0.0
        if seconds > 0:
            seconds = min(max(seconds, 30.0), 2 * 3600.0)
        return AssistantTextDecision("rate_limit", cooldown_secs=seconds, reason="生图频率限流")

    # 4. 上游技术故障
    if any(pattern.search(message) for pattern in _TECHNICAL_PATTERNS):
        return AssistantTextDecision("technical", reason="上游生图技术故障")

    # 5. 纯拒绝文案（没命中任何配额/限流规则）：按内容政策处理，不冷却、不记失败
    if any(pattern.search(message) for pattern in _REFUSAL_PATTERNS):
        return AssistantTextDecision("content_policy", reason="模型拒绝生成")

    return AssistantTextDecision("unknown")
