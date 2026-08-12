"""core/approval.py 单元测试：自动决策 / 队列与通知 / 人工裁决（DESIGN §7）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.approval import (
    ApprovalService,
    AutoDecision,
    auto_decide,
    can_review,
    parse_decide_command,
)
from core.config import StewardConfig
from core.events import FriendRequestEvent, GroupInviteEvent
from core.store import Store


def test_auto_decide_priority_1_global_reject() -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True, "auto_agree_friend": True}})
    decision = auto_decide("friend", "u1", None, False, False, 0, cfg)
    assert decision.action == "reject"  # 全局拒绝优先于全局同意（§7.1 第 1 级）


def test_auto_decide_priority_2_blacklist() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True, "auto_agree_group": True}})
    assert auto_decide("friend", "u1", None, True, False, 0, cfg).action == "reject"
    assert auto_decide("group_invite", "u1", "g1", False, True, 0, cfg).action == "reject"
    # 邀请人在黑名单同样拒绝（§7.1：群邀请查 group 与邀请人 user）
    assert auto_decide("group_invite", "u1", "g1", True, False, 0, cfg).action == "reject"


def test_auto_decide_priority_3_capacity() -> None:
    cfg = StewardConfig(
        {"risk": {"max_group_capacity": 5}, "approval": {"auto_agree_group": True}}
    )
    assert auto_decide("group_invite", "u1", "g1", False, False, 5, cfg).action == "reject"
    assert auto_decide("group_invite", "u1", "g1", False, False, 4, cfg).action == "approve"
    # 0=不限；容量风控只作用于群邀请
    cfg0 = StewardConfig(
        {"risk": {"max_group_capacity": 0}, "approval": {"auto_agree_group": True}}
    )
    assert auto_decide("group_invite", "u1", "g1", False, False, 999, cfg0).action == "approve"
    cfg_friend = StewardConfig(
        {"risk": {"max_group_capacity": 1}, "approval": {"auto_agree_friend": True}}
    )
    assert auto_decide("friend", "u1", None, False, False, 99, cfg_friend).action == "approve"


def test_auto_decide_priority_4_agree_and_5_queue() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg).action == "approve"
    default = auto_decide("friend", "u1", None, False, False, 0, StewardConfig({}))
    assert default == AutoDecision(action="queue", reason="")


def test_auto_decide_reject_reason_is_human_readable() -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg).reason != ""


def test_parse_decide_command() -> None:
    assert parse_decide_command("同意 3") == ("approve", 3, "")
    assert parse_decide_command("拒绝 12 看着不像好人") == ("reject", 12, "看着不像好人")
    assert parse_decide_command("拉黑 7 广告机") == ("block", 7, "广告机")
    assert parse_decide_command("同意 abc") is None
    assert parse_decide_command("驳回 3") is None
    assert parse_decide_command("") is None
    assert parse_decide_command("同意") is None


def test_can_review() -> None:
    assert can_review("10001", ["10001"], is_admin=False) is True
    assert can_review("10002", ["10001"], is_admin=True) is True
    assert can_review("10002", ["10001"], is_admin=False) is False
    assert can_review("10001", [10001], is_admin=False) is True  # 兼容 int 配置项
