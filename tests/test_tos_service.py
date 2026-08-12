"""TosService 状态机单元测试（DESIGN §6.2/§15）：fake client/notifier + 真实 Store。"""

from __future__ import annotations

from core.store import Store
from core.tos import (
    STATUS_AGREED,
    STATUS_EXEMPT,
    STATUS_LEFT,
    STATUS_PENDING,
)
from core.tos import InterceptDecision as D

NOW = 1_700_000_000


# ---------------- 缓存与就绪 ----------------


async def test_load_cache_and_get_cached(store: Store, make_service) -> None:
    await store.upsert_tos_reset("1001", "9000", "aiocq", "群一", STATUS_PENDING, None, now=NOW)
    svc = make_service()
    assert svc.ready is False
    assert svc.get_cached("1001", "9000") is None  # 未加载前无缓存
    await svc.load_cache()
    assert svc.ready is True
    assert svc.get_cached("1001", "9000") == STATUS_PENDING
    assert svc.get_cached("1001", "9001") is None  # self_id 隔离
    svc.shutdown()
    assert svc.ready is False


async def test_intercept_wrapper_not_ready_passes(store: Store, make_service) -> None:
    await store.upsert_tos_reset("1001", "9000", "aiocq", "", STATUS_PENDING, None, now=NOW)
    svc = make_service()  # 故意不 load_cache
    decision = svc.intercept(
        "1001", "9000", "hi",
        is_bot_admin=False, is_approver_cmd=False, is_at_or_wake=False,
        now=NOW, wake_prefixes=("/",),
    )
    assert decision is D.PASS  # 缓存未就绪 → 放行（DESIGN §6.3）


async def test_intercept_wrapper_reads_cache_and_config(store: Store, make_service) -> None:
    svc = make_service({"tos": {"agree_command": "同意条款|接受条款"}})
    await svc.load_cache()

    def _decide(text: str) -> D:
        return svc.intercept(
            "1001", "9000", text,
            is_bot_admin=False, is_approver_cmd=False, is_at_or_wake=False,
            now=NOW, wake_prefixes=("/",),
        )

    assert _decide("hi") is D.PASS  # 无记录按 exempt 放行
    await svc.handle_join("1001", "9000", "aiocq", "群", "500", now=NOW)
    assert _decide("hi") is D.SWALLOW
    assert _decide("接受条款") is D.HANDLE_AGREE  # 配置别名生效


# ---------------- handle_join（DESIGN §6.2 入群流程） ----------------


async def test_handle_join_normal_pending_prompt_notify(
    store: Store, make_service, fake_client, fake_notifier
) -> None:
    svc = make_service()
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "测试群", "500", now=NOW)
    row = await store.get_tos("1001", "9000")
    assert row is not None
    assert row.status == STATUS_PENDING
    assert row.joined_at == NOW
    assert row.deadline == NOW + 72 * 3600  # 默认 timeout_hours=72
    assert row.status_source == "event"
    assert svc.get_cached("1001", "9000") == STATUS_PENDING  # 缓存同步
    prompts = fake_client.sent_group_texts()
    assert len(prompts) == 1 and "同意条款" in prompts[0]
    # 入群事件通知归属风控域（DESIGN §9.3 表行 4），由 RiskService 发送；
    # handle_join 本身不再重复通知管理员（Plan 4 收尾 fix）。
    assert fake_notifier.sent == []


async def test_handle_join_rejoin_resets_stale_fields(store: Store, make_service) -> None:
    # 重入群重置（DESIGN §6.2 整行重置式 upsert / §15 用例）
    svc = make_service()
    await svc.load_cache()
    await store.upsert_tos_reset("1001", "9000", "aiocq", "旧名", STATUS_PENDING, 100, now=50)
    await store.cas_update_tos_status(
        "1001", "9000", STATUS_PENDING, STATUS_AGREED, agreed_by="123", reminded=1
    )
    await svc.handle_join("1001", "9000", "aiocq", "新名", "500", now=NOW)
    row = await store.get_tos("1001", "9000")
    assert row is not None
    assert row.status == STATUS_PENDING
    assert row.agreed_by is None
    assert row.reminded == 0
    assert row.joined_at == NOW
    assert row.group_name == "新名"


async def test_handle_join_admin_inviter_auto_agrees(
    store: Store, make_service, fake_client
) -> None:
    # 豁免捷径（v2 收窄）：仅 Bot 全局管理员邀请（DESIGN §6.2）
    svc = make_service(admins=("42",))
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "群", "42", now=NOW)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_AGREED
    assert row.agreed_by == "42"
    assert row.tos_version != ""  # 条款文本哈希（审计用）
    assert fake_client.sent_group_texts() == []  # 不发条款提示
    assert svc.get_cached("1001", "9000") == STATUS_AGREED


async def test_handle_join_admin_invite_switch_off(store: Store, make_service) -> None:
    svc = make_service({"tos": {"admin_invite_auto_agree": False}}, admins=("42",))
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "群", "42", now=NOW)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING


async def test_handle_join_manage_group_forced_exempt(
    store: Store, make_service, fake_client
) -> None:
    # 审批群豁免（DESIGN §6.2：manage_group 强制 exempt，否则审批指令被拦截器吞掉）
    svc = make_service({"approval": {"manage_group": "555"}})
    await svc.load_cache()
    await svc.handle_join("555", "9000", "aiocq", "审批群", "500", now=NOW)
    row = await store.get_tos("555", "9000")
    assert row is not None and row.status == STATUS_EXEMPT
    assert fake_client.sent_group_texts() == []


async def test_handle_join_disabled_records_without_prompt(
    store: Store, make_service, fake_client, fake_notifier
) -> None:
    svc = make_service({"tos": {"enabled": False}})
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "群", "500", now=NOW)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING  # 记账，便于日后开启重算
    assert fake_client.sent_group_texts() == []  # 禁用期间不打扰群
    assert fake_notifier.sent == []  # 入群事件通知归属风控域，handle_join 不发


async def test_handle_join_notice_switch_off(store: Store, make_service, fake_notifier) -> None:
    svc = make_service({"notice": {"on_group_increase": False}})
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "群", "500", now=NOW)
    assert fake_notifier.sent == []


async def test_handle_join_truncates_group_name(store: Store, make_service) -> None:
    svc = make_service()
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "长" * 300, "500", now=NOW)
    row = await store.get_tos("1001", "9000")
    assert row is not None and len(row.group_name) == 200  # texts.GROUP_NAME_LIMIT


async def test_handle_join_writes_audit(store: Store, make_service) -> None:
    svc = make_service()
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "群", "500", now=NOW)
    actions = [a.action for a in await store.list_audit()]
    assert "tos_pending" in actions


async def test_handle_join_send_failure_tolerated(
    store: Store, make_service, fake_client
) -> None:
    fake_client.errors.add("send_group_msg")
    svc = make_service()
    await svc.load_cache()
    await svc.handle_join("1001", "9000", "aiocq", "群", "500", now=NOW)  # 不抛异常
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING  # 状态先落库，发送失败不影响


# ---------------- agree（DESIGN §6.2 同意流程） ----------------


async def _pending_group(svc, store: Store, gid: str = "1001") -> None:
    await svc.load_cache()
    await svc.handle_join(gid, "9000", "aiocq", "测试群", "500", now=NOW)


async def test_agree_by_owner(store: Store, make_service, fake_client, fake_notifier) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.responses["get_group_member_info"] = {"role": "owner"}
    result = await svc.agree("1001", "9000", "600", via="command", now=NOW + 60)
    assert "已同意" in result
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_AGREED
    assert row.agreed_by == "600"
    assert row.tos_version != ""
    assert svc.get_cached("1001", "9000") == STATUS_AGREED
    # 角色校验带 no_cache（DESIGN §3）
    info_calls = [p for a, p in fake_client.actions if a == "get_group_member_info"]
    assert info_calls and info_calls[0]["no_cache"] is True
    # 群内公告 + 管理员通知
    assert any("600" in t for t in fake_client.sent_group_texts())
    assert any(cat == "tos" for _, cat, _ in fake_notifier.sent)


async def test_agree_by_member_denied_with_cooldown(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.actions.clear()  # 丢弃入群提示，只观察后续
    fake_client.responses["get_group_member_info"] = {"role": "member"}
    result = await svc.agree("1001", "9000", "600", via="command", now=NOW + 60)
    assert "群主或群管理员" in result
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING
    assert row.last_prompt_at == NOW + 60  # 群内提示已发并计入冷却
    hints = fake_client.sent_group_texts()
    assert len(hints) == 1
    # 冷却内再次尝试：拒绝文本照返，但不再发群内提示（防刷）
    await svc.agree("1001", "9000", "600", via="command", now=NOW + 120)
    assert len(fake_client.sent_group_texts()) == 1


async def test_agree_role_query_failure_fail_closed(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.errors.add("get_group_member_info")
    result = await svc.agree("1001", "9000", "600", via="command", now=NOW + 60)
    assert "稍后再试" in result  # fail-closed（DESIGN §6.2/§14）
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING


async def test_agree_by_bot_admin_skips_role_query(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service(admins=("42",))
    await _pending_group(svc, store)
    result = await svc.agree("1001", "9000", "42", via="command", now=NOW + 60)
    assert "已同意" in result
    assert fake_client.count("get_group_member_info") == 0  # 管理员免角色查询
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.agreed_by == "42"


async def test_agree_idempotent_and_wrong_state(store: Store, make_service, fake_client) -> None:
    svc = make_service(admins=("42",))
    await _pending_group(svc, store)
    await svc.agree("1001", "9000", "42", via="command", now=NOW + 60)
    assert "已同意" in await svc.agree("1001", "9000", "42", via="command", now=NOW + 90)
    assert "没有条款记录" in await svc.agree("2002", "9000", "42", via="command")


async def test_agree_cas_conflict_reports(store: Store, make_service, monkeypatch) -> None:
    # 模拟跨写者竞态：CAS 返回 False（DESIGN §4.3）
    svc = make_service(admins=("42",))
    await _pending_group(svc, store)

    async def _cas_false(*args, **kwargs) -> bool:
        return False

    monkeypatch.setattr(store, "cas_update_tos_status", _cas_false)
    result = await svc.agree("1001", "9000", "42", via="command", now=NOW + 60)
    assert "未生效" in result


async def test_agree_audits_role_snapshot(store: Store, make_service, fake_client) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.responses["get_group_member_info"] = {"role": "admin"}
    await svc.agree("1001", "9000", "600", via="command", now=NOW + 60)
    audits = await store.list_audit(action="tos_agree_attempt")
    assert audits and '"role": "admin"' in audits[0].detail


# ---------------- reject（DESIGN §6.2 拒绝流程） ----------------


async def test_reject_command_disabled(store: Store, make_service) -> None:
    svc = make_service({"tos": {"allow_reject_command": False}}, admins=("42",))
    await _pending_group(svc, store)
    assert "未启用" in await svc.reject("1001", "9000", "42", via="command")
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING


async def test_reject_by_owner_leaves_and_marks_left(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.responses["get_group_member_info"] = {"role": "owner"}
    result = await svc.reject("1001", "9000", "600", via="command", now=NOW + 60)
    assert "已拒绝" in result
    assert fake_client.count("set_group_leave") == 1
    texts_sent = fake_client.sent_group_texts()
    assert any("600" in t for t in texts_sent)  # 告别文案先于退群
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_LEFT
    assert svc.get_cached("1001", "9000") == STATUS_LEFT


async def test_reject_leave_failure_keeps_pending(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.responses["get_group_member_info"] = {"role": "owner"}
    fake_client.errors.add("set_group_leave")
    result = await svc.reject("1001", "9000", "600", via="command", now=NOW + 60)
    assert "失败" in result
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING  # 先退群成功再落状态


# ---------------- set_status_webui（DESIGN §6.1 WebUI 覆盖） ----------------


async def test_webui_agree_exempt_reset(store: Store, make_service, fake_client) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    assert "同意" in await svc.set_status_webui("1001", "9000", "agree", "alice", now=NOW + 10)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_AGREED
    assert row.agreed_by == "webui:alice"
    assert row.status_source == "webui"
    assert "豁免" in await svc.set_status_webui("1001", "9000", "exempt", "alice", now=NOW + 20)
    assert (await store.get_tos("1001", "9000")).status == STATUS_EXEMPT
    fake_client.actions.clear()
    assert "重置" in await svc.set_status_webui("1001", "9000", "reset", "", now=NOW + 30)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING
    assert row.deadline == NOW + 30 + 72 * 3600  # deadline 重新起算
    assert len(fake_client.sent_group_texts()) == 1  # reset 重发条款
    audits = await store.list_audit(action="tos_webui_reset")
    assert audits and audits[0].operator == "webui:unknown"  # 空用户名记 unknown


async def test_webui_leave_success_and_failure(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.errors.add("set_group_leave")
    assert "失败" in await svc.set_status_webui("1001", "9000", "leave", "alice")
    assert (await store.get_tos("1001", "9000")).status == STATUS_PENDING
    fake_client.errors.clear()
    assert "退群" in await svc.set_status_webui("1001", "9000", "leave", "alice", now=NOW + 60)
    assert (await store.get_tos("1001", "9000")).status == STATUS_LEFT


async def test_webui_missing_row(store: Store, make_service) -> None:
    svc = make_service()
    await svc.load_cache()
    assert "无该群" in await svc.set_status_webui("7777", "9000", "agree", "alice")


# ---------------- on_prompt / on_reset_left（DESIGN §6.3） ----------------


async def test_on_prompt_sends_hint_and_updates_cooldown(
    store: Store, make_service, fake_client
) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    fake_client.actions.clear()
    await svc.on_prompt("1001", "9000", NOW + 60)
    hints = fake_client.sent_group_texts()
    assert len(hints) == 1 and "同意条款" in hints[0]
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.last_prompt_at == NOW + 60


async def test_on_prompt_noop_when_not_pending(store: Store, make_service, fake_client) -> None:
    svc = make_service(admins=("42",))
    await _pending_group(svc, store)
    await svc.agree("1001", "9000", "42", via="command", now=NOW + 30)
    fake_client.actions.clear()
    await svc.on_prompt("1001", "9000", NOW + 60)
    assert fake_client.sent_group_texts() == []


async def test_on_reset_left_self_heal(store: Store, make_service) -> None:
    # left 自愈（DESIGN §6.3/§15）：left 状态仍收到群消息 = 退群未成功
    svc = make_service()
    await _pending_group(svc, store)
    await store.cas_update_tos_status("1001", "9000", STATUS_PENDING, STATUS_LEFT)
    await svc.load_cache()  # 模拟重启后缓存为 left
    await svc.on_reset_left("1001", "9000", now=NOW + 100)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING
    assert row.deadline == NOW + 100 + 72 * 3600  # deadline 重算
    assert row.reminded == 0
    assert svc.get_cached("1001", "9000") == STATUS_PENDING


async def test_on_reset_left_noop_when_not_left(store: Store, make_service) -> None:
    svc = make_service()
    await _pending_group(svc, store)
    await svc.on_reset_left("1001", "9000", now=NOW + 100)
    row = await store.get_tos("1001", "9000")
    assert row is not None and row.status == STATUS_PENDING
    assert row.deadline == NOW + 72 * 3600  # 未被重算
