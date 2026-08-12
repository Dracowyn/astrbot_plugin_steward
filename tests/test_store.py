"""core/store.py 单元测试：临时库测建表迁移 / CRUD / CAS / 清理（DESIGN §15）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.store import Store


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


async def test_open_creates_schema_and_sets_user_version(tmp_path: Path) -> None:
    s = Store()
    await s.open(tmp_path / "steward.db")
    assert await s.user_version() == 1
    await s.close()
    # 二次 open 幂等：迁移不重跑、不报"表已存在"
    s2 = Store()
    await s2.open(tmp_path / "steward.db")
    assert await s2.user_version() == 1
    await s2.close()


async def test_wal_mode_enabled(store: Store) -> None:
    cursor = await store.db.execute("PRAGMA journal_mode")
    row = await cursor.fetchone()
    assert row[0].lower() == "wal"


async def test_all_tables_created(store: Store) -> None:
    cursor = await store.db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    )
    names = {row["name"] for row in await cursor.fetchall()}
    assert {"meta", "tos_status", "requests", "blacklist", "group_events", "audit_log"} <= names


async def test_meta_roundtrip(store: Store) -> None:
    assert await store.get_meta("bootstrapped:10001") is None
    await store.set_meta("bootstrapped:10001", "1")
    assert await store.get_meta("bootstrapped:10001") == "1"
    await store.set_meta("bootstrapped:10001", "2")  # 覆盖写
    assert await store.get_meta("bootstrapped:10001") == "2"


# ---------------- tos_status ----------------


async def test_upsert_tos_reset_and_get(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "测试群", "pending", 1000, now=100)
    row = await store.get_tos("g1", "bot1")
    assert row is not None
    assert row.status == "pending"
    assert row.status_source == "event"
    assert row.joined_at == 100
    assert row.deadline == 1000
    assert row.reminded == 0
    assert await store.get_tos("g1", "bot2") is None  # self_id 隔离


async def test_upsert_tos_reset_clears_stale_fields(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "测试群", "pending", 1000, now=100)
    ok = await store.cas_update_tos_status(
        "g1", "bot1", "pending", "agreed", agreed_by="123", reminded=1
    )
    assert ok is True
    # 退群重入：整行重置，不残留 agreed_by / reminded（DESIGN §6.2）
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "测试群2", "pending", 2000, now=200)
    row = await store.get_tos("g1", "bot1")
    assert row is not None
    assert row.status == "pending"
    assert row.agreed_by is None
    assert row.reminded == 0
    assert row.joined_at == 200
    assert row.group_name == "测试群2"


async def test_cas_update_tos_status_rejects_wrong_expect(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "", "pending", None)
    assert await store.cas_update_tos_status("g1", "bot1", "pending", "agreed") is True
    # 已是 agreed，按 pending 前置状态 CAS 必须失败（同意 vs 超时退群竞态，DESIGN §4.3）
    assert await store.cas_update_tos_status("g1", "bot1", "pending", "left") is False
    row = await store.get_tos("g1", "bot1")
    assert row is not None and row.status == "agreed"


async def test_cas_update_tos_status_rejects_illegal_field(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "", "pending", None)
    with pytest.raises(ValueError):
        await store.cas_update_tos_status("g1", "bot1", "pending", "agreed", status="hack")


async def test_list_tos_filters(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "", "pending", None)
    await store.upsert_tos_reset("g2", "bot1", "aiocqhttp", "", "agreed", None)
    await store.upsert_tos_reset("g3", "bot2", "aiocqhttp", "", "pending", None)
    assert len(await store.list_tos()) == 3
    assert len(await store.list_tos(self_id="bot1")) == 2
    assert [r.group_id for r in await store.list_tos(status="pending")] == ["g1", "g3"]
    assert [r.group_id for r in await store.list_tos(self_id="bot2", status="pending")] == ["g3"]
