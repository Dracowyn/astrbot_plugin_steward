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
KIND_TEXTS: dict[str, str] = {KIND_FRIEND: "好友申请", KIND_GROUP_INVITE: "群邀请"}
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


class ApprovalService:
    """占位：完整实现见 Cycle 5C（brief 5B 测试模块顶部提前 import 了该名字，
    此处先占位保证可导入；Cycle 5C 将替换为完整实现）。"""
