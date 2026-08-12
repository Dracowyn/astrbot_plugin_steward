"""core/proposals.py 单元测试：退群/屏蔽提议提交与执行（DESIGN §17.6）。"""

from __future__ import annotations

import json

from core import texts
from core.approval import KIND_LEAVE_GROUP, KIND_MUTE_USER
from core.config import StewardConfig
from core.mute import DISABLED_TEXT, PROTECTED_TEXT
from core.proposals import (
    AUDIT_EXECUTE,
    AUDIT_LEAVE_PROPOSAL,
    MUTE_MISSING_TEXT,
    PROTECTED_GROUP_TEXT,
    ProposalService,
)
from core.roster import BatchResult
from core.store import RequestRow, Store

# ---------------- fakes ----------------


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text, escalate_to_admins))


class FakeRoster:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.result = BatchResult(ok=["100"])

    async def leave_groups(self, self_id: str, group_ids: list[str]) -> BatchResult:
        self.calls.append((self_id, list(group_ids)))
        return self.result


class FakeTos:
    def __init__(self) -> None:
        self.mark_left_calls: list[dict] = []

    async def mark_left(
        self, group_id: str, self_id: str, *, operator: str, source: str, now: int | None = None
    ) -> bool:
        self.mark_left_calls.append(
            {"group_id": group_id, "self_id": self_id, "operator": operator, "source": source}
        )
        return True


class FakeMute:
    def __init__(self) -> None:
        self.force_mute_calls: list[dict] = []
        self.result = "已终止与该用户的对话"

    async def force_mute(
        self,
        user_id: str,
        tier_raw: str,
        reason: str,
        *,
        trigger_summary: str = "",
        operator: str,
        now: int | None = None,
    ) -> str:
        self.force_mute_calls.append(
            {
                "user_id": user_id,
                "tier": tier_raw,
                "reason": reason,
                "trigger_summary": trigger_summary,
                "operator": operator,
            }
        )
        return self.result


def _make_service(
    store: Store,
    *,
    cfg: StewardConfig | None = None,
    protected: tuple[str, ...] = (),
    clock=None,
    roster: FakeRoster | None = None,
    tos: FakeTos | None = None,
):
    notifier = FakeNotifier()
    cfg = cfg or StewardConfig({"autonomy": {"enabled": True}})
    roster = roster or FakeRoster()
    tos = tos or FakeTos()
    svc = ProposalService(
        store,
        cfg,
        notifier,
        roster,
        tos,
        lambda gid: gid in protected,
        clock=clock or (lambda: 1_700_000_000.0),
    )
    return svc, notifier, roster, tos


async def _insert_row(
    store: Store,
    *,
    kind: str,
    group_id: str = "",
    user_id: str = "",
    self_id: str = "111",
    platform_id: str = "aiocqhttp",
    payload: str = "{}",
) -> RequestRow:
    rid = await store.insert_request(
        kind=kind,
        flag="",
        user_id=user_id,
        nickname="",
        group_id=group_id or None,
        group_name="",
        comment="",
        self_id=self_id,
        platform_id=platform_id,
        expires_at=2_000_000_000,
        payload=payload,
    )
    row = await store.get_request(rid)
    assert row is not None
    return row


# ==================== 退群提议 ====================


async def test_propose_leave_disabled_switches(store: Store) -> None:
    svc, _, _, _ = _make_service(store, cfg=StewardConfig({"autonomy": {"enabled": False}}))
    result = await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="话题不合适",
    )
    assert result == DISABLED_TEXT
    assert await store.list_requests() == []

    svc2, _, _, _ = _make_service(
        store,
        cfg=StewardConfig({"autonomy": {"enabled": True, "leave_proposal_enabled": False}}),
    )
    result2 = await svc2.propose_leave_group(
        group_id="101", self_id="111", platform_id="aiocqhttp",
        group_name="测试群2", reason="话题不合适",
    )
    assert result2 == DISABLED_TEXT
    assert await store.list_requests() == []


async def test_propose_leave_refuses_manage_group(store: Store) -> None:
    svc, notifier, _, _ = _make_service(store, protected=("100",))
    result = await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="管理群", reason="话题不合适",
    )
    assert result == PROTECTED_GROUP_TEXT
    assert await store.list_requests() == []
    assert notifier.sent == []


async def test_propose_leave_inserts_request_with_payload(store: Store) -> None:
    now = 1_700_000_000
    svc, _, _, _ = _make_service(store, clock=lambda: now)
    result = await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="话题不合适", trigger_summary="连续多条辱骂",
    )
    rows = await store.list_requests()
    assert len(rows) == 1
    row = rows[0]
    assert f"#{row.id}" in result
    assert row.kind == KIND_LEAVE_GROUP
    assert row.flag == ""
    assert row.user_id == ""
    assert row.group_id == "100"
    assert row.self_id == "111"
    assert row.platform_id == "aiocqhttp"
    assert row.expires_at == now + StewardConfig({}).approval.flag_ttl_hours * 3600
    payload = json.loads(row.payload)
    assert payload["reason"] == "话题不合适"
    assert payload["trigger_summary"] == "连续多条辱骂"


async def test_propose_leave_truncates_untrusted_text(store: Store) -> None:
    svc, _, _, _ = _make_service(store)
    await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="群" * 300, reason="理" * 600,
    )
    row = (await store.list_requests())[0]
    assert len(row.group_name) <= texts.GROUP_NAME_LIMIT
    assert len(row.comment) <= texts.COMMENT_LIMIT


async def test_propose_leave_notifies_admins(store: Store) -> None:
    svc, notifier, _, _ = _make_service(store)
    await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="话题不合适",
    )
    assert len(notifier.sent) == 1
    category, text, _escalate = notifier.sent[0]
    assert category == "autonomy"
    row = (await store.list_requests())[0]
    assert f"#{row.id}" in text and "100" in text


async def test_propose_leave_writes_audit(store: Store) -> None:
    svc, _, _, _ = _make_service(store)
    await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="话题不合适",
    )
    logs = await store.list_audit(action=AUDIT_LEAVE_PROPOSAL)
    assert len(logs) == 1


async def test_propose_leave_dedups_pending(store: Store) -> None:
    svc, _, _, _ = _make_service(store)
    await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="话题不合适",
    )
    row = (await store.list_requests())[0]
    second = await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="又一次",
    )
    assert f"#{row.id}" in second
    assert "已有待审" in second
    assert len(await store.list_requests(status="pending")) == 1


async def test_propose_leave_respects_reject_cooldown(store: Store) -> None:
    now = {"t": 1_700_000_000}
    svc, _, _, _ = _make_service(store, clock=lambda: now["t"])
    await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="第一次",
    )
    row = (await store.list_requests())[0]
    await store.finalize_request(row.id, "rejected", "管理员拒绝", now=now["t"])

    result = await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="第二次",
    )
    assert "驳回" in result
    assert len(await store.list_requests()) == 1  # 冷却期内未插入新行

    now["t"] += 24 * 3600 + 1  # proposal_cooldown_hours 默认 24
    third = await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="测试群", reason="第三次",
    )
    assert "已提交退群提议" in third
    assert len(await store.list_requests()) == 2


async def test_propose_leave_cooldown_is_per_group(store: Store) -> None:
    now = {"t": 1_700_000_000}
    svc, _, _, _ = _make_service(store, clock=lambda: now["t"])
    await svc.propose_leave_group(
        group_id="100", self_id="111", platform_id="aiocqhttp",
        group_name="群A", reason="第一次",
    )
    row_a = (await store.list_requests())[0]
    await store.finalize_request(row_a.id, "rejected", "拒绝", now=now["t"])

    result_b = await svc.propose_leave_group(
        group_id="200", self_id="111", platform_id="aiocqhttp",
        group_name="群B", reason="第一次",
    )
    assert "已提交退群提议" in result_b


# ==================== 屏蔽提议 ====================


async def test_propose_mute_inserts_request_with_tier_in_payload(store: Store) -> None:
    svc, _, _, _ = _make_service(store)
    result = await svc.propose_mute(
        user_id="30003", tier="24h", reason="持续骚扰",
        trigger_summary="连续多条", limit_text="已达每小时上限 3",
        self_id="111", platform_id="aiocqhttp",
    )
    row = (await store.list_requests())[0]
    assert f"#{row.id}" in result
    assert row.kind == KIND_MUTE_USER
    assert row.user_id == "30003"
    payload = json.loads(row.payload)
    assert payload["tier"] == "24h"
    assert payload["limit_text"] == "已达每小时上限 3"


async def test_propose_mute_notifies_with_limit_text(store: Store) -> None:
    svc, notifier, _, _ = _make_service(store)
    await svc.propose_mute(
        user_id="30003", tier="24h", reason="持续骚扰",
        trigger_summary="连续多条", limit_text="已达每小时上限 3",
        self_id="111", platform_id="aiocqhttp",
    )
    assert len(notifier.sent) == 1
    category, text, _escalate = notifier.sent[0]
    assert category == "autonomy"
    assert "已达每小时上限 3" in text


# ==================== 执行 ====================


async def test_execute_leave_group_approve_calls_roster_and_marks_left(store: Store) -> None:
    roster = FakeRoster()
    roster.result = BatchResult(ok=["100"])
    tos = FakeTos()
    svc, _, _, _ = _make_service(store, roster=roster, tos=tos)
    row = await _insert_row(store, kind=KIND_LEAVE_GROUP, group_id="100", self_id="111")

    result = await svc.execute(row, True)

    assert result is None
    assert roster.calls == [("111", ["100"])]
    assert len(tos.mark_left_calls) == 1
    assert tos.mark_left_calls[0]["group_id"] == "100"
    assert tos.mark_left_calls[0]["self_id"] == "111"


async def test_execute_leave_group_failure_returns_error(store: Store) -> None:
    roster = FakeRoster()
    roster.result = BatchResult(failed=[("100", "账号 111 不在线")])
    tos = FakeTos()
    svc, _, _, _ = _make_service(store, roster=roster, tos=tos)
    row = await _insert_row(store, kind=KIND_LEAVE_GROUP, group_id="100", self_id="111")

    result = await svc.execute(row, True)

    assert result is not None
    assert "失败" in result
    assert tos.mark_left_calls == []


async def test_execute_leave_group_reject_is_noop(store: Store) -> None:
    roster = FakeRoster()
    tos = FakeTos()
    svc, _, _, _ = _make_service(store, roster=roster, tos=tos)
    row = await _insert_row(store, kind=KIND_LEAVE_GROUP, group_id="100", self_id="111")

    result = await svc.execute(row, False)

    assert result is None
    assert roster.calls == []
    assert tos.mark_left_calls == []


async def test_execute_mute_user_approve_calls_force_mute(store: Store) -> None:
    mute = FakeMute()
    svc, _, _, _ = _make_service(store)
    svc.mute = mute
    payload = json.dumps({"tier": "24h", "reason": "持续骚扰", "trigger_summary": "连续多条"})
    row = await _insert_row(store, kind=KIND_MUTE_USER, user_id="30003", payload=payload)

    result = await svc.execute(row, True)

    assert result is None
    assert len(mute.force_mute_calls) == 1
    call = mute.force_mute_calls[0]
    assert call["user_id"] == "30003"
    assert call["tier"] == "24h"
    assert call["operator"] == f"approval:{row.id}"


async def test_execute_mute_user_without_mute_service_returns_error(store: Store) -> None:
    svc, _, _, _ = _make_service(store)  # svc.mute 未注入，默认 None
    row = await _insert_row(store, kind=KIND_MUTE_USER, user_id="30003", payload="{}")

    result = await svc.execute(row, True)

    assert result == MUTE_MISSING_TEXT


async def test_execute_mute_respects_force_mute_protected_result(store: Store) -> None:
    """M-2：force_mute 命中防自锁时返回 PROTECTED_TEXT，_execute_mute 必须把它
    当失败传回——否则 decide() 会落 approved 并回执"已同意"，但 mutes 表其实
    没有新行，管理员会被误导。"""
    mute = FakeMute()
    mute.result = PROTECTED_TEXT
    svc, _, _, _ = _make_service(store)
    svc.mute = mute
    payload = json.dumps({"tier": "24h", "reason": "持续骚扰"})
    row = await _insert_row(store, kind=KIND_MUTE_USER, user_id="30003", payload=payload)

    result = await svc.execute(row, True)

    assert result == PROTECTED_TEXT
    assert len(mute.force_mute_calls) == 1  # 仍然调用了 force_mute（只是结果不算成功）
    logs = await store.list_audit(action=AUDIT_EXECUTE)
    assert logs == []  # 失败路径不写"已执行"审计（避免与失败回执矛盾）


async def test_execute_mute_success_result_still_writes_audit(store: Store) -> None:
    """回归：force_mute 正常成功（含幂等刷新）时行为不变，仍返回 None 并写审计。"""
    mute = FakeMute()
    svc, _, _, _ = _make_service(store)
    svc.mute = mute
    payload = json.dumps({"tier": "24h", "reason": "持续骚扰"})
    row = await _insert_row(store, kind=KIND_MUTE_USER, user_id="30003", payload=payload)

    result = await svc.execute(row, True)

    assert result is None
    logs = await store.list_audit(action=AUDIT_EXECUTE)
    assert len(logs) == 1


async def test_execute_leave_rechecks_protected_group_at_execution_time(store: Store) -> None:
    """M-3：manage_group 的防自锁只在提议创建时做过一次；管理员事后把 manage_group
    改指到这个群、再批准这条旧提议时，执行点必须再复查一次，与 force_mute 的执行
    点复查对等，否则审批群可能被"隔代"退掉。"""
    roster = FakeRoster()
    tos = FakeTos()
    svc, _, _, _ = _make_service(store, protected=("100",), roster=roster, tos=tos)
    row = await _insert_row(store, kind=KIND_LEAVE_GROUP, group_id="100", self_id="111")

    result = await svc.execute(row, True)

    assert result == PROTECTED_GROUP_TEXT
    assert roster.calls == []  # 从未调用退群 API
    assert tos.mark_left_calls == []


async def test_execute_unknown_kind_returns_error(store: Store) -> None:
    svc, _, _, _ = _make_service(store)
    row = await _insert_row(store, kind="friend", user_id="30003")

    result = await svc.execute(row, True)

    assert result is not None


async def test_describe_renders_both_proposal_kinds(store: Store) -> None:
    svc, _, _, _ = _make_service(store)
    leave_payload = json.dumps({"reason": "话" * 100})
    leave_row = await _insert_row(
        store, kind=KIND_LEAVE_GROUP, group_id="100", payload=leave_payload
    )
    mute_payload = json.dumps({"tier": "24h", "reason": "骚扰"})
    mute_row = await _insert_row(
        store, kind=KIND_MUTE_USER, user_id="30003", payload=mute_payload
    )

    leave_text = svc.describe(leave_row)
    mute_text = svc.describe(mute_row)

    assert f"#{leave_row.id}" in leave_text and "100" in leave_text
    assert f"#{mute_row.id}" in mute_text and "30003" in mute_text and "24h" in mute_text
    assert len(leave_text) < len(leave_payload)  # reason 经 truncate_untrusted 截断（60 上限）
