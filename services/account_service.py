from __future__ import annotations

import base64
import json
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Condition, Lock, Thread
from typing import Any
from urllib.parse import urlencode

from services.config import config
from services.log_service import (
    LOG_TYPE_ACCOUNT,
    log_service,
)
from services.storage.base import StorageBackend
from utils.helper import anonymize_token


def _release_bind_proxies(proxies: list[str]) -> None:
    """账号从号池移除后，把它占用的**静态代理绑定名额**还回去。

    ⚠️ 以前只有「注册结果导入号池失败」会回滚绑定名额；号池里删账号
    从不释放 → 静态代理默认只能绑 10 个号，删了号名额也不回来，
    慢慢就"名额已满"，新号只能直连入池。
    """
    unique = {str(p or "").strip() for p in (proxies or []) if str(p or "").strip()}
    if not unique:
        return
    try:
        from services.storage import register_store as store
    except Exception:  # noqa: BLE001
        return
    for proxy in unique:
        try:
            if store.is_static_proxy(proxy):
                store.release_bind_proxy(proxy)
        except Exception:  # noqa: BLE001
            # 释放失败不影响删除账号本身
            continue


class ImagePoolBusyError(RuntimeError):
    """号池里还有可用账号，但当前全在冷却/在途占满，排队等待后仍无空闲槽位。

    与「真的没有号/没额度」区分开：这种情况是短暂的，对外应返回 503 可重试，
    不能返回 429 insufficient_quota（下游会把它当成额度永久耗尽并停止调用）。
    """


class AccountService:
    """账号池服务，使用 token -> account 的 dict 保存账号。"""

    _NEW_ACCOUNT_INVALID_GRACE_SECONDS = 10 * 60
    _INVALID_CONFIRM_SECONDS = 30
    _ACCESS_TOKEN_REFRESH_SKEW_SECONDS = 24 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_SECONDS = 3 * 24 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_ERROR_BACKOFF_SECONDS = 6 * 60 * 60
    _REFRESH_TOKEN_KEEPALIVE_BATCH_SIZE = 3
    # 生图账号级冷却阶梯（秒）。参考上游 Go v2.2.1 的运行时冷却：
    # 不靠会失真的本地 quota 选号，而是失败后把账号摘出候选池一段时间。
    #   配额/套餐用尽：15m → 30m → 60m → 120m
    #   频率限制 / 429：3m → 6m → 15m → 30m
    #   轮询连续超时：5m → 10m → 20m（连续 3 次才触发短冷却）
    _IMAGE_COOLDOWN_LADDERS: dict[str, tuple[float, ...]] = {
        "quota": (15 * 60, 30 * 60, 60 * 60, 120 * 60),
        "rate_limit": (3 * 60, 6 * 60, 15 * 60, 30 * 60),
        "timeout": (5 * 60, 10 * 60, 20 * 60),
    }
    # 上传冷却阶梯（秒）：带参考图时上传文件接口 429（upload_protection_limit_exceeded 等）。
    # 与生图冷却分轨：上传被限流不代表账号不能文生图，只影响需要上传参考图的请求。
    _UPLOAD_COOLDOWN_LADDER: tuple[float, ...] = (5 * 60, 15 * 60, 30 * 60, 60 * 60)
    _IMAGE_TIMEOUT_COOLDOWN_THRESHOLD = 3
    _TOKEN_REFRESH_ERROR_BACKOFF_SECONDS = 5 * 60
    _OAUTH_TOKEN_URL = "https://auth.openai.com/oauth/token"
    _OAUTH_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
    # Codex CLI 的公开 OAuth client（无 client_secret，PKCE 保护）。
    #
    # ⚠️ codex 来源的账号必须用这个 client_id 刷新 —— OAuth grant 是绑定
    #    client 的：用 platform 的 client_id 去刷 codex 的 refresh_token，
    #    auth.openai.com 会直接返回 invalid_grant，那个号就永远刷不出来。
    #    跟 services/register/auth_flow.py 的 _build_codex_authorize 保持一致。
    _CODEX_OAUTH_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
    _OAUTH_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/145.0.0.0 Safari/537.36"
    )

    # 刷新进度追踪
    _refresh_progress: dict[str, dict] = {}
    _refresh_progress_lock = Lock()
    # 重新登录进度追踪
    _relogin_progress: dict[str, dict] = {}
    _relogin_progress_lock = Lock()

    def __init__(self, storage_backend: StorageBackend):
        self.storage = storage_backend
        self._lock = Lock()
        self._token_refresh_lock = Lock()
        self._image_slot_condition = Condition(self._lock)
        self._index = 0
        self._accounts = self._load_accounts()
        self._image_inflight: dict[str, int] = {}
        self._image_cooldown_until: dict[str, float] = {}
        # 账号级冷却升级：连续触发次数 / 连续轮询超时次数；成功后清零
        self._image_cooldown_streak: dict[str, int] = {}
        # 冷却来源（kind / reason）—— 仅内存展示用，给号池管理显示「等待释放」原因
        self._image_cooldown_meta: dict[str, dict[str, str]] = {}
        self._image_timeout_streak: dict[str, int] = {}
        self._quota_calibration_inflight: set[str] = set()
        self._token_aliases: dict[str, str] = {}
        # ── 候选索引 ──
        # 每次生图请求都要从「状态正常 + 额度 > 在途 + 不在冷却 + 符合 plan 过滤」
        # 的账号里挑一个。账号数一多，每请求全表扫就白费了。
        # 这里缓存「按过滤条件算好的候选 token 元组」：
        #   · _accounts_rev 每次账号发生变化就 +1（见 _invalidate_image_index）
        #   · 缓存条目带 rev，rev 不一致才重扫
        # 在途数变化**不**影响候选集合（在途/额度是选中时逐个判断的），
        # 所以稳态下每请求就是「取缓存 + 从游标往后找第一个有容量的」。
        self._accounts_rev = 0
        self._image_ready_cache: dict[tuple[str, str, tuple[str, ...]], tuple[int, tuple[str, ...]]] = {}
        self._cumulative_total = self._load_cumulative_total()

    def _get_cumulative_file(self) -> Path:
        from services.config import DATA_DIR
        return DATA_DIR / ".cumulative_total"

    def _load_cumulative_total(self) -> int:
        try:
            f = self._get_cumulative_file()
            if f.exists():
                return int(f.read_text().strip())
        except Exception:
            pass
        return len(self._accounts)

    def _save_cumulative_total(self) -> None:
        try:
            self._get_cumulative_file().write_text(str(self._cumulative_total))
        except Exception:
            pass

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _shanghai_today() -> str:
        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")

    @staticmethod
    def _decode_jwt_payload(token: str) -> dict:
        try:
            payload = str(token or "").split(".")[1]
            payload += "=" * ((4 - len(payload) % 4) % 4)
            import base64
            import json
            data = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _parse_time(value: object) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            try:
                parsed = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _timestamp_to_iso(value: object) -> str:
        try:
            ts = int(value)
        except (TypeError, ValueError):
            return ""
        tz = timezone(timedelta(hours=8))
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(tz).isoformat()

    def _load_accounts(self) -> dict[str, dict]:
        accounts = self.storage.load_accounts()
        return {
            normalized["access_token"]: normalized
            for item in accounts
            if (normalized := self._normalize_account(item)) is not None
        }

    def _save_accounts(self) -> None:
        self.storage.save_accounts(list(self._accounts.values()))
        # 账号结构/额度/状态变了 → 候选索引必须失效
        self._invalidate_image_index()

    def _persist_account(self, access_token: str) -> None:
        """只落盘**一个**账号。

        ⚠️ 为什么需要：`_save_accounts()` 会把整个号池重新序列化 + 整表 UPSERT。
        生图每次成功都要扣一次额度 —— 号池 2000 个号时，一张图就要写 2000 行。
        数据库后端支持单行 upsert，就只碰这一行；JSON 后端只能整文件重写，回退。
        """
        access_token = self._resolve_access_token_locked(access_token)
        saver = getattr(self.storage, "save_account", None)
        if callable(saver):
            account = self._accounts.get(access_token)
            if account is not None:
                saver(account)
                self._invalidate_image_index()
                return
        self._save_accounts()

    def _invalidate_image_index(self) -> None:
        """账号有任何变化（增删/改额度/改状态/换 token）时调用。

        只 bump 版本号 + 清缓存，不做全表重算 —— 重算推迟到下一次真正取号时，
        这样批量改账号（导入/刷新）不会卡在重复扫描上。
        """
        self._accounts_rev += 1
        self._image_ready_cache.clear()

    def _drop_account_locked(self, access_token: str) -> str:
        """持锁状态下把账号从内存号池移除并清掉所有内存态字段，返回其绑定的代理。

        ⚠️ 只动内存并返回代理地址；落盘由调用方负责。静态代理绑定名额的释放
        属于数据库 I/O，必须由调用方在锁外调用 `_release_bind_proxies`。
        """
        account = self._accounts.pop(access_token, None) or {}
        self._image_inflight.pop(access_token, None)
        self._image_cooldown_until.pop(access_token, None)
        self._image_cooldown_streak.pop(access_token, None)
        self._image_cooldown_meta.pop(access_token, None)
        self._image_timeout_streak.pop(access_token, None)
        self._quota_calibration_inflight.discard(access_token)
        self._token_aliases = {
            old: new
            for old, new in self._token_aliases.items()
            if old != access_token and new != access_token
        }
        return str(account.get("proxy") or "").strip()

    @staticmethod
    def _is_image_account_available(account: dict) -> bool:
        if not isinstance(account, dict):
            return False
        if account.get("status") in {"禁用", "限流", "异常"}:
            return False
        return int(account.get("quota") or 0) > 0

    @classmethod
    def _account_matches_plan_type(cls, account: dict, plan_type: str | None = None) -> bool:
        if not plan_type:
            return True
        normalized_plan = cls._normalize_account_type(plan_type)
        normalized_account = cls._normalize_account_type(account.get("type"))
        if not normalized_plan or not normalized_account:
            return False
        return normalized_plan.lower() == normalized_account.lower()

    @classmethod
    def _account_matches_source_type(cls, account: dict, source_type: str | None = None) -> bool:
        if not source_type:
            return True
        return cls._normalize_source_type(account.get("source_type")) == cls._normalize_source_type(source_type)

    @classmethod
    def _account_matches_any_plan_type(cls, account: dict, plan_types: set[str] | tuple[str, ...] | None = None) -> bool:
        if not plan_types:
            return True
        normalized_account = cls._normalize_account_type(account.get("type"))
        normalized_plans = {
            normalized
            for plan_type in plan_types
            if (normalized := cls._normalize_account_type(plan_type))
        }
        return bool(normalized_account and normalized_account in normalized_plans)

    @staticmethod
    def _normalize_source_type(value: object) -> str:
        return str(value or "web").strip().lower() or "web"

    @staticmethod
    def _normalize_account_type(value: object) -> str | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        key = raw.lower().replace("-", "_").replace(" ", "_")
        compact = key.replace("_", "")
        aliases = {
            "free": "free",
            "plus": "Plus",
            "pro": "Pro",
            "prolite": "ProLite",
            "team": "Team",
            "business": "Team",
            "enterprise": "Enterprise",
        }
        return aliases.get(compact) or aliases.get(key) or raw

    def _search_account_type(self, payload: object) -> str | None:
        if isinstance(payload, dict):
            for key in ("plan_type", "account_plan", "account_type", "subscription_type", "type"):
                plan = self._normalize_account_type(payload.get(key))
                if plan:
                    return plan
            for value in payload.values():
                plan = self._search_account_type(value)
                if plan:
                    return plan
        elif isinstance(payload, list):
            for value in payload:
                plan = self._search_account_type(value)
                if plan:
                    return plan
        return None

    def _normalize_account(self, item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        access_token = item.get("access_token") or item.get("accessToken") or ""
        if not access_token:
            return None
        normalized = dict(item)
        normalized.pop("accessToken", None)
        normalized["access_token"] = access_token
        if str(normalized.get("type") or "").strip().lower() == "codex":
            normalized["export_type"] = "codex"
            normalized.pop("type", None)
        normalized["type"] = normalized.get("type") or "free"
        normalized["status"] = normalized.get("status") or "正常"
        normalized["quota"] = max(0, int(normalized.get("quota") if normalized.get("quota") is not None else 0))
        # 单号每日生图软上限计数（北京时间自然日，仅成功出图 +1）
        normalized["daily_image_date"] = str(normalized.get("daily_image_date") or "").strip()
        try:
            normalized["daily_image_count"] = max(0, int(normalized.get("daily_image_count") or 0))
        except (TypeError, ValueError):
            normalized["daily_image_count"] = 0
        # 上传冷却（独立于生图内存冷却，落库保存；epoch 秒）
        try:
            normalized["upload_cooldown_until"] = max(0, int(float(normalized.get("upload_cooldown_until") or 0)))
        except (TypeError, ValueError):
            normalized["upload_cooldown_until"] = 0
        try:
            normalized["upload_cooldown_streak"] = max(0, int(normalized.get("upload_cooldown_streak") or 0))
        except (TypeError, ValueError):
            normalized["upload_cooldown_streak"] = 0
        normalized["upload_cooldown_reason"] = str(normalized.get("upload_cooldown_reason") or "")[:120]
        normalized["email"] = normalized.get("email") or None
        normalized["user_id"] = normalized.get("user_id") or None
        normalized["proxy"] = str(normalized.get("proxy") or "").strip()
        source_type = normalized.get("source_type")
        if not source_type and str(normalized.get("export_type") or "").strip().lower() == "codex":
            source_type = "codex"
        normalized["source_type"] = self._normalize_source_type(source_type)
        limits_progress = normalized.get("limits_progress")
        normalized["limits_progress"] = limits_progress if isinstance(limits_progress, list) else []
        normalized["default_model_slug"] = normalized.get("default_model_slug") or None
        normalized["restore_at"] = normalized.get("restore_at") or None
        normalized["success"] = int(normalized.get("success") or 0)
        normalized["fail"] = int(normalized.get("fail") or 0)
        normalized["invalid_count"] = int(normalized.get("invalid_count") or 0)
        normalized["last_used_at"] = normalized.get("last_used_at")
        normalized["last_invalid_at"] = normalized.get("last_invalid_at") or None
        normalized["last_refresh_error"] = normalized.get("last_refresh_error") or None
        normalized["last_refresh_error_at"] = normalized.get("last_refresh_error_at") or None
        normalized["last_token_refresh_at"] = normalized.get("last_token_refresh_at") or None
        normalized["last_token_refresh_error"] = normalized.get("last_token_refresh_error") or None
        normalized["last_token_refresh_error_at"] = normalized.get("last_token_refresh_error_at") or None
        normalized["created_at"] = normalized.get("created_at") or AccountService._now()
        return normalized

    @staticmethod
    def _jwt_exp(access_token: str) -> int:
        try:
            return int(AccountService._decode_jwt_payload(access_token).get("exp") or 0)
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _token_expires_in(cls, access_token: str) -> int | None:
        exp = cls._jwt_exp(access_token)
        if exp <= 0:
            return None
        return exp - int(time.time())

    @classmethod
    def _token_needs_refresh(cls, access_token: str, *, force: bool = False) -> bool:
        if force:
            return True
        remaining = cls._token_expires_in(access_token)
        return remaining is not None and remaining <= cls._ACCESS_TOKEN_REFRESH_SKEW_SECONDS

    @classmethod
    def _token_issued_at(cls, access_token: str) -> datetime | None:
        try:
            iat = int(cls._decode_jwt_payload(access_token).get("iat") or 0)
        except (TypeError, ValueError):
            return None
        if iat <= 0:
            return None
        return datetime.fromtimestamp(iat, tz=timezone.utc)

    @staticmethod
    def _safe_response_text(response: object, limit: int = 300) -> str:
        try:
            return str(getattr(response, "text", "") or "")[:limit]
        except Exception:
            return ""

    def _resolve_access_token_locked(self, access_token: str) -> str:
        token = str(access_token or "").strip()
        seen: set[str] = set()
        while token and token not in self._accounts and token in self._token_aliases and token not in seen:
            seen.add(token)
            token = self._token_aliases.get(token, token)
        return token

    def resolve_access_token(self, access_token: str) -> str:
        if not access_token:
            return ""
        with self._lock:
            return self._resolve_access_token_locked(access_token)

    def _get_account_for_token(self, access_token: str) -> tuple[str, dict | None]:
        with self._lock:
            resolved = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(resolved)
            return resolved, dict(account) if account else None

    def _record_token_refresh_error(self, access_token: str, event: str, error: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            resolved = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(resolved)
            if current is None:
                return
            next_item = dict(current)
            next_item["last_token_refresh_error"] = str(error or "refresh token failed")
            next_item["last_token_refresh_error_at"] = now
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[resolved] = account
                self._save_accounts()
        log_service.add(
            LOG_TYPE_ACCOUNT,
            "refresh_token 刷新 access_token 失败",
            {"source": event, "token": anonymize_token(access_token), "error": str(error or "")},
        )

    def _recent_token_refresh_error(self, account: dict) -> bool:
        last_error_at = self._parse_time(account.get("last_token_refresh_error_at"))
        if last_error_at is None:
            return False
        return (datetime.now(timezone.utc) - last_error_at).total_seconds() < self._TOKEN_REFRESH_ERROR_BACKOFF_SECONDS

    def _recent_refresh_token_keepalive_error(self, account: dict, now: datetime) -> bool:
        last_error_at = self._parse_time(account.get("last_token_refresh_error_at"))
        if last_error_at is None:
            return False
        return (now - last_error_at).total_seconds() < self._REFRESH_TOKEN_KEEPALIVE_ERROR_BACKOFF_SECONDS

    def _refresh_token_keepalive_anchor(self, account: dict) -> datetime | None:
        return (
            self._parse_time(account.get("last_token_refresh_at"))
            or self._token_issued_at(str(account.get("access_token") or ""))
            or self._parse_time(account.get("created_at"))
        )

    def _refresh_token_keepalive_due_at(self, account: dict, now: datetime) -> datetime | None:
        if not str(account.get("refresh_token") or "").strip():
            return None
        if account.get("status") == "禁用":
            return None
        if self._recent_refresh_token_keepalive_error(account, now):
            return None
        anchor = self._refresh_token_keepalive_anchor(account)
        if anchor is None:
            return now
        due_at = anchor + timedelta(seconds=self._REFRESH_TOKEN_KEEPALIVE_SECONDS)
        return due_at if due_at <= now else None

    @classmethod
    def _oauth_client_id_for(cls, account: dict | None) -> str:
        """按账号来源选 OAuth client_id。

        codex 来源（source_type / export_type = codex）用 Codex CLI 的公开
        client，其余用 platform 的 client。用错了 refresh_token 一定
        invalid_grant —— OAuth grant 绑定 client，不跨 client 通用。

        兜底：source_type 没标对时，解 id_token / access_token 的 aud claim
        反推是哪个 client 铸的（aud 就是 client_id）。
        """
        if account:
            if cls._is_codex_account(account):
                import os

                return (os.getenv("OAUTH_CODEX_CLIENT_ID", "") or "").strip() or cls._CODEX_OAUTH_CLIENT_ID
            for key in ("id_token", "access_token"):
                claims = cls._decode_jwt_payload(str(account.get(key) or ""))
                aud = str(
                    claims.get("aud") or claims.get("azp") or claims.get("client_id") or ""
                ).strip()
                if aud and aud == cls._CODEX_OAUTH_CLIENT_ID:
                    return cls._CODEX_OAUTH_CLIENT_ID
        return cls._OAUTH_CLIENT_ID

    def _request_access_token_refresh(self, refresh_token: str, account: dict | None = None) -> dict[str, str]:
        from curl_cffi import requests
        from services.proxy_service import proxy_settings

        client_id = self._oauth_client_id_for(account)
        session = requests.Session(**proxy_settings.build_session_kwargs(account=account, impersonate="chrome110", verify=True))
        try:
            response = session.post(
                self._OAUTH_TOKEN_URL,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": self._OAUTH_USER_AGENT,
                },
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                },
                timeout=60,
            )
            data = response.json() if response.text else {}
            if response.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
                detail = ""
                if isinstance(data, dict):
                    detail = str(data.get("error_description") or data.get("error") or data.get("message") or "")
                detail = detail or self._safe_response_text(response)
                raise RuntimeError(f"oauth_refresh_http_{response.status_code}{': ' + detail if detail else ''}")
            return {
                "access_token": str(data.get("access_token") or "").strip(),
                "refresh_token": str(data.get("refresh_token") or refresh_token).strip(),
                "id_token": str(data.get("id_token") or "").strip(),
            }
        finally:
            session.close()

    def _apply_refreshed_tokens(self, old_access_token: str, token_data: dict, event: str) -> str:
        now = datetime.now(timezone.utc).isoformat()
        with self._image_slot_condition:
            old_token = self._resolve_access_token_locked(old_access_token)
            current = self._accounts.get(old_token)
            if current is None:
                return old_token
            new_token = str(token_data.get("access_token") or old_token).strip()
            if not new_token:
                return old_token

            next_item = dict(current)
            next_item["access_token"] = new_token
            if token_data.get("refresh_token"):
                next_item["refresh_token"] = str(token_data.get("refresh_token") or "").strip()
            if token_data.get("id_token"):
                next_item["id_token"] = str(token_data.get("id_token") or "").strip()
            next_item["last_token_refresh_at"] = now
            next_item["last_token_refresh_error"] = None
            next_item["last_token_refresh_error_at"] = None
            next_item["invalid_count"] = 0
            next_item["last_invalid_at"] = None
            next_item["last_refresh_error"] = None
            next_item["last_refresh_error_at"] = None

            account = self._normalize_account(next_item)
            if account is None:
                return old_token

            rotated = new_token != old_token
            if rotated:
                self._accounts.pop(old_token, None)
                self._token_aliases[old_token] = new_token
                old_inflight = int(self._image_inflight.pop(old_token, 0))
                if old_inflight:
                    self._image_inflight[new_token] = int(self._image_inflight.get(new_token, 0)) + old_inflight
                old_cooldown = float(self._image_cooldown_until.pop(old_token, 0.0))
                if old_cooldown:
                    self._image_cooldown_until[new_token] = max(
                        old_cooldown,
                        float(self._image_cooldown_until.get(new_token, 0.0)),
                    )
                old_streak = int(self._image_cooldown_streak.pop(old_token, 0))
                if old_streak:
                    self._image_cooldown_streak[new_token] = max(
                        old_streak, int(self._image_cooldown_streak.get(new_token, 0))
                    )
                old_timeout_streak = int(self._image_timeout_streak.pop(old_token, 0))
                if old_timeout_streak:
                    self._image_timeout_streak[new_token] = max(
                        old_timeout_streak, int(self._image_timeout_streak.get(new_token, 0))
                    )
                old_meta = self._image_cooldown_meta.pop(old_token, None)
                if old_meta:
                    self._image_cooldown_meta[new_token] = old_meta
            self._accounts[new_token] = account
            self._save_accounts()
            self._image_slot_condition.notify_all()

        # 凭证轮换后回写注册结果表（导出给别的池时别给出作废的 RT）
        self._sync_registered_credentials(account, token_data)

        log_service.add(
            LOG_TYPE_ACCOUNT,
            "refresh_token 已刷新 access_token",
            {"source": event, "token": anonymize_token(new_token), "rotated": rotated},
        )
        return new_token

    def refresh_access_token(self, access_token: str, *, force: bool = False, event: str = "refresh_access_token") -> str:
        if not access_token:
            return ""
        with self._token_refresh_lock:
            resolved_token, account = self._get_account_for_token(access_token)
            if not account:
                return access_token
            active_token = str(account.get("access_token") or resolved_token or access_token)
            if not self._token_needs_refresh(active_token, force=force):
                return active_token
            refresh_token = str(account.get("refresh_token") or "").strip()
            if not refresh_token:
                return active_token
            if not force and self._recent_token_refresh_error(account):
                return active_token
            try:
                token_data = self._request_access_token_refresh(refresh_token, account)
            except Exception as exc:
                error_str = str(exc or "")
                self._record_token_refresh_error(active_token, event, error_str)
                # 如果是 app_session_terminated 错误，尝试密码重新登录
                if "app_session_terminated" in error_str.lower():
                    # 获取账号信息（email, password）
                    email = str(account.get("email") or "").strip()
                    password = str(account.get("password") or "").strip()
                    if email and password:
                        # 创建新线程执行密码重新登录
                        t = Thread(
                            target=self._password_re_login_thread,
                            args=(active_token, email, password, event),
                            daemon=True,
                        )
                        t.start()
                return active_token
            return self._apply_refreshed_tokens(active_token, token_data, event)

    def _password_re_login_thread(self, access_token: str, email: str, password: str, event: str, progress_id: str | None = None) -> None:
        """密码重新登录线程入口"""
        try:
            result = self._login_with_password(email, password)
            if result.get("ok"):
                # 登录成功，更新账号
                new_access_token = result.get("access_token", "")
                new_refresh_token = result.get("refresh_token", "")
                new_id_token = result.get("id_token", "")
                new_expires_at = result.get("expires_at")

                # 构建 token_data 供 _apply_refreshed_tokens 使用
                token_data = {
                    "access_token": new_access_token,
                    "refresh_token": new_refresh_token,
                    "id_token": new_id_token,
                }

                # 使用 _apply_refreshed_tokens 更新账号（处理 token 别名）
                new_token = self._apply_refreshed_tokens(access_token, token_data, f"{event}:password_relogin")

                # 额外更新 source_type 和 status（静默，避免重复日志）
                self.update_account(new_token, {
                    "source_type": result.get("source_type", "password"),
                    "status": "正常",
                }, quiet=True)

                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "更新账号",
                    {
                        "source": event,
                        "old_token": anonymize_token(access_token),
                        "new_token": anonymize_token(new_access_token),
                        "email": email,
                        "status": "成功",
                    },
                )
                if progress_id:
                    self.update_relogin_progress(progress_id, access_token, "成功")
            else:
                # 登录失败
                error_type = result.get("error", "")
                if error_type == "password_verify_failed_403" and isinstance(result.get("detail"), dict):
                    log_service.add(
                        LOG_TYPE_ACCOUNT,
                        "更新账号",
                        {
                            "source": event,
                            "token": anonymize_token(access_token),
                            "email": email,
                            "status": "失败",
                            "error": error_type,
                            "detail": result.get("detail", {}),
                        },
                    )
                    detail_error = result["detail"].get("error", {})
                    if isinstance(detail_error, dict) and detail_error.get("code") == "account_deactivated":
                        # 账号已删除/停用 → 标记为禁用
                        self.update_account(access_token, {"status": "禁用", "quota": 0}, quiet=True)
                        account = self.get_account(access_token) or {}
                        log_service.add(
                            LOG_TYPE_ACCOUNT,
                            "账号已停用-标记禁用",
                            {
                                "source": event,
                                "token": anonymize_token(access_token),
                                "email": email,
                                "detail": result.get("detail", {}),
                            },
                        )
                        if progress_id:
                            self.update_relogin_progress(progress_id, access_token, "禁用")
                    else:
                        # 永久故障：将账号标记为异常（或自动移除）
                        self.remove_invalid_token(access_token, f"{event}:password_relogin_failed", quiet=True)
                        if progress_id:
                            self.update_relogin_progress(progress_id, access_token, "异常", error_type)
                else:
                    log_service.add(
                        LOG_TYPE_ACCOUNT,
                        "更新账号",
                        {
                            "source": event,
                            "token": anonymize_token(access_token),
                            "email": email,
                            "status": "失败",
                            "error": error_type,
                            "detail": result.get("detail", {}),
                        },
                    )
                    # 永久故障：将账号标记为异常（或自动移除）
                    self.remove_invalid_token(access_token, f"{event}:password_relogin_failed", quiet=True)
                    if progress_id:
                        self.update_relogin_progress(progress_id, access_token, "异常", error_type)
        except Exception as exc:
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "更新账号",
                {
                    "source": event,
                    "token": anonymize_token(access_token),
                    "email": email,
                    "status": "异常",
                    "error": str(exc),
                },
            )
            # 将账号标记为异常（或自动移除）
            self.remove_invalid_token(access_token, f"{event}:password_relogin_exception", quiet=True)
            if progress_id:
                self.update_relogin_progress(progress_id, access_token, "异常", str(exc))

    def _login_with_password(self, email: str, password: str) -> dict:
        """通过邮箱+密码登录，返回 {access_token, refresh_token, id_token, ...}"""
        from curl_cffi import requests
        
        # 常量
        auth_base = "https://auth.openai.com"
        platform_oauth_audience = "https://api.openai.com/v1"
        platform_auth0_client = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
        platform_oauth_client_id = self._OAUTH_CLIENT_ID
        platform_oauth_redirect_uri = "https://platform.openai.com/auth/callback"
        user_agent = self._OAUTH_USER_AGENT
        
        # 创建 session
        session_kwargs = {"impersonate": "chrome110", "verify": False}
        proxy = config.get_proxy_settings()
        if proxy:
            session_kwargs["proxy"] = proxy
        session = requests.Session(**session_kwargs)
        
        try:
            device_id = str(uuid.uuid4())
            
            # ─── 方式2: OAuth authorize 流程 ──────────────────────────
            # 使用 Platform Client + PKCE
            
            from utils.pkce import generate_pkce
            code_verifier, code_challenge = generate_pkce()
            
            # ② 发起 OAuth authorize 请求 (使用 Platform Client + PKCE)
            session.cookies.set("oai-did", device_id, domain=".auth.openai.com")
            session.cookies.set("oai-did", device_id, domain="auth.openai.com")
            params = {
                "issuer": auth_base,
                "client_id": platform_oauth_client_id,
                "audience": platform_oauth_audience,
                "redirect_uri": platform_oauth_redirect_uri,
                "device_id": device_id,
                "screen_hint": "login_or_signup",
                "max_age": "0",
                "login_hint": email,
                "scope": "openid profile email offline_access",
                "response_type": "code",
                "response_mode": "query",
                "state": secrets.token_urlsafe(32),
                "nonce": secrets.token_urlsafe(32),
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "auth0Client": platform_auth0_client,
            }
            authorize_url = f"{auth_base}/api/accounts/authorize?{urlencode(params)}"
            resp = session.get(
                authorize_url,
                headers={
                    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "user-agent": user_agent,
                    "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "sec-fetch-dest": "document",
                    "sec-fetch-mode": "navigate",
                    "sec-fetch-site": "cross-site",
                    "sec-fetch-user": "?1",
                    "upgrade-insecure-requests": "1",
                    "referer": "https://platform.openai.com/",
                },
                allow_redirects=True,
                timeout=30,
            )
            
            if resp.status_code not in (200, 302):
                return {"ok": False, "error": f"authorize_failed_{resp.status_code}", "detail": {"url": resp.url, "text": resp.text[:500]}}
            
            # 检测最终 URL 是否指向错误页面
            final_url = str(resp.url)
            if "/error" in final_url and "payload=" in final_url:
                from urllib.parse import parse_qs, urlparse
                try:
                    parsed_query = parse_qs(urlparse(final_url).query)
                    error_payload_b64 = parsed_query.get("payload", [""])[0]
                    error_payload_b64 += "=" * ((4 - len(error_payload_b64) % 4) % 4)
                    error_payload = json.loads(base64.b64decode(error_payload_b64))
                    error_code = error_payload.get("errorCode", "")
                    if error_code == "rate_limit_exceeded":
                        return {"ok": False, "error": "rate_limit_exceeded", "detail": error_payload}
                    else:
                        return {"ok": False, "error": f"authorize_error_{error_code}", "detail": error_payload}
                except Exception as e:
                    return {"ok": False, "error": "authorize_redirect_error", "detail": {"url": final_url, "parse_error": str(e)}}
            
            # ③ 提交密码验证
            login_headers = {
                "accept": "application/json",
                "accept-language": "zh-CN,zh;q=0.9",
                "content-type": "application/json",
                "origin": auth_base,
                "priority": "u=1, i",
                "user-agent": user_agent,
                "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
                "referer": f"{auth_base}/email-verification",
                "oai-device-id": device_id,
            }
            
            # 添加 sentinel token
            try:
                from utils.sentinel import build_sentinel_token
                sentinel_val, oai_sc_val = build_sentinel_token(session, device_id, "password_verify")
                login_headers["openai-sentinel-token"] = sentinel_val
                if oai_sc_val:
                    session.cookies.set("oai-sc", oai_sc_val, domain=".openai.com")
            except Exception:
                pass
            
            login_resp = session.post(
                f"{auth_base}/api/accounts/password/verify",
                headers=login_headers,
                json={"password": password},
                timeout=30,
            )
            
            login_data = {}
            try:
                login_data = login_resp.json() if login_resp.text else {}
            except Exception:
                pass
            
            if login_resp.status_code != 200:
                error_code = login_data.get("error", {}).get("code", "")
                error_msg = login_data.get("error", {}).get("message", "")
                if error_code == "unsupported_country_region_territory":
                    return {"ok": False, "error": "unsupported_country_region_territory", "detail": login_data}
                elif error_code == "invalid_state":
                    return {"ok": False, "error": "invalid_state", "detail": login_data}
                elif "Invalid credentials" in error_msg or "wrong password" in error_msg.lower():
                    return {"ok": False, "error": "invalid_password", "detail": login_data}
                return {"ok": False, "error": f"password_verify_failed_{login_resp.status_code}", "detail": login_data}
            
            # 获取 authorization code
            continue_url = str(login_data.get("continue_url") or "").strip()
            auth_code = ""
            if continue_url:
                from urllib.parse import parse_qs, urlparse
                parsed_params = parse_qs(urlparse(continue_url).query)
                auth_code = str((parsed_params.get("code") or [""])[0]).strip()
            
            # ─── 处理邮箱 OTP 验证 ──────────────────────────
            if not auth_code:
                page_type = ""
                page_info = login_data.get("page")
                if isinstance(page_info, dict):
                    page_type = str(page_info.get("type") or "")
                
                if page_type == "email_otp_verification":
                    # 需要验证码才能登录，直接标记为账号异常
                    return {"ok": False, "error": "need_verification_code", "detail": login_data}
                else:
                    return {"ok": False, "error": "no_auth_code", "detail": login_data}
            
            # ④ 用 code 换 token (使用 Platform Client + code_verifier)
            platform_base = "https://platform.openai.com"
            token_resp = session.post(
                f"{auth_base}/api/accounts/oauth/token",
                headers={
                    "accept": "*/*",
                    "accept-language": "zh-CN,zh;q=0.9",
                    "auth0-client": platform_auth0_client,
                    "cache-control": "no-cache",
                    "content-type": "application/json",
                    "origin": platform_base,
                    "pragma": "no-cache",
                    "priority": "u=1, i",
                    "referer": f"{platform_base}/",
                    "sec-ch-ua": '"Chromium";v="145", "Google Chrome";v="145", "Not/A)Brand";v="99"',
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "sec-fetch-dest": "empty",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-site": "same-site",
                    "user-agent": user_agent,
                },
                json={
                    "client_id": platform_oauth_client_id,
                    "code_verifier": code_verifier,
                    "grant_type": "authorization_code",
                    "code": auth_code,
                    "redirect_uri": platform_oauth_redirect_uri,
                },
                verify=False,
                timeout=60,
            )
            
            token_data = {}
            try:
                token_data = token_resp.json() if token_resp.text else {}
            except Exception:
                pass
            
            if token_resp.status_code != 200 or not token_data.get("access_token"):
                return {"ok": False, "error": "token_exchange_failed", "detail": token_data}
            
            access_token = str(token_data.get("access_token") or "").strip()
            refresh_token = str(token_data.get("refresh_token") or "").strip()
            id_token = str(token_data.get("id_token") or "").strip()
            
            # ⑤ 用 access_token 获取用户信息
            user_info = {}
            try:
                me_resp = session.get(
                    "https://chatgpt.com/backend-api/me",
                    headers={
                        "accept": "application/json",
                        "authorization": f"Bearer {access_token}",
                        "user-agent": user_agent,
                    },
                    timeout=30,
                )
                if me_resp.status_code == 200:
                    user_info = me_resp.json() if me_resp.text else {}
            except Exception:
                pass
            
            # 解析 JWT payload
            jwt_payload = self._decode_jwt_payload(access_token)
            
            email_from_jwt = str(jwt_payload.get("https://api.openai.com/profile", {}).get("email") or "").strip()
            account_id_from_jwt = str(
                jwt_payload.get("https://api.openai.com/auth", {}).get("chatgpt_account_id") or ""
            ).strip()
            
            account_info = user_info.get("account") if isinstance(user_info.get("account"), dict) else {}
            result = {
                "ok": True,
                "email": email_from_jwt or email,
                "account_id": account_id_from_jwt or account_info.get("account_id", ""),
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expires_at": jwt_payload.get("exp"),
                "source_type": "password",
            }
            
            return result
        
        finally:
            session.close()

    def list_expiring_access_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for account in self._accounts.values()
                if str(account.get("refresh_token") or "").strip()
                and (token := str(account.get("access_token") or "").strip())
                and self._token_needs_refresh(token)
            ]

    def list_refresh_token_keepalive_tokens(self) -> list[str]:
        now = datetime.now(timezone.utc)
        due_items: list[tuple[datetime, str]] = []
        with self._lock:
            for account in self._accounts.values():
                # ⚠️ codex 账号不做 keepalive。
                #    Codex 的 refresh_token 是**单次使用 + 轮换制** —— 每次刷新
                #    服务端都会把旧的立即作废。keepalive 每 3 天主动刷一次，
                #    等于定期把这份凭证从别的池（CPA / sub2api）手里抢走，
                #    那边下一次用就 401。
                #    codex 账号的 RT 归使用方管，本池只在 access_token 真的
                #    快过期时才刷（那时不刷本池也活不了）。
                if self._is_codex_account(account):
                    continue
                due_at = self._refresh_token_keepalive_due_at(account, now)
                token = str(account.get("access_token") or "").strip()
                if due_at is not None and token:
                    due_items.append((due_at, token))
        due_items.sort(key=lambda item: item[0])
        return [token for _, token in due_items[: self._REFRESH_TOKEN_KEEPALIVE_BATCH_SIZE]]

    @staticmethod
    def _is_codex_account(account: dict | None) -> bool:
        """账号是不是 codex 来源（RT 由 Codex CLI 的 client 铸造）。"""
        if not account:
            return False
        source = str(account.get("source_type") or "").strip().lower()
        export = str(account.get("export_type") or "").strip().lower()
        return source == "codex" or export == "codex"

    def _sync_registered_credentials(self, account: dict, token_data: dict) -> None:
        """刷新成功后把新凭证回写到注册结果表。

        为什么需要：注册结果表（reg_registered）是我们导出配置给 CPA /
        sub2api 的数据源。refresh_token 轮换之后如果不同步，库里留的是
        **已经作废的旧 RT** —— 用户再导出一次，拿到的还是死凭证。

        只更新已存在的记录，不给外部导入的账号凭空造行。
        """
        email = str(account.get("email") or "").strip().lower()
        if not email:
            return
        try:
            from services.storage import register_store as reg_store

            if not reg_store.get_registered(email):
                return
            reg_store.save_registered(
                email=email,
                access_token=str(token_data.get("access_token") or "").strip(),
                refresh_token=str(token_data.get("refresh_token") or "").strip(),
                id_token=str(token_data.get("id_token") or "").strip(),
            )
        except Exception as exc:  # noqa: BLE001
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "刷新后回写注册结果凭证失败",
                {"email": email, "error": str(exc)},
            )

    def keepalive_refresh_tokens(self, access_tokens: list[str]) -> dict[str, Any]:
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            return {"refreshed": 0, "errors": [], "items": self.list_accounts()}

        refreshed = 0
        errors = []
        for access_token in access_tokens:
            before = self.resolve_access_token(access_token)
            after = self.refresh_access_token(before, force=True, event="refresh_token_keepalive")
            account = self.get_account(after)
            if account and str(account.get("last_token_refresh_error") or "").strip():
                errors.append({
                    "token": anonymize_token(before),
                    "error": str(account.get("last_token_refresh_error") or "refresh token failed"),
                })
                continue
            if account:
                refreshed += 1

        return {
            "refreshed": refreshed,
            "errors": errors,
            "items": self.list_accounts(),
            "relogined": 0,
        }

    def list_tokens(self) -> list[str]:
        with self._lock:
            return list(self._accounts)

    def _list_ready_candidate_tokens(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
    ) -> list[str]:
        excluded = set(excluded_tokens or set())
        return [
            token
            for item in self._accounts.values()
            if self._is_image_account_available(item)
               and self._account_matches_plan_type(item, plan_type)
               and self._account_matches_any_plan_type(item, plan_types)
               and self._account_matches_source_type(item, source_type)
               and (token := item.get("access_token") or "")
               and token not in excluded
        ]

    @staticmethod
    def _image_ready_cache_key(
            plan_type: str | None,
            source_type: str | None,
            plan_types: set[str] | tuple[str, ...] | None,
    ) -> tuple[str, str, tuple[str, ...]]:
        return (
            str(plan_type or "").strip().lower(),
            str(source_type or "").strip().lower(),
            tuple(sorted(str(item or "").strip().lower() for item in (plan_types or ()))),
        )

    def _image_ready_tokens(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        """按过滤条件返回「基本可用的候选 token」，带版本号缓存。

        ⚠️ 这里**不**过滤在途/冷却 —— 那两项每次取号都在变，缓存它们等于没有缓存。
        调用方（_acquire_next_candidate_token）会逐个判断容量，dict 查询 O(1)。
        """
        key = self._image_ready_cache_key(plan_type, source_type, plan_types)
        cached = self._image_ready_cache.get(key)
        if cached is not None and cached[0] == self._accounts_rev:
            return cached[1]
        tokens = tuple(self._list_ready_candidate_tokens(None, plan_type, source_type, plan_types))
        # 不同 plan/source 组合理论上有限，但防御性清一下，避免异常入参把缓存撑爆
        if len(self._image_ready_cache) > 64:
            self._image_ready_cache.clear()
        self._image_ready_cache[key] = (self._accounts_rev, tokens)
        return tokens

    @staticmethod
    def _image_slot_capacity(quota: object, max_concurrency: int) -> int:
        """这个号还能同时接几个在途请求 = min(并发上限, 剩余额度)。

        ⚠️ 额度是「成功一次 -1」，在途期间还没扣。所以额度只剩 1 的号如果同时
        接 2 个请求，第 2 个必然被上游以额度不足拒掉（用户实测：返回 free 号
        生图额度不够）。这里把额度也算进容量，等价于「只有 额度 > 在途 才能被选中」。
        """
        try:
            quota_value = int(quota or 0)
        except (TypeError, ValueError):
            quota_value = 0
        return min(max(1, int(max_concurrency)), max(0, quota_value))

    def _image_token_has_slot(
            self,
            token: str,
            max_concurrency: int,
            now: float,
            *,
            need_upload: bool = False,
            wall_now: float | None = None,
            today: str = "",
            daily_limit: int = 0,
    ) -> bool:
        cooldown_until = float(self._image_cooldown_until.get(token, 0.0))
        if cooldown_until > now:
            return False
        account = self._accounts.get(token)
        if account is None:
            return False
        if need_upload:
            wall = time.time() if wall_now is None else float(wall_now)
            try:
                upload_until = float(account.get("upload_cooldown_until") or 0)
            except (TypeError, ValueError):
                upload_until = 0.0
            if upload_until > wall:
                return False
        capacity = self._image_slot_capacity(account.get("quota"), max_concurrency)
        if daily_limit and daily_limit > 0:
            if not today:
                today = self._shanghai_today()
            stored_date = str(account.get("daily_image_date") or "")
            used = int(account.get("daily_image_count") or 0) if stored_date == today else 0
            remaining = int(daily_limit) - used
            if remaining <= 0:
                return False
            capacity = min(capacity, remaining)
        if capacity <= 0:
            return False
        # 冷却到期后不再限制为单并发探活 —— 账号各自独立代理 IP，到期即按正常容量调度；
        # 成功才会真正清除冷却与阶梯（cooldown_until 里的旧时间戳留着，下次失败靠
        # attempt_started 比较决定是否升档）。
        return int(self._image_inflight.get(token, 0)) < capacity

    def _list_available_candidate_tokens(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            need_upload: bool = False,
    ) -> list[str]:
        max_concurrency = max(1, int(config.image_account_concurrency or 1))
        now = time.monotonic()
        wall_now = time.time()
        today = self._shanghai_today()
        daily_limit = int(config.image_account_daily_limit or 0)
        excluded = set(excluded_tokens or set())
        return [
            token
            for token in self._image_ready_tokens(plan_type, source_type, plan_types)
            if token not in excluded and self._image_token_has_slot(
                token,
                max_concurrency,
                now,
                need_upload=need_upload,
                wall_now=wall_now,
                today=today,
                daily_limit=daily_limit,
            )
        ]

    def has_free_image_slot(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            need_upload: bool = False,
    ) -> bool:
        """池里当前是否有任意候选账号还有空闲槽位（未冷却/未达日上限/在途未满/有额度）。

        只用于重试前的快速判断：全部候选都在冷却/满载/达日上限时不必再调一次
        `get_available_access_token` 等满 `image_quota_wait_secs` 才返回 busy。
        """
        max_concurrency = max(1, int(config.image_account_concurrency or 1))
        with self._image_slot_condition:
            now = time.monotonic()
            wall_now = time.time()
            today = self._shanghai_today()
            daily_limit = int(config.image_account_daily_limit or 0)
            return any(
                self._image_token_has_slot(
                    token,
                    max_concurrency,
                    now,
                    need_upload=need_upload,
                    wall_now=wall_now,
                    today=today,
                    daily_limit=daily_limit,
                )
                for token in self._image_ready_tokens(plan_type, source_type, plan_types)
            )

    def _image_pool_diagnostics_locked(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            need_upload: bool = False,
    ) -> dict[str, Any]:
        """池状态快照（诊断 no available image quota 用；调用方必须已持锁）。"""
        now = time.monotonic()
        wall_now = time.time()
        today = self._shanghai_today()
        daily_limit = int(config.image_account_daily_limit or 0)
        status_counts: dict[str, int] = {}
        normal_quota_positive = 0
        normal_zero_quota = 0
        cooling = 0
        upload_cooling = 0
        daily_limited = 0
        matching = 0
        for item in self._accounts.values():
            status = str(item.get("status") or "")
            status_counts[status] = status_counts.get(status, 0) + 1
            quota = max(0, int(item.get("quota") or 0))
            if status == "正常":
                if quota > 0:
                    normal_quota_positive += 1
                    if (
                        self._account_matches_plan_type(item, plan_type)
                        and self._account_matches_any_plan_type(item, plan_types)
                        and self._account_matches_source_type(item, source_type)
                    ):
                        matching += 1
                    try:
                        upload_until = float(item.get("upload_cooldown_until") or 0)
                    except (TypeError, ValueError):
                        upload_until = 0.0
                    if upload_until > wall_now:
                        upload_cooling += 1
                    if daily_limit > 0:
                        stored_date = str(item.get("daily_image_date") or "")
                        used = int(item.get("daily_image_count") or 0) if stored_date == today else 0
                        if used >= daily_limit:
                            daily_limited += 1
                else:
                    normal_zero_quota += 1
            token = str(item.get("access_token") or "")
            if token and float(self._image_cooldown_until.get(token, 0.0)) > now:
                cooling += 1
        return {
            "total_accounts": len(self._accounts),
            "status_counts": status_counts,
            "normal_quota_positive": normal_quota_positive,
            "normal_zero_quota": normal_zero_quota,
            "cooling_accounts": cooling,
            "upload_cooling_accounts": upload_cooling,
            "daily_limited_accounts": daily_limited,
            "daily_limit": daily_limit,
            "matching_filter_accounts": matching,
            "plan_type": str(plan_type or ""),
            "source_type": str(source_type or ""),
            "plan_types": sorted(str(item or "") for item in (plan_types or ())),
            "need_upload": bool(need_upload),
        }

    def image_pool_diagnostics(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            need_upload: bool = False,
    ) -> dict[str, Any]:
        """对外暴露的池状态快照（线程安全）。"""
        with self._lock:
            return self._image_pool_diagnostics_locked(plan_type, source_type, plan_types, need_upload)

    @staticmethod
    def _no_image_quota_error(
            plan_type: str | None = None,
            source_type: str | None = None,
    ) -> RuntimeError:
        # ⚠️ 文案里必须同时出现 "no available" 和 "image quota"：
        #    log_service 靠这两个子串映射成 429 insufficient_quota，改文案会变成 502。
        message = (
            f"no available {plan_type or source_type or ''} image quota".replace("  ", " ").strip()
            if plan_type or source_type else "no available image quota"
        )
        return RuntimeError(message)

    @staticmethod
    def _image_pool_busy_error(
            plan_type: str | None = None,
            source_type: str | None = None,
    ) -> ImagePoolBusyError:
        """有候选账号但暂时都没有空闲槽位（冷却中/在途占满/排队超时）。

        ⚠️ 文案**不要**含 "no available"（否则会被 log_service 当成 429 没额度）；
        log_service 按 "temporarily busy" / image_pool_busy 映射到 503。
        """
        label = str(plan_type or source_type or "").strip()
        message = (
            f"{label} image quota is temporarily busy, please retry later".replace("  ", " ").strip()
            if label else "image quota is temporarily busy, please retry later"
        )
        return ImagePoolBusyError(message)

    def _acquire_next_candidate_token(
            self,
            excluded_tokens: set[str] | None = None,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            need_upload: bool = False,
    ) -> str:
        max_concurrency = max(1, int(config.image_account_concurrency or 1))
        wait_secs = float(config.image_quota_wait_secs or 0.0)
        excluded = set(excluded_tokens or set())
        deadline = time.monotonic() + wait_secs if wait_secs > 0 else 0.0
        with self._image_slot_condition:
            while True:
                tokens = self._image_ready_tokens(plan_type, source_type, plan_types)
                if not tokens:
                    # 池子里根本没有（可用的）账号 —— 等也没用，直接判没额度
                    err = self._no_image_quota_error(plan_type, source_type)
                    err.pool_diagnostics = self._image_pool_diagnostics_locked(
                        plan_type, source_type, plan_types, need_upload
                    )
                    raise err

                def _busy_error() -> ImagePoolBusyError:
                    err = self._image_pool_busy_error(plan_type, source_type)
                    err.pool_diagnostics = self._image_pool_diagnostics_locked(
                        plan_type, source_type, plan_types, need_upload
                    )
                    return err

                now = time.monotonic()
                wall_now = time.time()
                today = self._shanghai_today()
                daily_limit = int(config.image_account_daily_limit or 0)
                start = self._index
                has_eligible = False
                for offset in range(len(tokens)):
                    token = tokens[(start + offset) % len(tokens)]
                    if token in excluded:
                        continue
                    has_eligible = True
                    if not self._image_token_has_slot(
                        token,
                        max_concurrency,
                        now,
                        need_upload=need_upload,
                        wall_now=wall_now,
                        today=today,
                        daily_limit=daily_limit,
                    ):
                        continue
                    # 游标越过刚选中的这个，下一次从它后面开始（负载均衡）
                    self._index = (start + offset + 1) % len(tokens)
                    self._image_inflight[token] = int(self._image_inflight.get(token, 0)) + 1
                    return token
                if not has_eligible:
                    # 候选都在本请求的排除列表里（已经挨个试过）→ 不再等；
                    # 但池子里确实还有账号，属于临时不可调度，返回 503 busy 而非 429 没额度。
                    raise _busy_error()
                # 有账号但都满了（在途吃满额度 / 并发上限 / 冷却中 / 达每日上限）：
                # 等某个在途请求结束再重新判断，超过等待上限按「暂时繁忙」处理。
                if not deadline:
                    raise _busy_error()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _busy_error()
                self._image_slot_condition.wait(timeout=min(1.0, remaining))

    def release_image_slot(self, access_token: str) -> None:
        if not access_token:
            return
        with self._image_slot_condition:
            access_token = self._resolve_access_token_locked(access_token)
            current_inflight = int(self._image_inflight.get(access_token, 0))
            if current_inflight <= 1:
                self._image_inflight.pop(access_token, None)
            else:
                self._image_inflight[access_token] = current_inflight - 1
            self._image_slot_condition.notify_all()

    def get_available_access_token(
            self,
            plan_type: str | None = None,
            source_type: str | None = None,
            plan_types: set[str] | tuple[str, ...] | None = None,
            excluded_tokens: set[str] | None = None,
            need_upload: bool = False,
    ) -> str:
        """从候选池中获取一个可用的图片生图 token。

        选号**只在本地状态里选**（status / quota / 在途 / 冷却 / 上传冷却 / 每日上限），不再每张图都
        打上游接口做远程校验 —— 以前每张图都要调 fetch_remote_info 打三个上游
        请求，既慢（尾延迟直接吃掉生图超时预算），又容易因其中一个失败而误换号。
        额度由手动刷新 / 定时 watcher / 入池刷新更新。

        excluded_tokens：本次请求里已经试过/已经超时的号，优先避开。
        need_upload：本次请求需要上传参考图，会额外跳过处于「上传冷却」的账号。
        """
        attempted_tokens: set[str] = {str(t or "") for t in (excluded_tokens or set()) if t}
        for _attempt in range(20):  # 防止 token 变化导致无限循环
            access_token = self._acquire_next_candidate_token(
                excluded_tokens=attempted_tokens,
                plan_type=plan_type,
                source_type=source_type,
                plan_types=plan_types,
                need_upload=need_upload,
            )
            attempted_tokens.add(access_token)
            account = self.get_account(access_token)
            if (
                    account
                    and self._is_image_account_available(account)
                    and self._account_matches_plan_type(account, plan_type)
                    and self._account_matches_any_plan_type(account, plan_types)
                    and self._account_matches_source_type(account, source_type)
            ):
                return str(account.get("access_token") or access_token)
            self.release_image_slot(access_token)
        err = RuntimeError(
            f"no available {plan_type or source_type or ''} image quota (tried {len(attempted_tokens)} tokens)".replace("  ", " ").strip()
            if plan_type or source_type else f"no available image quota (tried {len(attempted_tokens)} tokens)"
        )
        with self._image_slot_condition:
            err.pool_diagnostics = self._image_pool_diagnostics_locked(
                plan_type, source_type, plan_types, need_upload
            )
        raise err

    def get_text_access_token(self, excluded_tokens: set[str] | None = None) -> str:
        excluded = set(excluded_tokens or set())
        with self._lock:
            candidates = [
                token
                for account in self._accounts.values()
                if account.get("status") not in {"禁用", "异常"}
                   and (token := account.get("access_token") or "")
                   and token not in excluded
            ]
            if not candidates:
                return ""
            access_token = candidates[self._index % len(candidates)]
            self._index += 1
        return self.refresh_access_token(access_token, event="get_text_access_token") or access_token

    def mark_text_used(self, access_token: str) -> None:
        if not access_token:
            return
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return
            next_item = dict(current)
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            account = self._normalize_account(next_item)
            if account is None:
                return
            self._accounts[access_token] = account
            self._save_accounts()

    def remove_invalid_token(self, access_token: str, event: str, quiet: bool = False) -> bool:
        if not config.auto_remove_invalid_accounts:
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
            return False
        removed = bool(self.delete_accounts([access_token])["removed"])
        if removed:
            log_service.add(LOG_TYPE_ACCOUNT, "自动移除异常账号",
                            {"source": event, "token": anonymize_token(access_token)})
        elif access_token:
            self.update_account(access_token, {"status": "异常", "quota": 0}, quiet=quiet)
        return removed

    def get_account(self, access_token: str) -> dict | None:
        if not access_token:
            return None
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            account = self._accounts.get(access_token)
            return dict(account) if account else None

    def get_account_by_email(self, email: str) -> dict | None:
        """按邮箱找号池里的账号。

        重新授权后 access_token 会变（号池以 token 为主键），需要靠邮箱
        找到「原来那个号」才能把新凭证换上去。
        """
        key = str(email or "").strip().lower()
        if not key:
            return None
        with self._lock:
            for account in self._accounts.values():
                if str(account.get("email") or "").strip().lower() == key:
                    return dict(account)
        return None

    def list_accounts(self) -> list[dict]:
        """返回所有账号的副本，并为每个账号附加当前图片在途数与冷却等待信息。

        image_inflight 为内存态并发计数(账号正在生成、尚未结束的图片数)。号池空闲时
        若某账号该值持续 > 0，说明其并发槽位泄漏、已被静默排除出调度，可借此在 UI 上诊断。

        image_cooldown_remaining_secs > 0 表示账号处于「生图冷却/等待释放」：
        选号会直接跳过它，UI 需要能把这类账号从「正常可生图」里区分出来。
        """
        now = time.monotonic()
        wall_now = time.time()
        today = self._shanghai_today()
        daily_limit = int(config.image_account_daily_limit or 0)
        with self._lock:
            result = []
            for item in self._accounts.values():
                account = dict(item)
                token = account.get("access_token") or ""
                account["image_inflight"] = int(self._image_inflight.get(token, 0))
                cooldown_until = float(self._image_cooldown_until.get(token, 0.0))
                remaining = int(cooldown_until - now + 0.999) if cooldown_until > now else 0
                if remaining > 0:
                    meta = self._image_cooldown_meta.get(token) or {}
                    account["image_cooldown_remaining_secs"] = remaining
                    account["image_cooldown_until_at"] = datetime.fromtimestamp(
                        wall_now + (cooldown_until - now)
                    ).strftime("%Y-%m-%d %H:%M:%S")
                    account["image_cooldown_kind"] = str(meta.get("kind") or "")
                    account["image_cooldown_reason"] = str(meta.get("reason") or "")
                    account["image_cooldown_streak"] = int(
                        self._image_cooldown_streak.get(token, 0) or 0
                    )
                else:
                    account["image_cooldown_remaining_secs"] = 0
                    account["image_cooldown_until_at"] = None
                    account["image_cooldown_kind"] = ""
                    account["image_cooldown_reason"] = ""
                    account["image_cooldown_streak"] = 0
                # 上传冷却（持久字段，独立于生图冷却；只影响带参考图的请求）
                try:
                    upload_until = float(account.get("upload_cooldown_until") or 0)
                except (TypeError, ValueError):
                    upload_until = 0.0
                upload_remaining = int(upload_until - wall_now + 0.999) if upload_until > wall_now else 0
                if upload_remaining > 0:
                    account["upload_cooldown_remaining_secs"] = upload_remaining
                    account["upload_cooldown_until_at"] = datetime.fromtimestamp(
                        upload_until
                    ).strftime("%Y-%m-%d %H:%M:%S")
                    account["upload_cooldown_reason"] = str(account.get("upload_cooldown_reason") or "")
                    account["upload_cooldown_streak"] = int(account.get("upload_cooldown_streak") or 0)
                else:
                    account["upload_cooldown_remaining_secs"] = 0
                    account["upload_cooldown_until_at"] = None
                    account["upload_cooldown_reason"] = ""
                    account["upload_cooldown_streak"] = 0
                # 每日生图软上限：只展示今天的有效计数（跨天按 0 计）
                stored_date = str(account.get("daily_image_date") or "")
                today_count = int(account.get("daily_image_count") or 0) if stored_date == today else 0
                account["daily_image_date"] = today
                account["daily_image_count"] = today_count
                account["daily_image_limit"] = daily_limit
                account["daily_image_limited"] = bool(daily_limit > 0 and today_count >= daily_limit)
                result.append(account)
            return result

    def list_limited_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for item in self._accounts.values()
                if item.get("status") == "限流"
                   and (token := item.get("access_token") or "")
            ]

    def list_normal_tokens(self) -> list[str]:
        with self._lock:
            return [
                token
                for item in self._accounts.values()
                if item.get("status") == "正常"
                   and (token := item.get("access_token") or "")
            ]

    @staticmethod
    def _account_payload_token(item: dict) -> str:
        return str(item.get("access_token") or item.get("accessToken") or "").strip()

    @staticmethod
    def _prepare_account_payload(item: dict) -> dict | None:
        if not isinstance(item, dict):
            return None
        access_token = AccountService._account_payload_token(item)
        if not access_token:
            return None
        payload = dict(item)
        payload.pop("accessToken", None)
        payload["access_token"] = access_token
        # CPA/Codex 导出文件里的 `type=codex` 是导出格式，不是号池套餐类型。
        if str(payload.get("type") or "").strip().lower() == "codex":
            payload["export_type"] = "codex"
            payload["source_type"] = "codex"
            payload.pop("type", None)
        if str(payload.get("export_type") or "").strip().lower() == "codex":
            payload["source_type"] = "codex"
        if payload.get("plan_type") and not payload.get("type"):
            payload["type"] = str(payload.get("plan_type") or "").strip()
        return payload

    def add_account_items(self, items: list[dict]) -> dict:
        payloads = [
            payload
            for item in items
            if (payload := self._prepare_account_payload(item)) is not None
        ]
        return self._add_account_payloads(payloads)

    def add_accounts(self, tokens: list[str], source_type: str = "web") -> dict:
        tokens = list(dict.fromkeys(token for token in tokens if token))
        if not tokens:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}
        return self._add_account_payloads([
            {"access_token": token, "source_type": self._normalize_source_type(source_type)}
            for token in tokens
        ])

    def _add_account_payloads(self, payloads: list[dict]) -> dict:
        deduped: dict[str, dict] = {}
        for payload in payloads:
            if not isinstance(payload, dict):
                continue
            access_token = self._account_payload_token(payload)
            if not access_token:
                continue
            current = deduped.get(access_token, {})
            deduped[access_token] = {**current, **payload, "access_token": access_token}

        if not deduped:
            return {"added": 0, "skipped": 0, "items": self.list_accounts()}

        with self._lock:
            added = 0
            skipped = 0
            for access_token, payload in deduped.items():
                current = self._accounts.get(access_token)
                if current is None:
                    added += 1
                    current = {"created_at": self._now()}
                else:
                    skipped += 1
                incoming = dict(payload)
                if not incoming.get("created_at"):
                    incoming.pop("created_at", None)
                account = self._normalize_account(
                    {
                        **current,
                        **incoming,
                        "access_token": access_token,
                        "type": str(incoming.get("type") or current.get("type") or "free"),
                    }
                )
                if account is not None:
                    self._accounts[access_token] = account
            if added:
                self._cumulative_total += added
                self._save_cumulative_total()
            self._save_accounts()
            log_service.add(LOG_TYPE_ACCOUNT, f"新增 {added} 个账号，跳过 {skipped} 个",
                            {"added": added, "skipped": skipped})
        # ⚠️ 返回带 image_inflight / 冷却字段的账号列表（list_accounts），
        #    不能直接返回 self._accounts 原始副本 —— 否则前端 setAccounts 后
        #    冷却字段丢失，筛选「冷却等待释放」会突然变空。
        return {"added": added, "skipped": skipped, "items": self.list_accounts()}

    def delete_accounts(self, tokens: list[str]) -> dict:
        target_set = set(token for token in tokens if token)
        if not target_set:
            return {"removed": 0, "items": self.list_accounts()}
        with self._lock:
            target_set = {self._resolve_access_token_locked(token) for token in target_set if token}
            # 删之前记下它们绑的代理 —— 号没了，绑定名额要还回代理池，
            # 否则静态代理的 bind_max_uses 会被"幽灵账号"永久占住。
            freed_proxies = [
                str((self._accounts.get(token) or {}).get("proxy") or "").strip()
                for token in target_set
                if token in self._accounts
            ]
            removed = sum(self._accounts.pop(token, None) is not None for token in target_set)
            for token in target_set:
                self._image_inflight.pop(token, None)
                self._image_cooldown_until.pop(token, None)
                self._image_cooldown_streak.pop(token, None)
                self._image_cooldown_meta.pop(token, None)
                self._image_timeout_streak.pop(token, None)
                self._quota_calibration_inflight.discard(token)
            self._token_aliases = {
                old: new
                for old, new in self._token_aliases.items()
                if old not in target_set and new not in target_set
            }
            if removed:
                if self._accounts:
                    self._index %= len(self._accounts)
                else:
                    self._index = 0
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, f"删除 {removed} 个账号", {"removed": removed})
        # 锁外取带内存态的账号列表（含 image_inflight / 冷却字段），
        # 否则前端删除后 setAccounts 会把剩余账号的冷却展示字段冲掉。
        items = self.list_accounts()
        # 锁外做数据库写（释放绑定名额），避免持锁做 I/O
        _release_bind_proxies(freed_proxies)
        return {"removed": removed, "items": items}

    def update_account(self, access_token: str, updates: dict, quiet: bool = False) -> dict | None:
        if not access_token:
            return None
        removed = False
        removed_proxy = ""
        account: dict | None = None
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return None
            account = self._normalize_account({**current, **updates, "access_token": access_token})
            if account is None:
                return None
            if account.get("status") == "限流" and config.auto_remove_rate_limited_accounts:
                removed = True
                removed_proxy = self._drop_account_locked(access_token)
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, "自动移除限流账号", {"token": anonymize_token(access_token)})
                self._image_slot_condition.notify_all()
            else:
                self._accounts[access_token] = account
                # 单账号变更 → 只写这一行（数据库后端），避免整表重写
                self._persist_account(access_token)
                # 手动改额度/状态后，等在队列里的请求要立刻重新判断，别傻等满 15 秒
                self._image_slot_condition.notify_all()
                if not quiet:
                    log_service.add(LOG_TYPE_ACCOUNT, "更新账号",
                                    {"token": anonymize_token(access_token), "status": account.get("status")})
        if removed:
            # 释放静态代理绑定名额是数据库 I/O，放到锁外做
            _release_bind_proxies([removed_proxy])
            return None
        return dict(account) if account is not None else None

    def _record_refresh_success(self, access_token: str) -> None:
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return
            next_item = dict(current)
            next_item["invalid_count"] = 0
            next_item["last_invalid_at"] = None
            next_item["last_refresh_error"] = None
            next_item["last_refresh_error_at"] = None
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[access_token] = account

    def _should_defer_invalid_token(self, account: dict | None, now: datetime) -> bool:
        if not isinstance(account, dict):
            return False
        created_at = self._parse_time(account.get("created_at"))
        if created_at is not None and (now - created_at).total_seconds() < self._NEW_ACCOUNT_INVALID_GRACE_SECONDS:
            return True
        last_invalid_at = self._parse_time(account.get("last_invalid_at"))
        invalid_count = int(account.get("invalid_count") or 0)
        if invalid_count <= 1:
            return True
        if last_invalid_at is not None and (now - last_invalid_at).total_seconds() < self._INVALID_CONFIRM_SECONDS:
            return True
        return False

    def _record_invalid_token_seen(
        self,
        access_token: str,
        event: str,
        error: str,
        defer_invalid_removal: bool = True,
    ) -> bool:
        now = datetime.now(timezone.utc)
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return True
            should_defer = defer_invalid_removal and self._should_defer_invalid_token(current, now)
            next_item = dict(current)
            next_item["invalid_count"] = int(next_item.get("invalid_count") or 0) + 1
            next_item["last_invalid_at"] = now.isoformat()
            next_item["last_refresh_error"] = str(error or "invalid access token")
            next_item["last_refresh_error_at"] = now.isoformat()
            account = self._normalize_account(next_item)
            if account is not None:
                self._accounts[access_token] = account
                self._persist_account(access_token)
            if should_defer:
                log_service.add(
                    LOG_TYPE_ACCOUNT,
                    "暂缓标记异常账号",
                    {"source": event, "token": anonymize_token(access_token), "error": str(error or "")},
                )
                return False
        return True

    def mark_image_result(
        self,
        access_token: str,
        success: bool,
        cooldown_secs: float = 0.0,
        count_fail: bool = True,
        attempt_started: float | None = None,
        kind: str = "",
        reason: str = "",
        used_upload: bool = False,
    ) -> dict | None:
        if not access_token:
            return None
        self.release_image_slot(access_token)
        if cooldown_secs > 0 and not kind:
            with self._image_slot_condition:
                access_token = self._resolve_access_token_locked(access_token)
                self._image_cooldown_until[access_token] = max(
                    float(self._image_cooldown_until.get(access_token, 0.0)),
                    time.monotonic() + float(cooldown_secs),
                )
                self._image_cooldown_meta[access_token] = {
                    "kind": "timeout",
                    "reason": "生图请求失败保护",
                }
                self._image_slot_condition.notify_all()
        removed = False
        removed_proxy = ""
        account: dict | None = None
        with self._lock:
            access_token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(access_token)
            if current is None:
                return None
            next_item = dict(current)
            next_item["last_used_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if success:
                next_item["success"] = int(next_item.get("success") or 0) + 1
                next_item["quota"] = max(0, int(next_item.get("quota") or 0) - 1)
                # 单号每日生图软上限：按北京时间自然日只统计成功出图
                today = self._shanghai_today()
                if str(next_item.get("daily_image_date") or "") == today:
                    next_item["daily_image_count"] = int(next_item.get("daily_image_count") or 0) + 1
                else:
                    next_item["daily_image_date"] = today
                    next_item["daily_image_count"] = 1
                # 上传冷却探活成功：仅当本次确实走了上传且冷却已到期（或未被兄弟覆盖）才清
                if used_upload:
                    try:
                        upload_until = float(next_item.get("upload_cooldown_until") or 0)
                    except (TypeError, ValueError):
                        upload_until = 0.0
                    if upload_until <= time.time():
                        next_item["upload_cooldown_until"] = 0
                        next_item["upload_cooldown_streak"] = 0
                        next_item["upload_cooldown_reason"] = ""
                if next_item["quota"] == 0:
                    next_item["status"] = "限流"
                    next_item["restore_at"] = next_item.get("restore_at") or None
                elif next_item.get("status") == "限流":
                    next_item["status"] = "正常"
                # 成功：
                #   · 普通请求（当前无冷却）→ 清零连续失败/冷却档位；
                #   · 冷却到期后的单并发探活成功 → 抛掉旧冷却，恢复正常并发；
                #   · 若并发兄弟请求刚写入新的冷却（cooldown_until > attempt_started），
                #     不要误清掉它的冷却。
                current_cooldown = float(self._image_cooldown_until.get(access_token, 0.0))
                if (
                    attempt_started is None
                    or current_cooldown == 0.0
                    or current_cooldown <= float(attempt_started)
                ):
                    self._image_cooldown_until.pop(access_token, None)
                    self._image_cooldown_streak.pop(access_token, None)
                    self._image_cooldown_meta.pop(access_token, None)
                    self._image_timeout_streak.pop(access_token, None)
            elif count_fail:
                next_item["fail"] = int(next_item.get("fail") or 0) + 1
            if kind and not success:
                # 额度/限流类失败：在持锁状态下记入账号冷却阶梯
                self._apply_image_cooldown_locked(
                    access_token,
                    kind=kind,
                    cooldown_secs=float(cooldown_secs or 0.0),
                    reason=reason,
                    attempt_started=attempt_started,
                )
            account = self._normalize_account(next_item)
            if account is None:
                return None
            if account.get("status") == "限流" and config.auto_remove_rate_limited_accounts:
                removed = True
                removed_proxy = self._drop_account_locked(access_token)
                self._save_accounts()
                log_service.add(LOG_TYPE_ACCOUNT, "自动移除限流账号", {"token": anonymize_token(access_token)})
                # 额度/状态变了 → 唤醒等在「没号可用」上的请求重新判断
                self._image_slot_condition.notify_all()
            else:
                self._accounts[access_token] = account
                # 每张图成功/失败都会走到这里 —— 只写这一行，
                # 不能把整个号池重新序列化（几千个号时那是一张图写几千行）。
                self._persist_account(access_token)
                # ⚠️ 额度变化必须唤醒等待者：额度由 1 → 0 时，等在队列里的请求要
                #    立刻醒来发现「没号了」并返回 429，而不是继续傻等到超时上限。
                self._image_slot_condition.notify_all()
        if removed:
            # 释放静态代理绑定名额是数据库 I/O，放到锁外做
            _release_bind_proxies([removed_proxy])
            return None
        return dict(account) if account is not None else None

    def _apply_image_cooldown_locked(
        self,
        access_token: str,
        *,
        kind: str,
        cooldown_secs: float = 0.0,
        reason: str = "",
        attempt_started: float | None = None,
    ) -> float:
        """记录账号级冷却（调用方必须已持有 self._lock / _image_slot_condition）。

        阶梯冷却 + 防并发误升档：
        - 若当前没有冷却，或当前冷却时间 <= 本次尝试开始时间（说明这次是冷却
          到期后的新尝试），streak += 1；
        - 若同批并发兄弟刚写过冷却（当前冷却时间 > 本次尝试开始时间），不升档，
          只取更长的截止时间。
        返回本次生效的冷却秒数（用于日志）。
        """
        now = time.monotonic()
        current_until = float(self._image_cooldown_until.get(access_token, 0.0))
        started = float(attempt_started) if attempt_started is not None else now
        previous_streak = int(self._image_cooldown_streak.get(access_token, 0) or 0)
        # ⚠️ 阶梯按错误类型各自计数：quota(15m起) / rate_limit(3m起) / timeout(5m起)
        #    用的是同一个 _image_cooldown_streak，类型切换时必须从 0 重新累计，
        #    否则「配额 → 限流」会直接套用限流第二档（6m），多冷却一倍时间。
        previous_kind = str((self._image_cooldown_meta.get(access_token) or {}).get("kind") or "")
        if previous_kind and previous_kind != str(kind or "quota"):
            previous_streak = 0
        if current_until <= 0.0 or current_until <= started:
            streak = previous_streak + 1
        else:
            streak = max(previous_streak, 1)
        ladder = self._IMAGE_COOLDOWN_LADDERS.get(kind) or self._IMAGE_COOLDOWN_LADDERS["quota"]
        default_secs = ladder[min(streak, len(ladder)) - 1]
        apply_secs = float(cooldown_secs) if cooldown_secs and cooldown_secs > 0 else float(default_secs)
        until = now + apply_secs
        if until > current_until:
            self._image_cooldown_until[access_token] = until
        self._image_cooldown_streak[access_token] = streak
        self._image_cooldown_meta[access_token] = {
            "kind": str(kind or "quota"),
            "reason": str(reason or "")[:120],
        }
        self._image_slot_condition.notify_all()
        account = self._accounts.get(access_token) or {}
        log_service.add(
            LOG_TYPE_ACCOUNT,
            "生图账号进入冷却",
            {
                "token": anonymize_token(access_token),
                "email": str(account.get("email") or ""),
                "kind": kind,
                "reason": str(reason or "")[:120],
                "streak": streak,
                "cooldown_secs": round(apply_secs, 1),
            },
        )
        return apply_secs

    def clear_image_cooldown(self, access_tokens: list[str]) -> dict:
        """手动解除指定账号的冷却（生图冷却 + 上传冷却）状态。

        生图冷却清内存态字段，上传冷却清持久字段；不动账号 status/quota 与每日
        生图计数，解除后账号立刻重新参与选号。
        """
        targets = [str(t or "").strip() for t in (access_tokens or []) if str(t or "").strip()]
        if not targets:
            return {"cleared": 0}
        cleared_tokens: list[str] = []
        with self._image_slot_condition:
            for raw in targets:
                token = self._resolve_access_token_locked(raw)
                account = self._accounts.get(token)
                if account is None:
                    continue
                try:
                    upload_until = float(account.get("upload_cooldown_until") or 0)
                except (TypeError, ValueError):
                    upload_until = 0.0
                had_upload = bool(
                    upload_until > 0
                    or int(account.get("upload_cooldown_streak") or 0) > 0
                    or str(account.get("upload_cooldown_reason") or "")
                )
                had = (
                    token in self._image_cooldown_until
                    or token in self._image_cooldown_streak
                    or token in self._image_cooldown_meta
                    or token in self._image_timeout_streak
                    or had_upload
                )
                self._image_cooldown_until.pop(token, None)
                self._image_cooldown_streak.pop(token, None)
                self._image_cooldown_meta.pop(token, None)
                self._image_timeout_streak.pop(token, None)
                if had_upload:
                    next_item = dict(account)
                    next_item["upload_cooldown_until"] = 0
                    next_item["upload_cooldown_streak"] = 0
                    next_item["upload_cooldown_reason"] = ""
                    normalized = self._normalize_account(next_item)
                    if normalized is not None:
                        self._accounts[token] = normalized
                        self._persist_account(token)
                if had:
                    cleared_tokens.append(token)
            if cleared_tokens:
                self._image_slot_condition.notify_all()
        for token in cleared_tokens:
            account = self.get_account(token) or {}
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "手动解除生图冷却",
                {
                    "token": anonymize_token(token),
                    "email": str(account.get("email") or ""),
                },
            )
        return {"cleared": len(cleared_tokens)}

    def record_upload_cooldown(
        self,
        access_token: str,
        *,
        cooldown_secs: float = 0.0,
        reason: str = "",
        attempt_started: float | None = None,
    ) -> float:
        """记录账号「上传冷却」（带参考图上传文件 429），独立于生图冷却。

        返回本次生效的冷却秒数。上传冷却落库保存（重启不丢），阶梯 5/15/30/60 分钟；
        文案/响应里有明确恢复时间则优先使用。
        """
        if not access_token:
            return 0.0
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            current = self._accounts.get(token)
            if current is None:
                return 0.0
            now = time.time()
            try:
                current_until = float(current.get("upload_cooldown_until") or 0)
            except (TypeError, ValueError):
                current_until = 0.0
            started = float(attempt_started) if attempt_started is not None else now
            previous_streak = int(current.get("upload_cooldown_streak") or 0)
            if current_until <= 0 or current_until <= started:
                streak = previous_streak + 1
            else:
                streak = max(previous_streak, 1)
            ladder = self._UPLOAD_COOLDOWN_LADDER
            default_secs = ladder[min(streak, len(ladder)) - 1]
            apply_secs = float(cooldown_secs) if cooldown_secs and cooldown_secs > 0 else float(default_secs)
            until = int(now + apply_secs)
            next_item = dict(current)
            next_item["upload_cooldown_until"] = max(int(current_until), until)
            next_item["upload_cooldown_streak"] = streak
            next_item["upload_cooldown_reason"] = str(reason or "文件上传限流")[:120]
            account = self._normalize_account(next_item)
            if account is None:
                return 0.0
            self._accounts[token] = account
            self._persist_account(token)
            self._image_slot_condition.notify_all()
            log_service.add(
                LOG_TYPE_ACCOUNT,
                "生图账号进入上传冷却",
                {
                    "token": anonymize_token(token),
                    "email": str(account.get("email") or ""),
                    "reason": str(reason or "文件上传限流")[:120],
                    "streak": streak,
                    "cooldown_secs": round(apply_secs, 1),
                },
            )
            return apply_secs

    def record_image_limit_cooldown(
        self,
        access_token: str,
        *,
        kind: str,
        cooldown_secs: float = 0.0,
        reason: str = "",
        attempt_started: float | None = None,
    ) -> float:
        """给账号记一次额度/限流冷却（不负责释放槽位/fail 计数，调用方先 mark_image_result）。"""
        if not access_token:
            return 0.0
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            if token not in self._accounts:
                return 0.0
            return self._apply_image_cooldown_locked(
                token,
                kind=kind,
                cooldown_secs=cooldown_secs,
                reason=reason,
                attempt_started=attempt_started,
            )

    def record_image_timeout(
        self,
        access_token: str,
        *,
        attempt_started: float | None = None,
        reason: str = "",
    ) -> float:
        """轮询超时计数：同一账号连续 3 次超时才给短冷却（5 分钟起）。

        单次超时可能是上游慢，不直接拉黑；连续多次仍未出图，才把它摘出候选池，
        避免一整批请求反复选中同一个慢号/坏号。
        """
        if not access_token:
            return 0.0
        with self._image_slot_condition:
            token = self._resolve_access_token_locked(access_token)
            if token not in self._accounts:
                return 0.0
            streak = int(self._image_timeout_streak.get(token, 0) or 0) + 1
            self._image_timeout_streak[token] = streak
            if streak < self._IMAGE_TIMEOUT_COOLDOWN_THRESHOLD:
                return 0.0
            self._image_timeout_streak[token] = 0
            return self._apply_image_cooldown_locked(
                token,
                kind="timeout",
                reason=reason or f"连续 {streak} 次轮询超时",
                attempt_started=attempt_started,
            )

    def calibrate_account_quota_async(self, access_token: str, event: str = "image_failure_calibrate") -> None:
        """失败后异步拉一次真实额度（只打 conversation/init），修正本地 quota 漂移。"""
        if not access_token:
            return
        token = self.resolve_access_token(access_token)
        if not token:
            return
        with self._lock:
            if token in self._quota_calibration_inflight:
                return
            if token not in self._accounts:
                return
            self._quota_calibration_inflight.add(token)

        def _run() -> None:
            try:
                self.fetch_quota_info(token, event=event)
            except Exception:  # noqa: BLE001
                # 校准失败不影响请求结果，下次失败/手动刷新会再试
                pass
            finally:
                with self._lock:
                    self._quota_calibration_inflight.discard(token)

        Thread(target=_run, daemon=True, name="image-quota-calibrate").start()

    def fetch_remote_info(
        self,
        access_token: str,
        event: str = "fetch_remote_info",
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any] | None:
        if not access_token:
            raise ValueError("access_token is required")

        active_token = self.refresh_access_token(access_token, event=f"{event}:preflight") or access_token
        try:
            from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI
            backend = OpenAIBackendAPI(active_token)
            try:
                result = backend.get_user_info()
            finally:
                backend.close()
        except InvalidAccessTokenError as exc:
            refreshed_token = self.refresh_access_token(active_token, force=True, event=f"{event}:invalid_access_token")
            if refreshed_token and refreshed_token != active_token:
                try:
                    backend = OpenAIBackendAPI(refreshed_token)
                    try:
                        result = backend.get_user_info()
                    finally:
                        backend.close()
                except InvalidAccessTokenError as retry_exc:
                    if self._record_invalid_token_seen(
                        refreshed_token,
                        event,
                        str(retry_exc),
                        defer_invalid_removal=defer_invalid_removal,
                    ):
                        self.remove_invalid_token(refreshed_token, event)
                    raise
                active_token = refreshed_token
            else:
                if self._record_invalid_token_seen(
                    active_token,
                    event,
                    str(exc),
                    defer_invalid_removal=defer_invalid_removal,
                ):
                    self.remove_invalid_token(active_token, event)
                raise
        self._record_refresh_success(active_token)
        return self.update_account(active_token, result)

    def fetch_quota_info(
        self,
        access_token: str,
        event: str = "fetch_quota_info",
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any] | None:
        """刷新额度：只调 `/backend-api/conversation/init`（单请求）。

        取代以前「/me + /conversation/init + /accounts/check 三个接口全部成功
        才算刷新成功」的做法 —— 套餐类型/邮箱入池时已有，后续只以 init 返回的
        quota / restore_at 为准。
        """
        if not access_token:
            raise ValueError("access_token is required")

        active_token = self.refresh_access_token(access_token, event=f"{event}:preflight") or access_token
        try:
            from services.openai_backend_api import InvalidAccessTokenError, OpenAIBackendAPI
            backend = OpenAIBackendAPI(active_token)
            try:
                result = backend.get_quota_info()
            finally:
                backend.close()
        except InvalidAccessTokenError as exc:
            refreshed_token = self.refresh_access_token(active_token, force=True, event=f"{event}:invalid_access_token")
            if refreshed_token and refreshed_token != active_token:
                try:
                    backend = OpenAIBackendAPI(refreshed_token)
                    try:
                        result = backend.get_quota_info()
                    finally:
                        backend.close()
                except InvalidAccessTokenError as retry_exc:
                    if self._record_invalid_token_seen(
                        refreshed_token,
                        event,
                        str(retry_exc),
                        defer_invalid_removal=defer_invalid_removal,
                    ):
                        self.remove_invalid_token(refreshed_token, event)
                    raise
                active_token = refreshed_token
            else:
                if self._record_invalid_token_seen(
                    active_token,
                    event,
                    str(exc),
                    defer_invalid_removal=defer_invalid_removal,
                ):
                    self.remove_invalid_token(active_token, event)
                raise
        self._record_refresh_success(active_token)
        return self.update_account(active_token, result)

    # ---- 刷新进度追踪 ----

    def init_refresh_progress(self, progress_id: str, total: int) -> None:
        """初始化刷新进度记录。"""
        with self._refresh_progress_lock:
            self._refresh_progress[progress_id] = {
                "total": total,
                "processed": 0,
                "done": False,
                "error": None,
                "status_counts": {"正常": 0, "限流": 0, "异常": 0, "禁用": 0},
                "total_quota": 0,
            }

    def update_refresh_progress(self, progress_id: str, token: str) -> None:
        """刷新单个账号后，更新进度计数。"""
        account = self.get_account(token)
        status = str(account.get("status") or "正常").strip() if account else "正常"
        quota = max(0, int(account.get("quota") or 0)) if account else 0

        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            if progress is None:
                return
            progress["processed"] += 1
            progress["status_counts"][status] = progress["status_counts"].get(status, 0) + 1
            progress["total_quota"] += quota

    def finish_refresh_progress(self, progress_id: str, result: dict | None = None, error: str | None = None) -> None:
        """标记刷新完成。"""
        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            if progress is None:
                return
            progress["done"] = True
            progress["result"] = result
            if error:
                progress["error"] = error

    def get_refresh_progress(self, progress_id: str) -> dict | None:
        """查询刷新进度。"""
        with self._refresh_progress_lock:
            progress = self._refresh_progress.get(progress_id)
            return dict(progress) if progress else None

    def clean_refresh_progress(self, progress_id: str) -> None:
        """清理过期进度记录。"""
        with self._refresh_progress_lock:
            self._refresh_progress.pop(progress_id, None)

    # ---- 重新登录进度追踪 ----

    def init_relogin_progress(self, progress_id: str, total: int) -> None:
        """初始化重新登录进度记录。"""
        with self._relogin_progress_lock:
            self._relogin_progress[progress_id] = {
                "total": total,
                "processed": 0,
                "done": False,
                "error": None,
                "results": [],
            }

    def update_relogin_progress(self, progress_id: str, token: str, status: str, error: str | None = None) -> None:
        """更新单个重新登录进度。当所有账号处理完毕时自动标记完成。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            if progress is None:
                return
            progress["processed"] += 1
            progress["results"].append({
                "token": anonymize_token(token),
                "status": status,
                "error": error,
            })
            if progress["processed"] >= progress["total"]:
                progress["done"] = True

    def finish_relogin_progress(self, progress_id: str, result: dict | None = None, error: str | None = None) -> None:
        """标记重新登录完成。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            if progress is None:
                return
            progress["done"] = True
            progress["result"] = result
            if error:
                progress["error"] = error

    def get_relogin_progress(self, progress_id: str) -> dict | None:
        """查询重新登录进度。"""
        with self._relogin_progress_lock:
            progress = self._relogin_progress.get(progress_id)
            return dict(progress) if progress else None

    def clean_relogin_progress(self, progress_id: str) -> None:
        """清理过期进度记录。"""
        with self._relogin_progress_lock:
            self._relogin_progress.pop(progress_id, None)

    def refresh_accounts(
        self,
        access_tokens: list[str],
        progress_id: str | None = None,
        defer_invalid_removal: bool = True,
    ) -> dict[str, Any]:
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            items = self.list_accounts()
            result = {"refreshed": 0, "errors": [], "items": items, "relogined": 0}
            if progress_id:
                self.finish_refresh_progress(progress_id, result)
            return result

        refreshed = 0
        errors = []
        max_workers = min(10, len(access_tokens))

        if progress_id:
            self.init_refresh_progress(progress_id, len(access_tokens))

        executor = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = {
                executor.submit(self.fetch_quota_info, token, "refresh_accounts", defer_invalid_removal): token
                for token in access_tokens
            }
            for future in as_completed(futures):
                token = futures[future]
                try:
                    account = future.result()
                except (KeyboardInterrupt, SystemExit):
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
                except Exception as exc:
                    error_str = str(exc)
                    # TLS/代理连接错误是网络问题，不计入账号失败
                    from services.protocol.conversation import is_tls_connection_error
                    if not is_tls_connection_error(error_str):
                        errors.append({"token": anonymize_token(token), "error": error_str})
                else:
                    if account is not None:
                        refreshed += 1

                if progress_id:
                    self.update_refresh_progress(progress_id, token)
        except (KeyboardInterrupt, SystemExit):
            if progress_id:
                self.finish_refresh_progress(progress_id, error="cancelled")
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True, cancel_futures=True)

        # 自动重新登录异常账号（仅当配置开启时）
        relogined = 0
        if config.auto_relogin_after_refresh:
            for token in access_tokens:
                account = self.get_account(token)
                if not account:
                    continue
                status = str(account.get("status") or "").strip()
                if status != "异常":
                    continue
                email = str(account.get("email") or "").strip()
                password = str(account.get("password") or "").strip()
                if not email or not password:
                    continue
                t = Thread(
                    target=self._password_re_login_thread,
                    args=(token, email, password, "auto_relogin_after_refresh"),
                    daemon=True,
                )
                t.start()
                relogined += 1

        result = {
            "refreshed": refreshed,
            "errors": errors,
            "items": self.list_accounts(),
            "relogined": relogined,
        }

        if progress_id:
            self.finish_refresh_progress(progress_id, result)

        return result

    def re_login_accounts(self, access_tokens: list[str], progress_id: str | None = None) -> dict[str, Any]:
        """对选中账号执行密码重新登录流程。

        仅对包含 email + password 的账号有效。
        登录成功后自动将状态设为"正常"。
        """
        access_tokens = list(dict.fromkeys(token for token in access_tokens if token))
        if not access_tokens:
            result = {"relogined": 0, "skipped": 0, "errors": [], "items": self.list_accounts()}
            if progress_id:
                self.finish_relogin_progress(progress_id, result)
            return result

        if progress_id:
            self.init_relogin_progress(progress_id, len(access_tokens))

        relogined = 0
        skipped = 0
        errors = []

        for token in access_tokens:
            account = self.get_account(token)
            if not account:
                errors.append({"token": anonymize_token(token), "error": "账号不存在"})
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "账号不存在")
                continue

            email = str(account.get("email") or "").strip()
            password = str(account.get("password") or "").strip()
            if not email or not password:
                skipped += 1
                if progress_id:
                    self.update_relogin_progress(progress_id, token, "跳过", "无邮箱密码")
                continue

            # 在新线程中执行密码重新登录
            t = Thread(
                target=self._password_re_login_thread,
                args=(token, email, password, "manual_relogin", progress_id),
                daemon=True,
            )
            t.start()
            relogined += 1

        result = {
            "relogined": relogined,
            "skipped": skipped,
            "errors": errors,
            "items": self.list_accounts(),
        }
        if progress_id:
            # 如果所有账号都已同步处理完毕（没有启动线程），直接标记完成
            if relogined == 0:
                self.finish_relogin_progress(progress_id, result)
            else:
                # 有线程在运行，等线程结束后再完成
                pass
        return result

    def build_export_items(self, access_tokens: list[str] | None = None) -> list[dict[str, str]]:
        target_tokens = set(token for token in (access_tokens or []) if token)
        with self._lock:
            accounts = [
                dict(item)
                for item in self._accounts.values()
                if not target_tokens or str(item.get("access_token") or "") in target_tokens
            ]

        items: list[dict[str, str]] = []
        for account in accounts:
            access_token = str(account.get("access_token") or "").strip()
            refresh_token = str(account.get("refresh_token") or "").strip()
            id_token = str(account.get("id_token") or "").strip()
            if not access_token or not refresh_token or not id_token:
                continue

            access_payload = self._decode_jwt_payload(access_token)
            id_payload = self._decode_jwt_payload(id_token)
            auth_claim = access_payload.get("https://api.openai.com/auth")
            auth_claim = auth_claim if isinstance(auth_claim, dict) else {}
            profile_claim = access_payload.get("https://api.openai.com/profile")
            profile_claim = profile_claim if isinstance(profile_claim, dict) else {}

            email = (
                str(account.get("email") or "").strip()
                or str(profile_claim.get("email") or "").strip()
                or str(id_payload.get("email") or "").strip()
            )
            account_id = (
                str(account.get("account_id") or "").strip()
                or str(auth_claim.get("chatgpt_account_id") or "").strip()
                or str(account.get("user_id") or "").strip()
            )
            item = {
                "type": str(account.get("export_type") or "codex"),
                "email": email,
                "account_id": account_id,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "expired": self._timestamp_to_iso(access_payload.get("exp")),
                "last_refresh": self._timestamp_to_iso(access_payload.get("iat")),
            }
            password = str(account.get("password") or "").strip()
            if password:
                item["password"] = password
            items.append(item)
        return items

    def get_stats(self) -> dict:
        with self._lock:
            items = list(self._accounts.values())
        total = len(items)
        active = sum(1 for a in items if a.get("status") == "正常")
        limited = sum(1 for a in items if a.get("status") == "限流")
        abnormal = sum(1 for a in items if a.get("status") == "异常")
        disabled = sum(1 for a in items if a.get("status") == "禁用")
        total_quota = sum(max(0, int(a.get("quota") or 0)) for a in items if a.get("status") == "正常")
        total_success = sum(int(a.get("success") or 0) for a in items)
        total_fail = sum(int(a.get("fail") or 0) for a in items)
        by_type = {}
        for a in items:
            t = a.get("type", "unknown")
            by_type[t] = by_type.get(t, 0) + 1
        return {
            "total": total,
            "cumulative_total": self._cumulative_total,
            "active": active,
            "limited": limited,
            "abnormal": abnormal,
            "disabled": disabled,
            "total_quota": total_quota,
            "total_success": total_success,
            "total_fail": total_fail,
            "by_type": by_type,
        }

    def account_health(self) -> dict:
        stats = self.get_stats()
        return {
            "healthy": stats["active"] > 0,
            "status": "ok" if stats["active"] > 0 else "degraded",
            **stats,
        }


account_service = AccountService(config.get_storage_backend())
