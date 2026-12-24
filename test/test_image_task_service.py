from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# ⚠️ 必须早于 services.* 的导入：把数据库指向临时库，
# 否则测试会写进真实的 data/chatgpt2api.db 并互相污染。
from test.db_fixture import reset_database_state, use_temp_database

use_temp_database("chatgpt2api-test-tasks-")

from services.image_task_service import ImageTaskService  # noqa: E402


OWNER = {"id": "owner-1", "name": "Owner", "role": "admin"}
OTHER_OWNER = {"id": "owner-2", "name": "Other", "role": "user"}


def wait_for_task(service: ImageTaskService, identity: dict[str, object], task_id: str, status: str, timeout: float = 2.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        result = service.list_tasks(identity, [task_id])
        last = (result.get("items") or [None])[0]
        if last and last.get("status") == status:
            return last
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} did not reach {status}, last={last}")


class ImageTaskServiceTests(unittest.TestCase):
    def setUp(self):
        # 每个用例从干净的表开始，避免相互污染
        reset_database_state()

    def make_service(self, path: Path, handler=None) -> ImageTaskService:
        return ImageTaskService(
            path,
            generation_handler=handler or (lambda _payload: {"data": [{"url": "http://example.test/image.png"}]}),
            edit_handler=handler or (lambda _payload: {"data": [{"url": "http://example.test/edit.png"}]}),
            retention_days_getter=lambda: 30,
        )

    def test_duplicate_submit_uses_existing_task(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            calls = 0

            def handler(_payload):
                nonlocal calls
                calls += 1
                time.sleep(0.05)
                return {"data": [{"url": "http://example.test/image.png"}]}

            service = self.make_service(Path(tmp_dir) / "image_tasks.json", handler)
            first = service.submit_generation(
                OWNER,
                client_task_id="task-1",
                prompt="cat",
                model="gpt-image-2",
                size=None,
                base_url="http://local.test",
            )
            second = service.submit_generation(
                OWNER,
                client_task_id="task-1",
                prompt="cat",
                model="gpt-image-2",
                size=None,
                base_url="http://local.test",
            )

            self.assertEqual(first["id"], "task-1")
            self.assertEqual(second["id"], "task-1")
            task = wait_for_task(service, OWNER, "task-1", "success")
            self.assertEqual(task["data"][0]["url"], "http://example.test/image.png")
            self.assertEqual(calls, 1)

    def test_different_owner_cannot_query_task(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self.make_service(Path(tmp_dir) / "image_tasks.json")
            service.submit_generation(
                OWNER,
                client_task_id="private-task",
                prompt="cat",
                model="gpt-image-2",
                size=None,
                base_url="http://local.test",
            )

            wait_for_task(service, OWNER, "private-task", "success")
            result = service.list_tasks(OTHER_OWNER, ["private-task"])

            self.assertEqual(result["items"], [])
            self.assertEqual(result["missing_ids"], ["private-task"])

    def test_success_task_persists_to_new_service_instance(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            path = Path(tmp_dir) / "image_tasks.json"
            service = self.make_service(path)
            service.submit_generation(
                OWNER,
                client_task_id="persisted-task",
                prompt="cat",
                model="gpt-image-2",
                size=None,
                base_url="http://local.test",
            )
            wait_for_task(service, OWNER, "persisted-task", "success")

            reloaded = self.make_service(path)
            result = reloaded.list_tasks(OWNER, ["persisted-task"])

            self.assertEqual(result["missing_ids"], [])
            self.assertEqual(result["items"][0]["status"], "success")
            self.assertEqual(result["items"][0]["data"][0]["url"], "http://example.test/image.png")

    def test_startup_marks_unfinished_tasks_as_error(self):
        # 存储已从 JSON 文件迁到数据库：直接写入「未完成」的任务，
        # 再构造一个服务实例，验证启动时把未完成任务标记为中断。
        from services.storage import runtime_store as store

        store.upsert_image_task({
            "owner_id": "owner-1",
            "task_id": "queued-task",
            "status": "queued",
            "mode": "generate",
            "model": "gpt-image-2",
            "created_at": "2099-01-01 00:00:00",
            "updated_at": "2099-01-01 00:00:00",
        })
        store.upsert_image_task({
            "owner_id": "owner-1",
            "task_id": "running-task",
            "status": "running",
            "mode": "generate",
            "model": "gpt-image-2",
            "created_at": "2099-01-01 00:00:00",
            "updated_at": "2099-01-01 00:00:00",
        })

        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self.make_service(Path(tmp_dir) / "image_tasks.json")
            result = service.list_tasks(OWNER, ["queued-task", "running-task"])

            self.assertEqual([item["status"] for item in result["items"]], ["error", "error"])
            self.assertTrue(all("已中断" in item.get("error", "") for item in result["items"]))

    def test_resume_poll_uses_task_account_token_and_returns_running_task(self):
        from services import image_task_service as task_module
        from services.storage import runtime_store as store

        store.upsert_image_task({
            "owner_id": "owner-1",
            "task_id": "timeout-task",
            "status": "error",
            "mode": "generate",
            "model": "gpt-image-2",
            "conversation_id": "conv-123",
            "account_email": "a@example.com",
            "error": "ChatGPT 生图超时（已等待 120 秒）",
            "created_at": "2026-01-01 00:00:00",
            "updated_at": "2026-01-01 00:00:00",
        })
        backend = mock.Mock()
        backend._poll_image_results.return_value = (["file-1"], [])
        backend.resolve_conversation_image_urls.return_value = ["https://files.test/1.png"]
        backend.download_image_bytes.return_value = [b"img"]
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = self.make_service(Path(tmp_dir) / "image_tasks.json")
            with (
                mock.patch.object(
                    task_module.account_service,
                    "get_account_by_email",
                    return_value={"access_token": "token-abc", "email": "a@example.com"},
                ) as get_by_email,
                mock.patch(
                    "services.openai_backend_api.OpenAIBackendAPI",
                    return_value=backend,
                ) as backend_cls,
                mock.patch(
                    "services.protocol.conversation.format_image_result",
                    return_value={"data": [{"url": "http://example.test/resumed.png"}]},
                ),
            ):
                resumed = service.resume_poll(OWNER, "timeout-task", 10.0)
                task = wait_for_task(service, OWNER, "timeout-task", "success")

        get_by_email.assert_called_once_with("a@example.com")
        backend_cls.assert_called_once_with(access_token="token-abc")
        self.assertEqual(resumed["status"], "running")
        self.assertEqual(task["status"], "success")
        self.assertEqual(task["data"][0]["url"], "http://example.test/resumed.png")
        backend.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
