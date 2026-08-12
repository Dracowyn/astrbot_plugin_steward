"""审批域：自动规则决策 + 待审队列 + set_*_request 执行（DESIGN §7）。

- auto_decide 为纯决策函数（输入状态 → AutoDecision，可单测，DESIGN §4 分层原则）；
- 副作用（调 API/写库/通知）集中在 ApprovalService（Cycle 5C/5D 交付）；
- 执行流程 CAS 认领（§4.3）：pending → processing → 终态 / 回滚 pending；
- flag 只存库，不进任何消息或日志正文（DESIGN §5）。
不 import astrbot；平台调用经 client_getter（返回 CQHttp 或 None）注入。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from . import texts
from .config import StewardConfig
from .events import FriendRequestEvent, GroupInviteEvent
from .notify import Notifier
from .store import RequestRow, Store

logger = logging.getLogger(__name__)

ClientGetter = Callable[[str], Any]
"""client_getter(self_id) -> CQHttp | None；None 表示目标账号当前不可用。"""

KIND_FRIEND = "friend"
KIND_GROUP_INVITE = "group_invite"
KIND_LEAVE_GROUP = "leave_group"
KIND_MUTE_USER = "mute_user"
PROPOSAL_KINDS: tuple[str, ...] = (KIND_LEAVE_GROUP, KIND_MUTE_USER)
REQUEST_KINDS: tuple[str, ...] = (KIND_FRIEND, KIND_GROUP_INVITE)

KIND_TEXTS: dict[str, str] = {
    KIND_FRIEND: "好友申请",
    KIND_GROUP_INVITE: "群邀请",
    KIND_LEAVE_GROUP: "退群提议",
    KIND_MUTE_USER: "屏蔽提议",
}
ACTION_TEXTS: dict[str, str] = {"approve": "同意", "reject": "拒绝", "block": "拉黑"}
DECIDE_WORDS: dict[str, str] = {"同意": "approve", "拒绝": "reject", "拉黑": "block"}

APPLICANT_WELCOME_TEXT = "你的好友申请已通过，现在可以直接和我对话啦。"
APPLICANT_WELCOME_DELAY_SECONDS = 5.0


@dataclass(frozen=True)
class AutoDecision:
    """自动决策结果：action ∈ approve/reject/queue，reason 为人可读原因。"""

    action: str
    reason: str


def auto_decide(
    kind: str,
    user_id: str,
    group_id: str | None,
    is_black_user: bool,
    is_black_group: bool,
    group_count: int,
    cfg: StewardConfig,
) -> AutoDecision:
    """DESIGN §7.1 五级优先级（含群邀请前置容量风控）。纯函数。"""
    is_invite = kind == KIND_GROUP_INVITE
    # 1. 全局拒绝
    if (kind == KIND_FRIEND and cfg.approval.auto_reject_friend) or (
        is_invite and cfg.approval.auto_reject_group
    ):
        return AutoDecision("reject", "配置了全局拒绝")
    # 2. 黑名单（好友申请查 user；群邀请查 group 与邀请人 user）
    if is_black_user:
        return AutoDecision("reject", f"用户 {user_id} 在黑名单中")
    if is_invite and is_black_group:
        return AutoDecision("reject", f"群 {group_id} 在黑名单中")
    # 3. 群邀请前置容量风控（v2 前移：避免同意→入群→风控退群→再邀请死循环）
    capacity = cfg.risk.max_group_capacity
    if is_invite and capacity > 0 and group_count >= capacity:
        return AutoDecision("reject", f"已加群数 {group_count} 达到容量上限 {capacity}")
    # 4. 全局同意
    if (kind == KIND_FRIEND and cfg.approval.auto_agree_friend) or (
        is_invite and cfg.approval.auto_agree_group
    ):
        return AutoDecision("approve", "配置了全局同意")
    # 5. 入待审队列
    return AutoDecision("queue", "")


def parse_decide_command(args: str) -> tuple[str, int, str] | None:
    """解析 `审批 同意|拒绝|拉黑 <编号> [理由]` 的参数部分；非法返回 None。"""
    parts = args.strip().split(maxsplit=2)
    if len(parts) < 2 or parts[0] not in DECIDE_WORDS or not parts[1].isdigit():
        return None
    reason = parts[2].strip() if len(parts) == 3 else ""
    return DECIDE_WORDS[parts[0]], int(parts[1]), reason


def can_review(sender_id: str, approvers: Sequence[str | int], is_admin: bool) -> bool:
    """待审/审批权限：审批员 ∪ Bot 全局管理员（DESIGN §7.2 / §8.1）。"""
    return is_admin or str(sender_id) in {str(a) for a in approvers}


def update_approvers(
    current: Sequence[str | int], op: str, user_id: str
) -> tuple[list[str], str]:
    """加/减审批员纯逻辑：返回（新列表, 人可读结果），不修改入参（不可变约定）。"""
    normalized = [str(a) for a in current]
    if not user_id.isdigit():
        return normalized, "QQ 号必须为数字。"
    if op == "add":
        if user_id in normalized:
            return normalized, f"{user_id} 已是审批员。"
        return [*normalized, user_id], f"已添加审批员 {user_id}。"
    if user_id not in normalized:
        return normalized, f"{user_id} 不是审批员。"
    return [a for a in normalized if a != user_id], f"已移除审批员 {user_id}。"


class ApprovalService:
    """审批执行服务：入队/通知/自动执行/人工裁决（DESIGN §7）。"""

    def __init__(
        self,
        store: Store,
        cfg: StewardConfig,
        notifier: Notifier,
        client_getter: ClientGetter,
        *,
        clock: Callable[[], float] = time.time,
        welcome_delay: float = APPLICANT_WELCOME_DELAY_SECONDS,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._client_getter = client_getter
        self._clock = clock
        self._welcome_delay = welcome_delay
        self._last_notified: dict[tuple[str, str, str, str], float] = {}
        self._tasks: set[asyncio.Task] = set()
        # BlacklistService，由 main.__init__ 注入（避免构造环）；
        # 未注入时 decide(block)/熔断记 error 并跳过连带拉黑。
        self.blacklist: Any = None
        # ProposalService，由 main.initialize 注入（避免构造环，DESIGN §17.6）；
        # 未注入时提议类 kind 的 _call_set_request 记 error 并返回失败文案。
        self.proposal_executor: Any = None

    async def close(self) -> None:
        """取消挂起的延迟任务（terminate 生命周期，DESIGN §4.3）。"""
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # ---------------- 入队与自动执行 ----------------

    async def handle_request(
        self,
        parsed: FriendRequestEvent | GroupInviteEvent,
        self_id: str,
        platform_id: str,
    ) -> None:
        """处理原始申请事件：auto_decide → 自动执行 或 入队+通知（§7.1）。"""
        kind = KIND_FRIEND if isinstance(parsed, FriendRequestEvent) else KIND_GROUP_INVITE
        group_id = parsed.group_id if isinstance(parsed, GroupInviteEvent) else None
        is_black_user = await self._store.is_blacklisted("user", parsed.user_id)
        is_black_group = bool(group_id) and await self._store.is_blacklisted(
            "group", group_id or ""
        )
        group_count = await self._count_groups(self_id) if kind == KIND_GROUP_INVITE else 0
        decision = auto_decide(
            kind, parsed.user_id, group_id, is_black_user, is_black_group, group_count, self._cfg
        )
        nickname, group_name = await self._enrich(parsed, self_id)
        now = int(self._clock())
        request_id = await self._store.insert_request(
            kind=kind,
            flag=parsed.flag,
            user_id=parsed.user_id,
            nickname=nickname,
            group_id=group_id,
            group_name=group_name,
            comment=texts.truncate_untrusted(
                getattr(parsed, "comment", ""), texts.COMMENT_LIMIT
            ),
            self_id=self_id,
            platform_id=platform_id,
            expires_at=now + self._cfg.approval.flag_ttl_hours * 3600,
            now=now,
        )
        row = await self._store.get_request(request_id)
        if row is None:  # 理论不可达，防御
            return
        if decision.action == "queue":
            await self._notify_pending(row)
            return
        await self._execute_auto(row, decision)

    async def _count_groups(self, self_id: str) -> int:
        """容量风控探测；失败按 0 计（探测类失败跳过该项，DESIGN §9.2/§14）。"""
        client = self._client_getter(self_id)
        if client is None:
            return 0
        try:
            groups = await client.call_action("get_group_list", self_id=int(self_id))
            return len(groups or [])
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_group_list 失败，容量风控跳过：self_id=%s err=%s", self_id, exc)
            return 0

    async def _enrich(
        self, parsed: FriendRequestEvent | GroupInviteEvent, self_id: str
    ) -> tuple[str, str]:
        """拉取昵称/群名（逐项容错，失败留空）；返回值已截断净化。"""
        client = self._client_getter(self_id)
        nickname = ""
        group_name = ""
        if client is not None:
            try:
                info = await client.call_action(
                    "get_stranger_info", user_id=int(parsed.user_id), self_id=int(self_id)
                )
                nickname = str((info or {}).get("nickname", ""))
            except Exception as exc:  # noqa: BLE001
                logger.warning("get_stranger_info 失败：%s", exc)
            if isinstance(parsed, GroupInviteEvent):
                try:
                    info = await client.call_action(
                        "get_group_info", group_id=int(parsed.group_id), self_id=int(self_id)
                    )
                    group_name = str((info or {}).get("group_name", ""))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("get_group_info 失败：%s", exc)
        return (
            texts.truncate_untrusted(nickname, texts.NICKNAME_LIMIT),
            texts.truncate_untrusted(group_name, texts.GROUP_NAME_LIMIT),
        )

    async def _notify_pending(self, row: RequestRow) -> None:
        """待审通知：模板 approval_notice；同源冷却内不重复通知（§7.1 去重）。"""
        key = (row.kind, row.user_id, row.group_id or "", row.self_id)
        now = self._clock()
        cooldown = self._cfg.approval.renotify_cooldown_minutes * 60
        last = self._last_notified.get(key)
        if last is not None and now - last < cooldown:
            logger.info("待审通知冷却中，跳过：%s", key)
            return
        self._last_notified[key] = now
        text = texts.render(
            self._cfg,
            "approval_notice",
            request_id=row.id,
            kind_text=KIND_TEXTS[row.kind],
            nickname=row.nickname or "未知",
            user_id=row.user_id,
            group_name=row.group_name or "-",
            group_id=row.group_id or "-",
            comment=row.comment or "-",
            expire_hours=self._cfg.approval.flag_ttl_hours,
        )
        await self._notifier.send_admin(text, category="approval")

    async def _execute_auto(self, row: RequestRow, decision: AutoDecision) -> None:
        """自动同意/拒绝：CAS 认领 → 调 API → 落终态与审计（decided_by='auto'）。"""
        claimed = await self._store.cas_claim_request(row.id, "auto", now=int(self._clock()))
        if claimed is None:
            return
        approve = decision.action == "approve"
        error = await self._call_set_request(claimed, approve, decision.reason)
        status = ("approved" if approve else "rejected") if error is None else "failed"
        reason = decision.reason if error is None else f"{decision.reason}；执行失败：{error}"
        await self._store.finalize_request(row.id, status, reason, now=int(self._clock()))
        await self._store.add_audit(
            f"approval_auto_{decision.action}",
            self._request_target(claimed),
            json.dumps({"reason": decision.reason}, ensure_ascii=False),
            "auto",
            "auto",
        )
        if status == "rejected":
            await self._maybe_auto_block(claimed.user_id)

    async def _call_set_request(self, row: RequestRow, approve: bool, reason: str) -> str | None:
        """用行内 self_id 调 set_*_request（§7.2）；成功返回 None，失败返回原因。"""
        if row.kind in PROPOSAL_KINDS:
            # M-5：提议执行分支必须与下方 OneBot 分支同规地容错——此时该 request
            # 已被 cas_claim_request 置为 processing，expire_stale_requests 只处理
            # pending，异常穿透会让这行永久卡死（既不能重试也不会过期）。
            try:
                return await self._execute_proposal(row, approve)
            except Exception as exc:  # noqa: BLE001 - 提议执行统一容错（DESIGN §14）
                logger.error("提议执行异常：request_id=%s err=%s", row.id, exc)
                return str(exc)
        client = self._client_getter(row.self_id)
        if client is None:
            return f"账号 {row.self_id} 不在线"
        try:
            if row.kind == KIND_FRIEND:
                await client.call_action(
                    "set_friend_add_request",
                    flag=row.flag,
                    approve=approve,
                    self_id=int(row.self_id),
                )
            else:
                await client.call_action(
                    "set_group_add_request",
                    flag=row.flag,
                    sub_type="invite",
                    approve=approve,
                    reason="" if approve else reason,
                    self_id=int(row.self_id),
                )
            return None
        except Exception as exc:  # noqa: BLE001 - 平台调用统一容错（DESIGN §14）
            logger.error("set_*_request 失败：request_id=%s err=%s", row.id, exc)
            return str(exc)

    async def _execute_proposal(self, row: RequestRow, approve: bool) -> str | None:
        """自主决策提议的执行分流（DESIGN §17.6）。

        提议没有 OneBot flag，绝不能落进 set_*_request 分支——那会向协议端发出
        一个空 flag 的审批调用。执行器由 main 注入（ProposalService）。
        """
        if self.proposal_executor is None:
            logger.error("ApprovalService.proposal_executor 未注入：request_id=%s", row.id)
            return "提议执行器未装配，请检查插件装配顺序"
        return await self.proposal_executor.execute(row, approve)

    def _request_target(self, row: RequestRow) -> str:
        if row.kind == KIND_FRIEND:
            return f"user:{row.user_id}"
        if row.kind == KIND_LEAVE_GROUP:
            return f"group:{row.group_id}"
        if row.kind == KIND_MUTE_USER:
            return f"user:{row.user_id}"
        return f"group:{row.group_id}(inviter:{row.user_id})"

    async def _maybe_auto_block(self, user_id: str) -> None:
        """§7.1 可选熔断：累计被拒达到阈值自动拉黑（默认 0=关闭）。"""
        threshold = self._cfg.approval.auto_block_after_rejects
        if threshold <= 0:
            return
        if self.blacklist is None:
            logger.error("ApprovalService.blacklist 未注入，熔断跳过：user=%s", user_id)
            return
        count = await self._store.count_user_rejections(user_id)
        if count >= threshold:
            await self.blacklist.block_user(
                user_id, f"累计被拒 {count} 次，自动拉黑", "auto", "approval"
            )

    # ---------------- 人工裁决 ----------------

    async def decide(
        self,
        request_id: int,
        action: Literal["approve", "reject", "block"],
        operator: str,
        source: str,
        reason: str = "",
    ) -> str:
        """人工/LLM/WebUI 裁决统一入口，返回人可读结果（§7.2）。"""
        claimed = await self._store.cas_claim_request(
            request_id, operator, now=int(self._clock())
        )
        if claimed is None:
            return await self._describe_unclaimable(request_id)
        now = int(self._clock())
        if now > claimed.expires_at:
            await self._store.finalize_request(request_id, "expired", "认领时已过期", now=now)
            return f"审批 #{request_id} 已过期（flag 失效），未执行任何操作。"
        # M-7：在线检查只应拦住真正需要调协议端的动作。mute_user 提议全程走
        # force_mute，从不需要 client；leave_group 的 execute(row, False) 是纯
        # 本地 no-op（"拒绝 = 什么都不做"），只有 approve 才会真的调 leave_groups，
        # 因此 reject/block 不该被在线检查一视同仁地挡住——否则账号掉线期间
        # 管理员连清空待审队列都做不到，冷却机制也无从起算。
        needs_client = claimed.kind in REQUEST_KINDS or (
            claimed.kind == KIND_LEAVE_GROUP and action == "approve"
        )
        if needs_client and self._client_getter(claimed.self_id) is None:
            await self._store.finalize_request(request_id, "pending", "", now=now)
            return f"账号 {claimed.self_id} 当前不在线，审批 #{request_id} 已放回待审，稍后再试。"
        error = await self._call_set_request(claimed, action == "approve", reason)
        if error is not None:
            await self._store.finalize_request(request_id, "failed", error, now=now)
            return f"审批 #{request_id} 执行失败：{error}"
        return await self._finalize_success(claimed, action, operator, source, reason)

    async def _describe_unclaimable(self, request_id: int) -> str:
        row = await self._store.get_request(request_id)
        if row is None:
            return f"审批 #{request_id} 不存在。"
        return f"审批 #{request_id} 已被 {row.decided_by or '系统'} 处理（当前状态：{row.status}）。"

    async def _finalize_success(
        self, row: RequestRow, action: str, operator: str, source: str, reason: str
    ) -> str:
        now = int(self._clock())
        status = {"approve": "approved", "reject": "rejected", "block": "blocked"}[action]
        await self._store.finalize_request(row.id, status, reason, now=now)
        await self._store.add_audit(
            f"approval_{action}",
            self._request_target(row),
            json.dumps({"reason": reason}, ensure_ascii=False),
            operator,
            source,
        )
        action_text = ACTION_TEXTS[action]
        # 回执仅投递审批群/审批员，不兜底到全局管理员（Plan 1 Handoff / §7.2）
        await self._notifier.send_admin(
            texts.render(
                self._cfg,
                "approval_result",
                request_id=row.id,
                action_text=action_text,
                operator=operator,
                reason=reason,
            ),
            category="approval",
            escalate_to_admins=False,
        )
        if action == "block":
            await self._block_request_target(row, operator, reason)
        if action == "reject" and row.kind in REQUEST_KINDS:
            await self._maybe_auto_block(row.user_id)
        if (
            action == "approve"
            and row.kind == KIND_FRIEND
            and self._cfg.approval.notify_applicant
        ):
            await self._schedule_welcome(row)
        if row.kind == KIND_FRIEND:
            target = row.nickname or row.user_id
        elif row.kind == KIND_MUTE_USER:
            target = row.user_id
        else:
            target = row.group_id
        return f"审批 #{row.id} 已{action_text}（{KIND_TEXTS[row.kind]}：{target}）。"

    async def _block_request_target(self, row: RequestRow, operator: str, reason: str) -> None:
        """拉黑 = 拒绝 + 黑名单（source=approval，§7.2）。

        好友申请拉黑申请人；群邀请拉黑目标群（邀请人可另用「拉黑用户」处理）；
        退群提议拉黑目标群（比批准更强的升级处置，效果覆盖退群提议本身，语义自洽）；
        屏蔽提议拉黑目标用户（比批准更强的升级处置）。
        """
        if self.blacklist is None:
            logger.error("ApprovalService.blacklist 未注入，跳过连带拉黑：request_id=%s", row.id)
            return
        block_reason = reason or f"审批 #{row.id} 拉黑"
        if row.kind in (KIND_FRIEND, KIND_MUTE_USER):
            await self.blacklist.block_user(row.user_id, block_reason, operator, "approval")
        else:
            await self.blacklist.block_group(row.group_id or "", block_reason, operator, "approval")

    # ---------------- 申请人回执（§7.2，默认关闭） ----------------

    async def _schedule_welcome(self, row: RequestRow) -> None:
        """好友申请同意后延迟私聊欢迎语；失败仅记日志（好友关系建立有延迟）。

        welcome_delay<=0 时同步执行（测试确定性）；否则创建受管延迟任务。
        文案为内置常量：texts 模板集已随 Plan 1 冻结为 22 个 key，
        自定义欢迎语留待后续版本扩展模板时提供。
        """
        if self._welcome_delay <= 0:
            await self._send_welcome(row)
            return
        task = asyncio.create_task(self._delayed_welcome(row))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _delayed_welcome(self, row: RequestRow) -> None:
        await asyncio.sleep(self._welcome_delay)
        await self._send_welcome(row)

    async def _send_welcome(self, row: RequestRow) -> None:
        client = self._client_getter(row.self_id)
        if client is None:
            logger.info("欢迎语投递跳过：账号 %s 不在线", row.self_id)
            return
        try:
            await client.call_action(
                "send_private_msg",
                user_id=int(row.user_id),
                message=APPLICANT_WELCOME_TEXT,
                self_id=int(row.self_id),
            )
        except Exception as exc:  # noqa: BLE001 - 拒绝场景不可达、失败仅记日志（§7.2）
            logger.info("欢迎语投递失败（可忽略）：%s", exc)

    # ---------------- 查询与后台入口 ----------------

    async def list_pending_text(self, page: int = 1) -> str:
        """待审清单分页文本，含剩余有效期（§7.2）。不含 flag。"""
        rows = await self._store.list_requests(
            status="pending", page=page, page_size=self._cfg.output.page_size
        )
        if not rows:
            return "当前没有待审申请。" if page <= 1 else f"第 {page} 页没有待审申请。"
        now = self._clock()
        lines = [f"待审申请（第 {page} 页）："]
        for row in rows:
            if row.kind in PROPOSAL_KINDS:
                lines.append(self._describe_proposal(row))
                continue
            remaining = max(int((row.expires_at - now) // 3600), 0)
            body = f"#{row.id} {KIND_TEXTS[row.kind]} {row.nickname or '未知'}（{row.user_id}）"
            if row.kind == KIND_GROUP_INVITE:
                body += f" → 群 {row.group_name or '-'}（{row.group_id}）"
            lines.append(f"{body}，剩余 {remaining} 小时")
        lines.append("回复「审批 同意/拒绝/拉黑 <编号> [理由]」处理。")
        return "\n".join(lines)

    def _describe_proposal(self, row: RequestRow) -> str:
        """提议行的渲染委托给 ProposalService（未注入时的兜底占位）。"""
        if self.proposal_executor is None:
            return f"#{row.id} {KIND_TEXTS[row.kind]}"
        return self.proposal_executor.describe(row)

    async def expire_stale(self) -> int:
        """把已过 expires_at 的 pending 批量置 expired（§7.2 后台任务入口）。"""
        return await self._store.expire_stale_requests(int(self._clock()))
