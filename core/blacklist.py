"""黑名单统一服务：所有入口（指令/LLM/WebUI/自动）收敛到此（DESIGN §8.2）。

- 幂等 upsert（重复拉黑刷新原因），黑名单为全局语义（跨 self_id，DESIGN §16.8）；
- block_group 连带退群 / block_user 连带删好友受 cfg.blacklist 开关控制；
- 拒绝拉黑 Bot 管理员与审批员（防自锁）；
- 全部写操作落 audit_log。
不 import astrbot；平台副作用经 RosterService（其内部走 client_getter）。
notifier 仅持引用：Plan 4 滥用风控路径经本服务拉黑后自行通知。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence

from .accounts import AccountRegistry
from .config import StewardConfig
from .notify import Notifier
from .roster import RosterError, RosterService
from .store import BlackRow, Store
from .texts import COMMENT_LIMIT, truncate_untrusted

logger = logging.getLogger(__name__)

AdminsGetter = Callable[[], Sequence[str]]
"""返回 Bot 全局管理员 ID 列表（main 绑定读全局配置 admins_id 的闭包）。"""


def format_blacklist_text(rows: list[BlackRow], page: int, page_size: int) -> str:
    """黑名单分页文本（纯函数，供指令/LLM 复用）。"""
    if not rows:
        return "黑名单为空。"
    size = max(page_size, 1)
    total_pages = max((len(rows) + size - 1) // size, 1)
    current = min(max(page, 1), total_pages)
    lines = [f"黑名单（第 {current}/{total_pages} 页，共 {len(rows)} 项）"]
    for row in rows[(current - 1) * size : current * size]:
        kind = "群" if row.target_type == "group" else "用户"
        reason = f"，原因：{row.reason}" if row.reason else ""
        lines.append(
            f"[{kind}] {row.target_id}（来源 {row.source}，操作人 {row.operator}{reason}）"
        )
    return "\n".join(lines)


class BlacklistService:
    """黑名单统一入口服务。"""

    def __init__(
        self,
        store: Store,
        cfg: StewardConfig,
        notifier: Notifier,
        roster: RosterService,
        admins_getter: AdminsGetter,
        *,
        accounts: AccountRegistry | None = None,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._roster = roster
        self._admins_getter = admins_getter
        self._accounts = accounts

    def is_protected_user(self, user_id: str) -> bool:
        """Bot 管理员 ∪ 审批员不允许拉黑（DESIGN §8.2 防自锁）。"""
        protected = {str(a) for a in self._admins_getter()}
        protected.update(str(a) for a in self._cfg.approval.approvers)
        return str(user_id) in protected

    def is_protected_group(self, group_id: str) -> bool:
        """审批群（manage_group）不允许拉黑（HIGH-5 防自锁）。

        manage_group 是管理员通知的主通道；一旦被拉黑会连带退群，且重邀会被
        黑名单拒绝形成闭环，摧毁通知链路。ToS 域对 manage_group 有强制 exempt，
        黑名单域必须补上同一不变量。manage_group 未配置（空）时不保护任何群。
        """
        manage_group = str(self._cfg.approval.manage_group).strip()
        return bool(manage_group) and str(group_id) == manage_group

    async def _list_account_ids(self) -> list[str]:
        if self._accounts is None:
            logger.warning("BlacklistService 未注入 AccountRegistry，跳过连带动作")
            return []
        return [self_id for self_id, _ in await self._accounts.list_accounts()]

    async def block_group(self, group_id: str, reason: str, operator: str, source: str) -> str:
        """拉黑群（幂等）→ 开关开启时对所有在群账号退群 → 落审计。"""
        if self.is_protected_group(group_id):
            return f"不能拉黑 {group_id}：该群是审批群 manage_group（防自锁）。"
        clean_reason = truncate_untrusted(reason, COMMENT_LIMIT)
        await self._store.upsert_black("group", group_id, clean_reason, operator, source)
        await self._store.add_audit(
            "block_group",
            group_id,
            json.dumps({"reason": clean_reason}, ensure_ascii=False),
            operator,
            source,
        )
        left_parts: list[str] = []
        if self._cfg.blacklist.on_block_group_leave:
            left_parts = await self._leave_group_everywhere(group_id)
        suffix = f"；连带退群：{'；'.join(left_parts)}" if left_parts else ""
        return f"已拉黑群 {group_id}{suffix}"

    async def _leave_group_everywhere(self, group_id: str) -> list[str]:
        """对所有仍在该群的账号退群，返回逐账号结果摘要（逐项容错）。"""
        parts: list[str] = []
        for self_id in await self._list_account_ids():
            try:
                groups = await self._roster.list_groups(self_id)
            except RosterError as exc:
                logger.warning("拉黑群连带退群：账号 %s 群列表不可用，跳过（%s）", self_id, exc)
                continue
            if not any(g["group_id"] == group_id for g in groups):
                continue
            result = await self._roster.leave_groups(self_id, [group_id])
            parts.append(f"账号 {self_id} {result.summary_text()}")
        return parts

    async def block_user(self, user_id: str, reason: str, operator: str, source: str) -> str:
        """拉黑用户（防自锁）→ 幂等 upsert → 可选连带删好友 → 落审计。"""
        if self.is_protected_user(user_id):
            return f"不能拉黑 {user_id}：该 ID 是 Bot 管理员或审批员（防自锁）。"
        clean_reason = truncate_untrusted(reason, COMMENT_LIMIT)
        await self._store.upsert_black("user", user_id, clean_reason, operator, source)
        await self._store.add_audit(
            "block_user",
            user_id,
            json.dumps({"reason": clean_reason}, ensure_ascii=False),
            operator,
            source,
        )
        deleted_parts: list[str] = []
        if self._cfg.blacklist.on_block_user_delete_friend:
            deleted_parts = await self._delete_friend_everywhere(user_id)
        suffix = f"；连带删好友：{'；'.join(deleted_parts)}" if deleted_parts else ""
        return f"已拉黑用户 {user_id}{suffix}"

    async def _delete_friend_everywhere(self, user_id: str) -> list[str]:
        parts: list[str] = []
        for self_id in await self._list_account_ids():
            try:
                friends = await self._roster.list_friends(self_id)
            except RosterError as exc:
                logger.warning(
                    "拉黑用户连带删好友：账号 %s 好友列表不可用，跳过（%s）", self_id, exc
                )
                continue
            if not any(f["user_id"] == user_id for f in friends):
                continue
            result = await self._roster.delete_friends(self_id, [user_id])
            parts.append(f"账号 {self_id} {result.summary_text()}")
        return parts

    async def unblock(self, target_type: str, target_id: str, operator: str, source: str) -> bool:
        """仅移除名单记录，不自动恢复任何关系（DESIGN §8.2）。"""
        removed = await self._store.remove_black(target_type, target_id)
        if removed:
            await self._store.add_audit(
                "unblock", f"{target_type}:{target_id}", "", operator, source
            )
        return removed
