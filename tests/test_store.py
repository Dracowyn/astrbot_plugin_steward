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
    assert await s.user_version() == 2
    await s.close()
    # 二次 open 幂等：迁移不重跑、不报"表已存在"
    s2 = Store()
    await s2.open(tmp_path / "steward.db")
    assert await s2.user_version() == 2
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


# ---------------- requests ----------------


def _req_kwargs(**overrides: object) -> dict:
    base: dict = dict(
        kind="friend",
        flag="flag-1",
        user_id="u1",
        nickname="申请人",
        group_id=None,
        group_name="",
        comment="你好",
        self_id="bot1",
        platform_id="aiocqhttp",
        expires_at=1000,
        now=100,
    )
    base.update(overrides)
    return base


async def test_insert_request_expires_same_source_pending(store: Store) -> None:
    first = await store.insert_request(**_req_kwargs(flag="flag-1"))
    second = await store.insert_request(**_req_kwargs(flag="flag-2", now=200))
    assert second == first + 1
    old = await store.get_request(first)
    new = await store.get_request(second)
    assert old is not None and old.status == "expired"  # 旧 flag 已作废（DESIGN §7.1）
    assert new is not None and new.status == "pending"


async def test_insert_request_different_source_untouched(store: Store) -> None:
    a = await store.insert_request(**_req_kwargs(user_id="u1"))
    b = await store.insert_request(**_req_kwargs(user_id="u2", flag="flag-2"))
    row_a = await store.get_request(a)
    row_b = await store.get_request(b)
    assert row_a is not None and row_a.status == "pending"
    assert row_b is not None and row_b.status == "pending"


async def test_cas_claim_request_single_winner(store: Store) -> None:
    rid = await store.insert_request(**_req_kwargs())
    claimed = await store.cas_claim_request(rid, "10001", now=150)
    assert claimed is not None
    assert claimed.status == "processing"
    assert claimed.decided_by == "10001"
    assert claimed.flag == "flag-1"  # 执行审批 API 需要 flag 与行内 self_id
    assert claimed.self_id == "bot1"
    # 双审批员认领同一编号：后到者拿 None（DESIGN §4.3 / §15 并发用例）
    assert await store.cas_claim_request(rid, "10002") is None


async def test_finalize_request(store: Store) -> None:
    rid = await store.insert_request(**_req_kwargs())
    await store.cas_claim_request(rid, "10001")
    await store.finalize_request(rid, "approved", "看着不错", now=300)
    row = await store.get_request(rid)
    assert row is not None
    assert row.status == "approved"
    assert row.reason == "看着不错"
    assert row.decided_at == 300


async def test_list_requests_filter_and_pagination(store: Store) -> None:
    for i in range(5):
        await store.insert_request(**_req_kwargs(user_id=f"u{i}", flag=f"f{i}"))
    page1 = await store.list_requests(status="pending", page=1, page_size=2)
    page2 = await store.list_requests(status="pending", page=2, page_size=2)
    assert [r.user_id for r in page1] == ["u4", "u3"]  # 新 → 旧
    assert [r.user_id for r in page2] == ["u2", "u1"]
    assert await store.list_requests(kind="group_invite") == []


async def test_expire_stale_requests(store: Store) -> None:
    a = await store.insert_request(**_req_kwargs(expires_at=1000))
    b = await store.insert_request(**_req_kwargs(user_id="u2", flag="f2", expires_at=5000))
    changed = await store.expire_stale_requests(now=2000)
    assert changed == 1
    row_a = await store.get_request(a)
    row_b = await store.get_request(b)
    assert row_a is not None and row_a.status == "expired"
    assert row_b is not None and row_b.status == "pending"


# ---------------- blacklist ----------------


async def test_upsert_black_idempotent_refreshes_reason(store: Store) -> None:
    await store.upsert_black("group", "g1", "滥用", "10001", "abuse", now=100)
    await store.upsert_black("group", "g1", "手动补充", "10002", "manual", now=200)
    rows = await store.list_black()
    assert len(rows) == 1
    assert rows[0].reason == "手动补充"
    assert rows[0].operator == "10002"
    assert rows[0].source == "manual"
    assert rows[0].created_at == 100  # 保留首次拉黑时间


async def test_is_blacklisted_and_remove(store: Store) -> None:
    assert await store.is_blacklisted("user", "u1") is False
    await store.upsert_black("user", "u1", "", "10001", "manual")
    assert await store.is_blacklisted("user", "u1") is True
    assert await store.is_blacklisted("group", "u1") is False  # 类型隔离
    assert await store.remove_black("user", "u1") is True
    assert await store.remove_black("user", "u1") is False  # 重复删除
    assert await store.is_blacklisted("user", "u1") is False


# ---------------- group_events ----------------


async def test_group_events_count_window(store: Store) -> None:
    for ts in (100, 200, 300, 400):
        await store.add_group_event("g1", "bot1", "admin_set", "op1", now=ts)
    await store.add_group_event("g1", "bot1", "admin_unset", "op1", now=350)
    await store.add_group_event("g2", "bot1", "admin_set", "op1", now=380)  # 其他群不计入
    n = await store.count_group_events(
        "g1", "bot1", ["admin_set", "admin_unset"], since_ts=250
    )
    assert n == 3  # set@300/400 + unset@350（滑动窗口，§9.1）
    assert await store.count_group_events("g1", "bot1", [], since_ts=0) == 0


async def test_last_group_event(store: Store) -> None:
    assert await store.last_group_event("g1", "bot1", "join") is None
    await store.add_group_event("g1", "bot1", "join", "inviter1", now=100)
    await store.add_group_event("g1", "bot1", "join", "inviter2", now=200)
    last = await store.last_group_event("g1", "bot1", "join")
    assert last is not None
    assert last.operator_id == "inviter2"
    assert last.created_at == 200


# ---------------- audit_log / purge ----------------


async def test_add_and_list_audit_with_filters(store: Store) -> None:
    await store.add_audit("block_group", "g1", "{}", "10001", "command", now=100)
    await store.add_audit("approve", "req:1", "{}", "auto", "auto", now=200)
    await store.add_audit("block_user", "u1", "{}", "webui:admin", "webui", now=300)
    all_rows = await store.list_audit(page=1, page_size=10)
    assert [r.action for r in all_rows] == ["block_user", "approve", "block_group"]  # 新 → 旧
    only_webui = await store.list_audit(page=1, page_size=10, source="webui")
    assert [r.source for r in only_webui] == ["webui"]
    only_approve = await store.list_audit(page=1, page_size=10, action="approve")
    assert [r.target for r in only_approve] == ["req:1"]
    page2 = await store.list_audit(page=2, page_size=2)
    assert [r.action for r in page2] == ["block_group"]


async def test_purge_expired(store: Store) -> None:
    class Retention:
        audit_log_days = 90
        requests_days = 30
        group_events_days = 7

    day = 86400
    now = 1_000_000_000
    await store.add_audit("old", "t", "", "op", "auto", now=now - 91 * day)
    await store.add_audit("new", "t", "", "op", "auto", now=now - 89 * day)
    await store.add_group_event("g1", "bot1", "join", "", now=now - 8 * day)
    await store.add_group_event("g1", "bot1", "join", "", now=now - 6 * day)
    old_req = await store.insert_request(
        **_req_kwargs(expires_at=now, now=now - 31 * day)
    )
    await store.finalize_request(old_req, "rejected", "", now=now - 31 * day)
    keep_req = await store.insert_request(
        **_req_kwargs(user_id="u9", flag="f9", expires_at=now, now=now - 31 * day)
    )
    # keep_req 仍 pending → 不清理（只清已决行，DESIGN §5 数据保留）
    result = await store.purge_expired(Retention(), now=now)
    assert result == {"audit_log": 1, "requests": 1, "group_events": 1}
    assert await store.get_request(old_req) is None
    assert await store.get_request(keep_req) is not None
    assert len(await store.list_audit(page=1, page_size=10)) == 1


# ---------------- Plan 2 扩展：count_user_rejections ----------------


async def test_count_user_rejections(store: Store) -> None:
    a = await store.insert_request(**_req_kwargs(user_id="u1", flag="f1"))
    b = await store.insert_request(
        **_req_kwargs(user_id="u1", flag="f2", kind="group_invite", group_id="g1")
    )
    c = await store.insert_request(**_req_kwargs(user_id="u2", flag="f3"))
    await store.finalize_request(a, "rejected", "")
    await store.finalize_request(b, "blocked", "")
    await store.finalize_request(c, "rejected", "")
    assert await store.count_user_rejections("u1") == 2  # rejected + blocked 都计入
    assert await store.count_user_rejections("u2") == 1
    assert await store.count_user_rejections("u9") == 0


async def test_count_user_rejections_excludes_mute_proposals(store: Store) -> None:
    """M-4：Plan 6 起 mute_user 屏蔽提议也带 user_id 落进 requests 表；被驳回的
    屏蔽提议不属于"申请"语义，不能计进好友申请的自动拉黑熔断（否则管理员驳回
    两次屏蔽提议就会把对方自动拉黑，语义完全反了）。"""
    friend = await store.insert_request(**_req_kwargs(user_id="u1", flag="f1"))
    mute_1 = await store.insert_request(
        **_req_kwargs(user_id="u1", flag="f2", kind="mute_user")
    )
    mute_2 = await store.insert_request(
        **_req_kwargs(user_id="u1", flag="f3", kind="mute_user")
    )
    await store.finalize_request(friend, "rejected", "")
    await store.finalize_request(mute_1, "rejected", "")
    await store.finalize_request(mute_2, "rejected", "")
    assert await store.count_user_rejections("u1") == 1  # 只数 1 条好友申请
