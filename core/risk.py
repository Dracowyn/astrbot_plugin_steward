"""入群风控 + 滥用行为检测 + 群事件通知（DESIGN §9）。

分层（DESIGN §4）：
- 模块级纯判定函数（check_* / should_consume）：输入状态 -> 输出结论，零 I/O 可单测。
- RiskService（执行层，见下）：采集落库与平台副作用，依赖全部注入。

约定：
- 采集与判定无条件执行；notice.* 开关只控通知（DESIGN §9）。
- 风控探测失败 -> 对应检查跳过（fail-open，DESIGN §9.2/§14）。
- 不顶层 import astrbot。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any

from . import onebot, texts
from .store import Store

logger = logging.getLogger(__name__)

SECONDS_PER_MINUTE = 60
SECONDS_PER_DAY = 86400
LEAVE_LOOP_WINDOW_SECONDS = SECONDS_PER_DAY  # §9.2：近 24h 风控退群循环窗口
RISK_LEAVE_EVENT = "risk_leave"              # group_events.event_type 扩展值（退群循环计数）
MUTUAL_CHECK_MAX_MEMBERS = 2000              # §9.2：群人数超过则跳过全员拉取
CONSUMED_NOTICE_TYPES = frozenset(
    {"group_admin", "group_ban", "group_decrease", "group_increase"}
)

ClientGetter = Callable[[str], Any]                       # self_id -> aiocqhttp client（不可用返回 None）
AdminsGetter = Callable[[], Sequence[str]]                # -> Bot 全局管理员 QQ 列表
InspectFunc = Callable[[str, str, int], Awaitable[None]]  # (self_id, group_id, count)


@dataclass(frozen=True)
class JoinVerdict:
    """§9.2 被拉群检查结论。命中时 text_key 为退群文案模板 key，rule 为审计用规则名。"""

    passed: bool
    text_key: str | None = None
    rule: str = ""


@dataclass(frozen=True)
class JoinFacts:
    """§9.2 判定所需事实快照；探测失败的项为 None（fail-open）。"""

    is_black_group: bool
    member_count: int | None
    bot_group_count: int | None
    mutual_hit: bool | None
    group_name: str


def check_join(
    is_black_group: bool,
    member_count: int | None,
    bot_group_count: int | None,
    mutual_hit: bool | None,
    inviter_is_bot_admin: bool,
    cfg: Any,
) -> JoinVerdict:
    """被拉群检查（DESIGN §9.2 顺序）。

    - 群黑名单命中不可旁路（对任何邀请人，v2）。
    - 其余四项在邀请人为 Bot 全局管理员时跳过。
    - member_count / bot_group_count / mutual_hit 为 None 表示探测失败，
      对应检查跳过（风控 fail-open）。
    - cfg 为 StewardConfig.risk 分组（鸭子类型）。
    """
    if is_black_group:
        return JoinVerdict(passed=False, text_key="risk_leave_blacklist", rule="blacklist")
    if inviter_is_bot_admin:
        return JoinVerdict(passed=True)
    if member_count is not None:
        if cfg.min_group_size > 0 and member_count < cfg.min_group_size:
            return JoinVerdict(passed=False, text_key="risk_leave_size", rule="size")
        if cfg.max_group_size > 0 and member_count > cfg.max_group_size:
            return JoinVerdict(passed=False, text_key="risk_leave_size", rule="size")
    if (
        bot_group_count is not None
        and cfg.max_group_capacity > 0
        and bot_group_count >= cfg.max_group_capacity
    ):
        return JoinVerdict(passed=False, text_key="risk_leave_capacity", rule="capacity")
    if mutual_hit:
        return JoinVerdict(passed=False, text_key="risk_leave_mutual", rule="mutual")
    return JoinVerdict(passed=True)


def check_admin_toggle(count: int, cfg: Any) -> bool:
    """反复设/撤管理员滥用判定（§9.1 规则 1）。

    count 为滑动窗口内 admin_set + admin_unset 合计次数（含本次事件）。
    cfg 为 StewardConfig.abuse 分组。
    """
    return bool(cfg.admin_toggle_enabled) and count >= cfg.admin_toggle_threshold


def check_quick_kick(joined_at: int | None, kicked_at: int, cfg: Any) -> bool:
    """拉群秒踢判定（§9.1 规则 2）。joined_at 未知（None）-> 跳过本规则。"""
    if not cfg.quick_kick_enabled or joined_at is None:
        return False
    return kicked_at - joined_at <= cfg.quick_kick_minutes * SECONDS_PER_MINUTE


def check_storm(hit_times: Sequence[int], now: int, cfg: Any) -> bool:
    """跨群协同攻击熔断判定（§9.1）：窗口内滥用拉黑次数 >= storm_threshold。"""
    since = now - cfg.storm_window_minutes * SECONDS_PER_MINUTE
    return sum(1 for t in hit_times if t >= since) >= cfg.storm_threshold


def should_consume(ev: Any, self_id: str) -> bool:
    """本插件是否消费该 notice（§4.1：仅 §9 所列且与 Bot 自身相关的事件才 stop_event）。

    ev 鸭子类型 = Plan 2 core/events.py 的 NoticeEvent。
    group_decrease 仅消费 sub_type=kick_me（他人退群/被踢不归本插件）；
    其余类型要求 user_id == self_id（全员禁言 user_id=0 不消费）。
    """
    if ev.notice_type not in CONSUMED_NOTICE_TYPES or not ev.group_id:
        return False
    if ev.notice_type == "group_decrease":
        return ev.sub_type == "kick_me"
    return str(ev.user_id) == str(self_id)


class RiskService:
    """风控域执行层（DESIGN §9）：采集落库、幂等滥用处置、事件通知、风暴熔断。

    依赖全部注入；平台调用统一经 _call（fail-open）。
    notifier / blacklist / tos 为鸭子类型（契约见计划头部"消费的既有契约"）。
    """

    def __init__(
        self,
        store: Store,
        cfg: Any,
        notifier: Any,
        client_getter: ClientGetter,
        blacklist: Any,
        tos: Any,
        admins_getter: AdminsGetter,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._client_getter = client_getter
        self._blacklist = blacklist
        self._tos = tos
        self._admins_getter = admins_getter
        self.inspect_func: InspectFunc | None = None  # main 装配 inspector.inspect_to_admin
        self._abuse_hits: list[int] = []  # 滥用拉黑时间戳（风暴熔断数据源，进程内即可）
        self._storm_active = False
        self._abuse_locks: dict[str, asyncio.Lock] = {}  # 按 group_id 串行化滥用处置（M-abuse）
        self._tasks: set[asyncio.Task] = set()
        self._closed = False

    # ---------------- 入口与生命周期 ----------------

    async def handle_notice(self, ev: Any, event: Any) -> None:
        """§9.3 事件表分发。采集与判定恒执行；通知受 notice.* 开关。

        整体兜底 try/except：notice 处理是高频必经点，异常不得外抛（DESIGN §14）。
        """
        self_id = str(event.get_self_id())
        now = int(time.time())
        try:
            if ev.notice_type == "group_admin" and str(ev.user_id) == self_id:
                await self._on_admin_toggle(ev, self_id, now)
            elif ev.notice_type == "group_ban" and str(ev.user_id) == self_id:
                await self._on_ban(ev, self_id, now)
            elif ev.notice_type == "group_decrease" and ev.sub_type == "kick_me":
                await self._on_kick_me(ev, self_id, now)
            elif ev.notice_type == "group_increase" and str(ev.user_id) == self_id:
                await self._on_self_join(ev, event, self_id, now)
        except Exception:
            logger.exception("notice 处理失败: type=%s group=%s", ev.notice_type, ev.group_id)

    async def tick(self, now: int) -> None:
        """统一调度循环钩子：风暴窗口维护——窗口内已无滥用命中则解除摘要模式（§9.1）。"""
        self._prune_hits(now)
        if self._storm_active and not self._abuse_hits:
            self._storm_active = False
            self._notifier.set_storm_mode(False)

    async def close(self) -> None:
        """terminate 时调用：取消并回收全部受管理任务（DESIGN §4.3）。"""
        self._closed = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """受管理后台任务：强引用集合 + done 回调移除（DESIGN §4.3）。"""
        if self._closed:
            coro.close()
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---------------- 平台调用（fail-open） ----------------

    async def _call(self, self_id: str, action: str, **params: Any) -> Any:
        """统一平台调用容错：client 不可用、参数非法或调用失败均返回 None（风控 fail-open，§9.2/§14）。

        group_id 的 int 转换放在 try 内（而非调用点）：Task 2 集成偏差修正——测试用非数字
        群号（"g1" 等）驱动风暴多群场景，若转换发生在调用点会抛 ValueError 逃出 fail-open。
        """
        client = self._client_getter(self_id)
        if client is None:
            logger.warning("账号 %s 的 client 不可用，跳过 %s", self_id, action)
            return None
        try:
            call_params = {
                key: (int(value) if key == "group_id" and isinstance(value, str) else value)
                for key, value in params.items()
            }
            return await client.call_action(action, self_id=int(self_id), **call_params)
        except Exception as exc:
            logger.warning("call_action %s 失败（fail-open）：%s", action, exc)
            return None

    async def _send_group(self, self_id: str, group_id: str, text: str) -> None:
        """群内发言；文案为空不发（texts 空模板语义）。"""
        if not text:
            return
        await self._call(self_id, "send_group_msg", group_id=group_id, message=text)

    async def _group_info(self, self_id: str, group_id: str) -> dict[str, Any]:
        """群信息查询（no_cache 强刷优先）；探测失败返回 {}（fail-open）。

        入群 notice 到达时协议端的群列表缓存往往还没刷新，不带 no_cache 查回来的
        group_name 是空的——这正是"通知里群名变成一串群号"的根因（见 core/onebot.py）。
        """
        return await onebot.fetch_group_info(self._client_getter(self_id), self_id, group_id)

    async def _display_group_name(
        self, self_id: str, group_id: str, *, in_group: bool = True
    ) -> str:
        """通知用群名：在群则实时查询，否则回退 tos_status 快照，最后回退群号。"""
        if in_group:
            info = await self._group_info(self_id, group_id)
            if info.get("group_name"):
                return texts.truncate_untrusted(str(info["group_name"]), texts.GROUP_NAME_LIMIT)
        row = await self._store.get_tos(group_id, self_id)
        if row and row.group_name:
            return row.group_name
        return group_id

    # ---------------- 滥用统一处置（§9.1，幂等唯一入口） ----------------

    def _abuse_lock(self, group_id: str) -> asyncio.Lock:
        """取（或惰性建）某群的滥用处置锁（M-abuse）。"""
        lock = self._abuse_locks.get(group_id)
        if lock is None:
            lock = asyncio.Lock()
            self._abuse_locks[group_id] = lock
        return lock

    async def _handle_abuse(
        self, group_id: str, self_id: str, rule: str, detail: str, *, in_group: bool, now: int
    ) -> None:
        """滥用命中统一处置：拉黑(source=abuse) -> 在群则发告别文案并退群 -> 通知。

        幂等：目标已在黑名单 -> 只记日志，不重复动作/通知。admin_toggle / quick_kick /
        leave_loop / kick_block 多规则同时命中时由此保证只处置一次（§9.1）。
        check-then-act 跨多个 await，两条 notice 并发命中同一群会双双越过黑名单
        前置检查、重复退群/通知/污染风暴计数（M-abuse）——故按 group_id 加锁串行化，
        后到者在锁内重查黑名单即幂等返回。
        告别文案先于拉黑发送：BlacklistService.block_group 的连带动作会立刻退群，
        先发后拉黑才能保证群内告别可达（净效果与 §9.1 顺序等价）；set_group_leave
        为连带退群被关闭（on_block_group_leave=false）时的兜底，重复调用由 _call 吞掉。
        """
        async with self._abuse_lock(group_id):
            if await self._store.is_blacklisted("group", group_id):
                logger.info("群 %s 已在黑名单，滥用规则 %s 幂等跳过", group_id, rule)
                return
            group_name = await self._display_group_name(self_id, group_id, in_group=in_group)
            if in_group:
                await self._send_group(
                    self_id, group_id, texts.render(self._cfg, "abuse_leave", rule=rule)
                )
            await self._blacklist.block_group(
                group_id, f"滥用风控自动拉黑（规则={rule}；{detail}）", "system", "abuse"
            )
            if in_group:
                await self._call(self_id, "set_group_leave", group_id=group_id)
            await self._store.add_audit(
                "abuse_block", f"group:{group_id}", f"规则={rule}；{detail}", "system", "auto", now=now
            )
            await self._record_abuse_hit(now)
            await self._notifier.send_admin(
                texts.render(
                    self._cfg, "notice_abuse",
                    group_name=group_name, group_id=group_id, rule=rule, detail=detail,
                ),
                category="abuse",
            )

    async def _record_abuse_hit(self, now: int) -> None:
        """记一次滥用拉黑并评估风暴熔断（§9.1 跨群协同攻击）。"""
        self._abuse_hits.append(now)
        self._prune_hits(now)
        if self._storm_active or not check_storm(self._abuse_hits, now, self._cfg.abuse):
            return
        self._storm_active = True
        self._notifier.set_storm_mode(True)
        await self._notifier.send_admin(
            f"疑似批量恶意拉群：{self._cfg.abuse.storm_window_minutes} 分钟内滥用拉黑已达 "
            f"{len(self._abuse_hits)} 次，管理员通知已切换为摘要模式。",
            category="storm",
        )

    def _prune_hits(self, now: int) -> None:
        since = now - self._cfg.abuse.storm_window_minutes * SECONDS_PER_MINUTE
        self._abuse_hits = [t for t in self._abuse_hits if t >= since]

    # ---------------- group_admin：被设/撤管理员（§9.3 行 1） ----------------

    async def _on_admin_toggle(self, ev: Any, self_id: str, now: int) -> None:
        """记事件 + 滑动窗口滥用检测（命中走统一处置并不再发常规通知）+ 通知/群内回应。"""
        event_type = "admin_set" if ev.sub_type == "set" else "admin_unset"
        operator = str(ev.operator_id or "")
        await self._store.add_group_event(ev.group_id, self_id, event_type, operator, now=now)
        window_start = now - self._cfg.abuse.admin_toggle_window_minutes * SECONDS_PER_MINUTE
        count = await self._store.count_group_events(
            ev.group_id, self_id, ["admin_set", "admin_unset"], window_start
        )
        if check_admin_toggle(count, self._cfg.abuse):
            detail = f"{self._cfg.abuse.admin_toggle_window_minutes} 分钟内设/撤管理员 {count} 次"
            await self._handle_abuse(
                ev.group_id, self_id, "admin_toggle", detail, in_group=True, now=now
            )
            return
        gate = (
            self._cfg.notice.on_admin_set
            if event_type == "admin_set"
            else self._cfg.notice.on_admin_unset
        )
        if not gate:
            return
        group_name = await self._display_group_name(self_id, ev.group_id)
        key = "notice_admin_set" if event_type == "admin_set" else "notice_admin_unset"
        await self._notifier.send_admin(
            texts.render(self._cfg, key, group_name=group_name, group_id=ev.group_id),
            category="admin_toggle",
        )
        await self._send_group(
            self_id, ev.group_id, texts.render(self._cfg, f"{key}_reply", group_name=group_name)
        )

    # ---------------- group_decrease/kick_me：被踢（§9.3 行 3） ----------------

    async def _on_kick_me(self, ev: Any, self_id: str, now: int) -> None:
        """记事件 + 秒踢检测 + kick_block 拉黑 + 通知。

        秒踢（abuse）优先评估；kick_block_group 仅在群尚未被拉黑时执行——
        双命中场景由黑名单前置检查保证只拉黑/通知一次（§9.1）。
        kick_block_user 直接走 BlacklistService（其内部已实现管理员/审批员防自锁，§8.2）。
        """
        operator = str(ev.operator_id or "")
        await self._store.add_group_event(ev.group_id, self_id, "kick_me", operator, now=now)
        joined_at = await self._resolve_joined_at(ev.group_id, self_id)
        if check_quick_kick(joined_at, now, self._cfg.abuse):
            minutes = 0 if joined_at is None else max(0, (now - joined_at) // SECONDS_PER_MINUTE)
            await self._handle_abuse(
                ev.group_id, self_id, "quick_kick", f"入群后 {minutes} 分钟内被踢",
                in_group=False, now=now,
            )
        if self._cfg.risk.kick_block_group and not await self._store.is_blacklisted(
            "group", ev.group_id
        ):
            await self._blacklist.block_group(
                ev.group_id, "机器人被移出群，自动拉黑", "system", "kick"
            )
            await self._store.add_audit(
                "kick_block", f"group:{ev.group_id}", "被踢自动拉黑群", "system", "auto", now=now
            )
        if self._cfg.risk.kick_block_user and operator:
            await self._blacklist.block_user(
                operator, f"将机器人移出群 {ev.group_id}", "system", "kick"
            )
            await self._store.add_audit(
                "kick_block", f"user:{operator}", "被踢自动拉黑操作者", "system", "auto", now=now
            )
        if not self._cfg.notice.on_kick:
            return
        group_name = await self._display_group_name(self_id, ev.group_id, in_group=False)
        await self._notifier.send_admin(
            texts.render(
                self._cfg, "notice_kick",
                group_name=group_name, group_id=ev.group_id, operator_id=operator,
            ),
            category="kick",
        )

    async def _resolve_joined_at(self, group_id: str, self_id: str) -> int | None:
        """入群时间：tos_status.joined_at -> group_events 最近 join -> None（§9.1 规则 2）。"""
        row = await self._store.get_tos(group_id, self_id)
        if row and row.joined_at:
            return row.joined_at
        last_join = await self._store.last_group_event(group_id, self_id, "join")
        return last_join.created_at if last_join else None

    # ---------------- group_ban：被禁言/解禁（§9.3 行 2） ----------------

    async def _on_ban(self, ev: Any, self_id: str, now: int) -> None:
        """超长禁言自动退群（恒执行）；通知受 on_ban 开关。duration=0 为解禁。"""
        duration = int(ev.duration or 0)
        max_days = self._cfg.risk.max_ban_days
        group_name = await self._display_group_name(self_id, ev.group_id)  # 退群前先取名
        left = False
        if duration > 0 and max_days > 0 and duration > max_days * SECONDS_PER_DAY:
            await self._call(self_id, "set_group_leave", group_id=int(ev.group_id))
            await self._store.add_audit(
                "ban_leave", f"group:{ev.group_id}",
                f"禁言 {duration} 秒超过上限 {max_days} 天，自动退群", "system", "auto", now=now,
            )
            left = True
        if not self._cfg.notice.on_ban:
            return
        if duration == 0:
            duration_text = "解除禁言"
        else:
            duration_text = f"禁言 {duration} 秒" + ("，已自动退群" if left else "")
        await self._notifier.send_admin(
            texts.render(
                self._cfg, "notice_ban",
                group_name=group_name, group_id=ev.group_id,
                operator_id=str(ev.operator_id or ""), duration_text=duration_text,
            ),
            category="ban",
        )

    # ---------------- group_increase：自己入群（§9.2 / §9.3 行 4） ----------------

    async def _on_self_join(self, ev: Any, event: Any, self_id: str, now: int) -> None:
        """记事件 -> §9.2 风控 -> 通过则 ToS 流程 + 通知 + 延迟抽查排程。"""
        inviter = str(ev.operator_id or "")
        await self._store.add_group_event(ev.group_id, self_id, "join", inviter, now=now)
        facts = await self._gather_join_facts(ev.group_id, self_id)
        inviter_is_admin = inviter in {str(a) for a in self._admins_getter()}
        verdict = check_join(
            facts.is_black_group, facts.member_count, facts.bot_group_count,
            facts.mutual_hit, inviter_is_admin, self._cfg.risk,
        )
        if not verdict.passed:
            await self._leave_for_risk(ev.group_id, self_id, facts, verdict, now)
            return
        await self._tos.handle_join(
            ev.group_id, self_id, str(event.get_platform_id()), facts.group_name, inviter
        )
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                texts.render(
                    self._cfg, "notice_group_increase",
                    group_name=facts.group_name or ev.group_id,
                    group_id=ev.group_id, operator_id=inviter,
                ),
                category="join",
            )
        self._schedule_new_group_inspect(ev.group_id, self_id)

    async def _gather_join_facts(self, group_id: str, self_id: str) -> JoinFacts:
        """采集 §9.2 判定所需事实；每项探测失败 -> None（fail-open，_call 内已记日志）。"""
        is_black = await self._store.is_blacklisted("group", group_id)
        info = await self._group_info(self_id, group_id)
        raw_count = info.get("member_count")
        member_count = int(raw_count) if raw_count else None
        group_name = texts.truncate_untrusted(
            str(info.get("group_name", "") or ""), texts.GROUP_NAME_LIMIT
        )
        if not group_name:
            snapshot = await self._store.get_tos(group_id, self_id)
            group_name = snapshot.group_name if snapshot and snapshot.group_name else ""
        groups = await self._call(self_id, "get_group_list")
        bot_group_count = len(groups) if isinstance(groups, list) else None
        mutual_hit = await self._check_mutual(group_id, self_id, member_count)
        return JoinFacts(is_black, member_count, bot_group_count, mutual_hit, group_name)

    async def _check_mutual(
        self, group_id: str, self_id: str, member_count: int | None
    ) -> bool | None:
        """互斥成员探测：名单为空恒 False；巨型群跳过拉取、拉取失败 -> None（§9.2 第 5 项）。"""
        mutual = {str(x) for x in self._cfg.risk.mutual_blacklist}
        if not mutual:
            return False
        if member_count is not None and member_count > MUTUAL_CHECK_MAX_MEMBERS:
            logger.info(
                "群 %s 人数 %s 超过 %s，跳过互斥成员拉取（§9.2）",
                group_id, member_count, MUTUAL_CHECK_MAX_MEMBERS,
            )
            return None
        members = await self._call(self_id, "get_group_member_list", group_id=int(group_id))
        if not isinstance(members, list):
            return None
        return any(str(m.get("user_id")) in mutual for m in members)

    async def _leave_for_risk(
        self, group_id: str, self_id: str, facts: JoinFacts, verdict: JoinVerdict, now: int
    ) -> None:
        """§9.2 命中：发文案 -> 退群 -> 记事件/审计 -> 通知 -> 24h 循环计数拉黑。"""
        r = self._cfg.risk
        text = "" if verdict.text_key is None else texts.render(
            self._cfg, verdict.text_key,
            group_name=facts.group_name or group_id, group_id=group_id,
            member_count=facts.member_count or 0, min_size=r.min_group_size,
            max_size=r.max_group_size, capacity=r.max_group_capacity,
        )
        await self._send_group(self_id, group_id, text)
        await self._call(self_id, "set_group_leave", group_id=int(group_id))
        await self._store.add_group_event(
            group_id, self_id, RISK_LEAVE_EVENT, verdict.rule, now=now
        )
        await self._store.add_audit(
            "risk_leave", f"group:{group_id}",
            f"入群风控命中（{verdict.rule}），自动退群", "system", "auto", now=now,
        )
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                f"已按风控规则（{verdict.rule}）退出群 "
                f"{facts.group_name or group_id}（{group_id}）。",
                category="risk",
            )
        leaves = await self._store.count_group_events(
            group_id, self_id, [RISK_LEAVE_EVENT], now - LEAVE_LOOP_WINDOW_SECONDS
        )
        if leaves >= r.leave_loop_threshold:
            await self._handle_abuse(
                group_id, self_id, "leave_loop",
                f"24 小时内风控退群 {leaves} 次", in_group=False, now=now,
            )

    def _schedule_new_group_inspect(self, group_id: str, self_id: str) -> None:
        """新群延迟抽查排程（§10）：开关开启且 main 已注入 inspect_func 才排程。"""
        if not (self._cfg.inspect.enabled and self._cfg.inspect.new_group_check):
            return
        if self.inspect_func is None:
            return
        self._spawn(self._delayed_inspect(group_id, self_id))

    async def _delayed_inspect(self, group_id: str, self_id: str) -> None:
        """延迟 inspect.delay 秒后执行；到点复查 ToS 缓存，条款未同意/未豁免不抽查（§10）。

        说明：Bot 管理员邀请（admin_invite_auto_agree）与豁免群在 handle_join 后
        即为 agreed/exempt，可直接抽查；pending 群跳过（条款未同意不读聊天记录）。
        """
        await asyncio.sleep(self._cfg.inspect.delay)
        inspect_func = self.inspect_func
        if inspect_func is None:
            return
        status = self._tos.get_cached(group_id, self_id)
        if status not in ("agreed", "exempt"):
            logger.info("群 %s 条款状态 %s，跳过新群自动抽查", group_id, status)
            return
        try:
            await inspect_func(self_id, group_id, self._cfg.inspect.default_count)
        except Exception:
            logger.exception("新群自动抽查失败: group=%s", group_id)
