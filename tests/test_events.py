"""core/events.py 单元测试：request/notice 原始事件解析（DESIGN §4.1 / FRAMEWORK-NOTES §5）。"""

from __future__ import annotations

import dataclasses

import pytest

from core.events import (
    KNOWN_NOTICE_TYPES,
    FriendRequestEvent,
    GroupInviteEvent,
    NoticeEvent,
    parse_raw,
)


def test_parse_friend_request() -> None:
    raw = {
        "post_type": "request",
        "request_type": "friend",
        "user_id": 10001,
        "comment": "我是老朋友",
        "flag": "flag-abc",
    }
    assert parse_raw(raw) == FriendRequestEvent(
        user_id="10001", comment="我是老朋友", flag="flag-abc"
    )


def test_parse_group_invite() -> None:
    raw = {
        "post_type": "request",
        "request_type": "group",
        "sub_type": "invite",
        "user_id": 10001,
        "group_id": 20002,
        "flag": "flag-xyz",
    }
    assert parse_raw(raw) == GroupInviteEvent(
        user_id="10001", group_id="20002", flag="flag-xyz"
    )


def test_group_add_request_ignored() -> None:
    # 他人申请加入 Bot 管理的群（sub_type=add）明确不做（DESIGN §2）
    raw = {
        "post_type": "request",
        "request_type": "group",
        "sub_type": "add",
        "user_id": 1,
        "group_id": 2,
        "flag": "f",
    }
    assert parse_raw(raw) is None


def test_parse_notice_group_ban() -> None:
    raw = {
        "post_type": "notice",
        "notice_type": "group_ban",
        "sub_type": "ban",
        "group_id": 20002,
        "user_id": 30003,
        "operator_id": 40004,
        "duration": 600,
    }
    assert parse_raw(raw) == NoticeEvent(
        notice_type="group_ban",
        sub_type="ban",
        group_id="20002",
        user_id="30003",
        operator_id="40004",
        duration=600,
    )


def test_parse_notice_known_types_and_missing_fields() -> None:
    assert KNOWN_NOTICE_TYPES == frozenset(
        {"group_increase", "group_decrease", "group_admin", "group_ban"}
    )
    for notice_type in sorted(KNOWN_NOTICE_TYPES):
        parsed = parse_raw(
            {"post_type": "notice", "notice_type": notice_type, "group_id": 1, "user_id": 2}
        )
        assert isinstance(parsed, NoticeEvent)
        assert parsed.notice_type == notice_type
        assert parsed.operator_id == ""  # 缺失字段容错为空串
        assert parsed.duration == 0


def test_unknown_notice_type_ignored() -> None:
    assert parse_raw({"post_type": "notice", "notice_type": "notify", "sub_type": "poke"}) is None


def test_non_request_notice_ignored() -> None:
    assert parse_raw({"post_type": "message", "message": []}) is None
    assert parse_raw({}) is None


def test_bad_duration_falls_back_to_zero() -> None:
    parsed = parse_raw({"post_type": "notice", "notice_type": "group_ban", "duration": "abc"})
    assert isinstance(parsed, NoticeEvent)
    assert parsed.duration == 0


def test_frozen_dataclasses_immutable() -> None:
    parsed = parse_raw(
        {"post_type": "request", "request_type": "friend", "user_id": 1, "flag": "f"}
    )
    assert isinstance(parsed, FriendRequestEvent)
    assert parsed.comment == ""  # comment 缺失容错为空串
    with pytest.raises(dataclasses.FrozenInstanceError):
        parsed.comment = "hack"  # type: ignore[misc]
