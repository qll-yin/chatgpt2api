"""账号级冷却 + 无图文本分类测试。"""

from __future__ import annotations

import os
import tempfile
import unittest

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-auth")

from pathlib import Path
from unittest import mock

from services.account_service import AccountService
from services.config import config
from services.image_error_classify import (
    classify_assistant_no_image_text,
    parse_recovery_seconds,
)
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
