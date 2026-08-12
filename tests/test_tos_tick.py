"""TosService.tick 单元测试：自举/对账/enforce/提醒超时/purge（DESIGN §6.2/§15）。"""

from __future__ import annotations

from core.accounts import AccountRegistry
from core.store import Store
from core.tos import (
    STATUS_AGREED,
    STATUS_EXEMPT,
    STATUS_LEFT,
    STATUS_PENDING,
)

NOW = 1_700_000_000
SID = "9000"
PID = "aiocq"


async def _register(store: Store) -> None:
    await AccountRegistry(store).register(SID, PID)


async def _mark_bootstrapped(store: Store) -> None:
    await store.set_meta(f"bootstrapped:{SID}", "1")


def _group(gid: int, name: str = "群") -> dict:
    return {"group_id": gid, "group_name": name}


# ---------------- 自举（DESIGN §6.2） ----------------


async def test_bootstrap_marks_all_groups_exempt(store, make_service, fake_client) -> None:
    await _register(store)
    fake_client.responses["get_group_list"] = [_group(1001, "A"), _group(1002, "B")]
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    rows = await store.list_tos(self_id=SID)
    assert {r.group_id: r.status for r in rows} == {"1001": STATUS_EXEMPT, "1002": STATUS_EXEMPT}
    assert all(r.status_source == "bootstrap" for r in rows)
    assert await store.get_meta(f"bootstrapped:{SID}") == str(NOW)
    assert fake_client.sent_group_texts() == []  # 自举轮不发条款
    assert svc.get_cached("1001", SID) == STATUS_EXEMPT  # 缓存同步


async def test_bootstrap_skipped_when_group_list_fails(store, make_service, fake_client) -> None:
    await _register(store)
    fake_client.errors.add("get_group_list")
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    assert await store.get_meta(f"bootstrapped:{SID}") is None  # 仅成功后才写 meta
    assert await store.list_tos() == []


async def test_bootstrap_does_not_overwrite_existing_rows(store, make_service, fake_client) -> None:
    await _register(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW + 100, now=NOW - 5)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    row = await store.get_tos("1001", SID)
    assert row is not None and row.status == STATUS_PENDING  # 已有行不被自举覆盖


# ---------------- 双向对账（DESIGN §6.2） ----------------


async def test_reconcile_adds_missing_group_as_pending(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    row = await store.get_tos("1001", SID)
    assert row is not None
    assert row.status == STATUS_PENDING  # 漏掉的入群事件补录
    assert row.deadline == NOW + 72 * 3600
    assert len(fake_client.sent_group_texts()) == 1  # 补发条款
    assert svc.get_cached("1001", SID) == STATUS_PENDING


async def test_reconcile_prompt_cap_and_interval(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    fake_client.responses["get_group_list"] = [_group(1000 + i) for i in range(7)]
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    pending = await store.list_tos(status=STATUS_PENDING)
    assert len(pending) == 5  # 每轮上限 5 群
    assert len(fake_client.sent_group_texts()) == 5
    assert svc.recorded_sleeps == [2.0] * 5  # 间隔 ≥2s
    await svc.tick(NOW + 300)  # 下一轮接手剩余 2 群
    assert len(await store.list_tos(status=STATUS_PENDING)) == 7


async def test_reconcile_marks_left_when_gone_from_list(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "", STATUS_PENDING, None, now=NOW - 5)
    await store.upsert_tos_reset("1002", SID, PID, "", STATUS_AGREED, None, now=NOW - 5)
    await store.upsert_tos_reset("1003", SID, PID, "", STATUS_EXEMPT, None, now=NOW - 5)
    fake_client.responses["get_group_list"] = []
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    statuses = {r.group_id: r.status for r in await store.list_tos(self_id=SID)}
    assert statuses == {"1001": STATUS_LEFT, "1002": STATUS_LEFT, "1003": STATUS_LEFT}
    assert fake_client.count("set_group_leave") == 0  # 对账只改状态，不调退群


async def test_reconcile_manage_group_forced_exempt(store, make_service, fake_client) -> None:
    # 审批群豁免：库无 → 直接 exempt；库中 pending → 强制 exempt（DESIGN §6.2）
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("556", SID, PID, "", STATUS_PENDING, NOW + 100, now=NOW - 5)
    fake_client.responses["get_group_list"] = [_group(555, "审批群"), _group(556, "审批群2")]
    svc = make_service({"approval": {"manage_group": "555"}})
    await svc.load_cache()
    await svc.tick(NOW)
    assert (await store.get_tos("555", SID)).status == STATUS_EXEMPT
    assert (await store.get_tos("556", SID)).status == STATUS_PENDING  # 非审批群不受影响
    # 换审批群指向 556：pending 行被强制豁免
    svc2 = make_service({"approval": {"manage_group": "556"}})
    await svc2.load_cache()
    await svc2.tick(NOW + 300)
    assert (await store.get_tos("556", SID)).status == STATUS_EXEMPT


# ---------------- enforce_existing 转换与回滚（DESIGN §6.2） ----------------


async def test_enforce_converts_bootstrap_exempt(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_EXEMPT, None,
                                 status_source="bootstrap", now=NOW - 5)
    await store.upsert_tos_reset("555", SID, PID, "审批群", STATUS_EXEMPT, None,
                                 status_source="bootstrap", now=NOW - 5)
    await store.upsert_tos_reset("1002", SID, PID, "B", STATUS_EXEMPT, None,
                                 status_source="webui", now=NOW - 5)
    fake_client.responses["get_group_list"] = [_group(1001, "A"), _group(555), _group(1002, "B")]
    svc = make_service({"tos": {"enforce_existing": True}, "approval": {"manage_group": "555"}})
    await svc.load_cache()
    await svc.tick(NOW)
    row = await store.get_tos("1001", SID)
    assert row.status == STATUS_PENDING
    assert row.status_source == "enforce"
    assert row.deadline == NOW + 72 * 3600  # deadline 重新起算
    assert (await store.get_tos("555", SID)).status == STATUS_EXEMPT  # 审批群不受 enforce 影响
    assert (await store.get_tos("1002", SID)).status == STATUS_EXEMPT  # 非 bootstrap 来源不转换
    assert len(fake_client.sent_group_texts()) == 1  # 只给被转换的群发条款


async def test_enforce_rollback_when_disabled(store, make_service, fake_client) -> None:
    # 关闭开关 → enforce 来源且仍 pending 的行回滚 exempt（防"打开试一下"丢群）
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW + 100,
                                 status_source="enforce", now=NOW - 5)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    svc = make_service()  # enforce_existing 默认 False
    await svc.load_cache()
    await svc.tick(NOW)
    row = await store.get_tos("1001", SID)
    assert row.status == STATUS_EXEMPT
    assert row.status_source == "bootstrap"  # 再次开启可重新转换
    assert fake_client.count("set_group_leave") == 0


# ---------------- 提醒与超时（DESIGN §6.2） ----------------


async def test_reminder_sent_once(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING,
                                 NOW + 10 * 3600, now=NOW - 5)  # 剩 10h < 默认提前 12h
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    texts_sent = fake_client.sent_group_texts()
    assert len(texts_sent) == 1 and "同意条款" in texts_sent[0]
    assert (await store.get_tos("1001", SID)).reminded == 1
    await svc.tick(NOW + 300)
    assert len(fake_client.sent_group_texts()) == 1  # 不重复提醒


async def test_timeout_leaves_and_marks_left(store, make_service, fake_client, fake_notifier) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW - 10, now=NOW - 100)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    assert fake_client.count("set_group_leave") == 1
    assert len(fake_client.sent_group_texts()) == 1  # 退群前发最后提醒（tos_timeout_leave）
    row = await store.get_tos("1001", SID)
    assert row is not None and row.status == STATUS_LEFT
    assert any(cat == "tos" for _, cat, _ in fake_notifier.sent)
    audits = await store.list_audit(action="tos_timeout_leave")
    assert audits  # 自动退群留痕


async def test_timeout_leave_failure_keeps_pending(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW - 10, now=NOW - 100)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    fake_client.errors.add("set_group_leave")
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    row = await store.get_tos("1001", SID)
    assert row is not None and row.status == STATUS_PENDING  # 退群失败保持 pending 下轮重试


async def test_disabled_tick_only_reconciles(store, make_service, fake_client) -> None:
    # tos.enabled=false：只对账，不提醒、不退群、不发条款（DESIGN §6.2）
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1002", SID, PID, "B", STATUS_PENDING, NOW - 10, now=NOW - 100)
    fake_client.responses["get_group_list"] = [_group(1001, "A"), _group(1002, "B")]
    svc = make_service({"tos": {"enabled": False}})
    await svc.load_cache()
    await svc.tick(NOW)
    assert (await store.get_tos("1001", SID)).status == STATUS_PENDING  # 漏群仍补录
    assert fake_client.sent_group_texts() == []
    assert fake_client.count("set_group_leave") == 0
    assert await store.get_meta("tos_enabled") == "0"


async def test_enabled_reopen_recomputes_expired_deadlines(store, make_service, fake_client) -> None:
    # enabled false→true：过期 pending 重算 deadline、reminded=0（防批量误退群，§6.1）
    await _register(store)
    await _mark_bootstrapped(store)
    await store.set_meta("tos_enabled", "0")
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW - 100, now=NOW - 200)
    await store.cas_update_tos_status("1001", SID, STATUS_PENDING, STATUS_PENDING, reminded=1)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    svc = make_service()  # enabled 默认 True
    await svc.load_cache()
    await svc.tick(NOW)
    row = await store.get_tos("1001", SID)
    assert row is not None
    assert row.status == STATUS_PENDING
    assert row.deadline == NOW + 72 * 3600
    assert row.reminded == 0
    assert fake_client.count("set_group_leave") == 0  # 未被误退群
    assert await store.get_meta("tos_enabled") == "1"


# ---------------- 同意 vs 超时竞态（DESIGN §4.3/§15） ----------------


async def test_agree_wins_over_timeout(store, make_service, fake_client) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW - 10, now=NOW - 100)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    fake_client.responses["get_group_member_info"] = {"role": "owner"}
    svc = make_service()
    await svc.load_cache()
    await svc.agree("1001", SID, "600", via="command", now=NOW)  # 同意先落库
    await svc.tick(NOW)
    assert fake_client.count("set_group_leave") == 0  # 退群作废
    assert (await store.get_tos("1001", SID)).status == STATUS_AGREED


async def test_timeout_wins_then_agree_refused_then_self_heal(
    store, make_service, fake_client
) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    await store.upsert_tos_reset("1001", SID, PID, "A", STATUS_PENDING, NOW - 10, now=NOW - 100)
    fake_client.responses["get_group_list"] = [_group(1001, "A")]
    fake_client.responses["get_group_member_info"] = {"role": "owner"}
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)  # 超时先退群 → left
    assert (await store.get_tos("1001", SID)).status == STATUS_LEFT
    result = await svc.agree("1001", SID, "600", via="command", now=NOW + 10)
    assert "无法执行同意" in result  # CAS 前置状态不符
    await svc.on_reset_left("1001", SID, now=NOW + 20)  # left 自愈重新排队
    assert (await store.get_tos("1001", SID)).status == STATUS_PENDING


# ---------------- 数据保留调度（DESIGN §5） ----------------


async def test_purge_expired_scheduled(store, make_service, fake_client, monkeypatch) -> None:
    await _register(store)
    await _mark_bootstrapped(store)
    fake_client.responses["get_group_list"] = []
    calls: list[int | None] = []

    async def _fake_purge(retention, *, now=None):
        calls.append(now)
        return {}

    monkeypatch.setattr(store, "purge_expired", _fake_purge)
    svc = make_service()
    await svc.load_cache()
    await svc.tick(NOW)
    assert calls == [NOW]
