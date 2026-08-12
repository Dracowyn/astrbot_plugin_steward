"""request/notice 原始事件解析（DESIGN §4.1 / FRAMEWORK-NOTES §5）。

纯函数模型层：dict 进、frozen dataclass 出，无任何副作用，不 import astrbot。
parse_raw 返回 None 表示"本插件不消费该事件"——分流器据此决定是否 stop_event
（DESIGN §4.1：仅当确实消费才 stop，戳一戳等未消费类型直接放行）。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FriendRequestEvent:
    """好友申请（request_type=friend）。"""

    user_id: str
    comment: str
    flag: str


@dataclass(frozen=True)
class GroupInviteEvent:
    """邀请 Bot 入群（request_type=group, sub_type=invite）。"""

    user_id: str
    group_id: str
    flag: str


@dataclass(frozen=True)
class NoticeEvent:
    """群 notice 事件（§9 消费的四类）。duration 仅 group_ban 有意义（0=解禁）。"""

    notice_type: str
    sub_type: str
    group_id: str
    user_id: str
    operator_id: str
    duration: int


ParsedEvent = FriendRequestEvent | GroupInviteEvent | NoticeEvent
RequestEvent = FriendRequestEvent | GroupInviteEvent

KNOWN_NOTICE_TYPES: frozenset[str] = frozenset(
    {"group_increase", "group_decrease", "group_admin", "group_ban"}
)


def _s(raw: dict, key: str) -> str:
    value = raw.get(key)
    return "" if value is None else str(value)


def _i(raw: dict, key: str) -> int:
    try:
        return int(raw.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def parse_raw(raw: dict) -> ParsedEvent | None:
    """解析 aiocqhttp 原始事件；非本插件消费的事件返回 None。"""
    post_type = raw.get("post_type")
    if post_type == "request":
        return _parse_request(raw)
    if post_type == "notice":
        return _parse_notice(raw)
    return None


def _parse_request(raw: dict) -> ParsedEvent | None:
    request_type = raw.get("request_type")
    if request_type == "friend":
        return FriendRequestEvent(
            user_id=_s(raw, "user_id"), comment=_s(raw, "comment"), flag=_s(raw, "flag")
        )
    if request_type == "group" and raw.get("sub_type") == "invite":
        return GroupInviteEvent(
            user_id=_s(raw, "user_id"), group_id=_s(raw, "group_id"), flag=_s(raw, "flag")
        )
    return None  # sub_type=add（他人申请入群）明确不做（DESIGN §2）


def _parse_notice(raw: dict) -> NoticeEvent | None:
    notice_type = raw.get("notice_type")
    if notice_type not in KNOWN_NOTICE_TYPES:
        return None
    return NoticeEvent(
        notice_type=str(notice_type),
        sub_type=_s(raw, "sub_type"),
        group_id=_s(raw, "group_id"),
        user_id=_s(raw, "user_id"),
        operator_id=_s(raw, "operator_id"),
        duration=_i(raw, "duration"),
    )
