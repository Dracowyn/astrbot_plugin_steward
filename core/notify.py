"""管理员通知统一投递：审批群 → 审批员私聊 → Bot 管理员（DESIGN §9.1 / §14）。

- 依赖注入：send_func 由 main.py 绑定 context.send_message；测试注入 fake。
- 全局节流：同 category 通知在合并窗口内首条立即发，其余合并为一条延迟投递。
- 风暴摘要模式：set_storm_mode(True) 后除 "storm" 类别外全部按类计数缓冲，
  关闭时投递统计摘要（§9.1 跨群协同攻击熔断的通知侧）。
- 投递失败降级记日志，绝不向调用方抛异常。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import Any

logger = logging.getLogger(__name__)

SendFunc = Callable[[str, str, str], Awaitable[bool]]
"""(target_type: "group"|"private", target_id, text) -> 是否投递成功。"""

STORM_CATEGORY = "storm"
DEFAULT_MERGE_WINDOW_SECONDS = 60.0


class Notifier:
    def __init__(
        self,
        cfg: Any,
        send_func: SendFunc,
        *,
        get_admins: Callable[[], Sequence[str]] | None = None,
        merge_window: float = DEFAULT_MERGE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._send = send_func
        self._get_admins = get_admins or (lambda: ())
        self._window = merge_window
        self._clock = clock
        self._storm_mode = False
        self._storm_counts: dict[str, int] = {}
        self._last_sent: dict[str, float] = {}
        self._pending: dict[str, list[tuple[str, bool]]] = {}
        self._flush_tasks: dict[str, asyncio.Task] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    def set_storm_mode(self, enabled: bool) -> None:
        """风暴摘要模式（§9.1）：开启后除 storm 类别外全部按类计数缓冲。"""
        if enabled == self._storm_mode:
            return
        self._storm_mode = enabled
        if enabled:
            self._storm_counts = {}
            return
        counts, self._storm_counts = self._storm_counts, {}
        if not counts:
            return
        lines = [f"- {category}: {count} 条" for category, count in sorted(counts.items())]
        summary = "【风暴模式结束，期间被合并的通知】\n" + "\n".join(lines)
        self._spawn(self._deliver(summary))

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        if self._storm_mode and category != STORM_CATEGORY:
            self._storm_counts[category] = self._storm_counts.get(category, 0) + 1
            return
        now = self._clock()
        last = self._last_sent.get(category)
        if last is None or now - last >= self._window:
            self._last_sent[category] = now
            await self._deliver(text, escalate_to_admins)
            return
        self._pending.setdefault(category, []).append((text, escalate_to_admins))
        if category not in self._flush_tasks:
            delay = self._window - (now - last)
            self._flush_tasks[category] = asyncio.create_task(
                self._flush_later(category, delay)
            )

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _flush_later(self, category: str, delay: float) -> None:
        await asyncio.sleep(delay)
        self._flush_tasks.pop(category, None)
        entries = self._pending.pop(category, [])
        if not entries:
            return
        self._last_sent[category] = self._clock()
        await self._deliver(
            self._merge([text for text, _ in entries]),
            any(escalate for _, escalate in entries),
        )

    async def close(self) -> None:
        """terminate 时调用：停掉延迟任务、等待后台投递、不丢缓冲通知。"""
        for task in list(self._flush_tasks.values()):
            task.cancel()
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks.values(), return_exceptions=True)
        self._flush_tasks.clear()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        for category in sorted(self._pending):
            entries = self._pending.pop(category)
            if entries:
                await self._deliver(
                    self._merge([text for text, _ in entries]),
                    any(escalate for _, escalate in entries),
                )

    # ---------------- 投递链 ----------------

    async def _deliver(self, text: str, escalate_to_admins: bool = True) -> None:
        """审批群 → 审批员逐个私聊 →（可选）Bot 管理员；全链失败仅记 error。"""
        try:
            if await self._deliver_group(text):
                return
            if await self._deliver_privates(text, list(self._cfg.approval.approvers)):
                return
            if escalate_to_admins and await self._deliver_privates(
                text, list(self._get_admins())
            ):
                return
            logger.error("管理员通知全部投递失败，正文（截断）：%.200s", text)
        except Exception:
            logger.exception("管理员通知投递异常（已吞掉）")

    async def _deliver_group(self, text: str) -> bool:
        group_id = str(self._cfg.approval.manage_group).strip()
        if not group_id:
            return False
        return await self._send_one("group", group_id, text)

    async def _deliver_privates(self, text: str, targets: Sequence[str]) -> bool:
        delivered = False
        for target in targets:
            if await self._send_one("private", str(target), text):
                delivered = True
        return delivered

    async def _send_one(self, target_type: str, target_id: str, text: str) -> bool:
        try:
            return bool(await self._send(target_type, target_id, text))
        except Exception:
            logger.exception("通知投递失败：%s %s", target_type, target_id)
            return False

    @staticmethod
    def _merge(texts: list[str]) -> str:
        if len(texts) == 1:
            return texts[0]
        return f"【合并通知 ×{len(texts)}】\n" + "\n---\n".join(texts)
