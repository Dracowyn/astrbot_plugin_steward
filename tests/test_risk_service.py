"""core/risk.py RiskService 单元测试：滥用处置幂等 / 事件分支 / 风暴熔断（DESIGN §9/§15）。

真实 Store（临时库）+ 假 notifier/client/blacklist/tos；NoticeEvent 用 SimpleNamespace
构造同形对象（鸭子类型，不依赖 Plan 2 模块，保持测试独立）。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import StewardConfig
from core.risk import RISK_LEAVE_EVENT, RiskService
from core.store import Store


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []  # (category, text)
        self.storm_modes: list[bool] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text))

    def set_storm_mode(self, enabled: bool) -> None:
        self.storm_modes.append(enabled)


class FakeClient:
    """可编程 call_action 假 client：按 action 名配置返回值或抛错。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[str, object] = {}
        self.errors: set[str] = set()
        # True 模拟真实协议端：刚入的群还不在本地缓存里，
        # 只有带 no_cache=True 的强刷调用才查得到群信息（core/onebot.py 的动机）。
        self.no_cache_only = False

    async def call_action(self, action: str, **params: object):
        self.calls.append((action, params))
        if action in self.errors:
            raise RuntimeError(f"{action} failed")
        if self.no_cache_only and action == "get_group_info" and not params.get("no_cache"):
            return {"group_id": params.get("group_id")}
        return self.responses.get(action)

    def actions(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeBlacklist:
    """契约同 Plan 2 BlacklistService：幂等 upsert（写穿真实 store 便于断言）。"""

    def __init__(self, store: Store) -> None:
        self._store = store
        self.group_calls: list[tuple[str, str, str, str]] = []
        self.user_calls: list[tuple[str, str, str, str]] = []

    async def block_group(self, gid: str, reason: str, operator: str, source: str) -> str:
        self.group_calls.append((gid, reason, operator, source))
        await self._store.upsert_black("group", gid, reason, operator, source)
        return f"已拉黑群 {gid}"

    async def block_user(self, uid: str, reason: str, operator: str, source: str) -> str:
        self.user_calls.append((uid, reason, operator, source))
        await self._store.upsert_black("user", uid, reason, operator, source)
        return f"已拉黑用户 {uid}"


class FakeTos:
    def __init__(self) -> None:
        self.joins: list[tuple[str, str, str, str, str]] = []
        self.cached: dict[tuple[str, str], str] = {}

    async def handle_join(
        self, group_id: str, self_id: str, platform_id: str, group_name: str, inviter_id: str
    ) -> None:
        self.joins.append((group_id, self_id, platform_id, group_name, inviter_id))

    def get_cached(self, group_id: str, self_id: str) -> str | None:
        return self.cached.get((group_id, self_id))


class FakeEvent:
    def __init__(self, self_id: str = "20000", platform_id: str = "qq_main") -> None:
        self._self_id = self_id
        self._platform_id = platform_id

    def get_self_id(self) -> str:
        return self._self_id

    def get_platform_id(self) -> str:
        return self._platform_id


def notice(
    notice_type: str,
    *,
    sub_type: str = "",
    group_id: str = "777",
    user_id: str = "20000",
    operator_id: str = "999",
    duration: int = 0,
):
    return SimpleNamespace(
        notice_type=notice_type, sub_type=sub_type, group_id=group_id,
        user_id=user_id, operator_id=operator_id, duration=duration,
    )


@pytest.fixture
async def env_factory(tmp_path: Path):
    created: list[SimpleNamespace] = []

    async def make(
        cfg_overrides: dict | None = None, admins: tuple[str, ...] = ("10001",)
    ) -> SimpleNamespace:
        store = Store()
        await store.open(tmp_path / f"steward_{len(created)}.db")
        cfg = StewardConfig(cfg_overrides or {})
        notifier = FakeNotifier()
        client = FakeClient()
        blacklist = FakeBlacklist(store)
        tos = FakeTos()
        svc = RiskService(
            store, cfg, notifier, lambda _sid: client, blacklist, tos, lambda: list(admins)
        )
        e = SimpleNamespace(
            store=store, cfg=cfg, notifier=notifier, client=client,
            blacklist=blacklist, tos=tos, svc=svc, event=FakeEvent(),
        )
        created.append(e)
        return e

    yield make
    for e in created:
        await e.svc.close()
        await e.store.close()


# ---------------- group_admin：设/撤管理员（§9.3 行 1 + §9.1 规则 1） ----------------


async def test_admin_toggle_records_event_and_notifies(env_factory) -> None:
    e = await env_factory()
    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)
    assert await e.store.count_group_events("777", "20000", ["admin_set"], 0) == 1
    assert len(e.notifier.sent) == 1
    category, text = e.notifier.sent[0]
    assert category == "admin_toggle"
    assert "777" in text
    assert e.blacklist.group_calls == []  # 未达阈值不拉黑


async def test_admin_toggle_notice_gate_off_still_records(env_factory) -> None:
    e = await env_factory({"notice": {"on_admin_set": False}})
    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)
    # 采集恒执行（§9），通知被开关关闭
    assert await e.store.count_group_events("777", "20000", ["admin_set"], 0) == 1
    assert e.notifier.sent == []


async def test_admin_toggle_abuse_hit_blocks_and_leaves(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    # 预置窗口内 3 条设/撤事件，第 4 条经 handle_notice 触发（默认阈值 4）
    for i, kind in enumerate(("admin_set", "admin_unset", "admin_set")):
        await e.store.add_group_event("777", "20000", kind, "999", now=now - 10 * (i + 1))
    await e.svc.handle_notice(notice("group_admin", sub_type="unset"), e.event)
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]
    assert await e.store.is_blacklisted("group", "777") is True
    # 群内告别文案（abuse_leave 默认非空）+ 退群兜底
    assert "send_group_msg" in e.client.actions()
    assert "set_group_leave" in e.client.actions()
    # 只发 abuse 通知，不再发常规 admin_toggle 通知（只通知一次）
    assert [c for c, _ in e.notifier.sent] == ["abuse"]
    assert len(await e.store.list_audit(action="abuse_block")) == 1


async def test_admin_toggle_window_expiry_no_abuse(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    window = e.cfg.abuse.admin_toggle_window_minutes * 60
    for i in range(3):  # 3 条全部落在窗口外
        await e.store.add_group_event("777", "20000", "admin_set", "999", now=now - window - 100 - i)
    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)
    assert e.blacklist.group_calls == []  # 窗口过期不计入（§9.1）
    assert await e.store.is_blacklisted("group", "777") is False


async def test_concurrent_abuse_hits_block_group_once(env_factory) -> None:
    # M-abuse：两条 notice 并发命中同一群的滥用处置（阈值=1，单条即命中）——
    # _handle_abuse 是 check-then-act，无锁时两者会双双越过黑名单前置检查、
    # 重复退群/通知/污染风暴计数。按 group_id 加锁串行化后只处置一次。
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    await asyncio.gather(
        e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event),
        e.svc.handle_notice(notice("group_admin", sub_type="unset"), e.event),
    )
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]  # 只拉黑一次
    assert len([t for c, t in e.notifier.sent if c == "abuse"]) == 1  # 只通知一次
    assert len(await e.store.list_audit(action="abuse_block")) == 1  # 只落一条审计


async def test_abuse_idempotent_when_already_blacklisted(env_factory) -> None:
    e = await env_factory()
    await e.store.upsert_black("group", "777", "旧原因", "10001", "manual")
    now = int(time.time())
    for i in range(4):
        await e.store.add_group_event("777", "20000", "admin_set", "999", now=now - i - 1)
    await e.svc.handle_notice(notice("group_admin", sub_type="unset"), e.event)
    # 已在黑名单：只记日志，不重复拉黑/退群/通知（§9.1 幂等）
    assert e.blacklist.group_calls == []
    assert "set_group_leave" not in e.client.actions()
    assert e.notifier.sent == []


# ---------------- 风暴熔断（§9.1）与 tick ----------------


async def test_storm_activates_after_threshold_abuse_blocks(env_factory) -> None:
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    for gid in ("g1", "g2", "g3", "g4", "g5"):  # 默认 storm_threshold=5
        await e.svc.handle_notice(notice("group_admin", sub_type="set", group_id=gid), e.event)
    assert e.notifier.storm_modes == [True]
    storm_alerts = [t for c, t in e.notifier.sent if c == "storm"]
    assert len(storm_alerts) == 1
    assert "疑似批量恶意拉群" in storm_alerts[0]


async def test_storm_not_triggered_below_threshold(env_factory) -> None:
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    for gid in ("g1", "g2", "g3", "g4"):
        await e.svc.handle_notice(notice("group_admin", sub_type="set", group_id=gid), e.event)
    assert e.notifier.storm_modes == []


async def test_tick_deactivates_storm_after_window(env_factory) -> None:
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    now = int(time.time())
    for gid in ("g1", "g2", "g3", "g4", "g5"):
        await e.svc.handle_notice(notice("group_admin", sub_type="set", group_id=gid), e.event)
    assert e.notifier.storm_modes == [True]
    window = e.cfg.abuse.storm_window_minutes * 60
    await e.svc.tick(now + window + 60)   # 窗口内已无命中 -> 解除
    assert e.notifier.storm_modes == [True, False]
    await e.svc.tick(now + window + 120)  # 再次 tick：不重复解除
    assert e.notifier.storm_modes == [True, False]


# ---------------- group_decrease/kick_me：被踢（§9.3 行 3） ----------------


async def test_quick_kick_double_hit_idempotent(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    await e.store.add_group_event("777", "20000", "join", "999", now=now - 60)  # 1 分钟前入群
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    # 秒踢（abuse）与 kick_block_group（默认开）同时命中：只拉黑一次、只发一次 abuse 通知（§9.1）
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]
    assert len([t for c, t in e.notifier.sent if c == "abuse"]) == 1
    # 被踢事件通知照常（on_kick 默认开）
    assert any(c == "kick" for c, _ in e.notifier.sent)
    # 踢人者拉黑（kick_block_user 默认开）
    assert [c[3] for c in e.blacklist.user_calls] == ["kick"]
    assert e.blacklist.user_calls[0][0] == "999"
    # 已不在群：不得尝试发群消息/退群
    assert "send_group_msg" not in e.client.actions()
    assert "set_group_leave" not in e.client.actions()


async def test_kick_beyond_quick_window_uses_kick_block(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    window = e.cfg.abuse.quick_kick_minutes * 60
    await e.store.add_group_event("777", "20000", "join", "999", now=now - window - 3600)
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    assert [c[3] for c in e.blacklist.group_calls] == ["kick"]  # 非秒踢：source=kick（§9.3）
    assert [c for c, _ in e.notifier.sent] == ["kick"]
    assert await e.store.count_group_events("777", "20000", ["kick_me"], 0) == 1


async def test_kick_unknown_join_time_skips_quick_kick(env_factory) -> None:
    e = await env_factory()
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    # 无 tos 行、无 join 事件 -> 秒踢规则跳过（§9.1），走 kick_block
    assert [c[3] for c in e.blacklist.group_calls] == ["kick"]


async def test_kick_block_disabled_only_notifies(env_factory) -> None:
    e = await env_factory({"risk": {"kick_block_user": False, "kick_block_group": False}})
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    assert e.blacklist.group_calls == []
    assert e.blacklist.user_calls == []
    assert [c for c, _ in e.notifier.sent] == ["kick"]


async def test_quick_kick_uses_tos_joined_at(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    await e.store.upsert_tos_reset("777", "20000", "qq_main", "测试群", "pending", None, now=now - 120)
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]  # joined_at 取 tos_status（§9.1）


# ---------------- group_ban：被禁言/解禁（§9.3 行 2） ----------------


async def test_ban_over_limit_auto_leaves(env_factory) -> None:
    e = await env_factory({"risk": {"max_ban_days": 1}})
    await e.svc.handle_notice(notice("group_ban", duration=2 * 86400), e.event)
    assert "set_group_leave" in e.client.actions()
    assert len(await e.store.list_audit(action="ban_leave")) == 1
    bans = [t for c, t in e.notifier.sent if c == "ban"]
    assert len(bans) == 1
    assert "已自动退群" in bans[0]


async def test_ban_within_limit_only_notifies(env_factory) -> None:
    e = await env_factory({"risk": {"max_ban_days": 1}})
    await e.svc.handle_notice(notice("group_ban", duration=600), e.event)
    assert "set_group_leave" not in e.client.actions()
    assert [c for c, _ in e.notifier.sent] == ["ban"]


async def test_ban_zero_limit_unlimited(env_factory) -> None:
    e = await env_factory()  # 默认 max_ban_days=0：不限
    await e.svc.handle_notice(notice("group_ban", duration=30 * 86400), e.event)
    assert "set_group_leave" not in e.client.actions()


async def test_lift_ban_notice_text(env_factory) -> None:
    e = await env_factory()
    await e.svc.handle_notice(notice("group_ban", duration=0), e.event)
    bans = [t for c, t in e.notifier.sent if c == "ban"]
    assert len(bans) == 1
    assert "解除禁言" in bans[0]


async def test_ban_leave_runs_even_with_notice_off(env_factory) -> None:
    e = await env_factory({"risk": {"max_ban_days": 1}, "notice": {"on_ban": False}})
    await e.svc.handle_notice(notice("group_ban", duration=2 * 86400), e.event)
    assert "set_group_leave" in e.client.actions()  # 判定/动作恒执行（§9）
    assert e.notifier.sent == []


# ---------------- group_increase：自己入群（§9.2 / §9.3 行 4） ----------------


def _join_env_responses(client: FakeClient, member_count: int = 50, group_name: str = "新群") -> None:
    client.responses["get_group_info"] = {
        "group_id": 777, "group_name": group_name, "member_count": member_count,
    }
    client.responses["get_group_list"] = [{"group_id": 777}]
    client.responses["get_group_member_list"] = [{"user_id": 111}, {"user_id": 222}]


async def test_join_pass_flows_into_tos_and_notifies(env_factory) -> None:
    e = await env_factory()
    _join_env_responses(e.client)
    await e.svc.handle_notice(notice("group_increase", operator_id="888"), e.event)
    assert e.tos.joins == [("777", "20000", "qq_main", "新群", "888")]
    assert [c for c, _ in e.notifier.sent] == ["join"]
    assert await e.store.count_group_events("777", "20000", ["join"], 0) == 1
    assert "set_group_leave" not in e.client.actions()


async def test_join_blacklisted_group_leaves_even_for_admin_inviter(env_factory) -> None:
    e = await env_factory()
    _join_env_responses(e.client)
    await e.store.upsert_black("group", "777", "test", "10001", "manual")
    await e.svc.handle_notice(notice("group_increase", operator_id="10001"), e.event)  # 管理员邀请
    assert "send_group_msg" in e.client.actions()  # risk_leave_blacklist 默认文案非空
    assert "set_group_leave" in e.client.actions()
    assert e.tos.joins == []  # 不进入 ToS 流程
    assert await e.store.count_group_events("777", "20000", [RISK_LEAVE_EVENT], 0) == 1
    assert len(await e.store.list_audit(action="risk_leave")) == 1
    assert [c for c, _ in e.notifier.sent] == ["risk"]


async def test_join_size_check_leaves(env_factory) -> None:
    e = await env_factory({"risk": {"min_group_size": 100}})
    _join_env_responses(e.client, member_count=50)
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "set_group_leave" in e.client.actions()
    assert e.tos.joins == []


async def test_join_admin_inviter_skips_size_check(env_factory) -> None:
    e = await env_factory({"risk": {"min_group_size": 100}})
    _join_env_responses(e.client, member_count=50)
    await e.svc.handle_notice(notice("group_increase", operator_id="10001"), e.event)  # Bot 管理员
    assert "set_group_leave" not in e.client.actions()
    assert len(e.tos.joins) == 1


async def test_join_capacity_check(env_factory) -> None:
    e = await env_factory({"risk": {"max_group_capacity": 1}})
    _join_env_responses(e.client)  # get_group_list 长度 1 >= 上限 1
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "set_group_leave" in e.client.actions()


async def test_join_mutual_member_check(env_factory) -> None:
    e = await env_factory({"risk": {"mutual_blacklist": ["6666"]}})
    _join_env_responses(e.client)
    e.client.responses["get_group_member_list"] = [{"user_id": 111}, {"user_id": 6666}]
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "set_group_leave" in e.client.actions()


async def test_join_mutual_skipped_for_huge_group(env_factory) -> None:
    e = await env_factory({"risk": {"mutual_blacklist": ["6666"]}})
    _join_env_responses(e.client, member_count=2001)  # §9.2：>2000 跳过全员拉取
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "get_group_member_list" not in e.client.actions()
    assert len(e.tos.joins) == 1  # 探测跳过 -> 该项放行


async def test_join_fail_open_when_probes_fail(env_factory) -> None:
    e = await env_factory(
        {"risk": {"min_group_size": 100, "max_group_capacity": 1, "mutual_blacklist": ["6666"]}}
    )
    e.client.errors = {"get_group_info", "get_group_list", "get_group_member_list"}
    await e.svc.handle_notice(notice("group_increase"), e.event)
    # 全部探测失败 -> 各项检查跳过（fail-open），入群继续走 ToS（§9.2/§14）
    assert len(e.tos.joins) == 1
    assert "set_group_leave" not in e.client.actions()


async def test_leave_loop_auto_blacklists(env_factory) -> None:
    e = await env_factory({"risk": {"min_group_size": 100, "leave_loop_threshold": 2}})
    _join_env_responses(e.client, member_count=50)
    await e.svc.handle_notice(notice("group_increase"), e.event)  # 第 1 次风控退群
    assert await e.store.is_blacklisted("group", "777") is False
    await e.svc.handle_notice(notice("group_increase"), e.event)  # 第 2 次 -> 达阈值自动拉黑
    assert await e.store.is_blacklisted("group", "777") is True
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]


async def test_new_group_check_schedules_delayed_inspect(env_factory) -> None:
    e = await env_factory({"inspect": {"new_group_check": True, "delay": 0}})
    _join_env_responses(e.client)
    calls: list[tuple[str, str, int]] = []

    async def fake_inspect(self_id: str, group_id: str, count: int) -> None:
        calls.append((self_id, group_id, count))

    e.svc.inspect_func = fake_inspect
    e.tos.cached[("777", "20000")] = "agreed"
    await e.svc.handle_notice(notice("group_increase"), e.event)
    await asyncio.sleep(0.05)  # 让 delay=0 的后台任务跑完
    assert calls == [("20000", "777", e.cfg.inspect.default_count)]


async def test_new_group_check_skips_pending_tos(env_factory) -> None:
    e = await env_factory({"inspect": {"new_group_check": True, "delay": 0}})
    _join_env_responses(e.client)
    calls: list[tuple[str, str, int]] = []

    async def fake_inspect(self_id: str, group_id: str, count: int) -> None:
        calls.append((self_id, group_id, count))

    e.svc.inspect_func = fake_inspect
    e.tos.cached[("777", "20000")] = "pending"  # 条款未同意：不抽查（§10）
    await e.svc.handle_notice(notice("group_increase"), e.event)
    await asyncio.sleep(0.05)
    assert calls == []


# ---------------- 群名解析（入群瞬间协议端缓存还没刷新） ----------------


async def test_join_notice_resolves_group_name_with_no_cache(env_factory) -> None:
    e = await env_factory()
    e.client.no_cache_only = True  # 不带 no_cache 时协议端查不到刚入的群
    _join_env_responses(e.client, group_name="摸鱼群")

    await e.svc.handle_notice(notice("group_increase", operator_id="888"), e.event)

    assert e.tos.joins == [("777", "20000", "qq_main", "摸鱼群", "888")]
    assert "摸鱼群" in e.notifier.sent[0][1]  # 通知里是群名而不是一串群号


async def test_join_group_name_falls_back_to_tos_snapshot(env_factory) -> None:
    """协议端两种调用都查不到群名时，用 tos_status 里的历史快照兜底。"""
    e = await env_factory()
    await e.store.upsert_tos_reset("777", "20000", "qq_main", "老群名", "left", None, now=1000)
    e.client.errors = {"get_group_info"}

    await e.svc.handle_notice(notice("group_increase", operator_id="888"), e.event)

    assert "老群名" in e.notifier.sent[0][1]


async def test_display_group_name_uses_no_cache(env_factory) -> None:
    e = await env_factory()
    e.client.no_cache_only = True
    e.client.responses["get_group_info"] = {"group_id": 777, "group_name": "摸鱼群"}

    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)

    assert "摸鱼群" in e.notifier.sent[0][1]
