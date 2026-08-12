"""core/blacklist.py 单元测试：统一拉黑服务（幂等/防自锁/连带动作/审计，DESIGN §8.2）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.blacklist import BlacklistService, format_blacklist_text
from core.config import StewardConfig
from core.roster import BatchResult, RosterError
from core.store import BlackRow, Store


class FakeRoster:
    def __init__(self) -> None:
        self.groups_by_account: dict[str, list[dict]] = {}
        self.friends_by_account: dict[str, list[dict]] = {}
        self.left: list[tuple[str, list[str]]] = []
        self.deleted: list[tuple[str, list[str]]] = []
        self.fail_accounts: set[str] = set()

    async def list_groups(self, self_id: str) -> list[dict]:
        if self_id in self.fail_accounts:
            raise RosterError("账号不在线")
        return self.groups_by_account.get(self_id, [])

    async def list_friends(self, self_id: str) -> list[dict]:
        if self_id in self.fail_accounts:
            raise RosterError("账号不在线")
        return self.friends_by_account.get(self_id, [])

    async def leave_groups(self, self_id: str, group_ids: list[str]) -> BatchResult:
        self.left.append((self_id, group_ids))
        return BatchResult(ok=list(group_ids), failed=[])

    async def delete_friends(self, self_id: str, user_ids: list[str]) -> BatchResult:
        self.deleted.append((self_id, user_ids))
        return BatchResult(ok=list(user_ids), failed=[])


class FakeAccounts:
    def __init__(self, accounts: list[tuple[str, str]]) -> None:
        self._accounts = accounts

    async def list_accounts(self) -> list[tuple[str, str]]:
        return list(self._accounts)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text, escalate_to_admins))


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


def _service(store, roster, *, cfg=None, accounts=None, admins=("90001",)):
    return BlacklistService(
        store,
        cfg or StewardConfig({}),
        FakeNotifier(),
        roster,
        lambda: list(admins),
        accounts=accounts,
    )


async def test_block_user_refuses_admin_and_approver(store) -> None:
    cfg = StewardConfig({"approval": {"approvers": ["80001"]}})
    svc = _service(store, FakeRoster(), cfg=cfg)
    msg_admin = await svc.block_user("90001", "test", "10001", "command")
    msg_approver = await svc.block_user("80001", "test", "10001", "command")
    assert "不能拉黑" in msg_admin  # 防自锁（DESIGN §8.2）
    assert "不能拉黑" in msg_approver
    assert await store.is_blacklisted("user", "90001") is False
    assert await store.is_blacklisted("user", "80001") is False


async def test_block_user_persists_and_audits(store) -> None:
    svc = _service(store, FakeRoster())
    msg = await svc.block_user("30003", "捣乱", "10001", "command")
    assert await store.is_blacklisted("user", "30003") is True
    assert "30003" in msg
    logs = await store.list_audit(action="block_user")
    assert len(logs) == 1
    assert logs[0].operator == "10001"
    assert logs[0].source == "command"


async def test_block_user_deletes_friend_when_enabled(store) -> None:
    cfg = StewardConfig({"blacklist": {"on_block_user_delete_friend": True}})
    roster = FakeRoster()
    roster.friends_by_account = {
        "111": [{"user_id": "30003", "nickname": "x", "remark": ""}],
        "222": [],
    }
    accounts = FakeAccounts([("111", "aiocqhttp"), ("222", "aiocqhttp")])
    svc = _service(store, roster, cfg=cfg, accounts=accounts)
    await svc.block_user("30003", "", "10001", "command")
    assert roster.deleted == [("111", ["30003"])]  # 仅好友账号执行删除


async def test_block_user_no_delete_by_default(store) -> None:
    roster = FakeRoster()
    roster.friends_by_account = {"111": [{"user_id": "30003", "nickname": "x", "remark": ""}]}
    svc = _service(store, roster, accounts=FakeAccounts([("111", "aiocqhttp")]))
    await svc.block_user("30003", "", "10001", "command")
    assert roster.deleted == []  # on_block_user_delete_friend 默认关闭（DESIGN §8.2）


async def test_block_group_refuses_manage_group(store) -> None:
    # HIGH-5：审批群（manage_group）不可被拉黑（防自锁），与 block_user 对称
    cfg = StewardConfig({"approval": {"manage_group": "999888"}})
    roster = FakeRoster()
    roster.groups_by_account = {
        "111": [{"group_id": "999888", "group_name": "审批群", "member_count": 3}]
    }
    svc = _service(store, roster, cfg=cfg, accounts=FakeAccounts([("111", "aiocqhttp")]))
    msg = await svc.block_group("999888", "test", "10001", "command")
    assert "不能拉黑" in msg
    assert await store.is_blacklisted("group", "999888") is False  # 未落库
    assert roster.left == []  # 未连带退群
    assert await store.list_audit(action="block_group") == []  # 未落审计


async def test_is_protected_group_only_when_configured(store) -> None:
    # manage_group 未配置：不保护任何群
    assert _service(store, FakeRoster()).is_protected_group("999888") is False
    cfg = StewardConfig({"approval": {"manage_group": "999888"}})
    svc = _service(store, FakeRoster(), cfg=cfg)
    assert svc.is_protected_group("999888") is True
    assert svc.is_protected_group("111") is False  # 非审批群不受保护


async def test_block_group_allows_non_manage_group_when_configured(store) -> None:
    # manage_group 配置后，其他群仍可正常拉黑（保护面仅限审批群）
    cfg = StewardConfig({"approval": {"manage_group": "999888"}})
    svc = _service(store, FakeRoster(), cfg=cfg)
    msg = await svc.block_group("555", "滥用", "10001", "command")
    assert "已拉黑群 555" in msg
    assert await store.is_blacklisted("group", "555") is True


async def test_block_group_leaves_all_in_group_accounts(store) -> None:
    roster = FakeRoster()
    roster.groups_by_account = {
        "111": [{"group_id": "555", "group_name": "a", "member_count": 3}],
        "222": [{"group_id": "666", "group_name": "b", "member_count": 3}],
        "333": [{"group_id": "555", "group_name": "a", "member_count": 3}],
    }
    accounts = FakeAccounts(
        [("111", "aiocqhttp"), ("222", "aiocqhttp"), ("333", "aiocqhttp")]
    )
    svc = _service(store, roster, accounts=accounts)
    msg = await svc.block_group("555", "滥用", "10001", "command")
    assert await store.is_blacklisted("group", "555") is True
    assert roster.left == [("111", ["555"]), ("333", ["555"])]  # 所有在群账号退群
    assert "555" in msg


async def test_block_group_survives_offline_account(store) -> None:
    roster = FakeRoster()
    roster.groups_by_account = {
        "222": [{"group_id": "555", "group_name": "a", "member_count": 3}]
    }
    roster.fail_accounts = {"111"}
    accounts = FakeAccounts([("111", "aiocqhttp"), ("222", "aiocqhttp")])
    svc = _service(store, roster, accounts=accounts)
    await svc.block_group("555", "", "10001", "command")
    assert roster.left == [("222", ["555"])]  # 掉线账号跳过，不影响其余账号


async def test_block_group_leave_disabled(store) -> None:
    cfg = StewardConfig({"blacklist": {"on_block_group_leave": False}})
    roster = FakeRoster()
    roster.groups_by_account = {
        "111": [{"group_id": "555", "group_name": "a", "member_count": 3}]
    }
    svc = _service(store, roster, cfg=cfg, accounts=FakeAccounts([("111", "aiocqhttp")]))
    await svc.block_group("555", "", "10001", "command")
    assert roster.left == []
    assert await store.is_blacklisted("group", "555") is True


async def test_unblock(store) -> None:
    svc = _service(store, FakeRoster())
    await svc.block_group("555", "", "10001", "command")
    assert await svc.unblock("group", "555", "10001", "command") is True
    assert await store.is_blacklisted("group", "555") is False
    assert await svc.unblock("group", "555", "10001", "command") is False  # 幂等
    logs = await store.list_audit(action="unblock")
    assert len(logs) == 1  # 仅真正移除时落审计


async def test_block_reason_truncated(store) -> None:
    svc = _service(store, FakeRoster())
    await svc.block_user("30003", "长" * 600, "10001", "command")
    rows = await store.list_black()
    assert len(rows[0].reason) <= 500  # COMMENT_LIMIT 截断（Global Constraints）


def test_format_blacklist_text() -> None:
    rows = [
        BlackRow(
            id=1, target_type="group", target_id="555",
            reason="滥用", operator="10001", source="abuse", created_at=0,
        ),
        BlackRow(
            id=2, target_type="user", target_id="30003",
            reason="", operator="auto", source="approval", created_at=0,
        ),
    ]
    text = format_blacklist_text(rows, page=1, page_size=30)
    assert "555" in text and "30003" in text and "abuse" in text
    assert format_blacklist_text([], page=1, page_size=30) == "黑名单为空。"
