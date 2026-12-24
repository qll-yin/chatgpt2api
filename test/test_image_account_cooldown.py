"""账号级冷却 + 无图文本分类测试。"""

from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-auth")

from pathlib import Path
from unittest import mock

from services.account_service import AccountService, ImagePoolBusyError
from services.config import config
from services.image_error_classify import (
    classify_assistant_no_image_text,
    classify_upload_limit_error,
    parse_recovery_seconds,
)
from services.openai_backend_api import ImagePollTimeoutError
from utils.helper import UpstreamHTTPError
from services.protocol.conversation import (
    ConversationRequest,
    ImageGenerationError,
    ImageOutput,
    _generate_single_image,
    stream_image_outputs,
)
from services.storage.json_storage import JSONStorageBackend


class ImageNoImageTextClassifierTests(unittest.TestCase):
    def test_quota_texts(self):
        for text in (
            "已达到图像生成上限，请稍后再试",
            "你的套餐额度不足，无法生成图片",
            "You've reached your image generation limit",
            "image generation limit reached, more images will be available after 2 hours",
        ):
            decision = classify_assistant_no_image_text(text)
            self.assertEqual(decision.kind, "quota", text)

    def test_quota_text_parses_recovery_time(self):
        decision = classify_assistant_no_image_text("生图额度已用完，请等待2小时30分钟后恢复")
        self.assertEqual(decision.kind, "quota")
        self.assertEqual(decision.cooldown_secs, 9000.0)
        self.assertEqual(parse_recovery_seconds("in 15 minutes"), 900.0)

    def test_rate_limit_texts(self):
        for text in (
            "生成过于频繁，触发频率限制",
            "Too many requests, please slow down",
            "rate limit exceeded",
        ):
            decision = classify_assistant_no_image_text(text)
            self.assertEqual(decision.kind, "rate_limit", text)

    def test_content_policy_is_not_cooldown(self):
        for text in (
            "你的提示词违反内容政策，无法生成",
            "This request violates our content policy",
            "涉及版权内容，不能生成",
        ):
            decision = classify_assistant_no_image_text(text)
            self.assertEqual(decision.kind, "content_policy", text)
            self.assertEqual(decision.cooldown_secs, 0.0)

    def test_technical_and_unknown(self):
        decision = classify_assistant_no_image_text("遇到技术错误，请稍后重试")
        self.assertEqual(decision.kind, "technical")
        decision = classify_assistant_no_image_text("好的，我理解你的要求，图片正在准备中")
        self.assertEqual(decision.kind, "unknown")
        self.assertEqual(decision.cooldown_secs, 0.0)
        self.assertEqual(classify_assistant_no_image_text("").kind, "unknown")

    def test_quota_variants_without_image_keyword(self):
        for text in (
            "今日额度不足，无法生成",
            "当前账户配额不足，无法为您生成",
            "已达到今日生成上限，无法继续生成",
            "You've reached your image generation limit. Try again in 2 hours.",
        ):
            self.assertEqual(classify_assistant_no_image_text(text).kind, "quota", text)

    def test_prompt_validation_limit_is_not_quota(self):
        # 「超出……生成……上限」不能把提示词长度校验误判成账号额度不足
        decision = classify_assistant_no_image_text(
            "提示词长度超出了本次生成允许的长度上限，请缩短后重试。"
        )
        self.assertNotEqual(decision.kind, "quota")
        self.assertEqual(decision.cooldown_secs, 0.0)

    def test_rate_limit_variants_and_generic_limit_not_quota(self):
        for text in (
            "系统检测到您的账号生图过于频繁，请稍后再试",
            "您的账号已被限流，请稍后再试",
            "You've reached your limit for messages. Try again in 5 minutes.",
        ):
            decision = classify_assistant_no_image_text(text)
            self.assertEqual(decision.kind, "rate_limit", text)
        self.assertEqual(
            classify_assistant_no_image_text(
                "You've reached your limit for messages. Try again in 5 minutes."
            ).cooldown_secs,
            300.0,
        )

    def test_upload_limit_classification_is_separate_from_image_limit(self):
        upload = UpstreamHTTPError(
            "/backend-api/files",
            429,
            {
                "detail": {
                    "code": "throttled",
                    "error_code": "throttled",
                    "message": "你已达到文件上传上限。请34分钟 内重试。",
                    "reason": "upload_protection_limit_exceeded",
                }
            },
        )
        decision = classify_upload_limit_error(upload)
        self.assertTrue(decision.matched)
        self.assertEqual(decision.cooldown_secs, 34 * 60)

        structured = UpstreamHTTPError(
            "/backend-api/files/abc/uploaded",
            429,
            {"detail": {"resets_in_seconds": 120}},
        )
        self.assertEqual(classify_upload_limit_error(structured).cooldown_secs, 120.0)

        # 对话/生图限流不属于上传冷却
        conversation = UpstreamHTTPError(
            "/backend-api/conversation",
            429,
            {"detail": "rate_limit_exceeded"},
        )
        self.assertFalse(classify_upload_limit_error(conversation).matched)
        # 文件下载限流不是上传（即使 body 里带 upload 字样）
        download = UpstreamHTTPError("/backend-api/files/download/file-1", 429, "throttled")
        self.assertFalse(classify_upload_limit_error(download).matched)
        download_with_keyword = UpstreamHTTPError(
            "/backend-api/files/download/file-1", 429, "file upload limit exceeded"
        )
        self.assertFalse(classify_upload_limit_error(download_with_keyword).matched)
        # blob PUT 的 context 叫 image_upload（下划线），也要识别为上传限流
        for context_name in ("image upload", "image_upload"):
            blob = UpstreamHTTPError(context_name, 429, "throttled", retry_after=15)
            self.assertTrue(classify_upload_limit_error(blob).matched, context_name)
        # 非 429 不算
        self.assertFalse(
            classify_upload_limit_error(
                UpstreamHTTPError("/backend-api/files", 400, "bad request")
            ).matched
        )


class AccountCooldownTests(unittest.TestCase):
    def _service(self, accounts=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = AccountService(JSONStorageBackend(Path(tmp.name) / "accounts.json"))
        service.add_account_items(accounts or [
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        return service

    def test_quota_cooldown_ladder_and_concurrent_does_not_bump(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="quota text", attempt_started=999.0
            )
            self.assertEqual(service._image_cooldown_streak["token-1"], 1)
            self.assertEqual(service._image_cooldown_until["token-1"], 1000.0 + 15 * 60)

            # 同批并发请求：attempt_started 早于冷却截止时间，不应再升档
            service.mark_image_result(
                "token-1", False, kind="quota", reason="quota text", attempt_started=990.0
            )
            self.assertEqual(service._image_cooldown_streak["token-1"], 1)
            self.assertLessEqual(service._image_cooldown_until["token-1"], 1000.0 + 15 * 60)

        # 冷却到期后再次失败：streak → 2，冷却 30 分钟
        with mock.patch("services.account_service.time.monotonic", return_value=2000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="quota text", attempt_started=1901.0
            )
            self.assertEqual(service._image_cooldown_streak["token-1"], 2)
            self.assertEqual(service._image_cooldown_until["token-1"], 2000.0 + 30 * 60)

    def test_cooldown_streak_is_isolated_per_error_kind(self):
        """配额冷却之后遇到限流，应从限流第一档（3 分钟）开始，不继承配额阶梯。"""
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="quota", attempt_started=999.0
            )
        self.assertEqual(service._image_cooldown_streak["token-1"], 1)
        expired_at = 1000.0 + 15 * 60
        with mock.patch("services.account_service.time.monotonic", return_value=expired_at + 1):
            service.mark_image_result(
                "token-1", False, kind="rate_limit", reason="rate", attempt_started=expired_at
            )
        self.assertEqual(service._image_cooldown_streak["token-1"], 1)
        self.assertEqual(
            service._image_cooldown_until["token-1"], expired_at + 1 + 3 * 60
        )

    def test_explicit_recovery_seconds_override_ladder(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", cooldown_secs=9000.0,
                reason="2小时30分钟后恢复", attempt_started=999.0,
            )
            self.assertEqual(service._image_cooldown_until["token-1"], 1000.0 + 9000.0)

    def test_cooldown_expiry_returns_to_normal_concurrency_and_success_clears(self):
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="quota", attempt_started=999.0
            )
        # 冷却到期：账号按正常容量重新调度（不再限制单并发探活）
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0, "image_account_concurrency": 3}), \
                mock.patch("services.account_service.time.monotonic", return_value=1000.0 + 15 * 60 + 1):
            acquired = [service.get_available_access_token(plan_type="plus") for _ in range(3)]
            self.assertEqual(set(acquired), {"token-1"})
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus")
            self.assertIn("temporarily busy", str(ctx.exception).lower())
            # 成功结算 → 清冷却/阶梯
            service.mark_image_result(acquired[0], True, attempt_started=1000.0 + 15 * 60 + 1)
            self.assertNotIn("token-1", service._image_cooldown_until)
            self.assertNotIn("token-1", service._image_cooldown_streak)
            self.assertNotIn("token-1", service._image_cooldown_meta)
            for token in acquired[1:]:
                service.release_image_slot(token)
            fourth = service.get_available_access_token(plan_type="plus")
            self.assertEqual(fourth, "token-1")
            service.release_image_slot(fourth)

    def test_clear_image_cooldown_releases_account_immediately(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="生图额度不足", attempt_started=999.0
            )
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0, "image_account_concurrency": 3}), \
                mock.patch("services.account_service.time.monotonic", return_value=1060.0):
            # 冷却中选不到（有候选但不可用 → busy）
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus")
            self.assertIn("temporarily busy", str(ctx.exception).lower())
            result = service.clear_image_cooldown(["token-1"])
            self.assertEqual(result["cleared"], 1)
            item = service.list_accounts()[0]
            self.assertEqual(item["image_cooldown_remaining_secs"], 0)
            token = service.get_available_access_token(plan_type="plus")
            self.assertEqual(token, "token-1")
            service.release_image_slot(token)
        # 重复解除返回 0
        self.assertEqual(service.clear_image_cooldown(["token-1"])["cleared"], 0)

    def test_delete_and_add_return_items_keep_cooldown_fields(self):
        """删除/导入接口返回的 items 必须带内存态冷却字段（否则前端筛选会瞬间变空）。"""
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
            {"access_token": "token-2", "type": "Plus", "status": "正常", "quota": 5},
        ])
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-2", False, kind="quota", reason="生图额度不足", attempt_started=999.0
            )
        with mock.patch("services.account_service.time.monotonic", return_value=1060.0):
            deleted = service.delete_accounts(["token-1"])
            remaining = next(
                item for item in deleted["items"] if item["access_token"] == "token-2"
            )
            self.assertEqual(remaining["image_cooldown_remaining_secs"], 840)
            self.assertEqual(remaining["image_cooldown_kind"], "quota")

            added = service.add_accounts(["token-3"])
            still_cooling = next(
                item for item in added["items"] if item["access_token"] == "token-2"
            )
            self.assertEqual(still_cooling["image_cooldown_remaining_secs"], 840)
            self.assertEqual(still_cooling["image_cooldown_reason"], "生图额度不足")

    def test_no_available_quota_attaches_pool_diagnostics(self):
        """池里没有正常且 quota>0 的账号时，异常上要带池状态快照（便于日志定位）。"""
        service = self._service([
            {"access_token": "token-1", "type": "free", "status": "正常", "quota": 0},
        ])
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0}):
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus")
        diag = getattr(ctx.exception, "pool_diagnostics", None)
        self.assertIsInstance(diag, dict)
        self.assertEqual(diag["normal_zero_quota"], 1)
        self.assertEqual(diag["normal_quota_positive"], 0)
        self.assertEqual(diag["matching_filter_accounts"], 0)
        self.assertEqual(diag["plan_type"], "plus")

    def test_no_available_quota_diagnostics_shows_filter_mismatch(self):
        """有额度账号但 plan/source 过滤后为 0 时，快照要能看出来。"""
        service = self._service([
            {"access_token": "token-1", "type": "free", "status": "正常", "quota": 5,
             "source_type": "register"},
        ])
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0}):
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(
                    plan_types=("plus", "team", "pro"), source_type="codex"
                )
        diag = getattr(ctx.exception, "pool_diagnostics", None)
        self.assertEqual(diag["normal_quota_positive"], 1)
        self.assertEqual(diag["matching_filter_accounts"], 0)
        self.assertEqual(diag["source_type"], "codex")
        self.assertEqual(diag["plan_types"], ["plus", "pro", "team"])

    def test_empty_pool_still_returns_no_available_quota(self):
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 0},
        ])
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0}):
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus")
        self.assertIn("no available", str(ctx.exception).lower())
        self.assertNotIn("temporarily busy", str(ctx.exception).lower())

    def test_timeout_streak_only_cools_after_three(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            for expected_before, expected_after in ((0, 0), (0, 0), (0, 5 * 60)):
                applied = service.record_image_timeout("token-1", attempt_started=999.0)
                self.assertEqual(applied, expected_after)
            self.assertEqual(service._image_cooldown_until["token-1"], 1000.0 + 5 * 60)
            self.assertEqual(service._image_timeout_streak["token-1"], 0)

    def test_rate_limit_ladder_starts_at_three_minutes(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="rate_limit", reason="rate", attempt_started=999.0
            )
            self.assertEqual(service._image_cooldown_until["token-1"], 1000.0 + 3 * 60)

    def test_busy_error_attaches_pool_diagnostics(self):
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="生图额度不足", attempt_started=999.0
            )
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0, "image_account_concurrency": 3}), \
                mock.patch("services.account_service.time.monotonic", return_value=1060.0):
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus")
        self.assertIn("temporarily busy", str(ctx.exception).lower())
        diag = getattr(ctx.exception, "pool_diagnostics", None)
        self.assertIsInstance(diag, dict)
        self.assertEqual(diag["normal_quota_positive"], 1)
        self.assertEqual(diag["cooling_accounts"], 1)
        self.assertEqual(diag["plan_type"], "plus")

    def test_has_free_image_slot_reports_cooldown(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            self.assertTrue(service.has_free_image_slot(plan_type="plus"))
            service.mark_image_result(
                "token-1", False, kind="quota", reason="quota", attempt_started=999.0
            )
            self.assertFalse(service.has_free_image_slot(plan_type="plus"))
            self.assertFalse(service.has_free_image_slot(plan_type="free"))

    def test_auto_remove_on_quota_exhausted_releases_proxy_bind(self):
        proxy = "http://user:pass@1.2.3.4:8000"
        service = self._service([
            {
                "access_token": "token-1", "type": "Plus", "status": "正常",
                "quota": 1, "proxy": proxy,
            },
        ])
        with mock.patch.dict(config.data, {"auto_remove_rate_limited_accounts": True}), \
                mock.patch("services.account_service._release_bind_proxies") as release:
            result = service.mark_image_result("token-1", True)
        self.assertIsNone(result)
        self.assertEqual(service.list_accounts(), [])
        release.assert_called_once_with([proxy])
        self.assertNotIn("token-1", service._image_inflight)

    def test_update_account_auto_remove_releases_proxy_bind(self):
        proxy = "http://user:pass@1.2.3.4:8000"
        service = self._service([
            {
                "access_token": "token-1", "type": "Plus", "status": "正常",
                "quota": 5, "proxy": proxy,
            },
        ])
        with mock.patch.dict(config.data, {"auto_remove_rate_limited_accounts": True}), \
                mock.patch("services.account_service._release_bind_proxies") as release:
            result = service.update_account("token-1", {"status": "限流"})
        self.assertIsNone(result)
        self.assertEqual(service.list_accounts(), [])
        release.assert_called_once_with([proxy])

    def test_upload_cooldown_ladder_and_need_upload_scheduling(self):
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        with mock.patch("services.account_service.time.time", return_value=1000.0):
            applied = service.record_upload_cooldown("token-1", reason="上传限流", attempt_started=999.0)
        self.assertEqual(applied, 5 * 60)
        account = service._accounts["token-1"]
        self.assertEqual(account["upload_cooldown_until"], 1000 + 5 * 60)
        self.assertEqual(account["upload_cooldown_streak"], 1)
        # 需要上传参考图的请求跳过上传冷却中的号；纯文生图仍可用
        with mock.patch.dict(config.data, {"image_quota_wait_secs": 0, "image_account_concurrency": 3}), \
                mock.patch("services.account_service.time.time", return_value=1060.0):
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus", need_upload=True)
            self.assertIn("temporarily busy", str(ctx.exception).lower())
            diag = getattr(ctx.exception, "pool_diagnostics", None)
            self.assertEqual(diag["upload_cooling_accounts"], 1)
            self.assertTrue(diag["need_upload"])
            token = service.get_available_access_token(plan_type="plus")
            self.assertEqual(token, "token-1")
            service.release_image_slot(token)
            items = service.list_accounts()
            self.assertEqual(items[0]["upload_cooldown_remaining_secs"], 240)
            self.assertEqual(items[0]["upload_cooldown_reason"], "上传限流")
        # 冷却到期后再次上传失败：升到第二档（15 分钟）
        with mock.patch("services.account_service.time.time", return_value=1301.0):
            applied = service.record_upload_cooldown("token-1", attempt_started=1301.0)
        self.assertEqual(applied, 15 * 60)
        self.assertEqual(service._accounts["token-1"]["upload_cooldown_streak"], 2)

    def test_upload_cooldown_success_clears_and_manual_clear_works(self):
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        with mock.patch("services.account_service.time.time", return_value=1000.0):
            service.record_upload_cooldown("token-1", attempt_started=999.0)
        # 文生图成功（未上传）不清上传冷却
        with mock.patch("services.account_service.time.time", return_value=1060.0):
            service.mark_image_result("token-1", True, used_upload=False)
        self.assertEqual(service._accounts["token-1"]["upload_cooldown_until"], 1000 + 5 * 60)
        # 到期后上传成功清掉
        with mock.patch("services.account_service.time.time", return_value=1000 + 5 * 60 + 1):
            service.mark_image_result("token-1", True, used_upload=True)
        self.assertEqual(service._accounts["token-1"]["upload_cooldown_until"], 0)
        self.assertEqual(service._accounts["token-1"]["upload_cooldown_streak"], 0)
        # 手动解除冷却也清上传冷却
        with mock.patch("services.account_service.time.time", return_value=2000.0):
            service.record_upload_cooldown("token-1", attempt_started=1999.0)
        cleared = service.clear_image_cooldown(["token-1"])
        self.assertEqual(cleared["cleared"], 1)
        self.assertEqual(service._accounts["token-1"]["upload_cooldown_until"], 0)
        self.assertEqual(service.list_accounts()[0]["upload_cooldown_remaining_secs"], 0)

    def test_daily_image_limit_skips_account_after_successes(self):
        service = self._service([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        with mock.patch.dict(config.data, {
            "image_account_daily_limit": 2,
            "image_quota_wait_secs": 0,
            "image_account_concurrency": 3,
        }):
            service.mark_image_result("token-1", True)
            service.mark_image_result("token-1", True)
            item = service.list_accounts()[0]
            self.assertEqual(item["daily_image_count"], 2)
            self.assertEqual(item["daily_image_limit"], 2)
            self.assertTrue(item["daily_image_limited"])
            with self.assertRaises(RuntimeError) as ctx:
                service.get_available_access_token(plan_type="plus")
            self.assertIn("temporarily busy", str(ctx.exception).lower())
            diag = getattr(ctx.exception, "pool_diagnostics", None)
            self.assertEqual(diag["daily_limited_accounts"], 1)
            self.assertEqual(diag["daily_limit"], 2)
        # 关掉上限后恢复可选
        with mock.patch.dict(config.data, {"image_account_daily_limit": 0, "image_quota_wait_secs": 0}):
            token = service.get_available_access_token(plan_type="plus")
            self.assertEqual(token, "token-1")
            service.release_image_slot(token)

    def test_daily_image_limit_resets_on_new_day(self):
        service = self._service([
            {
                "access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5,
                "daily_image_date": "2000-01-01", "daily_image_count": 99,
            },
        ])
        with mock.patch.dict(config.data, {"image_account_daily_limit": 1, "image_quota_wait_secs": 0}):
            item = service.list_accounts()[0]
            self.assertEqual(item["daily_image_count"], 0)
            self.assertFalse(item["daily_image_limited"])
            token = service.get_available_access_token(plan_type="plus")
            service.release_image_slot(token)
            service.mark_image_result("token-1", True)
            self.assertEqual(service.list_accounts()[0]["daily_image_count"], 1)
            self.assertTrue(service.list_accounts()[0]["daily_image_limited"])


class AssistantTextIntegrationTests(unittest.TestCase):
    def test_stream_short_circuits_on_quota_text_without_polling(self):
        backend = mock.Mock()
        event = {
            "type": "conversation.done",
            "conversation_id": "conv-quota",
            "file_ids": [],
            "sediment_ids": [],
            "text": "已达到图像生成上限，请稍后再试",
            "tool_invoked": True,
            "turn_use_case": "image gen",
            "blocked": False,
        }
        with mock.patch(
            "services.protocol.conversation.conversation_events", return_value=iter([event])
        ):
            outputs = list(stream_image_outputs(
                backend, ConversationRequest(prompt="draw", model="gpt-image-2", n=1)
            ))
        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0].kind, "message")
        self.assertEqual(getattr(backend, "image_stream_decision")["kind"], "quota")
        backend.resolve_conversation_image_urls.assert_not_called()

    def test_quota_text_cools_account_and_retries_other_account(self):
        backend = mock.Mock()
        token = "token-1"
        seen = []

        def fake_stream(b, _request, _index=1, _total=1):
            seen.append(getattr(b, "access_token", ""))
            if len(seen) == 1:
                b.image_stream_decision = {
                    "kind": "quota", "cooldown_secs": 0.0, "reason": "生图额度不足",
                }
                yield ImageOutput(
                    kind="message", model="gpt-image-2", index=1, total=1,
                    text="已达到图像生成上限", conversation_id="conv-1",
                )
            else:
                yield ImageOutput(
                    kind="result", model="gpt-image-2", index=1, total=1,
                    data=[{"b64_json": "ok"}], conversation_id="conv-2",
                )

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                side_effect=["token-1", "token-2"],
            ),
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                side_effect=lambda t: {"email": f"{t}@x.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result") as mark,
            mock.patch("services.protocol.conversation._schedule_quota_calibration") as calibrate,
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            outputs = _generate_single_image(
                ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
            )

        self.assertEqual(len(outputs), 1)
        self.assertEqual(outputs[0].kind, "result")
        # 第一个号失败并带 kind=quota 记冷却；第二个号成功
        first_call, second_call = mark.call_args_list
        self.assertEqual(first_call.args[0], "token-1")
        self.assertEqual(first_call.kwargs.get("kind"), "quota")
        self.assertEqual(second_call.args[0], "token-2")
        self.assertTrue(second_call.args[1])
        calibrate.assert_called_once_with("token-1")

    def test_quota_text_retries_exhausted_returns_503_busy_with_diagnostics(self):
        """连续多个账号返回额度不足文本时，返回 503 busy 而不是 429 no available quota。"""
        backend = mock.Mock()

        def fake_stream(b, _request, _index=1, _total=1):
            b.image_stream_decision = {
                "kind": "quota", "cooldown_secs": 0.0, "reason": "生图额度不足",
            }
            yield ImageOutput(
                kind="message", model="gpt-image-2", index=1, total=1,
                text="已达到图像生成上限", conversation_id=f"conv-{id(b)}",
            )

        pool_diag = {
            "total_accounts": 42, "status_counts": {"正常": 42},
            "normal_quota_positive": 40, "normal_zero_quota": 2,
            "cooling_accounts": 2, "matching_filter_accounts": 40,
            "plan_type": "", "source_type": "", "plan_types": [],
        }
        tokens = [f"token-{i}" for i in range(1, 7)]
        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                side_effect=tokens,
            ) as pick,
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                side_effect=lambda t: {"email": f"{t}@x.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result"),
            mock.patch("services.protocol.conversation._schedule_quota_calibration"),
            mock.patch(
                "services.protocol.conversation.account_service.image_pool_diagnostics",
                return_value=pool_diag,
            ),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            with self.assertRaises(ImageGenerationError) as ctx:
                _generate_single_image(
                    ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
                )

        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.code, "image_pool_busy")
        self.assertIn("temporarily busy", str(ctx.exception))
        self.assertEqual(pick.call_count, 6)  # 最多尝试 MAX_LIMIT_RETRIES(5) + 最后一次
        self.assertEqual(getattr(ctx.exception, "pool_diagnostics", None), pool_diag)

    def test_quota_text_with_progress_deltas_still_retries_other_account(self):
        """额度文本先以 progress 增量流出、再归类为无图文本时，仍应换号重试。

        失败尝试的 outputs 只在局部列表里，重试会被丢弃，不会把额度文本发给客户端。
        """
        backend = mock.Mock()
        calls: list[int] = []

        def fake_stream(b, _request, _index=1, _total=1):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                yield ImageOutput(
                    kind="progress", model="gpt-image-2", index=1, total=1,
                    text="已达到图像生成", upstream_event_type="conversation.delta",
                )
                b.image_stream_decision = {
                    "kind": "quota", "cooldown_secs": 0.0, "reason": "生图额度不足",
                }
                yield ImageOutput(
                    kind="message", model="gpt-image-2", index=1, total=1,
                    text="已达到图像生成上限", conversation_id="conv-1",
                )
            else:
                b.image_stream_decision = None
                yield ImageOutput(
                    kind="result", model="gpt-image-2", index=1, total=1,
                    data=[{"b64_json": "ok"}], conversation_id="conv-2",
                )

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                side_effect=["token-1", "token-2"],
            ) as pick,
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                side_effect=lambda t: {"email": f"{t}@x.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result"),
            mock.patch("services.protocol.conversation._schedule_quota_calibration"),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            outputs = _generate_single_image(
                ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
            )

        self.assertEqual(pick.call_count, 2)
        self.assertEqual(calls, [1, 2])
        # 失败尝试的 progress 文本被丢弃，最终输出只有成功那个号的结果
        self.assertEqual([o.kind for o in outputs], ["result"])
        self.assertEqual(outputs[0].data, [{"b64_json": "ok"}])

    def test_all_accounts_cooled_after_quota_retry_returns_busy_without_waiting(self):
        """两个号都因额度文本冷却后，下一次取号直接 503 busy，不白等 image_quota_wait_secs。"""
        backend = mock.Mock()

        def fake_stream(b, _request, _index=1, _total=1):
            b.image_stream_decision = {
                "kind": "quota", "cooldown_secs": 0.0, "reason": "生图额度不足",
            }
            yield ImageOutput(
                kind="message", model="gpt-image-2", index=1, total=1,
                text="已达到图像生成上限", conversation_id="conv-quota",
            )

        busy_exc = ImagePoolBusyError("plus image quota is temporarily busy, please retry later")
        busy_exc.pool_diagnostics = {"cooling_accounts": 2, "normal_quota_positive": 2}
        pick = mock.Mock(side_effect=["token-1", busy_exc])
        fake_account_service = mock.Mock()
        fake_account_service.get_available_access_token = pick
        fake_account_service.has_free_image_slot.return_value = False
        fake_account_service.get_account.return_value = {"email": "a@x.com"}
        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch("services.protocol.conversation.account_service", fake_account_service),
            mock.patch("services.protocol.conversation._schedule_quota_calibration"),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            with self.assertRaises(ImageGenerationError) as ctx:
                _generate_single_image(
                    ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
                )

        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.code, "image_pool_busy")
        self.assertEqual(pick.call_count, 2)
        fake_account_service.has_free_image_slot.assert_called_once()
        self.assertEqual(
            getattr(ctx.exception, "pool_diagnostics", None),
            {"cooling_accounts": 2, "normal_quota_positive": 2},
        )

    def test_poll_timeout_retries_other_account_after_progress_output(self):
        """SSE 先流出 progress 再轮询超时，仍应换号重试（失败尝试的输出不会发给客户端）。"""
        backend = mock.Mock()
        calls = []

        def fake_stream(b, _request, _index=1, _total=1):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                yield ImageOutput(
                    kind="progress", model="gpt-image-2", index=1, total=1,
                    text="正在生成", upstream_event_type="conversation.delta",
                )
                raise ImagePollTimeoutError("timed out")
            yield ImageOutput(
                kind="result", model="gpt-image-2", index=1, total=1,
                data=[{"b64_json": "ok"}], conversation_id="conv-2",
            )

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                side_effect=["token-1", "token-2"],
            ) as pick,
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                side_effect=lambda t: {"email": f"{t}@x.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result"),
            mock.patch("services.protocol.conversation.account_service.record_image_timeout"),
            mock.patch("services.protocol.conversation._schedule_quota_calibration"),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            outputs = _generate_single_image(
                ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
            )

        self.assertEqual(pick.call_count, 2)
        self.assertEqual([o.kind for o in outputs], ["result"])

    def test_upload_429_cools_upload_track_and_retries_other_account(self):
        """带参考图上传 429：记上传冷却并换号重试，不把账号按生图限流整体冷却。"""
        backend = mock.Mock()
        calls: list[int] = []

        def fake_stream(_b, _request, _index=1, _total=1):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                raise UpstreamHTTPError(
                    "/backend-api/files",
                    429,
                    {
                        "detail": {
                            "code": "throttled",
                            "reason": "upload_protection_limit_exceeded",
                            "message": "你已达到文件上传上限。请34分钟 内重试。",
                        }
                    },
                )
            return iter([ImageOutput(
                kind="result", model="gpt-image-2", index=1, total=1,
                data=[{"b64_json": "ok"}], conversation_id="conv-2",
            )])

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                side_effect=["token-1", "token-2"],
            ) as pick,
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                side_effect=lambda t: {"email": f"{t}@x.com"},
            ),
            mock.patch(
                "services.protocol.conversation.account_service.mark_image_result"
            ) as mark,
            mock.patch(
                "services.protocol.conversation.account_service.record_upload_cooldown",
                return_value=34 * 60,
            ) as record_upload,
            mock.patch(
                "services.protocol.conversation.account_service.has_free_image_slot",
                return_value=True,
            ) as has_free,
            mock.patch(
                "services.protocol.conversation.account_service.image_pool_diagnostics",
                return_value={"upload_cooling_accounts": 1},
            ),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            outputs = _generate_single_image(
                ConversationRequest(
                    prompt="edit", model="gpt-image-2", n=1, images=["base64-image"]
                ),
                1, 1,
            )

        self.assertEqual(pick.call_count, 2)
        self.assertTrue(pick.call_args.kwargs.get("need_upload"))
        self.assertEqual(outputs[0].kind, "result")
        record_upload.assert_called_once()
        self.assertEqual(record_upload.call_args.args[0], "token-1")
        self.assertEqual(record_upload.call_args.kwargs.get("cooldown_secs"), 34 * 60)
        has_free.assert_called_once()
        self.assertTrue(has_free.call_args.kwargs.get("need_upload"))
        first_call, second_call = mark.call_args_list
        self.assertEqual(first_call.args[0], "token-1")
        self.assertFalse(first_call.args[1])
        self.assertIsNone(first_call.kwargs.get("kind"))
        # 上传 429 不算生成失败，避免 fail_guard 把仍可文生图的号标记异常
        self.assertFalse(first_call.kwargs.get("count_fail", True))
        self.assertEqual(second_call.args[0], "token-2")
        self.assertTrue(second_call.args[1])
        self.assertTrue(second_call.kwargs.get("used_upload"))

    def test_codex_model_with_reference_image_does_not_use_upload_cooldown(self):
        """codex 把参考图内联成 data URL 发送、不经过文件上传，不应按上传冷却选号/清冷。"""
        backend = mock.Mock()
        token_output = ImageOutput(
            kind="result", model="codex-gpt-image-2", index=1, total=1,
            data=[{"b64_json": "ok"}], conversation_id="conv-codex",
        )

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                return_value="token-1",
            ) as pick,
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                return_value={"email": "a@x.com"},
            ),
            mock.patch(
                "services.protocol.conversation.account_service.mark_image_result"
            ) as mark,
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch(
                "services.protocol.conversation.stream_codex_image_outputs",
                return_value=iter([token_output]),
            ),
        ):
            outputs = _generate_single_image(
                ConversationRequest(
                    prompt="edit", model="codex-gpt-image-2", n=1, images=["base64-image"]
                ),
                1, 1,
            )

        self.assertFalse(pick.call_args.kwargs.get("need_upload"))
        self.assertTrue(mark.call_args.args[1])
        self.assertFalse(mark.call_args.kwargs.get("used_upload", False))
        self.assertEqual(outputs[0].kind, "result")

    def test_upload_429_without_free_slot_returns_503_busy_with_diagnostics(self):
        backend = mock.Mock()

        def fake_stream(_b, _request, _index=1, _total=1):
            raise UpstreamHTTPError(
                "/backend-api/files",
                429,
                {"detail": {"reason": "upload_protection_limit_exceeded"}},
            )
            yield  # pragma: no cover

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                side_effect=["token-1"],
            ),
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                return_value={"email": "a@x.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result"),
            mock.patch(
                "services.protocol.conversation.account_service.record_upload_cooldown",
                return_value=5 * 60,
            ),
            mock.patch(
                "services.protocol.conversation.account_service.has_free_image_slot",
                return_value=False,
            ),
            mock.patch(
                "services.protocol.conversation.account_service.image_pool_diagnostics",
                return_value={"upload_cooling_accounts": 1, "need_upload": True},
            ),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            with self.assertRaises(ImageGenerationError) as ctx:
                _generate_single_image(
                    ConversationRequest(
                        prompt="edit", model="gpt-image-2", n=1, images=["base64-image"]
                    ),
                    1, 1,
                )

        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(ctx.exception.code, "image_pool_busy")
        self.assertEqual(
            getattr(ctx.exception, "pool_diagnostics", None),
            {"upload_cooling_accounts": 1, "need_upload": True},
        )

    def test_content_policy_text_does_not_cool_or_count_fail(self):
        backend = mock.Mock()

        def fake_stream(b, _request, _index=1, _total=1):
            b.image_stream_decision = {
                "kind": "content_policy", "cooldown_secs": 0.0, "reason": "内容政策拒绝",
            }
            yield ImageOutput(
                kind="message", model="gpt-image-2", index=1, total=1,
                text="你的提示词违反内容政策", conversation_id="conv-policy",
            )

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 30}),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                return_value="token-1",
            ) as pick,
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                return_value={"email": "a@x.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result") as mark,
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            with self.assertRaises(ImageGenerationError) as ctx:
                _generate_single_image(
                    ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
                )

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "content_policy_violation")
        self.assertEqual(pick.call_count, 1)
        mark.assert_called_once()
        self.assertFalse(mark.call_args.kwargs.get("count_fail", True))
        self.assertIsNone(mark.call_args.kwargs.get("kind"))


class AccountCooldownVisibilityTests(unittest.TestCase):
    """号池管理需要展示「冷却中（等待释放）」账号及剩余时间。"""

    def _service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        service = AccountService(JSONStorageBackend(Path(tmp.name) / "accounts.json"))
        service.add_account_items([
            {"access_token": "token-1", "type": "Plus", "status": "正常", "quota": 5},
        ])
        return service

    def test_list_accounts_exposes_cooldown_wait_fields(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="生图额度不足", attempt_started=999.0
            )
        with mock.patch("services.account_service.time.monotonic", return_value=1060.0):
            item = service.list_accounts()[0]
        # 15 分钟冷却、已过 60 秒 → 还剩 840 秒
        self.assertEqual(item["image_cooldown_remaining_secs"], 840)
        self.assertEqual(item["image_cooldown_kind"], "quota")
        self.assertEqual(item["image_cooldown_reason"], "生图额度不足")
        self.assertEqual(item["image_cooldown_streak"], 1)
        self.assertTrue(item["image_cooldown_until_at"])

    def test_list_accounts_clears_fields_after_cooldown_expires(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="rate_limit", reason="频率限制", attempt_started=999.0
            )
        # rate_limit 第一档 3 分钟（180 秒），到期后再查应不再显示为冷却中
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0 + 181):
            item = service.list_accounts()[0]
        self.assertEqual(item["image_cooldown_remaining_secs"], 0)
        self.assertIsNone(item["image_cooldown_until_at"])
        self.assertEqual(item["image_cooldown_kind"], "")
        self.assertEqual(item["image_cooldown_reason"], "")
        self.assertEqual(item["image_cooldown_streak"], 0)

    def test_timeout_protection_cooldown_is_visible(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, cooldown_secs=30, attempt_started=999.0
            )
        with mock.patch("services.account_service.time.monotonic", return_value=1005.0):
            item = service.list_accounts()[0]
        self.assertEqual(item["image_cooldown_remaining_secs"], 25)
        self.assertEqual(item["image_cooldown_kind"], "timeout")
        self.assertEqual(item["image_cooldown_reason"], "生图请求失败保护")

    def test_probe_success_clears_visible_cooldown(self):
        service = self._service()
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0):
            service.mark_image_result(
                "token-1", False, kind="quota", reason="生图额度不足", attempt_started=999.0
            )
        with mock.patch("services.account_service.time.monotonic", return_value=1000.0 + 901):
            service.mark_image_result("token-1", True, attempt_started=1000.0 + 901)
            item = service.list_accounts()[0]
        self.assertEqual(item["image_cooldown_remaining_secs"], 0)
        self.assertEqual(item["image_cooldown_kind"], "")


if __name__ == "__main__":
    unittest.main()
