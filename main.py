"""astrbot_plugin_steward —— QQ 管家插件入口。

main.py 只做装饰器注册、依赖装配与参数转发，业务逻辑在 core/ 各域模块（DESIGN §4）。
Plan 2 装配：store / config / accounts / notifier + 原始事件分流器 + 审批与关系管理指令。
Plan 3 装配：ToS 拦截器与条款状态指令。Plan 4 装配：notice 风控（RiskService）与抽查
指令（InspectService）。LLM 工具与 WebUI（Plan 5）后续接入。

运行时以 data.plugins.astrbot_plugin_steward.main 包路径导入（star_manager.py:1114），
因此对 core 的导入必须使用包内相对导入。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools

from .core import llm_tools, texts
from .core.accounts import AccountRegistry
from .core.approval import (
    KIND_TEXTS,
    ApprovalService,
    can_review,
    parse_decide_command,
    update_approvers,
)
from .core.blacklist import BlacklistService, format_blacklist_text
from .core.config import StewardConfig
from .core.confirm import ConfirmBusyError, confirm_action
from .core.events import NoticeEvent, parse_raw
from .core.inspect import InspectService
from .core.mute import (
    PRIVATE_CHAT_TEXT,
    MuteService,
    build_system_injection,
    format_mute_list,
)
from .core.notify import Notifier
from .core.proposals import ProposalService
from .core.risk import RiskService, should_consume
from .core.roster import (
    BatchResult,
    RosterError,
    RosterService,
    parse_id_list,
    parse_page,
)
from .core.store import Store
from .core.tos import (
    STATUS_AGREED,
    STATUS_EXEMPT,
    STATUS_LEFT,
    STATUS_PENDING,
    InterceptDecision,
    TosService,
    collect_global_config_warnings,
    extract_post_type,
    is_approver_command,
)
from .core.webapi import WebApi

RAW_DISPATCHER_PRIORITY = 20000
"""Plan 2 原始事件分流器优先级（DESIGN §4.1 第 1 条）；沿用 Plan 2 的值，仅更名
以匹配 Plan 3 起统一的 `RAW_DISPATCHER_*` 命名，供 priority 自检基准复用。"""

EXPIRE_SWEEP_INTERVAL_SECONDS = 600

TOS_INTERCEPTOR_PRIORITY = 10000
"""ToS 拦截器优先级（DESIGN §4.1 第 2 条）。必须写在最内层 filter 装饰器上。"""

SCHEDULER_INTERVAL_SECONDS = 300
"""统一后台调度周期（DESIGN §6.2「后台任务每 5 分钟」）。"""

RAW_DISPATCHER_HANDLER = "on_raw_event"
"""Plan 2 分流器的函数名——priority 自检的唯一引用点，落地命名不同时只改这里。"""

APPROVER_COMMAND_NAMES = ("待审", "审批")
"""审批员在 pending 群内仍可用的本插件指令名（DESIGN §6.3 第 4 条 / §8.1）。"""

TOS_STATUS_CHOICES = (STATUS_PENDING, STATUS_AGREED, STATUS_EXEMPT, STATUS_LEFT)
"""`条款状态` 指令可选的筛选值。"""

ROUTE_PREFIX = "/astrbot_plugin_steward"
"""WebUI 后端路由统一前缀（DESIGN §12.2，Plan 5）。"""

NoticeHandler = Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]]


def _format_tos_page(rows: list[Any], page: int, page_size: int) -> str:
    """渲染条款状态分页文本（DESIGN §8.2：与群列表/好友列表同款分页风格）。"""
    total = len(rows)
    pages = max((total + page_size - 1) // page_size, 1)
    page = min(max(page, 1), pages)
    start = (page - 1) * page_size
    lines = [f"条款状态（共 {total} 条，第 {page}/{pages} 页）"]
    for row in rows[start : start + page_size]:
        agreed = f" 同意人 {row.agreed_by}" if row.agreed_by else ""
        lines.append(f"{row.group_id} {row.group_name or '（未知群名）'} [{row.status}]{agreed}")
    return "\n".join(lines)


class Steward(Star):
    """QQ 管家：审批 / 关系管理 / 群事件通知 / ToS / 风控。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        self._raw_config: MutableMapping = config if config is not None else {}
        self.cfg = StewardConfig(self._raw_config)
        self.store = Store()
        self.accounts = AccountRegistry(self.store)
        self.notifier = Notifier(self.cfg, self._send_notice, get_admins=self._get_admins)
        self.roster = RosterService(self.cfg, self._get_client)
        self.blacklist = BlacklistService(
            self.store,
            self.cfg,
            self.notifier,
            self.roster,
            self._get_admins,
            accounts=self.accounts,
        )
        self.approval = ApprovalService(self.store, self.cfg, self.notifier, self._get_client)
        self.approval.blacklist = self.blacklist
        # Plan 4 在其装配阶段注入；None 表示 notice 暂不消费（分流器不 stop）
        self._notice_handler: NoticeHandler | None = None
        self._platform_by_self: dict[str, str] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    # ---------------- 生命周期 ----------------

    async def initialize(self) -> None:
        """插件激活：开库、预热账号映射、ToS/风控/抽查域装配、启动自检、后台调度与过期清理。"""
        data_dir = StarTools.get_data_dir("astrbot_plugin_steward")
        await self.store.open(data_dir / "steward.db")
        for self_id, platform_id in await self.accounts.list_accounts():
            self._platform_by_self[self_id] = platform_id
        await self._probe_online_accounts()
        self._spawn_bg(self._expire_sweep_loop())
        # ---- ToS 域装配（Plan 3）----
        self.tos = TosService(
            self.store,
            self.cfg,
            self.notifier,
            self._get_platform_client,
            self._get_admins,
        )
        await self.tos.load_cache()
        # ---- Plan 4：风控与抽查装配 ----
        self.inspector = InspectService(
            self.cfg,
            self._get_client,
            self.notifier,
            audit_func=self.store.add_audit,
        )
        self.risk = RiskService(
            self.store,
            self.cfg,
            self.notifier,
            self._get_client,
            self.blacklist,
            self.tos,
            self._get_admins,
        )
        self.risk.inspect_func = self.inspector.inspect_to_admin
        self._notice_handler = self._on_notice
        self._wire_autonomy()
        self._run_startup_checks()
        self._spawn(self._scheduler_loop(), "scheduler")
        # ---- Plan 5：WebUI 路由装配 ----
        self.webapi = WebApi(self)
        self._register_web_api()

    def _wire_autonomy(self) -> None:
        """Plan 6：自主决策域装配（DESIGN §17）。

        从 initialize 提取（终审裁决 2）：纯局部提取、零行为变更，只为把
        initialize 压回 <50 行上限；本函数本身不做任何 I/O，因此不必是 async。
        """
        self.mutes = MuteService(
            self.store, self.cfg, self.notifier, self.blacklist.is_protected_user
        )
        self.proposals = ProposalService(
            self.store, self.cfg, self.notifier, self.roster, self.tos,
            self.blacklist.is_protected_group,
        )
        # 双向属性注入（避免构造环，同 approval.blacklist 既有模式）
        self.mutes.proposals = self.proposals
        self.proposals.mute = self.mutes
        self.approval.proposal_executor = self.proposals

    async def terminate(self) -> None:
        """插件禁用/重载：停 ToS/风控域与后台任务、冲刷通知缓冲，最后关库。

        逐项独立容错（M-terminate）：initialize 若在早期失败（如 store.open 抛错），
        self.tos/self.risk 等域服务可能尚未装配；任一清理项抛异常都不得跳过其余
        项，否则热重载会残留后台任务与未关闭的数据库连接。

        Plan 6（self.mutes / self.proposals）**不需要**在这里新增清理项：两者均
        无后台任务、无外部连接，全部状态落在 self.store（由下方统一 close）——
        照猫画虎补一个无效的 close() 只会掩盖"这里本该做什么"的真实意图。
        """
        # ---- ToS 域清理（Plan 3，DESIGN §4.3）----
        if getattr(self, "tos", None) is not None:
            try:
                self.tos.shutdown()  # 置就绪标志 False：残留调用立即按"缓存未就绪"放行
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("ToS 域关闭失败：%s", exc)
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        for name in ("approval", "risk", "notifier"):
            service = getattr(self, name, None)
            if service is None:
                continue
            try:
                await service.close()
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("%s 域清理失败：%s", name, exc)
        try:
            await self.store.close()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("关库失败：%s", exc)

    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _expire_sweep_loop(self) -> None:
        """§7.2 后台任务：周期把过期 pending 置 expired；异常捕获后继续下轮。"""
        while True:
            await asyncio.sleep(EXPIRE_SWEEP_INTERVAL_SECONDS)
            try:
                changed = await self.approval.expire_stale()
                if changed:
                    self.logger.info("过期待审清理：%s 条置 expired", changed)
            except Exception as exc:  # noqa: BLE001 - 后台任务不因单轮异常退出（DESIGN §14）
                self.logger.error("过期待审清理异常：%s", exc)

    # ---------------- 依赖注入闭包（core 不 import astrbot 的边界，DESIGN §4.2） ----------------

    def _get_admins(self) -> list[str]:
        return [str(a) for a in self.context.get_config().get("admins_id", [])]

    def _get_client(self, self_id: str):
        """client_getter：self_id → CQHttp；未知账号或平台不可用返回 None（不静默换号）。"""
        platform_id = self._platform_by_self.get(self_id)
        if platform_id is None:
            return None
        platform = self.context.get_platform_inst(platform_id)
        if platform is None:
            return None
        try:
            return platform.get_client()
        except Exception as exc:  # noqa: BLE001
            self.logger.error("get_client 失败：platform_id=%s err=%s", platform_id, exc)
            return None

    async def _send_notice(self, target_type: str, target_id: str, text: str) -> bool:
        """Notifier 的 send_func：构造 session 串逐平台投递，任一成功即 True。

        context.send_message 找不到匹配平台时返回 False 而非抛异常（框架
        context.py:508-571）。必须据实回传：恒返回 True 会让 Notifier 的三级
        降级链（审批群→审批员→管理员）在首个不可达目标上误判"已送达"而提前
        return，通知静默蒸发且不记 error（HIGH-3）。返回 falsy 时继续尝试下一
        平台，全部落空才 return False，让降级链接手下一目标。
        """
        message_type = "GroupMessage" if target_type == "group" else "FriendMessage"
        platform_ids = list(dict.fromkeys(self._platform_by_self.values())) or ["aiocqhttp"]
        for platform_id in platform_ids:
            session = f"{platform_id}:{message_type}:{target_id}"
            try:
                ok = await self.context.send_message(session, MessageChain().message(text))
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("通知投递失败：session=%s err=%s", session, exc)
                continue
            if ok:
                return True
            self.logger.warning("通知投递未匹配平台：session=%s", session)
        return False

    # ---------------- 原始事件分流器（DESIGN §4.1 第 1 条） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=RAW_DISPATCHER_PRIORITY)
    async def on_raw_event(self, event: AstrMessageEvent):
        """request/notice 原始事件入口：解析 → 分流 → 仅消费时 stop_event。"""
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            if not isinstance(raw, dict):
                return
            if raw.get("post_type") not in ("request", "notice"):
                return
            parsed = parse_raw(raw)
            if parsed is None:
                return  # 未消费的类型（戳一戳等）不 stop，不影响其他插件
            await self._register_account(event)
            if isinstance(parsed, NoticeEvent):
                if self._notice_handler is None:
                    return  # Plan 4 注入前不消费 notice，也不 stop
                # stop 决定权完全收敛回 _on_notice：should_consume 命中才 stop，
                # 未消费的 notice（他人进退群/被踢/被设管理员等）不 stop——否则
                # priority=20000 会抢先静默下线其他插件的群成员事件（HIGH-1，§4.1）。
                await self._notice_handler(parsed, event)
                return
            await self.approval.handle_request(
                parsed, str(event.get_self_id()), event.get_platform_id()
            )
            event.stop_event()
        except Exception as exc:  # noqa: BLE001 - 高频必经点，异常放行（DESIGN §14）
            self.logger.error("分流器异常（事件已放行）：%s", exc, exc_info=True)

    async def _register_account(self, event: AstrMessageEvent) -> None:
        """账号注册表：每条经本插件的事件都幂等登记（DESIGN §4.2 / HIGH-4）。

        幂等（AccountRegistry.register 相同映射不写库）、异常吞掉、不外抛——
        本方法在高频必经点（分流器 on_raw_event 与 ToS 拦截器 _tos_gate_inner）
        被调用，登记失败绝不能阻断消息处理，也不该污染上层兜底日志。
        """
        try:
            self_id = str(event.get_self_id())
            platform_id = event.get_platform_id()
            if not self_id or not platform_id:
                return
            self._platform_by_self[self_id] = platform_id
            await self.accounts.register(self_id, platform_id)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("账号登记失败（已忽略）：%s", exc)

    async def _probe_online_accounts(self) -> None:
        """initialize 主动探测：把已连接的 aiocqhttp 账号提前登记进注册表（HIGH-4）。

        全新部署在收到第一条群消息/notice 前注册表为空，_get_client 恒返回
        None（群/好友列表、审批执行、抽查、WebUI 账号选择器全不可用）。这里对
        在线 aiocqhttp 实例做一次 best-effort 探测提前 seeding；反向 WebSocket
        尚未连上时探测不到属正常，之后第一条群消息经 _tos_gate_inner 仍会自愈，
        因此本探测只加速、不作为正确性依赖（DESIGN §4.2 以持久化注册表为准）。
        """
        try:
            manager = getattr(self.context, "platform_manager", None)
            insts = list(getattr(manager, "platform_insts", None) or [])
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("枚举平台实例失败，跳过账号探测：%s", exc)
            return
        for inst in insts:
            try:
                meta = inst.meta()
                if getattr(meta, "name", "") != "aiocqhttp":
                    continue  # meta().name 为适配器类型；meta().id 才是实例 platform_id
                platform_id = str(getattr(meta, "id", "") or "")
                if not platform_id:
                    continue
                client = inst.get_client()
                # 反向 WS 的 _wsr_api_clients 以 self_id 为键，即当前已连接的账号；
                # 全程 getattr 守卫，取不到就静默降级，不使插件正确性依赖此私有结构。
                api_clients = getattr(client, "_wsr_api_clients", None)
                self_ids = list(api_clients.keys()) if isinstance(api_clients, dict) else []
                for raw_self_id in self_ids:
                    self_id = str(raw_self_id)
                    if not self_id.isdigit():
                        continue  # 过滤 "*" 等通配 self_id
                    self._platform_by_self[self_id] = platform_id
                    await self.accounts.register(self_id, platform_id)
                    self.logger.info("探测到在线账号 %s@%s，已登记", self_id, platform_id)
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("探测平台实例账号失败（跳过）：%s", exc)

    # ---------------- 指令公共小工具 ----------------

    @staticmethod
    def _args_after(event: AstrMessageEvent, command: str) -> str:
        text = (event.message_str or "").strip()
        return text[len(command):].strip() if text.startswith(command) else text

    async def _text_reply(self, event: AstrMessageEvent, text: str):
        """列表类输出：render_as_image=true 时转图片，失败回退纯文本（DESIGN §8.2）。"""
        if self.cfg.output.render_as_image:
            try:
                url = await self.text_to_image(text)
                return event.image_result(url)
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("text_to_image 失败，回退纯文本：%s", exc)
        return event.plain_result(text)

    async def _group_names(self, self_id: str) -> dict[str, str]:
        try:
            return {g["group_id"]: g["group_name"] for g in await self.roster.list_groups(self_id)}
        except RosterError:
            return {}

    async def _friend_names(self, self_id: str) -> dict[str, str]:
        try:
            return {
                f["user_id"]: (f["remark"] or f["nickname"])
                for f in await self.roster.list_friends(self_id)
            }
        except RosterError:
            return {}

    async def _confirmed_batch(
        self,
        event: AstrMessageEvent,
        action: str,
        prompt: str,
        runner: Callable[[str], Awaitable[BatchResult]],
        targets: list[str],
    ):
        """退群/删好友公共流程：确认 → 执行 → 审计 → 汇总（DESIGN §8.2）。"""
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError as exc:
            yield event.plain_result(str(exc))
            return
        if not confirmed:
            yield event.plain_result("已取消。")
            return
        result = await runner(str(event.get_self_id()))
        await self.store.add_audit(
            action,
            ",".join(targets),
            json.dumps({"ok": result.ok, "failed": result.failed}, ensure_ascii=False),
            str(event.get_sender_id()),
            "command",
        )
        yield event.plain_result(result.summary_text())

    # ---------------- 关系管理指令（DESIGN §8.1：Bot 全局管理员） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("群列表")
    async def cmd_list_groups(self, event: AstrMessageEvent):
        """群列表 [页码]"""
        page = parse_page(self._args_after(event, "群列表"))
        try:
            groups = await self.roster.list_groups(str(event.get_self_id()))
        except RosterError as exc:
            yield event.plain_result(str(exc))
            return
        yield await self._text_reply(event, self.roster.format_groups_text(groups, page))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("好友列表")
    async def cmd_list_friends(self, event: AstrMessageEvent):
        """好友列表 [页码]"""
        page = parse_page(self._args_after(event, "好友列表"))
        try:
            friends = await self.roster.list_friends(str(event.get_self_id()))
        except RosterError as exc:
            yield event.plain_result(str(exc))
            return
        yield await self._text_reply(event, self.roster.format_friends_text(friends, page))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("退群")
    async def cmd_leave_groups(self, event: AstrMessageEvent):
        """退群 <群号...>：列出目标详情 → 二次确认 → 批量执行（DESIGN §8.2）。"""
        group_ids = parse_id_list(self._args_after(event, "退群"))
        if not group_ids:
            yield event.plain_result("用法：退群 <群号> [群号...]")
            return
        names = await self._group_names(str(event.get_self_id()))
        details = "、".join(f"{gid}（{names.get(gid, '未知群名')}）" for gid in group_ids)
        prompt = (
            f"将退出 {len(group_ids)} 个群：{details}\n"
            "回复「确认」执行，「取消」放弃（60 秒超时）。"
        )
        async for res in self._confirmed_batch(
            event,
            "leave_group",
            prompt,
            lambda sid: self.roster.leave_groups(sid, group_ids),
            group_ids,
        ):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("删好友")
    async def cmd_delete_friends(self, event: AstrMessageEvent):
        """删好友 <QQ...>：列出目标详情 → 二次确认 → 批量执行（DESIGN §8.2）。"""
        user_ids = parse_id_list(self._args_after(event, "删好友"))
        if not user_ids:
            yield event.plain_result("用法：删好友 <QQ> [QQ...]")
            return
        names = await self._friend_names(str(event.get_self_id()))
        details = "、".join(f"{uid}（{names.get(uid, '未知昵称')}）" for uid in user_ids)
        prompt = (
            f"将删除 {len(user_ids)} 个好友：{details}\n"
            "回复「确认」执行，「取消」放弃（60 秒超时）。"
        )
        async for res in self._confirmed_batch(
            event,
            "delete_friend",
            prompt,
            lambda sid: self.roster.delete_friends(sid, user_ids),
            user_ids,
        ):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("拉黑群")
    async def cmd_block_group(self, event: AstrMessageEvent):
        """拉黑群 <群号> [理由]"""
        parts = self._args_after(event, "拉黑群").split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            yield event.plain_result("用法：拉黑群 <群号> [理由]")
            return
        reason = parts[1] if len(parts) > 1 else ""
        yield event.plain_result(
            await self.blacklist.block_group(
                parts[0], reason, str(event.get_sender_id()), "command"
            )
        )

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("拉黑用户")
    async def cmd_block_user(self, event: AstrMessageEvent):
        """拉黑用户 <QQ> [理由]"""
        parts = self._args_after(event, "拉黑用户").split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            yield event.plain_result("用法：拉黑用户 <QQ> [理由]")
            return
        reason = parts[1] if len(parts) > 1 else ""
        yield event.plain_result(
            await self.blacklist.block_user(
                parts[0], reason, str(event.get_sender_id()), "command"
            )
        )

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("解除拉黑")
    async def cmd_unblock(self, event: AstrMessageEvent):
        """解除拉黑 <群|用户> <ID>"""
        parts = self._args_after(event, "解除拉黑").split()
        target_types = {"群": "group", "用户": "user"}
        if len(parts) != 2 or parts[0] not in target_types or not parts[1].isdigit():
            yield event.plain_result("用法：解除拉黑 <群|用户> <ID>")
            return
        removed = await self.blacklist.unblock(
            target_types[parts[0]], parts[1], str(event.get_sender_id()), "command"
        )
        yield event.plain_result("已解除拉黑。" if removed else "该目标不在黑名单中。")

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("黑名单")
    async def cmd_list_blacklist(self, event: AstrMessageEvent):
        """黑名单 [页码]"""
        page = parse_page(self._args_after(event, "黑名单"))
        rows = await self.store.list_black()
        yield await self._text_reply(
            event, format_blacklist_text(rows, page, self.cfg.output.page_size)
        )

    # ---------------- 审批指令（审批员 ∪ Bot 管理员，函数体校验，DESIGN §8.1） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("待审")
    async def cmd_pending(self, event: AstrMessageEvent):
        """待审 [页码]"""
        if not can_review(
            str(event.get_sender_id()), self.cfg.approval.approvers, event.is_admin()
        ):
            return  # 无权限静默忽略（不暴露指令存在）
        page = parse_page(self._args_after(event, "待审"))
        yield await self._text_reply(event, await self.approval.list_pending_text(page))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("审批")
    async def cmd_decide(self, event: AstrMessageEvent):
        """审批 同意|拒绝|拉黑 <编号> [理由]"""
        if not can_review(
            str(event.get_sender_id()), self.cfg.approval.approvers, event.is_admin()
        ):
            return
        parsed = parse_decide_command(self._args_after(event, "审批"))
        if parsed is None:
            yield event.plain_result("用法：审批 同意|拒绝|拉黑 <编号> [理由]")
            return
        action, request_id, reason = parsed
        yield event.plain_result(
            await self.approval.decide(
                request_id, action, str(event.get_sender_id()), "command", reason
            )
        )

    # ---------------- 审批员管理（Bot 全局管理员） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("加审批员")
    async def cmd_add_approver(self, event: AstrMessageEvent):
        """加审批员 <QQ>"""
        async for res in self._mutate_approvers(event, "add", "加审批员"):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("减审批员")
    async def cmd_remove_approver(self, event: AstrMessageEvent):
        """减审批员 <QQ>"""
        async for res in self._mutate_approvers(event, "remove", "减审批员"):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("审批员列表")
    async def cmd_list_approvers(self, event: AstrMessageEvent):
        """审批员列表"""
        approvers = [str(a) for a in self.cfg.approval.approvers]
        yield event.plain_result(
            f"审批员（{len(approvers)}）：{'、'.join(approvers)}"
            if approvers
            else "尚未配置审批员。"
        )

    async def _mutate_approvers(self, event: AstrMessageEvent, op: str, command: str):
        """审批员增删：存 cfg.approval.approvers 并 save（DESIGN §5：配置不进库）。"""
        user_id = self._args_after(event, command).strip()
        current = [str(a) for a in self.cfg.approval.approvers]
        new_list, message = update_approvers(current, op, user_id)
        if new_list != current:
            approval_group = self._raw_config.setdefault("approval", {})
            approval_group["approvers"] = new_list
            self.cfg.reload()
            self.cfg.save()
            await self.store.add_audit(
                f"approver_{op}", user_id, "", str(event.get_sender_id()), "command"
            )
        yield event.plain_result(message)

    # ---------------- ToS 依赖注入闭包与受管任务（Plan 3，DESIGN §4.2/§4.3） ----------------

    def _get_platform_client(self, platform_id: str) -> Any | None:
        """platform_id → OneBot client（FRAMEWORK-NOTES §6）；不可用返回 None。

        与既有 `_get_client(self_id)`（self_id → client，供 roster/approval 使用）
        是两条不同的解析路径：TosService 落库存的是 platform_id（DESIGN §6），
        因此这里直接以 platform_id 查平台实例，不经 `_platform_by_self` 二次换算。
        """
        try:
            platform = self.context.get_platform_inst(platform_id)
            return platform.get_client() if platform is not None else None
        except Exception:
            logger.exception("获取平台 %s 的 client 失败", platform_id)
            return None

    def _wake_prefixes(self) -> tuple[str, ...]:
        """全局唤醒前缀（配置 wake_prefix，默认 ["/"]）。

        条款指令要容忍 "/同意条款" 这类带前缀的变体（DESIGN §6.2），
        读取失败或用户清空时回退 ("/",)——对指令匹配而言多一个前缀只是宽松超集。
        """
        try:
            raw = self.context.get_config().get("wake_prefix") or []
        except Exception:
            logger.exception("读取 wake_prefix 失败，按默认 / 处理")
            return ("/",)
        if isinstance(raw, str):
            raw = [raw]
        prefixes = tuple(str(p) for p in raw if str(p).strip())
        return prefixes or ("/",)

    def _spawn(self, coro: Any, name: str) -> None:
        """创建受管后台任务：强引用集合 + done callback 移除（DESIGN §4.3）。

        复用 Plan 2 的 `self._bg_tasks` 单一任务集合（禁止两套并存）。
        """
        task = asyncio.create_task(coro, name=f"steward-{name}")
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_task_done)

    def _on_task_done(self, task: asyncio.Task) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("后台任务 %s 异常退出：%r", task.get_name(), exc)

    # ---------------- notice 分流回调（Plan 2 装配点 / Plan 4 风控接管） ----------------

    async def _on_notice(self, ev: NoticeEvent, event: AstrMessageEvent) -> None:
        """Plan 2 分流器注入点：消费 §9 所列 notice -> RiskService；消费后 stop_event。

        未消费的 notice（戳一戳、他人进退群等）直接 return 不 stop，
        不影响其他插件（DESIGN §4.1）。RiskService.handle_notice 内部处理
        group_increase（Bot 自身入群）时先过 §9.2 风控，通过后再驱动
        `self.tos.handle_join`（DESIGN §6.2）——取代 Plan 3 装配阶段本方法的
        直接调用，避免重复实现入群分支（Plan 5 交接注意事项）。
        """
        if not should_consume(ev, str(event.get_self_id())):
            return
        await self.risk.handle_notice(ev, event)
        event.stop_event()

    # ---------------- ToS 拦截器（DESIGN §4.1 第 2 条 / §6.3） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE, priority=TOS_INTERCEPTOR_PRIORITY
    )
    async def tos_gate(self, event: AstrMessageEvent) -> None:
        """ToS 拦截器：未同意条款的群禁用消息类功能。

        priority 写在最内层装饰器上（FRAMEWORK-NOTES §2：外层 kwargs 被静默丢弃）。
        整体 try/except：本函数是每条群消息的必经点，异常一律放行（DESIGN §14）。
        """
        try:
            await self._tos_gate_inner(event)
        except Exception:
            logger.exception("ToS 拦截器异常，本条消息放行")

    async def _tos_gate_inner(self, event: AstrMessageEvent) -> None:
        if extract_post_type(event.message_obj.raw_message) != "message":
            return  # notice/request 被适配器标为 GROUP_MESSAGE，不归拦截器管（§4.1）
        # HIGH-4：每条群消息幂等登记账号——全新部署收到首条群消息即自愈，
        # 无需等到第一条 notice 才让 _get_client / WebUI 账号选择器可用。
        await self._register_account(event)
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return
        if not self.tos.ready:
            # DESIGN §6.3：缓存未就绪（initialize 加载完成前 / terminate 之后）
            # 放行且不计冷却，warning 由调用方记——decide_intercept 内另有同义兜底
            logger.warning("ToS 缓存未就绪，群 %s 本条消息放行", group_id)
            return
        self_id = str(event.message_obj.self_id)
        now = int(time.time())
        decision = self._decide_tos(event, group_id, self_id, now)
        if decision is InterceptDecision.RESET_LEFT:
            await self.tos.on_reset_left(group_id, self_id, now=now)
            self._spawn(self.tos.tick(now), "tos-reconcile")  # 触发一次对账
            decision = self._decide_tos(event, group_id, self_id, now)  # 按 pending 重判
        await self._apply_tos_decision(event, decision, group_id, self_id, now)

    def _decide_tos(
        self, event: AstrMessageEvent, group_id: str, self_id: str, now: int
    ) -> InterceptDecision:
        """拼装判定入参（判定逻辑全在 core，main 不做业务决策，DESIGN §4）。"""
        text = event.message_str or ""
        wake_prefixes = self._wake_prefixes()
        return self.tos.intercept(
            group_id,
            self_id,
            text,
            is_bot_admin=event.is_admin(),
            is_approver_cmd=is_approver_command(
                text,
                event.get_sender_id(),
                self.cfg.approval.approvers,
                APPROVER_COMMAND_NAMES,
                wake_prefixes,
            ),
            is_at_or_wake=bool(getattr(event, "is_at_or_wake_command", False)),
            now=now,
            wake_prefixes=wake_prefixes,
        )

    async def _apply_tos_decision(
        self,
        event: AstrMessageEvent,
        decision: InterceptDecision,
        group_id: str,
        self_id: str,
        now: int,
    ) -> None:
        """执行判定结果；群内文案一律由 TosService 内部发送（此处只转发不重复发）。"""
        if decision is InterceptDecision.PASS:
            return
        event.stop_event()  # 其余分支一律不再向下传播（DESIGN §6.3）
        if decision is InterceptDecision.SWALLOW:
            return
        if decision is InterceptDecision.PROMPT:
            await self.tos.on_prompt(group_id, self_id, now)
            return
        sender = event.get_sender_id()
        if decision is InterceptDecision.HANDLE_AGREE:
            result = await self.tos.agree(group_id, self_id, sender, via="command", now=now)
        elif decision is InterceptDecision.HANDLE_REJECT:
            result = await self.tos.reject(group_id, self_id, sender, via="command", now=now)
        else:
            return  # 自愈后仍非常规状态（行缺失/CAS 失败）→ 保守吞掉，等对账收敛
        logger.info("ToS 指令：group=%s user=%s → %s", group_id, sender, result)

    # ---------------- LLM 请求统一门禁（DESIGN §4.1 第 3 条 / §16.3 / §17.3） ----------------

    @filter.on_llm_request()
    async def llm_request_gate(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """LLM 请求统一门禁：自主屏蔽拦截 → ToS 兜底 → 自卫准则注入。

        DESIGN §17.3：屏蔽的执行点只有这里——不用消息管道拦截器 stop_event
        （HIGH-1 教训：会连带吞掉其他插件的事件，签到/点歌等不应受屏蔽影响）。
        本钩子天然覆盖 empty_mention_waiting 绕过路径（§16.3）。
        屏蔽检查必须排在 ToS 检查之前（§17.3）；准则注入排在两项放行之后。
        整体 try/except：异常一律放行并记 error（§14）。
        """
        try:
            if event.get_platform_name() != "aiocqhttp":
                return
            if await self._autonomy_mute_gate(event):
                return
            if self._tos_llm_gate(event):
                return
            self._inject_guidelines(req)
        except Exception:
            logger.exception("on_llm_request 门禁异常，放行")

    async def _autonomy_mute_gate(self, event: AstrMessageEvent) -> bool:
        """自主屏蔽拦截；返回 True 表示已阻断本次 LLM 请求。"""
        if not self.cfg.autonomy.enabled or getattr(self, "mutes", None) is None:
            return False
        if event.is_admin():
            return False  # 管理员不可被屏蔽（§17.5 防自锁的第二道防线）
        inform = await self.mutes.check_blocked(str(event.get_sender_id()))
        if inform is None:
            return False
        if inform:
            # 首次命中发一次性告知；之后完全静默（§17.3）
            await event.send(event.plain_result(inform))
        event.stop_event()
        return True

    def _tos_llm_gate(self, event: AstrMessageEvent) -> bool:
        """ToS 兜底（Plan 3 原 tos_llm_gate 逻辑，原样搬入）；True 表示已阻断。

        框架内置"空 @ 唤醒"handler 优先级 ≈ maxsize，先于本插件拦截器执行，
        裸 @Bot 仍会触发 LLM——此处按缓存复查，未同意条款的群直接阻断。
        """
        group_id = str(event.get_group_id() or "")
        if not group_id or not self.cfg.tos.enabled or not self.tos.ready:
            return False
        if event.is_admin():
            return False
        status = self.tos.get_cached(group_id, str(event.message_obj.self_id))
        if status is None or status in (STATUS_AGREED, STATUS_EXEMPT):
            return False
        event.stop_event()
        logger.info("群 %s 未同意服务条款（%s），已阻断 LLM 请求", group_id, status)
        return True

    def _inject_guidelines(self, req: ProviderRequest) -> None:
        """自卫准则注入（DESIGN §17.2）：总开关关闭时不注入。"""
        if not self.cfg.autonomy.enabled or req is None:
            return
        injection = build_system_injection(self.cfg.autonomy.guidelines)
        req.system_prompt = f"{req.system_prompt or ''}\n{injection}".strip()

    # ---------------- 启动自检（DESIGN §4.1 / §13 / §16） ----------------

    def _run_startup_checks(self) -> None:
        """全部只 warning/error，不阻断插件加载。"""
        global_cfg = self._global_config_mapping()
        if global_cfg is None:
            logger.warning("读取全局配置失败，跳过 §16 配置冲突自检")
        else:
            for warning in collect_global_config_warnings(global_cfg):
                logger.warning("[配置冲突] %s", warning)
        for key in texts.validate_templates(self.cfg):
            logger.warning("[文案模板] %s 含非法占位符，该占位符将原样输出", key)
        self._check_handler_priorities()

    def _global_config_mapping(self) -> dict[str, Any] | None:
        try:
            return dict(self.context.get_config())
        except Exception:
            logger.exception("读取全局配置失败")
            return None

    def _check_handler_priorities(self) -> None:
        """从注册表读回实际 priority 自检（DESIGN §4.1 实现纪律）。

        filter 装饰器叠加时非最内层的 kwargs 会被静默丢弃（FRAMEWORK-NOTES §2）：
        priority 失效不报错，只会让拦截器排到内置 handler 之后——必须启动即发现。
        注册表属框架内部路径，导入失败只降级为跳过自检，不影响插件加载。
        """
        try:
            from astrbot.core.star.star_handler import star_handlers_registry
        except Exception:
            logger.warning("无法导入 star_handlers_registry，跳过 priority 自检")
            return
        module = type(self).__module__
        expected = {
            "tos_gate": TOS_INTERCEPTOR_PRIORITY,
            RAW_DISPATCHER_HANDLER: RAW_DISPATCHER_PRIORITY,
        }
        for name, want in expected.items():
            md = star_handlers_registry.get_handler_by_full_name(f"{module}_{name}")
            if md is None:
                logger.error("handler %s 未注册，事件链不完整", name)
                continue
            got = md.extras_configs.get("priority", 0)
            if got != want:
                logger.error(
                    "handler %s 的 priority 实际为 %s，期望 %s——"
                    "请把 priority 写在最内层 filter 装饰器上",
                    name,
                    got,
                    want,
                )

    # ---------------- 统一后台调度（DESIGN §4.3 / §6.2） ----------------

    async def _scheduler_loop(self) -> None:
        """每 300s 依次驱动各域 tick(now)；单域异常不影响其他域与后续轮次。

        首轮延迟一个周期：插件 initialize 时协议端往往尚未连上，
        此刻 get_group_list 必失败（对账逻辑会整轮跳过，白跑一轮）。
        """
        while True:
            await asyncio.sleep(SCHEDULER_INTERVAL_SECONDS)
            now = int(time.time())
            for name, service in self._tick_services():
                try:
                    await service.tick(now)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("后台任务 %s.tick 异常（下轮重试）", name)

    def _tick_services(self) -> list[tuple[str, Any]]:
        """实现了 `async def tick(self, now: int)` 的域服务。

        挂载约定：新增域服务实现同名方法后加入本表即接入调度；
        Plan 4 的 risk（风暴窗口维护，§9.1）已按此约定接入，inspect 无 tick 不挂载。
        """
        candidates = (
            ("tos", getattr(self, "tos", None)),
            ("approval", getattr(self, "approval", None)),
            ("risk", getattr(self, "risk", None)),
            ("mutes", getattr(self, "mutes", None)),
        )
        return [(n, s) for n, s in candidates if s is not None and hasattr(s, "tick")]

    # ---------------- ToS 管理指令（DESIGN §8.1：ADMIN） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("条款状态")
    async def cmd_tos_status(
        self, event: AstrMessageEvent, status: str = "", page: int = 1
    ):
        """查询本账号各群的服务条款状态。

        用法：条款状态 [pending|agreed|exempt|left] [页码]
        只列当前账号（self_id）的数据——绝不静默跨账号展示（DESIGN §4.2）。
        """
        wanted = status.strip() or None
        if wanted is not None and wanted not in TOS_STATUS_CHOICES:
            yield event.plain_result(
                f"未知状态：{status}（可选：{'/'.join(TOS_STATUS_CHOICES)}）"
            )
            return
        self_id = str(event.message_obj.self_id)
        rows = await self.tos.list_status(self_id=self_id, status=wanted)
        if not rows:
            yield event.plain_result(f"账号 {self_id} 暂无匹配的群条款记录")
            return
        yield await self._text_reply(
            event, _format_tos_page(rows, page, self.cfg.output.page_size)
        )

    # ---------------- 自主屏蔽管理指令（DESIGN §17.5，ADMIN） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("屏蔽列表")
    async def cmd_list_mutes(self, event: AstrMessageEvent):
        """屏蔽列表 [页码]：查看生效中的自主屏蔽。"""
        page = parse_page(self._args_after(event, "屏蔽列表"))
        rows = await self.mutes.list_active()
        yield await self._text_reply(
            event, format_mute_list(rows, int(time.time()), page, self.cfg.output.page_size)
        )

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("解除屏蔽")
    async def cmd_unmute(self, event: AstrMessageEvent):
        """解除屏蔽 <QQ号>：撤销一条生效中的自主屏蔽（误判兜底）。"""
        target = self._args_after(event, "解除屏蔽")
        if not target.isdigit():
            yield event.plain_result("用法：解除屏蔽 <QQ号>")
            return
        removed = await self.mutes.revoke(target, str(event.get_sender_id()), "command")
        yield event.plain_result(
            f"已解除对 {target} 的屏蔽。" if removed else f"{target} 当前没有生效中的屏蔽。"
        )

    # ---------------- 抽查指令（DESIGN §10 / §8.1：Bot 全局管理员） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("抽查")
    async def cmd_inspect(self, event: AstrMessageEvent, group_id: str, count: int = 0):
        """抽查 [群号] [数量]：拉取群最近聊天记录并以合并转发回复（仅 Bot 管理员，§10）。

        count 缺省 0 由 `InspectService.clamp_count` 归一到 inspect.default_count；
        回复/降级/审计留痕均由 InspectService 内部完成，本指令只做参数转发。
        """
        await self.inspector.inspect_to_event(event, group_id, count)

    # ---------------- WebUI 路由装配（DESIGN §12.2，Plan 5） ----------------

    def _register_web_api(self) -> None:
        """注册 WebUI 后端路由（DESIGN §12.2，路由前缀 ROUTE_PREFIX）。"""
        api = self.webapi
        routes = [
            ("/summary", api.get_summary, ["GET"], "概览统计"),
            ("/tos", api.get_tos, ["GET"], "条款状态列表"),
            ("/requests", api.get_requests, ["GET"], "审批队列"),
            ("/blacklist", api.get_blacklist, ["GET"], "黑名单列表"),
            ("/logs", api.get_logs, ["GET"], "审计日志"),
            ("/groups", api.get_groups, ["GET"], "群列表（实时）"),
            ("/friends", api.get_friends, ["GET"], "好友列表（实时）"),
            ("/tos/set", api.post_tos_set, ["POST"], "条款状态覆盖"),
            ("/requests/decide", api.post_requests_decide, ["POST"], "审批裁决"),
            ("/blacklist/add", api.post_blacklist_add, ["POST"], "拉黑"),
            ("/blacklist/remove", api.post_blacklist_remove, ["POST"], "解除拉黑"),
            ("/groups/leave", api.post_groups_leave, ["POST"], "批量退群"),
            ("/friends/delete", api.post_friends_delete, ["POST"], "批量删好友"),
            ("/mutes", api.get_mutes, ["GET"], "自主屏蔽列表"),
            ("/mutes/revoke", api.post_mutes_revoke, ["POST"], "撤销自主屏蔽"),
        ]
        for suffix, handler, methods, desc in routes:
            self.context.register_web_api(f"{ROUTE_PREFIX}{suffix}", handler, methods, desc)

    def _llm_guard(self, event: AstrMessageEvent) -> str | None:
        """11 个 LLM 工具共用的前两行硬校验（DESIGN §11：is_admin + aiocqhttp 平台）。"""
        return llm_tools.check_access(event.is_admin(), event.get_platform_name())

    # ---------------- LLM 工具：查询类（DESIGN §11） ----------------
    #
    # 必须物理定义在本类体内，不能搬去 core/llm_tools.py：AstrBot 加载器按
    # `handler.__module__ == 插件主模块路径` 判断一个 @filter.llm_tool 是否属于
    # 本插件并据此 functools.partial 绑定 self（star_manager.py 加载阶段实读确
    # 认，见本 Task 对应计划 Architecture 一节）。__module__ 由 def 语句所在模
    # 块决定，写在 core/ 里绑定必然失效。方法体本身只做两行权限校验 + 转调
    # core/llm_tools.py 纯函数与既有域服务，业务逻辑不下沉到这里（"薄壳"）。

    @filter.llm_tool(name="steward_list_groups")
    async def steward_list_groups(self, event: AstrMessageEvent, page: int = 1) -> str:
        """列出 Bot 当前账号已加入的全部 QQ 群（含群号/群名/人数）。

        Args:
            page(number): 页码，从 1 开始，默认第 1 页。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        self_id = str(event.get_self_id())
        try:
            groups = await self.roster.list_groups(self_id)
        except RosterError as exc:
            return str(exc)
        return llm_tools.wrap_untrusted(self.roster.format_groups_text(groups, int(page)))

    @filter.llm_tool(name="steward_list_friends")
    async def steward_list_friends(self, event: AstrMessageEvent, page: int = 1) -> str:
        """列出 Bot 当前账号的全部 QQ 好友（含 QQ 号/昵称/备注）。

        Args:
            page(number): 页码，从 1 开始，默认第 1 页。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        self_id = str(event.get_self_id())
        try:
            friends = await self.roster.list_friends(self_id)
        except RosterError as exc:
            return str(exc)
        return llm_tools.wrap_untrusted(self.roster.format_friends_text(friends, int(page)))

    @filter.llm_tool(name="steward_list_pending_requests")
    async def steward_list_pending_requests(self, event: AstrMessageEvent, page: int = 1) -> str:
        """列出当前待人工审批的好友申请与群邀请（编号/昵称/群/验证信息）。

        Args:
            page(number): 页码，从 1 开始，默认第 1 页。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        text = await self.approval.list_pending_text(int(page))
        return llm_tools.wrap_untrusted(text)

    @filter.llm_tool(name="steward_get_tos_status")
    async def steward_get_tos_status(self, event: AstrMessageEvent, group_id: str = "") -> str:
        """查询群的服务条款（ToS）同意状态；group_id 留空则返回本账号全部群组的状态汇总。

        Args:
            group_id(string): 群号，留空查询全部群的状态汇总。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        self_id = str(event.get_self_id())
        rows = await self.tos.list_status(self_id)
        text = llm_tools.build_tos_status_text(rows, group_id.strip() or None)
        return llm_tools.wrap_untrusted(text)

    @filter.llm_tool(name="steward_list_blacklist")
    async def steward_list_blacklist(self, event: AstrMessageEvent, page: int = 1) -> str:
        """列出黑名单（群 + 用户，黑名单为全局语义，跨账号生效）。

        Args:
            page(number): 页码，从 1 开始，默认第 1 页。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        rows = await self.store.list_black()
        text = format_blacklist_text(rows, int(page), self.cfg.output.page_size)
        return llm_tools.wrap_untrusted(text)

    # ---------------- LLM 工具：操作类（均经 confirm_action 二次确认） ----------------

    @filter.llm_tool(name="steward_leave_group")
    async def steward_leave_group(self, event: AstrMessageEvent, group_id: str) -> str:
        """退出指定 QQ 群，需要管理员二次确认后才会执行。

        Args:
            group_id(string): 要退出的群号。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        group_id = group_id.strip()
        self_id = str(event.get_self_id())
        group_name = (await self._group_names(self_id)).get(group_id, "")
        prompt = llm_tools.build_leave_group_confirm_text(group_id, group_name)
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError:
            return llm_tools.CONFIRM_BUSY_TEXT
        if not confirmed:
            return "已取消。"
        result = await self.roster.leave_groups(self_id, [group_id])
        operator = str(event.get_sender_id())
        await self.store.add_audit("leave_group", group_id, result.summary_text(), operator, "llm")
        return result.summary_text()

    @filter.llm_tool(name="steward_delete_friend")
    async def steward_delete_friend(self, event: AstrMessageEvent, user_id: str) -> str:
        """删除指定 QQ 好友，需要管理员二次确认后才会执行。

        Args:
            user_id(string): 要删除好友的 QQ 号。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        user_id = user_id.strip()
        self_id = str(event.get_self_id())
        nickname = ""
        try:
            friends = await self.roster.list_friends(self_id)
            match = next((f for f in friends if f["user_id"] == user_id), None)
            if match is not None:
                nickname = match.get("remark") or match.get("nickname") or ""
        except RosterError:
            pass
        prompt = llm_tools.build_delete_friend_confirm_text(user_id, nickname)
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError:
            return llm_tools.CONFIRM_BUSY_TEXT
        if not confirmed:
            return "已取消。"
        result = await self.roster.delete_friends(self_id, [user_id])
        operator = str(event.get_sender_id())
        await self.store.add_audit("delete_friend", user_id, result.summary_text(), operator, "llm")
        return result.summary_text()

    @filter.llm_tool(name="steward_block_group")
    async def steward_block_group(
        self, event: AstrMessageEvent, group_id: str, reason: str = ""
    ) -> str:
        """将指定 QQ 群拉入黑名单，需要管理员二次确认；命中后 Bot 会自动退出该群。

        Args:
            group_id(string): 要拉黑的群号。
            reason(string): 拉黑原因，可留空。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        group_id = group_id.strip()
        if self.blacklist.is_protected_group(group_id):
            return f"{group_id} 是审批群 manage_group，禁止拉黑（防自锁）。"
        self_id = str(event.get_self_id())
        group_name = (await self._group_names(self_id)).get(group_id, "")
        prompt = llm_tools.build_block_group_confirm_text(group_id, group_name, reason)
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError:
            return llm_tools.CONFIRM_BUSY_TEXT
        if not confirmed:
            return "已取消。"
        operator = str(event.get_sender_id())
        return await self.blacklist.block_group(group_id, reason, operator, "llm")

    @filter.llm_tool(name="steward_block_user")
    async def steward_block_user(
        self, event: AstrMessageEvent, user_id: str, reason: str = ""
    ) -> str:
        """将指定 QQ 用户拉入黑名单，需要管理员二次确认；审批员与 Bot 管理员不可被拉黑。

        Args:
            user_id(string): 要拉黑的 QQ 号。
            reason(string): 拉黑原因，可留空。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        user_id = user_id.strip()
        if self.blacklist.is_protected_user(user_id):
            return f"{user_id} 是审批员或 Bot 管理员，禁止拉黑。"
        self_id = str(event.get_self_id())
        nickname = ""
        try:
            friends = await self.roster.list_friends(self_id)
            match = next((f for f in friends if f["user_id"] == user_id), None)
            if match is not None:
                nickname = match.get("remark") or match.get("nickname") or ""
        except RosterError:
            pass
        prompt = llm_tools.build_block_user_confirm_text(user_id, nickname, reason)
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError:
            return llm_tools.CONFIRM_BUSY_TEXT
        if not confirmed:
            return "已取消。"
        operator = str(event.get_sender_id())
        return await self.blacklist.block_user(user_id, reason, operator, "llm")

    @filter.llm_tool(name="steward_unblock")
    async def steward_unblock(
        self, event: AstrMessageEvent, target_type: str, target_id: str
    ) -> str:
        """将群或用户从黑名单移除，需要管理员二次确认；仅移除名单记录，不自动恢复群/好友关系。

        Args:
            target_type(string): 取值 group 或 user。
            target_id(string): 群号或 QQ 号。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        target_type = target_type.strip().lower()
        target_id = target_id.strip()
        if target_type not in ("group", "user"):
            return "target_type 必须是 group 或 user。"
        prompt = llm_tools.build_unblock_confirm_text(target_type, target_id)
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError:
            return llm_tools.CONFIRM_BUSY_TEXT
        if not confirmed:
            return "已取消。"
        operator = str(event.get_sender_id())
        removed = await self.blacklist.unblock(target_type, target_id, operator, "llm")
        return "已解除拉黑。" if removed else "该目标不在黑名单中。"

    @filter.llm_tool(name="steward_decide_request")
    async def steward_decide_request(
        self, event: AstrMessageEvent, request_id: int, action: str, reason: str = ""
    ) -> str:
        """审批一条待处理的好友申请或群邀请。同意（approve）需管理员二次确认，
        拒绝（reject）与拉黑（block）直接执行。

        Args:
            request_id(number): 待审申请编号（由 steward_list_pending_requests 提供）。
            action(string): 取值 approve、reject 或 block。
            reason(string): 处理理由，可留空。
        """
        if (denial := self._llm_guard(event)) is not None:
            return denial
        normalized = llm_tools.normalize_decide_action(action)
        if normalized is None:
            return "action 必须是 approve、reject 或 block。"
        operator = str(event.get_sender_id())
        if normalized == "approve":
            row = await self.store.get_request(int(request_id))
            if row is None:
                return f"未找到编号为 {request_id} 的申请。"
            prompt = llm_tools.build_decide_confirm_text(
                row.id, KIND_TEXTS.get(row.kind, row.kind), row.nickname, row.group_name
            )
            try:
                confirmed = await confirm_action(event, prompt)
            except ConfirmBusyError:
                return llm_tools.CONFIRM_BUSY_TEXT
            if not confirmed:
                return "已取消。"
        result = await self.approval.decide(int(request_id), normalized, operator, "llm", reason)
        # decide() 回执含 row.nickname/decided_by（申请人可控，仅 truncate 未定界）——
        # 回灌 LLM 前与 5 个查询类工具一致做截断+定界+警示（HIGH-6，DESIGN §11）。
        return llm_tools.wrap_untrusted(result)

    # ---------------- LLM 工具：自主决策域（DESIGN §17.1） ----------------
    #
    # ⚠ 以下两个工具**故意不做 event.is_admin() 校验**，也不得改用 self._llm_guard
    # （它含 is_admin）——这是 DESIGN §17.1 的设计例外：它们面向普通用户开放，
    # 是 Bot 人格的有限自卫能力。安全性由"工具不接受任何目标参数"保证：目标恒
    # 取 event 上下文，用户 A 无法诱导 Bot 屏蔽用户 B 或退出别的群，注入的最大
    # 伤害是自伤（自己被屏蔽）或提议进待审队列（无直接伤害）。
    # 部署要求：这两个工具必须在 Dashboard「组件」页保持 member 权限，误配 admin
    # 会使自主能力整体失效（README 已知风险 a）。

    @filter.llm_tool(name="steward_terminate_conversation")
    async def steward_terminate_conversation(
        self, event: AstrMessageEvent, tier: str = "", reason: str = ""
    ) -> str:
        """当对方连续辱骂、持续骚扰或刻意诱导你违规时，终止与**当前对话者**的对话：
        在所有群聊和私聊中暂时不再回应他，到期自动恢复。作用对象由系统按当前对话
        锁定，无法指定他人。

        Args:
            tier(string): 屏蔽时长档位，取配置中的档位标签（如 1h、24h、168h）或档位序号；留空按最短档处理。
            reason(string): 触发该判断的简要理由，用于管理员审计。
        """
        if (denial := llm_tools.check_platform(event.get_platform_name())) is not None:
            return denial
        return await self.mutes.terminate(
            str(event.get_sender_id()),
            tier,
            reason,
            self_id=str(event.get_self_id()),
            platform_id=self._platform_by_self.get(str(event.get_self_id()), "aiocqhttp"),
            # M-1：只落库/落通知，不回灌 LLM——净化交给 MuteService._clean()
            # 的 truncate_untrusted；此处不得再 wrap_untrusted（方向反了，见
            # DESIGN §17 Global Constraint：入库先 truncate，出库回灌 LLM 才 wrap）。
            trigger_summary=event.message_str or "",
        )

    @filter.llm_tool(name="steward_propose_leave_group")
    async def steward_propose_leave_group(self, event: AstrMessageEvent, reason: str = "") -> str:
        """当**当前群**持续出现针对你的恶意行为、你认为不宜继续留在该群时，向管理员
        提交一条退群提议（不会立即退群，需管理员批准）。作用对象恒为当前群，无法
        指定其他群；私聊中不可用。

        Args:
            reason(string): 提议退群的简要理由，会展示给管理员。
        """
        if (denial := llm_tools.check_platform(event.get_platform_name())) is not None:
            return denial
        group_id = str(event.get_group_id() or "")
        if not group_id:
            return PRIVATE_CHAT_TEXT
        self_id = str(event.get_self_id())
        return await self.proposals.propose_leave_group(
            group_id=group_id,
            self_id=self_id,
            platform_id=self._platform_by_self.get(self_id, "aiocqhttp"),
            group_name=(await self._group_names(self_id)).get(group_id, ""),
            reason=reason,
            # M-1：同上，不 wrap_untrusted，交给 ProposalService 内部截断净化。
            trigger_summary=event.message_str or "",
        )
