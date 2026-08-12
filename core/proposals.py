"""自主决策提议域：把 Bot 的不可逆动作转成待审提议（DESIGN §17.6）。

设计要点：
- **复用 §7 审批域**，不另起一套队列——提议就是 requests 表里 kind 不同的行，
  因此编号审批指令 / 管理员 LLM 工具 / WebUI 待审页三入口天然同源可见可批；
- 执行经 ApprovalService.proposal_executor 回调回到本服务，审批域不感知业务；
- 退群提议带两道护栏：manage_group 不可被提议（防自锁）、被拒后同群冷却
  proposal_cooldown_hours（防骚扰管理员）。
不 import astrbot；平台副作用经 RosterService / TosService 注入。
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any

from . import texts
from .approval import KIND_LEAVE_GROUP, KIND_MUTE_USER
from .mute import DISABLED_TEXT, PROTECTED_TEXT, SUMMARY_LIMIT
from .store import RequestRow, Store

logger = logging.getLogger(__name__)

ProtectedGroupChecker = Callable[[str], bool]

PENDING_STATUSES: tuple[str, ...] = ("pending", "processing")
AUDIT_LEAVE_PROPOSAL = "leave_proposal"
AUDIT_MUTE_PROPOSAL = "mute_proposal"
AUDIT_EXECUTE = "proposal_execute"

PROTECTED_GROUP_TEXT = "该群是审批群，不能提议退出。"
MUTE_MISSING_TEXT = "屏蔽服务未装配，提议无法执行。"


class ProposalService:
    """退群 / 屏蔽提议的提交与执行。"""

    def __init__(
        self,
        store: Store,
        cfg: Any,
        notifier: Any,
        roster: Any,
        tos: Any,
        is_protected_group: ProtectedGroupChecker,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._roster = roster
        self._tos = tos
        self._is_protected_group = is_protected_group
        self._clock = clock
        # MuteService，由 main.initialize 注入（避免构造环）
        self.mute: Any = None

    # ---------------- 内部小工具 ----------------

    def _now(self, now: int | None) -> int:
        return int(self._clock()) if now is None else now

    def _expires_at(self, ts: int) -> int:
        return ts + self._cfg.approval.flag_ttl_hours * 3600

    def _render(self, key: str, **params: Any) -> str:
        return texts.render(self._cfg, key, **params)

    async def _audit(
        self, action: str, target: str, detail: dict[str, Any], ts: int,
        *, operator: str = "auto", source: str = "llm",
    ) -> None:
        await self._store.add_audit(
            action, target, json.dumps(detail, ensure_ascii=False), operator, source, now=ts
        )

    @staticmethod
    def _payload(**fields: Any) -> str:
        return json.dumps(fields, ensure_ascii=False)

    @staticmethod
    def _load_payload(row: RequestRow) -> dict[str, Any]:
        try:
            data = json.loads(row.payload or "{}")
        except ValueError:
            logger.warning("提议 #%s 的 payload 非法 JSON，按空处理", row.id)
            return {}
        return data if isinstance(data, dict) else {}

    # ---------------- 退群提议 ----------------

    async def propose_leave_group(
        self,
        *,
        group_id: str,
        self_id: str,
        platform_id: str,
        group_name: str,
        reason: str,
        trigger_summary: str = "",
        now: int | None = None,
    ) -> str:
        """提交退群提议（DESIGN §17.6）。返回给 LLM 的人可读结果。"""
        if not (self._cfg.autonomy.enabled and self._cfg.autonomy.leave_proposal_enabled):
            return DISABLED_TEXT
        gid, sid = str(group_id), str(self_id)
        if self._is_protected_group(gid):
            return PROTECTED_GROUP_TEXT
        ts = self._now(now)
        existing = await self._store.last_request(
            KIND_LEAVE_GROUP, group_id=gid, self_id=sid, statuses=PENDING_STATUSES
        )
        if existing is not None:
            return f"本群已有待审的退群提议 #{existing.id}，请等待管理员处理。"
        blocked = await self._cooldown_text(gid, sid, ts)
        if blocked is not None:
            return blocked
        name = texts.truncate_untrusted(str(group_name or ""), texts.GROUP_NAME_LIMIT)
        clean_reason = texts.truncate_untrusted(str(reason or ""), texts.COMMENT_LIMIT)
        clean_summary = texts.truncate_untrusted(str(trigger_summary or ""), SUMMARY_LIMIT)
        request_id = await self._store.insert_request(
            kind=KIND_LEAVE_GROUP, flag="", user_id="", nickname="", group_id=gid,
            group_name=name, comment=clean_reason, self_id=sid, platform_id=str(platform_id),
            expires_at=self._expires_at(ts),
            payload=self._payload(reason=clean_reason, trigger_summary=clean_summary),
            now=ts,
        )
        await self._audit(
            AUDIT_LEAVE_PROPOSAL, f"group:{gid}",
            {"request_id": request_id, "self_id": sid, "reason": clean_reason}, ts,
        )
        await self._notifier.send_admin(
            self._render(
                "autonomy_leave_proposal_notice",
                request_id=request_id, group_id=gid, group_name=name or gid,
                reason=clean_reason or "（未说明）", trigger_summary=clean_summary or "（无）",
            ),
            category="autonomy",
        )
        return f"已提交退群提议 #{request_id}，需要管理员批准后才会退出本群。"

    async def _cooldown_text(self, gid: str, sid: str, ts: int) -> str | None:
        """被拒后的同群冷却（DESIGN §17.6 防骚扰管理员）；未冷却返回 None。"""
        hours = self._cfg.autonomy.proposal_cooldown_hours
        if hours <= 0:
            return None
        last = await self._store.last_request(
            KIND_LEAVE_GROUP, group_id=gid, self_id=sid, statuses=("rejected",)
        )
        if last is None:
            return None
        decided = last.decided_at or last.created_at
        remaining = decided + hours * 3600 - ts
        if remaining <= 0:
            return None
        return (
            f"本群的退群提议 #{last.id} 刚被管理员驳回，"
            f"{max(remaining // 3600, 1)} 小时内不会重复提议。"
        )

    # ---------------- 屏蔽提议（熔断降级路径） ----------------

    async def propose_mute(
        self,
        *,
        user_id: str,
        tier: str,
        reason: str,
        trigger_summary: str,
        limit_text: str,
        self_id: str,
        platform_id: str,
        now: int | None = None,
    ) -> str:
        """自主屏蔽触发频率熔断时的降级提议（DESIGN §17.5）。"""
        uid = str(user_id)
        ts = self._now(now)
        existing = await self._store.last_request(
            KIND_MUTE_USER, user_id=uid, statuses=PENDING_STATUSES
        )
        if existing is not None:
            return f"该用户已有待审的屏蔽提议 #{existing.id}，请等待管理员处理。"
        clean_reason = texts.truncate_untrusted(str(reason or ""), texts.COMMENT_LIMIT)
        clean_summary = texts.truncate_untrusted(str(trigger_summary or ""), SUMMARY_LIMIT)
        request_id = await self._store.insert_request(
            kind=KIND_MUTE_USER, flag="", user_id=uid, nickname="", group_id=None,
            group_name="", comment=clean_reason, self_id=str(self_id),
            platform_id=str(platform_id), expires_at=self._expires_at(ts),
            payload=self._payload(
                tier=tier, reason=clean_reason,
                trigger_summary=clean_summary, limit_text=limit_text,
            ),
            now=ts,
        )
        await self._audit(
            AUDIT_MUTE_PROPOSAL, f"user:{uid}",
            {"request_id": request_id, "tier": tier, "limit": limit_text}, ts,
        )
        await self._notifier.send_admin(
            self._render(
                "autonomy_mute_proposal_notice",
                request_id=request_id, user_id=uid, tier=tier,
                reason=clean_reason or "（未说明）", trigger_summary=clean_summary or "（无）",
                limit_text=limit_text,
            ),
            category="autonomy",
        )
        return f"屏蔽频率已达上限，已改为提交屏蔽提议 #{request_id} 等待管理员批准。"

    # ---------------- 执行（ApprovalService 回调） ----------------

    async def execute(self, row: RequestRow, approve: bool) -> str | None:
        """审批域回调：成功返回 None，失败返回人可读错误（落 failed 用）。"""
        if not approve:
            return None  # 拒绝 = 什么都不做，终态与审计由审批域负责
        if row.kind == KIND_LEAVE_GROUP:
            return await self._execute_leave(row)
        if row.kind == KIND_MUTE_USER:
            return await self._execute_mute(row)
        logger.error("未知提议类型：request_id=%s kind=%s", row.id, row.kind)
        return f"未知提议类型 {row.kind}"

    async def _execute_leave(self, row: RequestRow) -> str | None:
        gid = str(row.group_id or "")
        # M-3：manage_group 的防自锁只在提议创建时查过一次（propose_leave_group），
        # 批准之间管理员可能把 manage_group 改指到本群——执行点必须再复查一次，
        # 与 force_mute 的执行点复查对等，否则审批群可被"隔代"退掉。
        if self._is_protected_group(gid):
            return PROTECTED_GROUP_TEXT
        result = await self._roster.leave_groups(row.self_id, [gid])
        if result.failed:
            return f"退群失败：{result.summary_text()}"
        await self._tos.mark_left(
            gid, row.self_id, operator=f"approval:{row.id}", source="auto"
        )
        await self._audit(
            AUDIT_EXECUTE, f"group:{gid}",
            {"request_id": row.id, "kind": row.kind}, self._now(None),
            operator=f"approval:{row.id}", source="auto",
        )
        return None

    async def _execute_mute(self, row: RequestRow) -> str | None:
        if self.mute is None:
            logger.error("ProposalService.mute 未注入：request_id=%s", row.id)
            return MUTE_MISSING_TEXT
        payload = self._load_payload(row)
        result = await self.mute.force_mute(
            row.user_id,
            str(payload.get("tier", "")),
            str(payload.get("reason", "")),
            trigger_summary=str(payload.get("trigger_summary", "")),
            operator=f"approval:{row.id}",
        )
        # M-2：force_mute 有返回语义（受保护身份 = 拒绝执行），不能一律当成功
        # 丢弃——否则 decide() 会落 approved 并回执"已同意"，但 mutes 表其实
        # 没有新行，管理员会被误导以为屏蔽已生效。
        if result in (PROTECTED_TEXT, DISABLED_TEXT):
            return result
        await self._audit(
            AUDIT_EXECUTE, f"user:{row.user_id}",
            {"request_id": row.id, "kind": row.kind}, self._now(None),
            operator=f"approval:{row.id}", source="auto",
        )
        return None

    # ---------------- 待审清单渲染 ----------------

    def describe(self, row: RequestRow) -> str:
        """待审清单里的单行渲染（ApprovalService.list_pending_text 调用）。"""
        payload = self._load_payload(row)
        reason = texts.truncate_untrusted(str(payload.get("reason", "") or ""), 60)
        suffix = f"，理由：{reason}" if reason else ""
        if row.kind == KIND_LEAVE_GROUP:
            name = row.group_name or row.group_id or "-"
            return f"#{row.id} 退群提议 → 群 {name}（{row.group_id}）{suffix}"
        tier = str(payload.get("tier", "") or "-")
        return f"#{row.id} 屏蔽提议 → 用户 {row.user_id}（档位 {tier}）{suffix}"
