"""生图超时诊断日志测试。

覆盖：
- 轮询超时时 _poll_image_results 把轮询统计挂到异常（attempts / retry_counts / 结果 id 数）
- _generate_single_image 最终超时时汇总阶段耗时、SSE 结果、轮询原因，写 image_timeout_diagnostics 日志
- 异常链上的诊断能被调用日志详情读取（timeout_summary / timeout_diagnostics）
"""

from __future__ import annotations

import os
import time
import unittest
from unittest import mock

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-auth")

from services.config import config
from services.log_service import timeout_detail_extra
from services.openai_backend_api import (
    ImagePollTimeoutError,
    OpenAIBackendAPI,
)
from services.protocol.conversation import (
    ConversationRequest,
    _generate_single_image,
    summarize_timeout_diagnostics,
)


class _ConfigPatch:
    def __init__(self, **values):
        self.values = values
        self.original = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.original[key] = config.data.get(key, "")
            config.data[key] = value
        return self

    def __exit__(self, *_exc):
        for key, value in self.original.items():
            config.data[key] = value


class PollTimeoutDiagnosticsTests(unittest.TestCase):
    def test_poll_timeout_attaches_attempt_and_retry_stats(self):
        backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
        backend._query_backend_tasks = mock.Mock(return_value=[])
        backend._get_conversation = mock.Mock(return_value={"mapping": {}})
        backend._extract_image_tool_records = mock.Mock(return_value=[])
        backend._find_content_policy_error_in_conversation = mock.Mock(return_value="")

        with _ConfigPatch(image_poll_initial_wait_secs=0, image_poll_interval_secs=0.5):
            with self.assertRaises(ImagePollTimeoutError) as ctx:
                backend._poll_image_results("conv-diag", timeout_secs=0.05)

        diag = getattr(ctx.exception, "poll_diag", {})
        self.assertIsInstance(diag, dict)
        self.assertGreaterEqual(diag.get("attempts", 0), 1)
        self.assertEqual(diag.get("result_ids"), 0)
        self.assertEqual(diag.get("initial_result_ids"), 0)
        self.assertFalse(diag.get("initial_wait_exhausted_budget"))
        self.assertEqual(diag.get("last_task_error"), None)
        self.assertIn("retry_counts", diag)
        self.assertIsInstance(diag.get("elapsed_secs"), (int, float))

    def test_poll_timeout_records_task_error_and_throttle_counts(self):
        backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
        backend._query_backend_tasks = mock.Mock(return_value=[{"id": "task-1"}])
        backend.check_task_error = mock.Mock(return_value=(True, "内容政策限制", {"is_error": True}))
        backend._get_conversation = mock.Mock(return_value={"mapping": {}})
        backend._extract_image_tool_records = mock.Mock(return_value=[])
        backend._find_content_policy_error_in_conversation = mock.Mock(return_value="")

        with _ConfigPatch(image_poll_initial_wait_secs=0, image_poll_interval_secs=0.5):
            with self.assertRaises(ImagePollTimeoutError) as ctx:
                backend._poll_image_results("conv-task", timeout_secs=0.05)

        diag = getattr(ctx.exception, "poll_diag", {})
        self.assertEqual(diag.get("last_task_error"), "内容政策限制")


class TimeoutDiagnosticsSummaryTests(unittest.TestCase):
    def test_final_poll_timeout_emits_diagnostic_log_and_attaches_to_exception(self):
        poll_diag = {
            "attempts": 9,
            "elapsed_secs": 87.9,
            "timeout_secs": 87.9,
            "initial_wait_secs": 10.0,
            "interval_secs": 10.0,
            "had_initial_ids": False,
            "initial_result_ids": 0,
            "result_ids": 0,
            "file_ids": 0,
            "sediment_ids": 0,
            "initial_wait_exhausted_budget": False,
            "retry_counts": {"http_429": 4},
            "last_http_status": 429,
            "last_error": "",
            "last_task_error": None,
        }
        poll_exc = ImagePollTimeoutError(
            "ChatGPT 生图超时（已等待 87.899 秒）。当前超时阈值可在 config.json 中调大 image_poll_timeout_secs"
        )
        poll_exc.poll_diag = poll_diag
        poll_exc.conversation_id = "conv-final"

        backend = mock.Mock()
        backend.image_stage_timings = {
            "upload": 123.4,
            "bootstrap": 200.0,
            "sentinel": 800.0,
            "prepare": 300.0,
            "sse": 7100.0,
        }
        backend.image_stream_stats = {"hard_cap_secs": 95.0, "payloads": 23, "hard_timeout": False}
        backend.image_stream_result = {
            "conversation_id": "conv-final",
            "file_ids": 0,
            "sediment_ids": 0,
            "is_text_reply": False,
            "turn_use_case": "image gen",
            "should_poll_for_image": True,
        }

        logged: list[dict] = []

        def fake_warning(payload, *_args, **_kwargs):
            if isinstance(payload, dict):
                logged.append(payload)

        with (
            mock.patch.dict(config.data, {"image_poll_timeout_secs": 1}),
            mock.patch(
                "services.protocol.conversation.time.monotonic",
                side_effect=[100.0, 100.0, 100.0, 101.5],
            ),
            mock.patch(
                "services.protocol.conversation.account_service.get_available_access_token",
                return_value="token-1",
            ),
            mock.patch(
                "services.protocol.conversation.account_service.get_account",
                return_value={"email": "diag@example.com"},
            ),
            mock.patch("services.protocol.conversation.account_service.mark_image_result"),
            mock.patch("services.protocol.conversation.account_service.record_image_timeout"),
            mock.patch("services.protocol.conversation._schedule_quota_calibration", return_value=None),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=poll_exc),
            mock.patch("services.protocol.conversation.logger.warning", side_effect=fake_warning),
        ):
            with self.assertRaises(ImagePollTimeoutError) as ctx:
                _generate_single_image(
                    ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
                )

        exc = ctx.exception
        diag = exc.timeout_diagnostics
        self.assertEqual(diag["reason"], "poll_upstream_throttled")
        self.assertEqual(diag["account_email"], "diag@example.com")
        self.assertEqual(diag["conversation_id"], "conv-final")
        self.assertEqual(diag["budget_secs"], 1.0)
        self.assertEqual(diag["attempt_count"], 1)
        last = diag["last_attempt"]
        self.assertEqual(last["outcome"], "timeout_poll")
        self.assertEqual(last["poll"]["attempts"], 9)
        self.assertEqual(last["stage_timings_ms"]["sse"], 7100.0)
        self.assertEqual(last["stream_result"]["turn_use_case"], "image gen")
        self.assertIn("原因=poll_upstream_throttled", exc.timeout_summary)
        self.assertIn("账号=diag@example.com", exc.timeout_summary)
        self.assertIn("http_429×4", exc.timeout_summary)
        self.assertIn("conversation_id=conv-final", exc.timeout_summary)

        events = [item for item in logged if item.get("event") == "image_timeout_diagnostics"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reason"], "poll_upstream_throttled")
        self.assertEqual(events[0]["last_attempt"]["poll"]["attempts"], 9)

    def test_timeout_classification_throttle_and_task_error(self):
        from services.protocol.conversation import _classify_timeout_reason

        reason, _text = _classify_timeout_reason(
            {"outcome": "timeout_poll", "poll": {"retry_counts": {"http_429": 3}}}
        )
        self.assertEqual(reason, "poll_upstream_throttled")
        reason, _text = _classify_timeout_reason(
            {"outcome": "timeout_poll", "poll": {"last_task_error": "moderation"}}
        )
        self.assertEqual(reason, "poll_task_error")
        reason, _text = _classify_timeout_reason(
            {"outcome": "timeout_poll", "poll": {"attempts": 0, "initial_wait_exhausted_budget": True}}
        )
        self.assertEqual(reason, "poll_initial_wait_exhausted")
        reason, _text = _classify_timeout_reason({"outcome": "timeout_stream"})
        self.assertEqual(reason, "sse_hard_timeout")

    def test_summary_handles_empty_and_task_error(self):
        self.assertEqual(summarize_timeout_diagnostics({}), "")
        summary = summarize_timeout_diagnostics(
            {
                "reason": "poll_task_error",
                "reason_text": "轮询期间上游任务返回了错误",
                "budget_secs": 95,
                "elapsed_secs": 95.2,
                "last_attempt": {
                    "poll": {
                        "attempts": 5,
                        "elapsed_secs": 80.0,
                        "last_task_error": "内容政策限制",
                    }
                },
            }
        )
        self.assertIn("原因=poll_task_error", summary)
        self.assertIn("task_error=内容政策限制", summary)

    def test_timeout_detail_extra_walks_exception_chain(self):
        diag = {"reason": "poll_no_result", "budget_secs": 95, "elapsed_secs": 95.2}
        inner = ImagePollTimeoutError("timeout")
        inner.timeout_diagnostics = diag
        inner.timeout_summary = summarize_timeout_diagnostics(diag)
        outer = RuntimeError("wrapped")
        outer.__cause__ = inner

        extra = timeout_detail_extra(outer)
        self.assertEqual(extra["timeout_diagnostics"]["reason"], "poll_no_result")
        self.assertIn("原因=poll_no_result", extra["timeout_summary"])
        self.assertEqual(timeout_detail_extra(RuntimeError("plain")), {})


if __name__ == "__main__":
    unittest.main()
