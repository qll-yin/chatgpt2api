"""批量改绑代理（按 IP 片段匹配）。

用户诉求：
  「弹窗两个输入框：原代理 IP、新代理 IP，我把这两个输入后，后端就匹配
    代理 IP 为原代理 IP 的，然后批量更新为新代理 IP 的。同时加个查询按钮，
    查询原代理 IP 当前数量」

这里只测服务层（接口层是薄封装）：
  · 片段匹配（大小写、部分 IP、空代理不匹配）
  · 名额「要么整批占上、要么一个都不改」
  · 已经是目标代理的账号跳过
  · 目标代理不存在 / 匹配到多条 → 拒绝
"""

from __future__ import annotations

import unittest
from unittest import mock

from services import register_service
from services.storage import register_store as store

OLD = "http://user:pass@1.2.3.4:8000"
NEW = "http://user:pass@5.6.7.8:8000"


class FakeAccountService:
    def __init__(self, accounts: list[dict]):
        self.accounts = accounts
        self.updates: list[tuple[str, dict]] = []

    def list_accounts(self):
        return list(self.accounts)

    def update_account(self, token, updates, quiet=False):
        self.updates.append((token, dict(updates)))
        for item in self.accounts:
            if item.get("access_token") == token:
                item.update(updates)
                return dict(item)
        return None


def _acc(token: str, proxy: str) -> dict:
    return {"access_token": token, "email": f"{token}@x.com", "proxy": proxy}


def _target_row(remaining: int = 10) -> dict:
    return {
        "proxy": NEW,
        "proxy_type": "static",
        "enabled": True,
        "bind_remaining": remaining,
    }


class CountByHintTests(unittest.TestCase):
    def test_counts_accounts_and_groups_by_proxy(self):
        fake = FakeAccountService(
            [
                _acc("t1", OLD),
                _acc("t2", OLD),
                _acc("t3", "http://user:pass@9.9.9.9:8000"),
                _acc("t4", ""),
            ]
        )
        with mock.patch("services.account_service.account_service", fake):
            data = register_service.count_accounts_by_proxy_hint("1.2.3.4")

        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["proxies"]), 1)
        self.assertEqual(data["proxies"][0]["proxy"], OLD)
        self.assertEqual(data["proxies"][0]["count"], 2)

    def test_empty_proxy_is_ignored(self):
        fake = FakeAccountService([_acc("t1", "")])
        with mock.patch("services.account_service.account_service", fake):
            self.assertEqual(register_service.count_accounts_by_proxy_hint("1.2.3.4")["count"], 0)

    def test_matching_is_exact_not_substring(self):
        """完整匹配：1.2.3.4 不能把 1.2.3.45 / 11.2.3.4 也算进来。

        用户实测反馈：子串匹配太宽泛，很容易误改别人的号。
        """
        fake = FakeAccountService(
            [
                _acc("hit", "http://user:pass@1.2.3.4:8000"),
                _acc("longer", "http://user:pass@1.2.3.45:8000"),
                _acc("prefixed", "http://user:pass@11.2.3.4:8000"),
            ]
        )
        with mock.patch("services.account_service.account_service", fake):
            data = register_service.count_accounts_by_proxy_hint("1.2.3.4")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["proxies"][0]["proxy"], "http://user:pass@1.2.3.4:8000")

    def test_full_url_matches_exactly(self):
        fake = FakeAccountService(
            [
                _acc("a", "http://user:pass@1.2.3.4:8000"),
                _acc("b", "http://user:pass@1.2.3.4:9000"),
            ]
        )
        with mock.patch("services.account_service.account_service", fake):
            data = register_service.count_accounts_by_proxy_hint("http://user:pass@1.2.3.4:8000")
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["proxies"][0]["proxy"], "http://user:pass@1.2.3.4:8000")

    def test_too_short_hint_rejected(self):
        with self.assertRaises(ValueError):
            register_service.count_accounts_by_proxy_hint("1.")


class RebindByHintTests(unittest.TestCase):
    def _call(self, accounts, proxies, reserve_ok=True):
        fake = FakeAccountService(accounts)
        released: dict[str, int] = {}

        def fake_release(proxy, count):
            released[proxy] = released.get(proxy, 0) + int(count)
            return True

        with mock.patch("services.account_service.account_service", fake), \
             mock.patch.object(store, "list_proxies", return_value=proxies), \
             mock.patch.object(store, "reserve_bind_slots", return_value=reserve_ok) as reserve, \
             mock.patch.object(store, "release_bind_slots", side_effect=fake_release), \
             mock.patch.object(store, "is_static_proxy", return_value=True), \
             mock.patch.object(store, "find_proxy", return_value={"bind_remaining": 0}), \
             mock.patch("services.log_service.log_service.add", return_value=None):
            result = register_service.rebind_accounts_by_proxy("1.2.3.4", "5.6.7.8")
        return result, fake, reserve, released

    def test_rebinds_all_matching_accounts(self):
        accounts = [_acc("t1", OLD), _acc("t2", OLD), _acc("t3", "http://user:pass@9.9.9.9:8000")]
        result, fake, reserve, released = self._call(accounts, [_target_row()])

        self.assertEqual(result["updated"], 2)
        self.assertEqual(result["target"], NEW)
        self.assertEqual([a["proxy"] for a in accounts[:2]], [NEW, NEW])
        self.assertEqual(accounts[2]["proxy"], "http://user:pass@9.9.9.9:8000", "不匹配的不能动")
        # 一次占 2 个名额（不是循环调单条）
        reserve.assert_called_once_with(NEW, 2)
        # 旧代理归还 2 个
        self.assertEqual(released.get(OLD), 2)

    def test_quota_shortfall_rejects_whole_batch(self):
        accounts = [_acc("t1", OLD), _acc("t2", OLD)]
        fake = FakeAccountService(accounts)

        with mock.patch("services.account_service.account_service", fake), \
             mock.patch.object(store, "list_proxies", return_value=[_target_row(0)]), \
             mock.patch.object(store, "reserve_bind_slots", return_value=False), \
             mock.patch.object(store, "release_bind_slots") as release, \
             mock.patch.object(store, "is_static_proxy", return_value=True), \
             mock.patch.object(store, "find_proxy", return_value={"bind_remaining": 0}), \
             mock.patch("services.log_service.log_service.add", return_value=None):
            with self.assertRaises(ValueError) as ctx:
                register_service.rebind_accounts_by_proxy("1.2.3.4", "5.6.7.8")

        self.assertIn("名额不足", str(ctx.exception))
        self.assertEqual(fake.updates, [], "名额不够时一个账号都不能改")
        release.assert_not_called()

    def test_accounts_already_on_target_are_skipped(self):
        accounts = [_acc("t1", NEW), _acc("t2", OLD)]
        result, fake, reserve, _ = self._call(accounts, [_target_row()])

        self.assertEqual(result["updated"], 1)
        self.assertEqual(len(fake.updates), 1)
        reserve.assert_called_once_with(NEW, 1)

    def test_unknown_target_rejected(self):
        accounts = [_acc("t1", OLD)]
        fake = FakeAccountService(accounts)

        with mock.patch("services.account_service.account_service", fake), \
             mock.patch.object(store, "list_proxies", return_value=[]):
            with self.assertRaises(ValueError) as ctx:
                register_service.rebind_accounts_by_proxy("1.2.3.4", "5.6.7.8")

        self.assertIn("没有匹配", str(ctx.exception))
        self.assertEqual(fake.updates, [])

    def test_ambiguous_target_rejected(self):
        accounts = [_acc("t1", OLD)]
        fake = FakeAccountService(accounts)
        proxies = [_target_row(), {**_target_row(), "proxy": "http://other:pass@5.6.7.8:9000"}]

        with mock.patch("services.account_service.account_service", fake), \
             mock.patch.object(store, "list_proxies", return_value=proxies):
            with self.assertRaises(ValueError) as ctx:
                register_service.rebind_accounts_by_proxy("1.2.3.4", "5.6.7.8")

        self.assertIn("匹配到 2 条", str(ctx.exception))
        self.assertEqual(fake.updates, [])

    def test_nothing_to_move_is_noop(self):
        accounts = [_acc("t1", "http://user:pass@9.9.9.9:8000")]
        result, fake, reserve, released = self._call(accounts, [_target_row()])

        self.assertEqual(result["updated"], 0)
        reserve.assert_not_called()
        self.assertEqual(released, {})


if __name__ == "__main__":
    unittest.main()
