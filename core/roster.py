"""群/好友列表查询与退群/删好友批量执行（DESIGN §8.2）。

平台调用全部经 client_getter 注入（返回 aiocqhttp CQHttp 实例或 None），
本模块不 import astrbot / aiocqhttp；批量操作逐项 try/except 容错，
汇总为 BatchResult（DESIGN §14）。审计（audit_log）由入口层负责——
本服务无 store 依赖（构造签名系 Plan 2 契约）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .config import StewardConfig

logger = logging.getLogger(__name__)

ClientGetter = Callable[[str], Any]
"""client_getter(self_id) -> CQHttp | None；None 表示目标账号当前不可用。"""

CLIENT_OFFLINE_REASON = "账号不在线或协议端未连接"


class RosterError(RuntimeError):
    """列表查询失败（client 不可用 / API 异常），message 为用户可读文案。"""


@dataclass
class BatchResult:
    """批量操作结果：ok=成功 ID 列表，failed=[(ID, 失败原因)]。"""

    ok: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    def summary_text(self) -> str:
        if not self.ok and not self.failed:
            return "没有可执行的目标。"
        if not self.failed:
            return f"全部成功（{len(self.ok)} 项）：{'、'.join(self.ok)}"
        lines = [f"成功 {len(self.ok)} 项，失败 {len(self.failed)} 项。"]
        if self.ok:
            lines.append(f"成功：{'、'.join(self.ok)}")
        for target_id, reason in self.failed:
            lines.append(f"失败：{target_id}（{reason}）")
        return "\n".join(lines)


def parse_id_list(text: str) -> list[str]:
    """指令参数解析：空白/中英文逗号分隔的数字 ID，去重保序，丢弃非数字。"""
    seen: list[str] = []
    for token in text.replace("，", " ").replace(",", " ").split():
        if token.isdigit() and token not in seen:
            seen.append(token)
    return seen


def parse_page(text: str) -> int:
    """页码解析：非法/空/小于 1 一律返回 1。"""
    stripped = text.strip()
    if not stripped.isdigit():
        return 1
    return max(int(stripped), 1)


class RosterService:
    """群/好友关系查询与批量执行。"""

    def __init__(self, cfg: StewardConfig, client_getter: ClientGetter) -> None:
        self._cfg = cfg
        self._client_getter = client_getter

    def _client_or_raise(self, self_id: str) -> Any:
        client = self._client_getter(self_id)
        if client is None:
            raise RosterError(f"账号 {self_id} {CLIENT_OFFLINE_REASON}，无法执行。")
        return client

    async def list_groups(self, self_id: str) -> list[dict]:
        """返回规整化群列表：[{group_id: str, group_name: str, member_count: int}]。"""
        client = self._client_or_raise(self_id)
        try:
            rows = await client.call_action("get_group_list", self_id=int(self_id))
        except Exception as exc:  # noqa: BLE001 - 平台调用统一容错（DESIGN §14）
            logger.error("get_group_list 失败：self_id=%s err=%s", self_id, exc)
            raise RosterError(f"拉取群列表失败：{exc}") from exc
        return [
            {
                "group_id": str(row.get("group_id", "")),
                "group_name": str(row.get("group_name", "")),
                "member_count": int(row.get("member_count") or 0),
            }
            for row in rows or []
        ]

    async def list_friends(self, self_id: str) -> list[dict]:
        """返回规整化好友列表：[{user_id: str, nickname: str, remark: str}]。"""
        client = self._client_or_raise(self_id)
        try:
            rows = await client.call_action("get_friend_list", self_id=int(self_id))
        except Exception as exc:  # noqa: BLE001
            logger.error("get_friend_list 失败：self_id=%s err=%s", self_id, exc)
            raise RosterError(f"拉取好友列表失败：{exc}") from exc
        return [
            {
                "user_id": str(row.get("user_id", "")),
                "nickname": str(row.get("nickname", "")),
                "remark": str(row.get("remark", "")),
            }
            for row in rows or []
        ]

    def _paginate(self, lines: list[str], page: int, header: str) -> str:
        page_size = max(self._cfg.output.page_size, 1)
        total_pages = max((len(lines) + page_size - 1) // page_size, 1)
        current = min(max(page, 1), total_pages)
        start = (current - 1) * page_size
        body = "\n".join(lines[start : start + page_size])
        return f"{header}（第 {current}/{total_pages} 页，共 {len(lines)} 项）\n{body}"

    def format_groups_text(self, groups: list[dict], page: int) -> str:
        if not groups:
            return "群列表为空。"
        lines = [
            f"{g['group_id']}  {g['group_name']}（{g['member_count']} 人）" for g in groups
        ]
        return self._paginate(lines, page, "群列表")

    def format_friends_text(self, friends: list[dict], page: int) -> str:
        if not friends:
            return "好友列表为空。"
        lines = [f"{f['user_id']}  {f['remark'] or f['nickname']}" for f in friends]
        return self._paginate(lines, page, "好友列表")

    async def leave_groups(self, self_id: str, group_ids: list[str]) -> BatchResult:
        """逐群退群；client 不可用时全部计入 failed（不抛异常）。"""
        return await self._batch(self_id, group_ids, "set_group_leave", "group_id")

    async def delete_friends(self, self_id: str, user_ids: list[str]) -> BatchResult:
        """逐个删除好友；client 不可用时全部计入 failed（不抛异常）。"""
        return await self._batch(self_id, user_ids, "delete_friend", "user_id")

    async def _batch(
        self, self_id: str, ids: list[str], action: str, id_key: str
    ) -> BatchResult:
        result = BatchResult()
        client = self._client_getter(self_id)
        if client is None:
            result.failed = [(i, f"账号 {self_id} {CLIENT_OFFLINE_REASON}") for i in ids]
            return result
        for target_id in ids:
            if not target_id.isdigit():
                result.failed.append((target_id, "ID 必须为数字"))
                continue
            try:
                await client.call_action(
                    action, **{id_key: int(target_id)}, self_id=int(self_id)
                )
                result.ok.append(target_id)
            except Exception as exc:  # noqa: BLE001 - 逐项容错（DESIGN §14）
                logger.error(
                    "%s 失败：self_id=%s %s=%s err=%s", action, self_id, id_key, target_id, exc
                )
                result.failed.append((target_id, str(exc)))
        return result
