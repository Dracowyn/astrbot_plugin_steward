"""core/approval.py 单元测试：自动决策 / 队列与通知 / 人工裁决（DESIGN §7）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from core.approval import (
    KIND_LEAVE_GROUP,
    KIND_MUTE_USER,
    KIND_TEXTS,
    ApprovalService,
    AutoDecision,
    auto_decide,
    can_review,
    parse_decide_command,
    update_approvers,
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
        self.stranger_levels: dict[int, int] = {}
        self.group_names: dict[int, str] = {}
        self.group_list: list[dict] = []
        self.fail_actions: set[str] = set()
        # True 模拟真实协议端：未加入的群 / 陌生人不在本地缓存里，
        # 只有带 no_cache=True 的强刷调用才查得到（core/onebot.py 的动机）。
        self.no_cache_only = False

    async def call_action(self, action: str, **params):
        self.calls.append((action, params))
        if action in self.fail_actions:
            raise RuntimeError(f"{action} failed")
        cached_miss = self.no_cache_only and not params.get("no_cache")
        if action == "get_stranger_info":
            if cached_miss:
                return {"user_id": params["user_id"]}
            return {
                "nickname": self.stranger_names.get(params["user_id"], ""),
                "level": self.stranger_levels.get(params["user_id"], 0),
            }
        if action == "get_group_info":
            if cached_miss:
                return {"group_id": params["group_id"]}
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


class FakeExecutor:
    """ProposalService 替身：只记录 decide() 路由是否正确到达（Task 5 集成用例）。"""

    def __init__(self, result: str | None = None, raises: Exception | None = None) -> None:
        self.calls: list[tuple] = []
        self.result = result
        self.raises = raises

    async def execute(self, row, approve: bool) -> str | None:
        self.calls.append((row, approve))
        if self.raises is not None:
            raise self.raises
        return self.result

    def describe(self, row) -> str:
        return f"#{row.id} 描述"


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
    logs = await store.list_audit(action="approval_auto_approve")
    assert len(logs) == 1 and logs[0].source == "auto"
    # 自动处理同样通知管理员（不是待审通知，而是自动处理结果通知）
    assert len(notifier.sent) == 1
    category, text, _ = notifier.sent[0]
    assert category == "approval"
    assert "已自动同意" in text and "30003" in text
    assert "待审" not in text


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


# ---------------- decide / list_pending_text / expire_stale ----------------


async def _queue_friend(svc, store, *, user_id="30003", flag="fg-1") -> int:
    await svc.handle_request(
        FriendRequestEvent(user_id=user_id, comment="", flag=flag), "111", "aiocqhttp"
    )
    return (await store.list_requests(status="pending"))[0].id


async def test_decide_approve_success(store) -> None:
    client = FakeClient()
    svc, notifier = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "同意" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "approved" and row.decided_by == "10001"
    params = dict(client.calls)
    assert params["set_friend_add_request"] == {"flag": "fg-1", "approve": True, "self_id": 111}
    # approval_result 回执：仅投递审批群/审批员，不兜底到全局管理员（Plan 1 Handoff）
    assert any(
        cat == "approval" and "已同意" in text and escalate is False
        for cat, text, escalate in notifier.sent
    )
    logs = await store.list_audit(action="approval_approve")
    assert len(logs) == 1 and logs[0].source == "command"


async def test_decide_double_claim(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    second = await svc.decide(rid, "reject", "10002", "command")
    assert "已被" in second  # CAS 认领失败（DESIGN §4.3 / §15 并发用例）


async def test_decide_not_found(store) -> None:
    svc, _ = _make_service(store, FakeClient())
    assert "不存在" in await svc.decide(999, "approve", "10001", "command")


async def test_decide_expired(store) -> None:
    client = FakeClient()
    now = {"t": 1000.0}
    svc, _ = _make_service(store, client, clock=lambda: now["t"])
    rid = await _queue_friend(svc, store)
    now["t"] += 73 * 3600  # 超过 flag_ttl_hours=72
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "过期" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "expired"
    assert "set_friend_add_request" not in dict(client.calls)  # 不再调用 API


async def test_decide_client_offline_rolls_back(store) -> None:
    svc, _ = _make_service(store, None)  # client_getter 恒返回 None
    rid = await _queue_friend(svc, store)
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "不在线" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "pending"  # 回滚，可再次认领（§7.2）
    retry = await svc.decide(rid, "approve", "10001", "command")
    assert "不在线" in retry


async def test_decide_api_failure_marks_failed(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    client.fail_actions.add("set_friend_add_request")
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "失败" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "failed"


async def test_decide_block_friend_blacklists_user(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    result = await svc.decide(rid, "block", "10001", "command", reason="广告机")
    row = await store.get_request(rid)
    assert row is not None and row.status == "blocked"
    assert svc.blacklist.blocked_users == ["30003"]  # 拉黑 = 拒绝 + 黑名单（§7.2）
    params = dict(client.calls)
    assert params["set_friend_add_request"]["approve"] is False
    assert "拉黑" in result


async def test_decide_block_group_invite_blacklists_group(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-9"), "111", "aiocqhttp"
    )
    rid = (await store.list_requests(status="pending"))[0].id
    await svc.decide(rid, "block", "10001", "command")
    assert svc.blacklist.blocked_groups == ["555"]
    assert svc.blacklist.blocked_users == []  # 群邀请拉黑对象是群；邀请人另用「拉黑用户」


async def test_auto_block_after_rejects(store) -> None:
    cfg = StewardConfig({"approval": {"auto_block_after_rejects": 2}})
    client = FakeClient()
    svc, _ = _make_service(store, client, cfg=cfg)
    rid1 = await _queue_friend(svc, store, flag="f1")
    await svc.decide(rid1, "reject", "10001", "command")
    assert svc.blacklist.blocked_users == []  # 1 次未达阈值
    rid2 = await _queue_friend(svc, store, flag="f2")
    await svc.decide(rid2, "reject", "10001", "command")
    assert svc.blacklist.blocked_users == ["30003"]  # 达阈值自动拉黑（§7.1 熔断）


async def test_notify_applicant_welcome(store) -> None:
    cfg = StewardConfig({"approval": {"notify_applicant": True}})
    client = FakeClient()
    svc, _ = _make_service(store, client, cfg=cfg)  # welcome_delay=0 → 同步投递（测试确定性）
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    params = dict(client.calls)
    assert "send_private_msg" in params
    assert params["send_private_msg"]["user_id"] == 30003


async def test_notify_applicant_disabled_by_default(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    assert "send_private_msg" not in dict(client.calls)  # v2 默认 false（§7.2）


async def test_close_cancels_delayed_welcome(store) -> None:
    cfg = StewardConfig({"approval": {"notify_applicant": True}})
    client = FakeClient()
    svc = ApprovalService(
        store, cfg, FakeNotifier(), lambda s: client, clock=lambda: 1000.0, welcome_delay=60.0
    )
    svc.blacklist = FakeBlacklist()
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    await svc.close()  # 取消挂起的延迟欢迎任务（terminate 生命周期）
    assert "send_private_msg" not in dict(client.calls)


async def test_list_pending_text(store) -> None:
    client = FakeClient()
    client.stranger_names[30003] = "小明"
    now = {"t": 1000.0}
    svc, _ = _make_service(store, client, clock=lambda: now["t"])
    assert await svc.list_pending_text() == "当前没有待审申请。"
    await _queue_friend(svc, store)
    await svc.handle_request(
        GroupInviteEvent(user_id="40004", group_id="555", flag="fg-2"), "111", "aiocqhttp"
    )
    text = await svc.list_pending_text(page=1)
    assert "小明" in text and "555" in text and "剩余" in text
    assert "fg-" not in text  # flag 不进任何消息


async def test_expire_stale(store) -> None:
    client = FakeClient()
    now = {"t": 1000.0}
    svc, _ = _make_service(store, client, clock=lambda: now["t"])
    await _queue_friend(svc, store)
    now["t"] += 73 * 3600
    assert await svc.expire_stale() == 1  # §7.2 后台任务入口
    assert await store.list_requests(status="pending") == []


# ---------------- update_approvers（Task 6 指令支撑） ----------------


def test_update_approvers() -> None:
    lst, msg = update_approvers([], "add", "10001")
    assert lst == ["10001"] and "已添加" in msg
    lst2, msg2 = update_approvers(lst, "add", "10001")
    assert lst2 == ["10001"] and "已是" in msg2
    lst3, msg3 = update_approvers([10001, "10002"], "remove", "10001")
    assert lst3 == ["10002"] and "已移除" in msg3
    _, msg4 = update_approvers([], "remove", "10001")
    assert "不是审批员" in msg4
    _, msg5 = update_approvers([], "add", "abc")
    assert "数字" in msg5
    original = ["10001"]
    update_approvers(original, "add", "10002")
    assert original == ["10001"]  # 不修改入参（不可变约定）


# ---------------- 提议域集成（DESIGN §17.6 / Task 5） ----------------


def test_kind_texts_cover_proposal_kinds() -> None:
    assert KIND_TEXTS[KIND_LEAVE_GROUP] == "退群提议"
    assert KIND_TEXTS[KIND_MUTE_USER] == "屏蔽提议"


async def _queue_proposal(store, *, kind: str, group_id=None, user_id: str = "") -> int:
    return await store.insert_request(
        kind=kind, flag="", user_id=user_id, nickname="", group_id=group_id,
        group_name="测试群" if group_id else "", comment="话题不合适",
        self_id="111", platform_id="aiocqhttp", expires_at=2_000_000_000,
    )


async def test_decide_routes_proposal_to_executor(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")
    executor = FakeExecutor()
    svc.proposal_executor = executor

    result = await svc.decide(rid, "approve", "10001", "command")

    assert "同意" in result
    assert len(executor.calls) == 1
    row, approve = executor.calls[0]
    assert row.id == rid and approve is True
    assert "set_group_add_request" not in dict(client.calls)


async def test_decide_proposal_execution_exception_marks_failed_not_stuck(store) -> None:
    """M-5：提议执行分支没有 try/except 时，异常会穿透 decide()，而该 request 已
    被 cas_claim_request 置为 processing——expire_stale_requests 只处理 pending，
    会永久卡死。执行异常必须转成 failed 终态，与既有 set_*_request 分支同规。"""
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")
    svc.proposal_executor = FakeExecutor(raises=RuntimeError("db 挂了"))

    result = await svc.decide(rid, "approve", "10001", "command")

    assert "失败" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "failed"  # 不再永久卡在 processing


async def test_decide_proposal_without_executor_fails_cleanly(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")

    result = await svc.decide(rid, "approve", "10001", "command")

    assert "未装配" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "failed"


async def test_decide_mute_proposal_skips_online_check(store) -> None:
    svc, _ = _make_service(store, None)  # client_getter 恒返回 None
    rid = await _queue_proposal(store, kind=KIND_MUTE_USER, user_id="30003")
    executor = FakeExecutor(result=None)
    svc.proposal_executor = executor

    await svc.decide(rid, "approve", "10001", "command")

    row = await store.get_request(rid)
    assert row is not None and row.status != "pending"
    assert len(executor.calls) == 1


async def test_decide_leave_proposal_still_requires_online(store) -> None:
    svc, _ = _make_service(store, None)  # client_getter 恒返回 None
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")
    executor = FakeExecutor()
    svc.proposal_executor = executor

    result = await svc.decide(rid, "approve", "10001", "command")

    assert "不在线" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "pending"
    assert executor.calls == []


async def test_decide_reject_leave_proposal_works_while_offline(store) -> None:
    """M-7：驳回退群提议是纯本地操作（execute(row, False) 直接 return None），
    不需要协议端在线——在线检查不应对 approve/reject 一视同仁地拦住 leave_group，
    否则账号掉线期间管理员连清空待审队列都做不到，冷却机制也无从起算。"""
    svc, _ = _make_service(store, None)  # client_getter 恒返回 None
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")
    executor = FakeExecutor(result=None)
    svc.proposal_executor = executor

    result = await svc.decide(rid, "reject", "10001", "command")

    assert "拒绝" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "rejected"  # 不再被挡回 pending
    assert len(executor.calls) == 1


async def test_reject_proposal_does_not_trigger_auto_block(store) -> None:
    cfg = StewardConfig({"approval": {"auto_block_after_rejects": 1}})
    client = FakeClient()
    svc, _ = _make_service(store, client, cfg=cfg)
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")
    svc.proposal_executor = FakeExecutor(result=None)

    await svc.decide(rid, "reject", "10001", "command")

    assert svc.blacklist.blocked_users == []


async def test_list_pending_text_renders_proposals(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")

    text = await svc.list_pending_text()

    assert "退群提议" in text


# ---------------- QQ 等级门槛（§7.1 第 4 级） ----------------


def _level_cfg(min_level: int, action: str = "queue", **approval) -> StewardConfig:
    return StewardConfig(
        {"approval": {"friend_min_level": min_level, "friend_low_level_action": action, **approval}}
    )


def test_auto_decide_level_gate_disabled_by_default() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg, qq_level=1).action == "approve"


def test_auto_decide_level_below_threshold_queues() -> None:
    cfg = _level_cfg(10, auto_agree_friend=True)
    decision = auto_decide("friend", "u1", None, False, False, 0, cfg, qq_level=3)
    assert decision.action == "queue"  # 门槛压过全局同意
    assert "3" in decision.reason and "10" in decision.reason


def test_auto_decide_level_below_threshold_rejects_when_configured() -> None:
    cfg = _level_cfg(10, action="reject", auto_agree_friend=True)
    decision = auto_decide("friend", "u1", None, False, False, 0, cfg, qq_level=3)
    assert decision.action == "reject" and "低于门槛" in decision.reason


def test_auto_decide_level_at_or_above_threshold_passes() -> None:
    cfg = _level_cfg(10, auto_agree_friend=True)
    assert auto_decide("friend", "u1", None, False, False, 0, cfg, qq_level=10).action == "approve"
    assert auto_decide("friend", "u1", None, False, False, 0, cfg, qq_level=99).action == "approve"


def test_auto_decide_unknown_level_queues_instead_of_auto_agreeing() -> None:
    """协议端不上报等级时既不放行也不误杀：转人工审核。"""
    cfg = _level_cfg(10, action="reject", auto_agree_friend=True)
    decision = auto_decide("friend", "u1", None, False, False, 0, cfg, qq_level=None)
    assert decision.action == "queue" and "探测不到" in decision.reason


def test_auto_decide_level_gate_does_not_apply_to_group_invite() -> None:
    cfg = _level_cfg(50, action="reject", auto_agree_group=True)
    decision = auto_decide("group_invite", "u1", "g1", False, False, 0, cfg, qq_level=1)
    assert decision.action == "approve"


def test_auto_decide_higher_priorities_beat_level_gate() -> None:
    reject_all = _level_cfg(10, auto_reject_friend=True)
    assert auto_decide("friend", "u1", None, False, False, 0, reject_all, qq_level=99).reason == (
        "配置了全局拒绝"
    )
    black = _level_cfg(10)
    assert "黑名单" in auto_decide("friend", "u1", None, True, False, 0, black, qq_level=99).reason


async def test_handle_request_low_level_auto_rejects(store) -> None:
    cfg = _level_cfg(20, action="reject", auto_agree_friend=True)
    client = FakeClient()
    client.stranger_levels[30003] = 5
    svc, notifier = _make_service(store, client, cfg=cfg)

    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )

    params = dict(client.calls)
    assert params["set_friend_add_request"]["approve"] is False
    row = (await store.list_requests(status="rejected"))[0]
    assert row.decided_by == "auto"
    assert any("QQ 等级：5" in text for _, text, _ in notifier.sent)


async def test_handle_request_low_level_queues_for_review(store) -> None:
    cfg = _level_cfg(20, auto_agree_friend=True)
    client = FakeClient()
    client.stranger_levels[30003] = 5
    svc, notifier = _make_service(store, client, cfg=cfg)

    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )

    assert "set_friend_add_request" not in dict(client.calls)  # 既不同意也不拒绝
    assert len(await store.list_requests(status="pending")) == 1
    assert any("待审" in text and "QQ 等级：5" in text for _, text, _ in notifier.sent)


async def test_pending_notice_shows_unknown_level(store) -> None:
    client = FakeClient()  # 不设 stranger_levels → 协议端上报 0，按未知处理
    svc, notifier = _make_service(store, client)

    await _queue_friend(svc, store)

    assert "QQ 等级：未知" in notifier.sent[0][1]


async def test_pending_list_shows_level(store) -> None:
    client = FakeClient()
    client.stranger_levels[30003] = 42
    svc, _ = _make_service(store, client)
    await _queue_friend(svc, store)

    assert "Lv.42" in await svc.list_pending_text()


# ---------------- 自动处理结果通知 ----------------


async def test_auto_reject_notifies_admin(store) -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True}})
    client = FakeClient()
    client.stranger_names[30003] = "小明"
    svc, notifier = _make_service(store, client, cfg=cfg)

    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="求通过", flag="fg-1"), "111", "aiocqhttp"
    )

    assert len(notifier.sent) == 1
    category, text, escalate = notifier.sent[0]
    assert category == "approval"
    assert escalate is True  # 没配审批群时也要能兜底到 Bot 管理员
    assert "已自动拒绝" in text and "小明" in text and "配置了全局拒绝" in text
    assert "fg-1" not in text  # flag 不进任何消息（DESIGN §5）


async def test_auto_decision_notice_reports_execution_failure(store) -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    client = FakeClient()
    client.fail_actions.add("set_friend_add_request")
    svc, notifier = _make_service(store, client, cfg=cfg)

    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )

    assert len(await store.list_requests(status="failed")) == 1
    text = notifier.sent[0][1]
    assert "自动同意失败" in text and "已自动同意" not in text


async def test_auto_decision_notice_can_be_disabled(store) -> None:
    cfg = StewardConfig(
        {"approval": {"auto_agree_friend": True, "notify_auto_decision": False}}
    )
    svc, notifier = _make_service(store, FakeClient(), cfg=cfg)

    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )

    assert notifier.sent == []
    assert len(await store.list_requests(status="approved")) == 1  # 只静默通知，动作照做


async def test_auto_decision_notice_carries_group_name(store) -> None:
    cfg = StewardConfig({"approval": {"auto_agree_group": True}})
    client = FakeClient()
    client.no_cache_only = True
    client.group_names[555] = "摸鱼群"
    svc, notifier = _make_service(store, client, cfg=cfg)

    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )

    assert "摸鱼群" in notifier.sent[0][1]


# ---------------- 群名解析（未加入的群不在协议端缓存里） ----------------


async def test_group_invite_notice_resolves_name_via_no_cache(store) -> None:
    client = FakeClient()
    client.no_cache_only = True  # 只有强刷才查得到——不带 no_cache 时群名恒为空
    client.group_names[555] = "摸鱼群"
    svc, notifier = _make_service(store, client)

    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )

    assert "摸鱼群" in notifier.sent[0][1]
    assert (await store.list_requests(status="pending"))[0].group_name == "摸鱼群"


async def test_group_invite_name_falls_back_to_tos_snapshot(store) -> None:
    """协议端彻底查不到时，用 Bot 上次待在该群时留下的群名快照兜底。"""
    await store.upsert_tos_reset("555", "111", "aiocqhttp", "老群名", "left", None, now=1000)
    client = FakeClient()
    client.fail_actions.add("get_group_info")
    svc, notifier = _make_service(store, client)

    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )

    assert "老群名" in notifier.sent[0][1]


async def test_group_invite_notice_marks_unknown_group_name(store) -> None:
    client = FakeClient()
    client.fail_actions.add("get_group_info")
    svc, notifier = _make_service(store, client)

    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )

    text = notifier.sent[0][1]
    assert "未知群名（555）" in text  # 不是含义不明的 "-"


async def test_friend_notice_keeps_dash_for_group_fields(store) -> None:
    svc, notifier = _make_service(store, FakeClient())

    await _queue_friend(svc, store)

    assert "群：-（-）" in notifier.sent[0][1]  # 好友申请与群无关，仍用 "-"


async def test_decide_result_text_includes_group_name(store) -> None:
    client = FakeClient()
    client.group_names[555] = "摸鱼群"
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )
    rid = (await store.list_requests(status="pending"))[0].id

    result = await svc.decide(rid, "approve", "10001", "command")

    assert "摸鱼群（555）" in result


async def test_auto_decision_notice_respects_source_cooldown(store) -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True}})
    now = {"t": 1000.0}
    svc, notifier = _make_service(store, FakeClient(), cfg=cfg, clock=lambda: now["t"])

    for flag in ("fg-1", "fg-2"):
        await svc.handle_request(
            FriendRequestEvent(user_id="30003", comment="", flag=flag), "111", "aiocqhttp"
        )
        now["t"] += 60  # 仍在默认 30 分钟冷却内

    assert len(notifier.sent) == 1  # 反复申请不刷屏（与待审通知共用同源闸门）
    assert len(await store.list_requests(status="rejected")) == 2  # 动作照做


async def test_auto_decision_failure_always_notifies(store) -> None:
    """失败要人介入，重试失败不能被冷却压掉。"""
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    client = FakeClient()
    client.fail_actions.add("set_friend_add_request")
    now = {"t": 1000.0}
    svc, notifier = _make_service(store, client, cfg=cfg, clock=lambda: now["t"])

    for flag in ("fg-1", "fg-2"):
        await svc.handle_request(
            FriendRequestEvent(user_id="30003", comment="", flag=flag), "111", "aiocqhttp"
        )
        now["t"] += 60

    assert len(notifier.sent) == 2
    assert all("自动同意失败" in text for _, text, _ in notifier.sent)


async def test_corrupt_payload_degrades_level_to_unknown(store) -> None:
    """payload 被写坏时只影响等级展示，不能让待审清单整体抛异常。"""
    rid = await store.insert_request(
        kind="friend", flag="fg-1", user_id="30003", nickname="小明", group_id=None,
        group_name="", comment="", self_id="111", platform_id="aiocqhttp",
        expires_at=2_000_000_000, payload="{坏掉的 JSON",
    )
    svc, _ = _make_service(store, FakeClient())

    text = await svc.list_pending_text()

    assert f"#{rid}" in text and "Lv.未知" in text


async def test_leave_proposal_receipt_names_the_group(store) -> None:
    """退群提议的裁决回执要带群名——只给群号，管理员分不清批的是哪个群。"""
    svc, _ = _make_service(store, FakeClient())
    rid = await _queue_proposal(store, kind=KIND_LEAVE_GROUP, group_id="100")
    svc.proposal_executor = FakeExecutor(result=None)

    result = await svc.decide(rid, "approve", "10001", "command")

    assert "测试群（100）" in result
