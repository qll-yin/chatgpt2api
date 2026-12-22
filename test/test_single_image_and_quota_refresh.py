"""本轮优化回归测试：

- 额度刷新只调 conversation/init 单接口，失败原因能返回
- 选号不再每张图做远程校验
- n=1 提示词 / 硬截断 / image_generation_settings
- 生图 95 秒预算从 prepare 之后开始算
- 首页 bootstrap 全局缓存
- 注册入池逐号异步刷额度
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "test-auth")

from test.db_fixture import use_temp_database

use_temp_database("chatgpt2api-test-single-image-")

from services import register_batch
from services.account_service import AccountService
from services.config import config
from services.openai_backend_api import (
    OpenAIBackendAPI,
    reset_bootstrap_cache,
)
from services.protocol.conversation import (
    ConversationRequest,
    ImageOutput,
    _generate_single_image,
    _limit_image_urls_for_request,
    build_image_generation_settings,
    build_image_prompt,
    is_token_invalid_error,
)
from services.storage.json_storage import JSONStorageBackend
from services.storage import register_store as store

DEFAULT_SUFFIX = "【生图数量】只生成1张图"


class _ConfigPatch:
    def __init__(self, **values):
        self.values = values
        self.original = {}

    def __enter__(self):
        for key, value in self.values.items():
            self.original[key] = config.data.get(key, "")
            if value is None:
                config.data.pop(key, None)
            else:
                config.data[key] = value
        return self

    def __exit__(self, *exc):
        for key, value in self.original.items():
            if value is None:
                config.data.pop(key, None)
            else:
                config.data[key] = value


def _make_service(accounts: list[dict]) -> AccountService:
    tmp = tempfile.mkdtemp()
    service = AccountService(JSONStorageBackend(Path(tmp) / "accounts.json"))
    service.add_account_items(accounts)
    return service


class QuotaRefreshTests(unittest.TestCase):
    def test_get_quota_info_uses_only_conversation_init(self):
        backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
        backend.access_token = "token"
        backend.account = {"email": "a@x.com"}
        backend._get_conversation_init = mock.Mock(return_value={
            "limits_progress": [
                {"feature_name": "image_gen", "remaining": 7, "reset_after": "2026-12-23T00:00:00Z"},
            ],
            "default_model_slug": "gpt-5",
        })
        backend._get_me = mock.Mock(side_effect=AssertionError("不应调用 /me"))
        backend._get_default_account = mock.Mock(side_effect=AssertionError("不应调用 accounts/check"))

        result = backend.get_quota_info()

        self.assertEqual(result["quota"], 7)
        self.assertEqual(result["restore_at"], "2026-12-23T00:00:00Z")
        self.assertEqual(result["status"], "正常")
        backend._get_conversation_init.assert_called_once_with()

    def test_refresh_accounts_updates_quota_from_init_and_ignores_other_errors(self):
        service = _make_service([{"access_token": "t1", "email": "a@x.com", "status": "正常", "quota": 0}])
        with (
            mock.patch(
                "services.openai_backend_api.OpenAIBackendAPI.get_quota_info",
                return_value={"quota": 25, "restore_at": "2026-12-24T00:00:00Z", "status": "正常", "limits_progress": []},
            ),
            mock.patch(
                "services.openai_backend_api.OpenAIBackendAPI.get_user_info",
                side_effect=AssertionError("刷新不应走三接口的 get_user_info"),
            ),
        ):
            result = service.refresh_accounts(["t1"])

        self.assertEqual(result["refreshed"], 1)
        self.assertEqual(result["errors"], [])
        account = service.get_account("t1")
        self.assertEqual(account["quota"], 25)
        self.assertEqual(account["restore_at"], "2026-12-24T00:00:00Z")

    def test_refresh_failure_returns_reason(self):
        service = _make_service([{"access_token": "t1", "status": "正常", "quota": 3}])
        with mock.patch(
            "services.openai_backend_api.OpenAIBackendAPI.get_quota_info",
            side_effect=RuntimeError("conversation/init failed: HTTP 403"),
        ):
            result = service.refresh_accounts(["t1"])

        self.assertEqual(result["refreshed"], 0)
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("403", result["errors"][0]["error"])

    def test_image_selection_does_not_call_remote_validation(self):
        service = _make_service([{"access_token": "t1", "type": "Plus", "status": "正常", "quota": 5}])
        service.fetch_remote_info = mock.Mock(side_effect=AssertionError("选号不应远程校验"))
        with _ConfigPatch(image_account_concurrency=3, image_quota_wait_secs=0):
            token = service.get_available_access_token(plan_type="plus")
            self.assertEqual(token, "t1")
            service.release_image_slot(token)


class SingleImageLimitTests(unittest.TestCase):
    def test_prompt_suffix_only_for_n1(self):
        with _ConfigPatch(
            single_image_prompt_enabled=True,
            single_image_prompt_suffix=DEFAULT_SUFFIX,
            single_image_hard_limit=True,
        ):
            prompt_n1 = build_image_prompt("画一只猫", None, n=1)
            prompt_n2 = build_image_prompt("画一只猫", None, n=2)
        self.assertIn(DEFAULT_SUFFIX, prompt_n1)
        self.assertNotIn(DEFAULT_SUFFIX, prompt_n2)

    def test_prompt_suffix_can_be_disabled(self):
        with _ConfigPatch(
            single_image_prompt_enabled=False,
            single_image_prompt_suffix=DEFAULT_SUFFIX,
        ):
            prompt = build_image_prompt("画一只猫", None, n=1)
        self.assertNotIn(DEFAULT_SUFFIX, prompt)

    def test_image_generation_settings(self):
        settings = build_image_generation_settings("1024x1024")
        self.assertEqual(settings["image_count"], 1)
        self.assertEqual(settings["aspect_ratio"], "1:1")
        self.assertEqual(build_image_generation_settings("1792x1024")["aspect_ratio"], "16:9")
        self.assertEqual(build_image_generation_settings(None), {"image_count": 1})

    def test_start_image_generation_sends_metadata_settings(self):
        backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
        backend.base_url = "https://chatgpt.test"
        backend._image_model_slug = lambda model: model
        backend._headers = mock.Mock(return_value={})
        backend.session = mock.Mock()
        response = mock.Mock(status_code=200)
        backend.session.post.return_value = response
        requirements = mock.Mock(token="token", proof_token="", turnstile_token="", so_token="")

        backend._start_image_generation(
            "draw", requirements, "conduit", "gpt-image-2", [], {"image_count": 1, "aspect_ratio": "1:1"}
        )

        payload = backend.session.post.call_args.kwargs["json"]
        settings = payload["messages"][0]["metadata"]["image_generation_settings"]
        self.assertEqual(settings, {"image_count": 1, "aspect_ratio": "1:1"})

    def test_n1_hard_limit_truncates_multiple_images(self):
        backend = mock.Mock()
        token = "token-1"

        def fake_stream(_backend, _request, _index=1, _total=1):
            yield ImageOutput(
                kind="result", model="gpt-image-2", index=1, total=1,
                data=[{"b64_json": "a"}, {"b64_json": "b"}, {"b64_json": "c"}],
            )

        with (
            _ConfigPatch(single_image_hard_limit=True),
            mock.patch("services.protocol.conversation.account_service.get_available_access_token", return_value=token),
            mock.patch("services.protocol.conversation.account_service.get_account", return_value={"email": "a@x.com"}),
            mock.patch("services.protocol.conversation.account_service.mark_image_result") as mark,
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            outputs = _generate_single_image(
                ConversationRequest(prompt="draw", model="gpt-image-2", n=1), 1, 1
            )

        self.assertEqual(len(outputs), 1)
        self.assertEqual(len(outputs[0].data), 1)
        mark.assert_called_once()
        self.assertEqual(mark.call_args.args[:2], (token, True))

    def test_n2_does_not_truncate_single_call_result(self):
        backend = mock.Mock()
        token = "token-1"

        def fake_stream(_backend, _request, _index=1, _total=1):
            yield ImageOutput(
                kind="result", model="gpt-image-2", index=1, total=2,
                data=[{"b64_json": "a"}, {"b64_json": "b"}],
            )

        with (
            _ConfigPatch(single_image_hard_limit=True),
            mock.patch("services.protocol.conversation.account_service.get_available_access_token", return_value=token),
            mock.patch("services.protocol.conversation.account_service.get_account", return_value={"email": "a@x.com"}),
            mock.patch("services.protocol.conversation.account_service.mark_image_result"),
            mock.patch("services.protocol.conversation.OpenAIBackendAPI", return_value=backend),
            mock.patch("services.protocol.conversation.stream_image_outputs", side_effect=fake_stream),
        ):
            outputs = _generate_single_image(
                ConversationRequest(prompt="draw", model="gpt-image-2", n=2), 1, 2
            )

        self.assertEqual(len(outputs[0].data), 2)

    def test_n1_hard_limit_truncates_urls_before_download(self):
        request = ConversationRequest(prompt="draw", model="gpt-image-2", n=1)
        with _ConfigPatch(single_image_hard_limit=True):
            self.assertEqual(_limit_image_urls_for_request(["u1", "u2", "u3"], request), ["u1"])
        with _ConfigPatch(single_image_hard_limit=False):
            self.assertEqual(_limit_image_urls_for_request(["u1", "u2"], request), ["u1", "u2"])

    def test_token_invalidated_error_string_is_recognized(self):
        # OpenAI backend 的 401 文案是带空格的 "token invalidated (...)"
        self.assertTrue(is_token_invalid_error("token invalidated (/backend-api/conversation)"))
        self.assertTrue(is_token_invalid_error("token_invalidated"))
        self.assertFalse(is_token_invalid_error("HTTP 500"))


class ImageBudgetAndBootstrapTests(unittest.TestCase):
    def test_image_deadline_starts_after_prepare(self):
        backend = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
        backend.access_token = "token"
        backend.image_timeout_secs = 95.0
        backend.image_request_deadline = 10.0
        backend.progress_callback = None
        backend._upload_image = mock.Mock()
        backend._bootstrap = mock.Mock()
        backend._get_chat_requirements = mock.Mock(return_value=mock.Mock(token="t", proof_token="", turnstile_token="", so_token=""))
        backend._prepare_image_conversation = mock.Mock(return_value="conduit")
        response = mock.Mock()
        backend._start_image_generation = mock.Mock(return_value=response)
        backend._iter_sse_payloads_capped = mock.Mock(return_value=iter(["[DONE]"]))

        with mock.patch("services.openai_backend_api.time.monotonic", return_value=200.0):
            list(backend._stream_picture_conversation("draw", "gpt-image-2", []))

        self.assertEqual(backend.image_request_deadline, 295.0)
        backend._iter_sse_payloads_capped.assert_called_once_with(response, 95.0)

    def test_bootstrap_cache_reused_across_backends(self):
        reset_bootstrap_cache()
        try:
            first = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
            first.base_url = "https://chatgpt.test"
            first._bootstrap_cache_enabled = True
            first._bootstrap_headers = mock.Mock(return_value={})
            first.session = mock.Mock()
            first.session.get.return_value = mock.Mock(status_code=200, text="")

            second = OpenAIBackendAPI.__new__(OpenAIBackendAPI)
            second.base_url = "https://chatgpt.test"
            second._bootstrap_cache_enabled = True
            second._bootstrap_headers = mock.Mock(return_value={})
            second.session = mock.Mock()

            with mock.patch("services.openai_backend_api.parse_pow_resources", return_value=(["https://sdk.js"], "build-1")):
                first._bootstrap()
                second._bootstrap()

            first.session.get.assert_called_once()
            second.session.get.assert_not_called()
            self.assertEqual(second.pow_script_sources, ["https://sdk.js"])
            self.assertEqual(second.pow_data_build, "build-1")
        finally:
            reset_bootstrap_cache()


class AsyncQuotaRefreshTests(unittest.TestCase):
    def test_schedule_refreshes_each_imported_token_immediately(self):
        controller = register_batch.AutoLoopController()
        controller._state = register_batch.AutoLoopState.RUNNING
        calls: list[str] = []

        def fake_refresh(token):
            calls.append(token)
            return {"refreshed": 1, "errors": []}

        with mock.patch.object(controller, "_refresh_single_account_quota", side_effect=fake_refresh):
            controller._schedule_quota_refresh("AT-1")
            controller._schedule_quota_refresh("AT-1")  # 去重
            controller._quota_refresh_queue.join()

        self.assertEqual(calls, ["AT-1"])
        self.assertIn("AT-1", controller._quota_refresh_done)
        self.assertNotIn("AT-1", controller._quota_refresh_pending)

    def test_import_success_schedules_refresh_when_batch_running(self):
        controller = register_batch.AutoLoopController()
        controller._state = register_batch.AutoLoopState.RUNNING
        controller._options = {"auto_import": True, "with_proxy": True}
        store.save_registered(email="async@x.com", access_token="AT-ASYNC")
        with (
            mock.patch(
                "services.register_service.import_to_pool_with_refresh",
                return_value={"imported": 1, "skipped": 0},
            ),
            mock.patch.object(controller, "_schedule_quota_refresh") as schedule,
            mock.patch.object(controller, "_broadcast", return_value=None),
        ):
            ok = controller._import_to_pool({"email": "async@x.com"}, "http://p:1")

        self.assertTrue(ok)
        schedule.assert_called_once_with("AT-ASYNC")


if __name__ == "__main__":
    unittest.main()
