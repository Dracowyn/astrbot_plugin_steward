"""core/accounts.py 单元测试：登记 / 幂等 / 持久化恢复 / 损坏容错。"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from core.accounts import AccountRegistry, load_accounts_snapshot
from core.store import Store


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


async def test_register_and_get(store: Store) -> None:
    reg = AccountRegistry(store)
    assert await reg.get_platform_id("10001") is None
    await reg.register("10001", "aiocqhttp")
    assert await reg.get_platform_id("10001") == "aiocqhttp"


async def test_register_idempotent_and_persistent(tmp_path: Path) -> None:
    db = tmp_path / "steward.db"
    s1 = Store()
    await s1.open(db)
    reg1 = AccountRegistry(s1)
    await reg1.register("10001", "aiocqhttp")
    await reg1.register("10001", "aiocqhttp")  # 幂等：不报错、不重复
    await s1.close()
    s2 = Store()
    await s2.open(db)
    reg2 = AccountRegistry(s2)  # 新实例：从 meta 表恢复
    assert await reg2.get_platform_id("10001") == "aiocqhttp"
    await s2.close()


async def test_list_accounts_sorted(store: Store) -> None:
    reg = AccountRegistry(store)
    await reg.register("20002", "aiocqhttp_b")
    await reg.register("10001", "aiocqhttp_a")
    assert await reg.list_accounts() == [
        ("10001", "aiocqhttp_a"),
        ("20002", "aiocqhttp_b"),
    ]


async def test_register_updates_platform_id(store: Store) -> None:
    reg = AccountRegistry(store)
    await reg.register("10001", "old_platform")
    await reg.register("10001", "new_platform")  # 协议端迁移：覆盖更新
    assert await reg.get_platform_id("10001") == "new_platform"


async def test_corrupt_meta_json_falls_back_to_empty(store: Store, caplog) -> None:
    await store.set_meta("accounts", "{not json")
    reg = AccountRegistry(store)
    with caplog.at_level(logging.WARNING):
        assert await reg.list_accounts() == []
    assert any("accounts" in r.getMessage() for r in caplog.records)
    await reg.register("10001", "aiocqhttp")  # 损坏后仍可正常登记
    assert await reg.get_platform_id("10001") == "aiocqhttp"


async def test_load_accounts_snapshot_reads_fresh(store: Store) -> None:
    assert await load_accounts_snapshot(store) == {}
    reg = AccountRegistry(store)
    await reg.register("10001", "aiocqhttp")
    # 快照每次直读 meta，不经实例缓存（后台任务用，DESIGN §4.2）
    assert await load_accounts_snapshot(store) == {"10001": "aiocqhttp"}


async def test_load_accounts_snapshot_corrupt_falls_back(store: Store, caplog) -> None:
    await store.set_meta("accounts", "{not json")
    with caplog.at_level(logging.WARNING):
        assert await load_accounts_snapshot(store) == {}
    assert any("accounts" in r.getMessage() for r in caplog.records)
