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
