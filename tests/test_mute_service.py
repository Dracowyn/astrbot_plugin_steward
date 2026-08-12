"""MuteService 副作用层单元测试（DESIGN §17.3–§17.5）。"""

from __future__ import annotations

import asyncio
import logging

from core.mute import (
    DISABLED_TEXT,
    PROPOSALS_MISSING_TEXT,
    PROTECTED_TEXT,
    REASON_LIMIT,
    SUMMARY_LIMIT,
    format_until,
)
from core.store import Store

NOW = 1_700_000_000
SELF_ID = "9000"
PLATFORM_ID = "aiocq"


# ---------------- 开关与护栏 ----------------


async def test_terminate_returns_disabled_when_autonomy_off(store: Store, make_mute_service, fake_notifier):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": False}})
    # Act
    result = await svc.terminate(
        "10001", "1h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    assert result == DISABLED_TEXT
    assert await store.get_active_mute("10001") is None
    assert fake_notifier.sent == []


async def test_terminate_returns_disabled_when_terminate_off(store: Store, make_mute_service, fake_notifier):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "terminate_enabled": False}})
    # Act
    result = await svc.terminate(
        "10001", "1h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    assert result == DISABLED_TEXT
    assert await store.get_active_mute("10001") is None
    assert fake_notifier.sent == []


async def test_terminate_refuses_protected_user(store: Store, make_mute_service, fake_notifier):
    # Arrange
    svc = make_mute_service(protected=("42",))
    # Act
    result = await svc.terminate(
        "42", "1h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    assert result == PROTECTED_TEXT
    assert await store.get_active_mute("42") is None
    assert fake_notifier.sent == []


# ---------------- 正常屏蔽 ----------------


async def test_terminate_creates_mute_with_resolved_tier(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    # Act
    await svc.terminate(
        "10001", "24h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    row = await store.get_active_mute("10001")
    assert row is not None
    assert row.tier == "24h"
    assert row.until_ts == NOW + 24 * 3600
    assert row.status == "active"
    assert row.informed == 0
    assert row.created_by == "auto"


async def test_terminate_illegal_tier_falls_back_to_smallest(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    # Act
    await svc.terminate(
        "10001", "永久", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    row = await store.get_active_mute("10001")
    assert row is not None
    assert row.tier == "1h"


async def test_terminate_truncates_reason_and_summary(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    reason = "\x07" + "长" * 900
    summary = "\x07" + "摘" * 900
    # Act
    await svc.terminate(
        "10001", "1h", reason, self_id=SELF_ID, platform_id=PLATFORM_ID,
        trigger_summary=summary, now=NOW,
    )
    # Assert
    row = await store.get_active_mute("10001")
    assert row is not None
    assert len(row.reason) == REASON_LIMIT
    assert row.reason.endswith("…")
    assert "\x07" not in row.reason
    assert len(row.trigger_summary) == SUMMARY_LIMIT
    assert row.trigger_summary.endswith("…")
    assert "\x07" not in row.trigger_summary


async def test_terminate_notifies_admins_with_escalation(store: Store, make_mute_service, fake_notifier):
    # Arrange
    svc = make_mute_service()
    # Act
    await svc.terminate(
        "10001", "1h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    assert len(fake_notifier.sent) == 1
    text, category, escalate = fake_notifier.sent[0]
    assert category == "autonomy"
    assert escalate is True
    assert "10001" in text
    assert "1h" in text
    assert format_until(NOW + 3600) in text


async def test_terminate_writes_audit(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    # Act
    await svc.terminate(
        "10001", "1h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    # Assert
    audits = await store.list_audit()
    assert any(
        a.action == "auto_mute" and a.source == "llm" and a.target == "user:10001"
        for a in audits
    )


async def test_terminate_returns_human_readable_result(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    # Act
    result = await svc.terminate(
        "10001", "1h", "辱骂", self_id=SELF_ID, platform_id=PLATFORM_ID,
        trigger_summary="机密触发内容XYZ", now=NOW,
    )
    # Assert
    assert "1h" in result
    assert format_until(NOW + 3600) in result
    assert "机密触发内容XYZ" not in result


# ---------------- 幂等刷新 ----------------


async def test_terminate_twice_extends_until_and_skips_notify(store: Store, make_mute_service, fake_notifier):
    # Arrange
    svc = make_mute_service()
    # Act
    await svc.terminate(
        "10001", "1h", "辱骂1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    await svc.terminate(
        "10001", "24h", "辱骂2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 60
    )
    # Assert
    rows = await store.list_mutes()
    assert len(rows) == 1
    assert rows[0].until_ts == NOW + 60 + 24 * 3600  # 第二次调用发生在 NOW+60
    assert len(fake_notifier.sent) == 1
    audits = await store.list_audit()
    assert audits[0].action == "mute_refresh"  # DESC 排序，最近一条即第二次操作产生的审计


async def test_terminate_twice_shorter_keeps_longer_until(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    # Act
    await svc.terminate(
        "10001", "24h", "辱骂1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    await svc.terminate(
        "10001", "1h", "辱骂2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 60
    )
    # Assert
    row = await store.get_active_mute("10001")
    assert row is not None
    assert row.until_ts == NOW + 24 * 3600


async def test_refresh_does_not_count_toward_rate_limit(store: Store, make_mute_service, fake_proposals):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "hourly_limit": 1}})
    svc.proposals = fake_proposals
    # Act
    await svc.terminate(
        "10001", "1h", "辱骂1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW
    )
    result = await svc.terminate(
        "10001", "1h", "辱骂2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 60
    )
    # Assert
    assert fake_proposals.mute_calls == []
    assert result != fake_proposals.result


# ---------------- 熔断降级 ----------------


async def test_rate_limit_hourly_degrades_to_proposal(store: Store, make_mute_service, fake_proposals):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "hourly_limit": 2, "daily_limit": 0}})
    svc.proposals = fake_proposals
    # Act
    await svc.terminate("10001", "1h", "r1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    await svc.terminate("10002", "1h", "r2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 1)
    result = await svc.terminate("10003", "1h", "r3", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 2)
    # Assert
    assert await store.get_active_mute("10003") is None
    assert len(fake_proposals.mute_calls) == 1
    assert "limit_text" in fake_proposals.mute_calls[0]
    assert result == fake_proposals.result


async def test_rate_limit_daily_degrades_to_proposal(store: Store, make_mute_service, fake_proposals):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "hourly_limit": 0, "daily_limit": 2}})
    svc.proposals = fake_proposals
    # Act
    await svc.terminate("10001", "1h", "r1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    await svc.terminate("10002", "1h", "r2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 1)
    result = await svc.terminate("10003", "1h", "r3", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 2)
    # Assert
    assert await store.get_active_mute("10003") is None
    assert len(fake_proposals.mute_calls) == 1
    assert "limit_text" in fake_proposals.mute_calls[0]
    assert result == fake_proposals.result


async def test_degraded_proposal_escalates_alert(
    store: Store, make_mute_service, fake_notifier, fake_proposals
):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "hourly_limit": 1, "daily_limit": 0}})
    svc.proposals = fake_proposals
    # Act
    await svc.terminate("10001", "1h", "r1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    await svc.terminate("10002", "1h", "r2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 1)
    # Assert
    alerts = [s for s in fake_notifier.sent if s[1] == "autonomy_alert"]
    assert len(alerts) == 1
    assert alerts[0][2] is True
    audits = [a.action for a in await store.list_audit()]
    assert "mute_proposal" in audits


async def test_degrade_without_proposals_injected_logs_error(store: Store, make_mute_service, caplog):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "hourly_limit": 1, "daily_limit": 0}})
    await svc.terminate("10001", "1h", "r1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    # Act
    with caplog.at_level(logging.ERROR):
        result = await svc.terminate(
            "10002", "1h", "r2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW + 1
        )
    # Assert
    assert result == PROPOSALS_MISSING_TEXT
    assert await store.get_active_mute("10002") is None
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


async def test_force_mute_bypasses_rate_limit(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service({"autonomy": {"enabled": True, "hourly_limit": 1, "daily_limit": 0}})
    await svc.terminate("10001", "1h", "r1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    # Act
    await svc.force_mute("10002", "1h", "r2", operator="approval:5", now=NOW + 1)
    # Assert
    row = await store.get_active_mute("10002")
    assert row is not None
    assert row.created_by == "approval:5"


# ---------------- 并发（M-6：check-then-act 竞态） ----------------


async def test_concurrent_terminate_same_user_creates_only_one_active_mute(
    store: Store, make_mute_service, fake_notifier
):
    """M-6：_try_refresh（读"是否已 active"）与 _create_mute（写入）之间跨了多个
    await；两个并发请求（同一用户在群聊与私聊几乎同时触发终止）曾经可以都判定
    "无 active" 并各插一行，导致双倍扣配额、双倍通知。加锁后应串行化为
    "先到者创建、后到者幂等刷新"。"""
    svc = make_mute_service()
    await asyncio.gather(
        svc.terminate("10001", "1h", "辱骂1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW),
        svc.terminate("10001", "1h", "辱骂2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW),
    )
    rows = await store.list_mutes()
    assert len(rows) == 1  # 而非两条 active 行
    audits = [a.action for a in await store.list_audit()]
    assert audits.count("auto_mute") == 1  # 只扣一次熔断配额
    assert audits.count("mute_refresh") == 1  # 后到者走幂等刷新分支
    assert len(fake_notifier.sent) == 1  # 只通知一次管理员


async def test_concurrent_terminate_and_force_mute_same_user_no_duplicate(
    store: Store, make_mute_service
):
    """并发场景不止 LLM 路径内部——terminate()（LLM 触发）与 force_mute()
    （提议批准/WebUI 手动下发）也可能几乎同时命中同一用户，同样必须互斥。"""
    svc = make_mute_service()
    await asyncio.gather(
        svc.terminate("20002", "1h", "r1", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW),
        svc.force_mute("20002", "1h", "r2", operator="approval:1", now=NOW),
    )
    rows = await store.list_mutes()
    assert len(rows) == 1


# ---------------- inform 与拦截 ----------------


async def test_check_blocked_returns_none_when_not_muted(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    # Act / Assert
    assert await svc.check_blocked("10001", now=NOW) is None
    await svc.terminate("10001", "1h", "r", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    svc_disabled = make_mute_service({"autonomy": {"enabled": False}})
    assert await svc_disabled.check_blocked("10001", now=NOW) is None


async def test_check_blocked_informs_once_then_silent(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    await svc.terminate("10001", "1h", "r", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    # Act
    first = await svc.check_blocked("10001", now=NOW + 10)
    second = await svc.check_blocked("10001", now=NOW + 20)
    # Assert
    assert first
    assert format_until(NOW + 3600) in first
    assert second == ""
    row = await store.get_active_mute("10001")
    assert row is not None
    assert row.informed == 1


async def test_check_blocked_expires_due_row_inline(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    await svc.terminate("10001", "1h", "r", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    # Act
    result = await svc.check_blocked("10001", now=NOW + 3600 + 1)
    # Assert
    assert result is None
    assert await store.get_active_mute("10001") is None
    rows = await store.list_mutes()
    assert rows[0].status == "expired"


# ---------------- 撤销与 tick ----------------


async def test_revoke_and_tick_expire_with_audit(store: Store, make_mute_service):
    # Arrange
    svc = make_mute_service()
    await svc.terminate("10001", "1h", "r", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)

    # Act: 撤销成功
    revoked = await svc.revoke("10001", "webui:admin", "webui")
    # Assert
    assert revoked is True
    assert await store.get_active_mute("10001") is None
    audits = [a.action for a in await store.list_audit()]
    revoke_count = audits.count("mute_revoke")
    assert revoke_count == 1

    # Act: 撤销未命中不写审计
    missed = await svc.revoke("99999", "webui:admin", "webui")
    # Assert
    assert missed is False
    audits_after = [a.action for a in await store.list_audit()]
    assert audits_after.count("mute_revoke") == revoke_count

    # Act: tick 到期清理
    await svc.terminate("10002", "1h", "r2", self_id=SELF_ID, platform_id=PLATFORM_ID, now=NOW)
    await svc.tick(NOW + 3600 + 1)
    # Assert
    row_10002 = next(r for r in await store.list_mutes() if r.user_id == "10002")
    assert row_10002.status == "expired"
    audits_expire = [a.action for a in await store.list_audit()]
    expire_count = audits_expire.count("mute_expire")
    assert expire_count == 1

    # Act: 无到期行时 tick 不写审计
    await svc.tick(NOW + 3600 + 2)
    # Assert
    audits_final = [a.action for a in await store.list_audit()]
    assert audits_final.count("mute_expire") == expire_count
