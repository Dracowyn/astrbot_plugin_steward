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
    assert len(fake_notifier.sent) == 1
    assert fake_notifier.sent[0][1] == "group_increase"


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
    assert len(fake_notifier.sent) == 1  # 入群通知照发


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
