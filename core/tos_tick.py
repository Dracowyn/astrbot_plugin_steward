"""ToS 后台维护层（DESIGN §6.2）：自举 / 双向对账 / enforce 转换与回滚 /
提醒与超时退群 / 数据保留清理。

从 core/tos.py 拆出（文件体量纪律 <800 行），以混入类提供给 TosService；
常量经 core/tos.py re-export，`from core.tos import RECONCILE_PROMPT_LIMIT_PER_TICK`
继续有效。本模块不 import astrbot；平台调用经宿主类注入的 client_getter。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from . import texts
from .accounts import load_accounts_snapshot
from .store import Store, TosRow
from .tos_decide import STATUS_EXEMPT, STATUS_LEFT, STATUS_PENDING

logger = logging.getLogger(__name__)

RECONCILE_PROMPT_LIMIT_PER_TICK = 5  # 每轮补发条款上限（DESIGN §6.2，防风控/群发）
RECONCILE_PROMPT_INTERVAL_SECONDS = 2.0  # 补发间隔

_META_BOOTSTRAPPED_PREFIX = "bootstrapped:"
_META_TOS_ENABLED = "tos_enabled"


class TosTickMixin:
    """TosService 的后台维护混入（不自持状态，全部成员来自宿主类）。

    依赖契约——宿主类 TosService 必须提供：
    属性 `_store` / `_cfg` / `_notifier` / `_client` / `_sleep` / `_tick_lock`；
    方法 `_write_status` / `_send_group` / `_leave_group` / `_send_prompt` /
    `_lock_for` / `_deadline_from` / `_render` / `_audit`。
    下列注解只声明类型不赋值（`from __future__ import annotations` 下不求值），
    既不影响运行期属性查找，又让静态检查看得懂混入的依赖面。
    """

    _store: Store
    _cfg: Any
    _notifier: Any
    _client: Callable[[str], Any]
    _sleep: Callable[[float], Awaitable[None]]
    _tick_lock: asyncio.Lock

    # ---------------- 后台维护（DESIGN §6.2） ----------------

    async def tick(self, now: int) -> None:
        """每 300s 由 main._scheduler_loop 调度；tick 互斥防重入。

        顺序：enabled 迁移重算 → 逐账号（自举/对账/enforce 转换/提醒/超时）
        → enforce 回滚 → 数据保留清理。单账号异常不影响其他账号。
        """
        if self._tick_lock.locked():
            return
        async with self._tick_lock:
            try:
                await self._tick_enabled_transition(now)
            except Exception:
                logger.exception("ToS enabled 迁移重算异常")
            prompts_left = RECONCILE_PROMPT_LIMIT_PER_TICK
            accounts = await load_accounts_snapshot(self._store)
            for self_id, platform_id in sorted(accounts.items()):
                try:
                    prompts_left = await self._tick_account(
                        self_id, platform_id, now, prompts_left
                    )
                except Exception:
                    logger.exception("账号 %s ToS 维护异常（下轮重试）", self_id)
            try:
                await self._tick_enforce_rollback(now)
            except Exception:
                logger.exception("enforce 回滚异常")
            try:
                purged = await self._store.purge_expired(self._cfg.retention, now=now)
                if any(purged.values()):
                    logger.info("数据保留清理：%s", purged)
            except Exception:
                logger.exception("数据保留清理异常")

    async def _tick_enabled_transition(self, now: int) -> None:
        """tos.enabled false→true：过期 pending 重算 deadline、reminded=0
        （防批量误退群，DESIGN §6.1）。上次状态存 meta，跨重启可识别翻转。"""
        current = "1" if self._cfg.tos.enabled else "0"
        prev = await self._store.get_meta(_META_TOS_ENABLED)
        if prev == "0" and current == "1":
            for row in await self._store.list_tos(status=STATUS_PENDING):
                if row.deadline is not None and row.deadline <= now:
                    await self._write_status(
                        row.group_id, row.self_id, STATUS_PENDING,
                        expect=STATUS_PENDING,
                        deadline=self._deadline_from(now), reminded=0, now=now,
                    )
        if prev != current:
            await self._store.set_meta(_META_TOS_ENABLED, current)

    async def _tick_account(
        self, self_id: str, platform_id: str, now: int, prompts_left: int
    ) -> int:
        """单账号维护。get_group_list 失败 → 整轮跳过该账号
        （防把"拉不到列表"误判成"全部退群"，DESIGN §6.2）。返回剩余补发额度。"""
        client = self._client(platform_id)
        if client is None:
            logger.warning("平台 %s client 不可用，跳过账号 %s", platform_id, self_id)
            return prompts_left
        try:
            groups = await client.call_action("get_group_list", self_id=int(self_id))
        except Exception:
            logger.warning("get_group_list 失败，跳过账号 %s 本轮维护", self_id)
            return prompts_left
        if not isinstance(groups, list):
            logger.warning("get_group_list 返回非列表，跳过账号 %s", self_id)
            return prompts_left
        listed = {
            str(g["group_id"]): texts.truncate_untrusted(
                str(g.get("group_name", "")), texts.GROUP_NAME_LIMIT
            )
            for g in groups
            if isinstance(g, dict) and "group_id" in g
        }
        if await self._store.get_meta(_META_BOOTSTRAPPED_PREFIX + self_id) is None:
            await self._bootstrap_account(self_id, platform_id, listed, now)
            return prompts_left  # 自举轮不做补发/提醒，下一轮接手
        prompts_left = await self._reconcile_account(
            self_id, platform_id, listed, now, prompts_left
        )
        if self._cfg.tos.enabled:
            prompts_left = await self._enforce_convert(
                self_id, platform_id, listed, now, prompts_left
            )
            await self._remind_and_timeout(self_id, now)
        return prompts_left

    async def _bootstrap_account(
        self, self_id: str, platform_id: str, listed: dict[str, str], now: int
    ) -> None:
        """账号首次自举：所有群标 exempt（status_source=bootstrap），只补不覆盖；
        meta 标记仅在 get_group_list 成功并处理完后写（DESIGN §6.2）。"""
        for gid, gname in listed.items():
            if await self._store.get_tos(gid, self_id) is None:
                await self._write_status(
                    gid, self_id, STATUS_EXEMPT, reset=True, platform_id=platform_id,
                    group_name=gname, deadline=None, status_source="bootstrap", now=now,
                )
        await self._store.set_meta(_META_BOOTSTRAPPED_PREFIX + self_id, str(now))
        await self._audit(
            "tos_bootstrap", f"self:{self_id}", {"groups": len(listed)}, now
        )

    async def _reconcile_account(
        self,
        self_id: str,
        platform_id: str,
        listed: dict[str, str],
        now: int,
        prompts_left: int,
    ) -> int:
        """双向对账（DESIGN §6.2）：列表有库无 → pending 补发（限速）；
        库有列表无 → left；审批群强制 exempt。"""
        rows = {r.group_id: r for r in await self._store.list_tos(self_id=self_id)}
        prompts_left = await self._reconcile_missing_groups(
            self_id, platform_id, listed, rows, now, prompts_left
        )
        manage_group = str(self._cfg.approval.manage_group).strip()
        for gid, row in rows.items():
            if gid in listed or row.status == STATUS_LEFT:
                continue
            await self._write_status(
                gid, self_id, STATUS_LEFT, expect=row.status, now=now
            )
            await self._audit(
                "tos_reconcile_left", f"group:{gid}", {"self_id": self_id}, now
            )
        if (
            manage_group
            and manage_group in rows
            and rows[manage_group].status == STATUS_PENDING
        ):
            await self._write_status(
                manage_group, self_id, STATUS_EXEMPT, expect=STATUS_PENDING,
                status_source="bootstrap", now=now,
            )
        return prompts_left

    async def _reconcile_missing_groups(
        self,
        self_id: str,
        platform_id: str,
        listed: dict[str, str],
        rows: dict[str, TosRow],
        now: int,
        prompts_left: int,
    ) -> int:
        """listed 中 rows 缺失的群：审批群强制 exempt；其余 pending 补发（限速）。

        从 _reconcile_account 拆出（文件体量纪律：单函数 <=50 行）。
        """
        manage_group = str(self._cfg.approval.manage_group).strip()
        for gid, gname in listed.items():
            if gid in rows:
                continue
            if manage_group and gid == manage_group:
                await self._write_status(
                    gid, self_id, STATUS_EXEMPT, reset=True, platform_id=platform_id,
                    group_name=gname, deadline=None, status_source="event", now=now,
                )
                continue
            if prompts_left <= 0:
                continue  # 超出本轮上限，留到下轮（防群发风控）
            await self._write_status(
                gid, self_id, STATUS_PENDING, reset=True, platform_id=platform_id,
                group_name=gname, deadline=self._deadline_from(now),
                status_source="event", now=now,
            )
            await self._audit(
                "tos_reconcile_pending", f"group:{gid}", {"self_id": self_id}, now
            )
            if self._cfg.tos.enabled:
                await self._send_prompt(platform_id, self_id, gid, gname)
            prompts_left -= 1
            await self._sleep(RECONCILE_PROMPT_INTERVAL_SECONDS)
        return prompts_left

    async def _enforce_convert(
        self,
        self_id: str,
        platform_id: str,
        listed: dict[str, str],
        now: int,
        prompts_left: int,
    ) -> int:
        """enforce_existing 开启：bootstrap 来源的 exempt 批量转 pending
        （status_source=enforce、deadline 重新起算；审批群除外；共享限速）。"""
        if not self._cfg.tos.enforce_existing:
            return prompts_left
        manage_group = str(self._cfg.approval.manage_group).strip()
        for row in await self._store.list_tos(self_id=self_id, status=STATUS_EXEMPT):
            if row.status_source != "bootstrap" or row.group_id == manage_group:
                continue
            if row.group_id not in listed:
                continue  # 已不在群，交由对账置 left
            if prompts_left <= 0:
                break
            ok = await self._write_status(
                row.group_id, self_id, STATUS_PENDING, expect=STATUS_EXEMPT,
                status_source="enforce", deadline=self._deadline_from(now),
                reminded=0, now=now,
            )
            if not ok:
                continue
            await self._audit(
                "tos_enforce_pending", f"group:{row.group_id}",
                {"self_id": self_id}, now,
            )
            await self._send_prompt(platform_id, self_id, row.group_id, row.group_name)
            prompts_left -= 1
            await self._sleep(RECONCILE_PROMPT_INTERVAL_SECONDS)
        return prompts_left

    async def _tick_enforce_rollback(self, now: int) -> None:
        """enforce_existing 关闭 → status_source=enforce 且仍 pending 的行回滚 exempt
        （status_source 置回 bootstrap，再次开启可重新转换；DESIGN §6.2 防丢群）。
        安全回滚不受 tos.enabled 影响，恒执行。"""
        if self._cfg.tos.enforce_existing:
            return
        for row in await self._store.list_tos(status=STATUS_PENDING):
            if row.status_source != "enforce":
                continue
            if await self._write_status(
                row.group_id, row.self_id, STATUS_EXEMPT, expect=STATUS_PENDING,
                status_source="bootstrap", now=now,
            ):
                await self._audit(
                    "tos_enforce_rollback", f"group:{row.group_id}",
                    {"self_id": row.self_id}, now,
                )

    async def _remind_and_timeout(self, self_id: str, now: int) -> None:
        """提醒与超时退群（仅 tos.enabled 时由 _tick_account 调用；DESIGN §6.2）。"""
        remind_hours = self._cfg.tos.remind_before_hours
        for row in await self._store.list_tos(self_id=self_id, status=STATUS_PENDING):
            if row.deadline is None:
                continue  # timeout_hours<=0 → 永不超时
            if now >= row.deadline:
                if self._cfg.tos.auto_leave_on_timeout:
                    await self._timeout_leave(row, now)
                continue
            if (
                remind_hours > 0
                and not row.reminded
                and row.deadline - now <= remind_hours * 3600
            ):
                await self._send_reminder(row, now)

    async def _send_reminder(self, row: TosRow, now: int) -> None:
        remaining = max((row.deadline - now) // 3600, 1) if row.deadline else 0
        text = self._render(
            "tos_reminder",
            group_name=row.group_name or row.group_id,
            agree_command=self._agree_commands()[0],
            remaining_hours=remaining,
        )
        if await self._send_group(row.platform_id, row.self_id, row.group_id, text):
            await self._write_status(
                row.group_id, row.self_id, STATUS_PENDING, expect=STATUS_PENDING,
                reminded=1, now=now,
            )

    async def _timeout_leave(self, row: TosRow, now: int) -> None:
        """超时退群：锁内复查仍 pending → 发最后提醒 → 退群成功 → CAS 置 left
        （同意先落库则本次作废，DESIGN §4.3/§6.2）。"""
        group_name = ""
        async with self._lock_for(row.group_id, row.self_id):
            fresh = await self._store.get_tos(row.group_id, row.self_id)
            if fresh is None or fresh.status != STATUS_PENDING:
                return  # 同意先落库 → 退群作废
            await self._send_group(
                fresh.platform_id, row.self_id, row.group_id,
                self._render(
                    "tos_timeout_leave",
                    group_name=fresh.group_name or row.group_id,
                    timeout_hours=self._cfg.tos.timeout_hours,
                ),
            )
            if not await self._leave_group(fresh.platform_id, row.self_id, row.group_id):
                logger.warning(
                    "超时退群失败：group=%s，保持 pending 下轮重试", row.group_id
                )
                return
            if not await self._write_status(
                row.group_id, row.self_id, STATUS_LEFT, expect=STATUS_PENDING, now=now
            ):
                return
            await self._audit(
                "tos_timeout_leave", f"group:{row.group_id}",
                {"self_id": row.self_id}, now,
            )
            group_name = fresh.group_name or row.group_id
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                f"群 {group_name}（{row.group_id}）条款超时未同意，已自动退群",
                category="tos",
            )
