"""core/approval.py 单元测试：自动决策 / 队列与通知 / 人工裁决（DESIGN §7）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.approval import (
    ApprovalService,
    AutoDecision,
    auto_decide,
    can_review,
    parse_decide_command,
)
from core.config import StewardConfig
from core.events import FriendRequestEvent, GroupInviteEvent
from core.store import Store


def test_auto_decide_priority_1_global_reject() -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True, "auto_agree_friend": True}})
    decision = auto_decide("friend", "u1", None, False, False, 0, cfg)
    assert decision.action == "reject"  # 全局拒绝优先于全局同意（§7.1 第 1 级）


def test_auto_decide_priority_2_blacklist() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True, "auto_agree_group": True}})
    assert auto_decide("friend", "u1", None, True, False, 0, cfg).action == "reject"
    assert auto_decide("group_invite", "u1", "g1", False, True, 0, cfg).action == "reject"
    # 邀请人在黑名单同样拒绝（§7.1：群邀请查 group 与邀请人 user）
    assert auto_decide("group_invite", "u1", "g1", True, False, 0, cfg).action == "reject"


def test_auto_decide_priority_3_capacity() -> None:
    cfg = StewardConfig(
        {"risk": {"max_group_capacity": 5}, "approval": {"auto_agree_group": True}}
    )
    assert auto_decide("group_invite", "u1", "g1", False, False, 5, cfg).action == "reject"
    assert auto_decide("group_invite", "u1", "g1", False, False, 4, cfg).action == "approve"
    # 0=不限；容量风控只作用于群邀请
    cfg0 = StewardConfig(
        {"risk": {"max_group_capacity": 0}, "approval": {"auto_agree_group": True}}
    )
    assert auto_decide("group_invite", "u1", "g1", False, False, 999, cfg0).action == "approve"
    cfg_friend = StewardConfig(
        {"risk": {"max_group_capacity": 1}, "approval": {"auto_agree_friend": True}}
    )
    assert auto_decide("friend", "u1", None, False, False, 99, cfg_friend).action == "approve"


def test_auto_decide_priority_4_agree_and_5_queue() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg).action == "approve"
    default = auto_decide("friend", "u1", None, False, False, 0, StewardConfig({}))
    assert default == AutoDecision(action="queue", reason="")


def test_auto_decide_reject_reason_is_human_readable() -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg).reason != ""


def test_parse_decide_command() -> None:
    assert parse_decide_command("同意 3") == ("approve", 3, "")
    assert parse_decide_command("拒绝 12 看着不像好人") == ("reject", 12, "看着不像好人")
    assert parse_decide_command("拉黑 7 广告机") == ("block", 7, "广告机")
    assert parse_decide_command("同意 abc") is None
    assert parse_decide_command("驳回 3") is None
    assert parse_decide_command("") is None
    assert parse_decide_command("同意") is None


def test_can_review() -> None:
    assert can_review("10001", ["10001"], is_admin=False) is True
    assert can_review("10002", ["10001"], is_admin=True) is True
    assert can_review("10002", ["10001"], is_admin=False) is False
    assert can_review("10001", [10001], is_admin=False) is True  # 兼容 int 配置项


# ---------------- ApprovalService fakes ----------------


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.stranger_names: dict[int, str] = {}
        self.group_names: dict[int, str] = {}
        self.group_list: list[dict] = []
        self.fail_actions: set[str] = set()

    async def call_action(self, action: str, **params):
        self.calls.append((action, params))
        if action in self.fail_actions:
            raise RuntimeError(f"{action} failed")
        if action == "get_stranger_info":
            return {"nickname": self.stranger_names.get(params["user_id"], "")}
        if action == "get_group_info":
            return {"group_name": self.group_names.get(params["group_id"], "")}
        if action == "get_group_list":
            return self.group_list
        return {}


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text, escalate_to_admins))


class FakeBlacklist:
    def __init__(self) -> None:
        self.blocked_users: list[str] = []
        self.blocked_groups: list[str] = []

    async def block_user(self, user_id: str, reason: str, operator: str, source: str) -> str:
        self.blocked_users.append(user_id)
        return f"已拉黑用户 {user_id}"

    async def block_group(self, group_id: str, reason: str, operator: str, source: str) -> str:
        self.blocked_groups.append(group_id)
        return f"已拉黑群 {group_id}"


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


def _make_service(store, client, *, cfg=None, clock=None):
    notifier = FakeNotifier()
    svc = ApprovalService(
        store,
        cfg or StewardConfig({}),
        notifier,
        lambda self_id: client,
        clock=clock or (lambda: 1_000_000.0),
        welcome_delay=0.0,
    )
    svc.blacklist = FakeBlacklist()
    return svc, notifier


# ---------------- handle_request ----------------


async def test_handle_request_queues_and_notifies(store) -> None:
    client = FakeClient()
    client.stranger_names[30003] = "小明"
    svc, notifier = _make_service(store, client)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="加个好友", flag="fg-1"),
        "111",
        "aiocqhttp",
    )
    rows = await store.list_requests(status="pending")
    assert len(rows) == 1
    assert rows[0].nickname == "小明"
    assert rows[0].flag == "fg-1"
    assert rows[0].self_id == "111" and rows[0].platform_id == "aiocqhttp"
    assert len(notifier.sent) == 1
    category, text, escalate = notifier.sent[0]
    assert category == "approval"
    assert escalate is True  # 待审通知可兜底到 Bot 管理员
    assert "小明" in text and "30003" in text and f"#{rows[0].id}" in text
    assert "fg-1" not in text  # flag 不进任何消息（DESIGN §5）


async def test_handle_request_renotify_cooldown(store) -> None:
    client = FakeClient()
    now = {"t": 1000.0}
    svc, notifier = _make_service(store, client, clock=lambda: now["t"])
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )
    now["t"] += 60  # 冷却期内（默认 renotify_cooldown_minutes=30）
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-2"), "111", "aiocqhttp"
    )
    assert len(notifier.sent) == 1  # 只更新记录不重复通知（§7.1）
    rows = await store.list_requests(status="pending")
    assert len(rows) == 1 and rows[0].flag == "fg-2"  # 旧行已 expired，新 flag 生效
    now["t"] += 31 * 60  # 冷却过期
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-3"), "111", "aiocqhttp"
    )
    assert len(notifier.sent) == 2


async def test_handle_request_auto_approve_calls_api(store) -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    client = FakeClient()
    svc, notifier = _make_service(store, client, cfg=cfg)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )
    assert "set_friend_add_request" in [a for a, _ in client.calls]
    row = (await store.list_requests(status="approved"))[0]
    assert row.decided_by == "auto"  # §7.1 自动决策同样落 requests
    assert notifier.sent == []  # 自动通过不发待审通知
    logs = await store.list_audit(action="approval_auto_approve")
    assert len(logs) == 1 and logs[0].source == "auto"


async def test_handle_request_blacklist_reject(store) -> None:
    await store.upsert_black("group", "555", "", "10001", "manual")
    client = FakeClient()
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )
    params = dict(client.calls)  # action -> params（取最后一次）
    assert "set_group_add_request" in params
    assert params["set_group_add_request"]["approve"] is False
    assert params["set_group_add_request"]["sub_type"] == "invite"
    row = (await store.list_requests(status="rejected"))[0]
    assert row.decided_by == "auto"


async def test_handle_request_capacity_precheck(store) -> None:
    cfg = StewardConfig({"risk": {"max_group_capacity": 1}})
    client = FakeClient()
    client.group_list = [{"group_id": 1}]
    svc, _ = _make_service(store, client, cfg=cfg)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )
    assert len(await store.list_requests(status="rejected")) == 1  # §7.1 第 3 级前置容量风控


async def test_handle_request_api_failure_marks_failed(store) -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    client = FakeClient()
    client.fail_actions.add("set_friend_add_request")
    svc, _ = _make_service(store, client, cfg=cfg)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )
    assert len(await store.list_requests(status="failed")) == 1


async def test_handle_request_untrusted_text_truncated(store) -> None:
    client = FakeClient()
    client.stranger_names[30003] = "名" * 300
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="评" * 600, flag="fg-1"),
        "111",
        "aiocqhttp",
    )
    row = (await store.list_requests(status="pending"))[0]
    assert len(row.nickname) <= 200 and len(row.comment) <= 500  # 入库前截断（DESIGN §5）
