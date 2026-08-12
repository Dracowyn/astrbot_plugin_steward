"""astrbot_plugin_steward —— QQ 管家插件入口。

main.py 只做装饰器注册、依赖装配与参数转发，业务逻辑在 core/ 各域模块（DESIGN §4）。
Plan 2 装配：store / config / accounts / notifier + 原始事件分流器 + 审批与关系管理指令。
ToS 拦截器（Plan 3）、notice 风控（Plan 4）、LLM 工具与 WebUI（Plan 5）后续接入。

运行时以 data.plugins.astrbot_plugin_steward.main 包路径导入（star_manager.py:1114），
因此对 core 的导入必须使用包内相对导入。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, MutableMapping

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

from .core import texts
from .core.accounts import AccountRegistry
from .core.approval import (
    ApprovalService,
    can_review,
    parse_decide_command,
    update_approvers,
)
from .core.blacklist import BlacklistService, format_blacklist_text
from .core.config import StewardConfig
from .core.confirm import ConfirmBusyError, confirm_action
from .core.events import NoticeEvent, parse_raw
from .core.notify import Notifier
from .core.roster import BatchResult, RosterError, RosterService, parse_id_list, parse_page
from .core.store import Store

RAW_DISPATCH_PRIORITY = 20000
EXPIRE_SWEEP_INTERVAL_SECONDS = 600

NoticeHandler = Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]]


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
        """插件激活：开库、预热账号映射、模板校验、priority 自检、后台过期清理。"""
        data_dir = StarTools.get_data_dir("astrbot_plugin_steward")
        await self.store.open(data_dir / "steward.db")
        for self_id, platform_id in await self.accounts.list_accounts():
            self._platform_by_self[self_id] = platform_id
        for bad_key in texts.validate_templates(self.cfg):
            self.logger.warning("配置文案模板含非法占位符：%s", bad_key)
        self._verify_dispatch_priority()
        self._spawn_bg(self._expire_sweep_loop())

    async def terminate(self) -> None:
        """插件禁用/重载：停后台任务与延迟任务、冲刷通知缓冲，最后关库。"""
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        await self.approval.close()
        await self.notifier.close()
        await self.store.close()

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

    def _verify_dispatch_priority(self) -> None:
        """DESIGN §4.1：读回注册表校验分流器实际 priority（防装饰器 kwargs 静默丢弃）。"""
        try:
            from astrbot.core.star.star_handler import star_handlers_registry

            handlers = star_handlers_registry.get_handlers_by_module_name(self.__module__)
            for handler in handlers:
                if handler.handler_name != "on_raw_event":
                    continue
                actual = handler.extras_configs.get("priority", 0)
                if actual != RAW_DISPATCH_PRIORITY:
                    self.logger.error(
                        "分流器 priority 自检失败：期望 %s 实际 %s——priority 必须写在最内层装饰器",
                        RAW_DISPATCH_PRIORITY,
                        actual,
                    )
                return
            self.logger.error("分流器 priority 自检失败：注册表中未找到 on_raw_event")
        except Exception as exc:  # noqa: BLE001 - 自检失败不阻断启动
            self.logger.warning("priority 自检异常（跳过）：%s", exc)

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
        """Notifier 的 send_func：构造 session 串逐平台投递，任一成功即 True。"""
        message_type = "GroupMessage" if target_type == "group" else "FriendMessage"
        platform_ids = list(dict.fromkeys(self._platform_by_self.values())) or ["aiocqhttp"]
        for platform_id in platform_ids:
            session = f"{platform_id}:{message_type}:{target_id}"
            try:
                await self.context.send_message(session, MessageChain().message(text))
                return True
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("通知投递失败：session=%s err=%s", session, exc)
        return False

    # ---------------- 原始事件分流器（DESIGN §4.1 第 1 条） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=RAW_DISPATCH_PRIORITY)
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
                await self._notice_handler(parsed, event)
                event.stop_event()
                return
            await self.approval.handle_request(
                parsed, str(event.get_self_id()), event.get_platform_id()
            )
            event.stop_event()
        except Exception as exc:  # noqa: BLE001 - 高频必经点，异常放行（DESIGN §14）
            self.logger.error("分流器异常（事件已放行）：%s", exc, exc_info=True)

    async def _register_account(self, event: AstrMessageEvent) -> None:
        """账号注册表：首次见到即登记（DESIGN §4.2）。"""
        self_id = str(event.get_self_id())
        platform_id = event.get_platform_id()
        self._platform_by_self[self_id] = platform_id
        await self.accounts.register(self_id, platform_id)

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
