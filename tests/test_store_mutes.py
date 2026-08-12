"""core/store.py 的 mutes 表与提议查询单元测试（DESIGN §17.4 / §17.6）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.store import (
    MUTE_ACTIVE,
    MUTE_EXPIRED,
    MUTE_REVOKED,
    Store,
)

NOW = 1_700_000_000
HOUR = 3600


@pytest.fixture
async def s(tmp_path: Path):
    store = Store()
    await store.open(tmp_path / "steward.db")
    yield store
    await store.close()


async def _mute(store: Store, user_id: str = "10001", *, until: int = NOW + HOUR,
                created_by: str = "auto", now: int = NOW) -> int:
    return await store.insert_mute(
        user_id=user_id, tier="1h", until_ts=until, reason="连续辱骂",
        trigger_summary="（摘要）", created_by=created_by, now=now,
    )


# ---------------- 迁移 ----------------


async def test_migration_creates_mutes_and_payload_column(s: Store) -> None:
    assert await s.user_version() == 2
    cursor = await s.db.execute("SELECT COUNT(*) AS n FROM mutes")
    assert (await cursor.fetchone())["n"] == 0
    cursor = await s.db.execute("PRAGMA table_info(requests)")
    columns = {row["name"] for row in await cursor.fetchall()}
    assert "payload" in columns


async def test_migration_is_idempotent_across_reopen(tmp_path: Path) -> None:
    first = Store()
    await first.open(tmp_path / "steward.db")
    await first.close()
    second = Store()
    await second.open(tmp_path / "steward.db")  # 不得重复执行 V2 而报错
    assert await second.user_version() == 2
    await second.close()


# ---------------- 插入与查询 ----------------


async def test_insert_and_get_active_mute(s: Store) -> None:
    mute_id = await _mute(s)
    row = await s.get_active_mute("10001")
    assert row is not None
    assert row.id == mute_id
    assert row.status == MUTE_ACTIVE
    assert row.informed == 0
    assert row.tier == "1h"
    assert row.until_ts == NOW + HOUR
    assert row.created_by == "auto"
    assert row.revoked_by is None and row.revoked_at is None


async def test_get_active_mute_isolates_users(s: Store) -> None:
    await _mute(s, "10001")
    assert await s.get_active_mute("10002") is None


async def test_get_active_mute_prefers_latest_until(s: Store) -> None:
    await _mute(s, "10001", until=NOW + HOUR)
    await _mute(s, "10001", until=NOW + 5 * HOUR)
    row = await s.get_active_mute("10001")
    assert row is not None and row.until_ts == NOW + 5 * HOUR


# ---------------- CAS 语义 ----------------


async def test_cas_extend_only_lengthens(s: Store) -> None:
    mute_id = await _mute(s, until=NOW + HOUR)
    assert await s.cas_extend_mute(mute_id, NOW + 2 * HOUR) is True
    assert await s.cas_extend_mute(mute_id, NOW + HOUR) is False  # 更短，不生效
    row = await s.get_active_mute("10001")
    assert row is not None and row.until_ts == NOW + 2 * HOUR


async def test_cas_extend_rejects_non_active(s: Store) -> None:
    mute_id = await _mute(s)
    await s.cas_revoke_mute("10001", "admin1", now=NOW)
    assert await s.cas_extend_mute(mute_id, NOW + 10 * HOUR) is False


async def test_cas_mark_informed_succeeds_once(s: Store) -> None:
    mute_id = await _mute(s)
    assert await s.cas_mark_mute_informed(mute_id) is True
    assert await s.cas_mark_mute_informed(mute_id) is False  # 第二次抢不到
    row = await s.get_active_mute("10001")
    assert row is not None and row.informed == 1


async def test_cas_revoke_marks_operator_and_time(s: Store) -> None:
    await _mute(s)
    assert await s.cas_revoke_mute("10001", "admin1", now=NOW + 60) is True
    assert await s.cas_revoke_mute("10001", "admin1", now=NOW + 60) is False  # 已非 active
    rows = await s.list_mutes(status=MUTE_REVOKED)
    assert len(rows) == 1
    assert rows[0].revoked_by == "admin1"
    assert rows[0].revoked_at == NOW + 60
    assert await s.get_active_mute("10001") is None


async def test_expire_mutes_only_hits_due_active_rows(s: Store) -> None:
    await _mute(s, "10001", until=NOW + HOUR)
    await _mute(s, "10002", until=NOW - 1)
    await _mute(s, "10003", until=NOW)  # until == now 视为已到期
    assert await s.expire_mutes(NOW) == 2
    assert await s.expire_mutes(NOW) == 0  # 幂等
    assert {r.user_id for r in await s.list_mutes(status=MUTE_EXPIRED)} == {"10002", "10003"}
    assert await s.get_active_mute("10001") is not None


# ---------------- 列表与熔断计数 ----------------


async def test_list_mutes_filters_and_orders(s: Store) -> None:
    await _mute(s, "10001", until=NOW + HOUR)
    await _mute(s, "10002", until=NOW + 5 * HOUR)
    rows = await s.list_mutes()
    assert [r.user_id for r in rows] == ["10002", "10001"]  # until_ts DESC
    assert await s.list_mutes(status=MUTE_REVOKED) == []


async def test_count_mutes_since_window_and_creator(s: Store) -> None:
    await _mute(s, "10001", now=NOW - 7200)   # 2 小时前
    await _mute(s, "10002", now=NOW - 600)    # 10 分钟前
    await _mute(s, "10003", now=NOW - 60, created_by="webui:admin")
    assert await s.count_mutes_since(NOW - 3600) == 1          # 仅统计 auto
    assert await s.count_mutes_since(NOW - 86400) == 2
    assert await s.count_mutes_since(NOW - 3600, created_by="webui:admin") == 1


# ---------------- requests.payload 与 last_request ----------------


async def test_insert_request_stores_payload(s: Store) -> None:
    request_id = await s.insert_request(
        kind="leave_group", flag="", user_id="", nickname="", group_id="1001",
        group_name="测试群", comment="持续骚扰", self_id="9000", platform_id="aiocq",
        expires_at=NOW + 72 * HOUR, payload='{"tier": ""}', now=NOW,
    )
    row = await s.get_request(request_id)
    assert row is not None and row.payload == '{"tier": ""}'


async def test_insert_request_payload_defaults_to_empty(s: Store) -> None:
    request_id = await s.insert_request(
        kind="friend", flag="f1", user_id="10001", nickname="n", group_id=None,
        group_name="", comment="", self_id="9000", platform_id="aiocq",
        expires_at=NOW + HOUR, now=NOW,
    )
    row = await s.get_request(request_id)
    assert row is not None and row.payload == ""


async def test_last_request_filters_by_kind_target_and_status(s: Store) -> None:
    first = await s.insert_request(
        kind="leave_group", flag="", user_id="", nickname="", group_id="1001",
        group_name="", comment="", self_id="9000", platform_id="aiocq",
        expires_at=NOW + HOUR, now=NOW,
    )
    await s.finalize_request(first, "rejected", "管理员驳回", now=NOW + 10)
    second = await s.insert_request(
        kind="leave_group", flag="", user_id="", nickname="", group_id="1002",
        group_name="", comment="", self_id="9000", platform_id="aiocq",
        expires_at=NOW + HOUR, now=NOW + 20,
    )
    hit = await s.last_request("leave_group", group_id="1001", self_id="9000",
                               statuses=("rejected",))
    assert hit is not None and hit.id == first
    assert await s.last_request("leave_group", group_id="1001", self_id="9000",
                                statuses=("pending",)) is None
    pending = await s.last_request("leave_group", group_id="1002", self_id="9000",
                                   statuses=("pending", "processing"))
    assert pending is not None and pending.id == second


async def test_last_request_without_status_filter_takes_latest(s: Store) -> None:
    await s.insert_request(
        kind="mute_user", flag="", user_id="10001", nickname="", group_id=None,
        group_name="", comment="", self_id="9000", platform_id="aiocq",
        expires_at=NOW + HOUR, now=NOW,
    )
    latest = await s.insert_request(
        kind="mute_user", flag="", user_id="10001", nickname="", group_id=None,
        group_name="", comment="", self_id="9000", platform_id="aiocq",
        expires_at=NOW + HOUR, now=NOW + 5,
    )
    row = await s.last_request("mute_user", user_id="10001")
    assert row is not None and row.id == latest
