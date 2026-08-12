"""core/confirm.py 单元测试：确认词解析 + 同会话互斥（DESIGN §11）。

confirm_action 本体依赖 session_waiter（平台薄壳，人工联调，DESIGN §15）；
本文件只测纯逻辑：parse_confirm_reply 与 pending 槽位互斥。
"""

from __future__ import annotations

import pytest

from core.confirm import (
    ConfirmBusyError,
    acquire_confirm_slot,
    parse_confirm_reply,
    pending_confirm_count,
    release_confirm_slot,
    session_filter_key,
)


def test_parse_confirm_reply() -> None:
    assert parse_confirm_reply("确认") is True
    assert parse_confirm_reply("  确认  ") is True
    assert parse_confirm_reply("取消") is False
    assert parse_confirm_reply("\n取消 ") is False
    assert parse_confirm_reply("好的") is None
    assert parse_confirm_reply("") is None
    assert parse_confirm_reply("确认吧") is None  # 只认全词，防误触发


def test_acquire_release_slot() -> None:
    key = ("10001", "aiocqhttp:FriendMessage:10001")
    acquire_confirm_slot(key)
    with pytest.raises(ConfirmBusyError):
        acquire_confirm_slot(key)
    release_confirm_slot(key)
    acquire_confirm_slot(key)  # 释放后可再次获取
    release_confirm_slot(key)


def test_slots_isolated_by_key() -> None:
    a = ("10001", "sess-a")
    b = ("10001", "sess-b")
    c = ("10002", "sess-a")
    acquire_confirm_slot(a)
    acquire_confirm_slot(b)  # 不同 session 不互斥
    acquire_confirm_slot(c)  # 不同 sender 不互斥
    for key in (a, b, c):
        release_confirm_slot(key)
    assert pending_confirm_count() == 0


def test_release_is_idempotent() -> None:
    key = ("10001", "sess-x")
    acquire_confirm_slot(key)
    release_confirm_slot(key)
    release_confirm_slot(key)  # 重复释放不抛错（finally 兜底安全）
    assert pending_confirm_count() == 0


def test_session_filter_key_scopes_by_sender_and_origin() -> None:
    origin = "aiocqhttp:GroupMessage:20002"
    a = session_filter_key(("10001", origin))
    b = session_filter_key(("10002", origin))  # 同一群（同一 origin）的不同管理员
    c = session_filter_key(("10001", origin))  # 相同键可重现
    assert a != b  # 群内不同发送者的会话键不得相同，否则在框架全局 USER_SESSIONS
    # 注册表中互相覆盖（session_waiter.py:131），先发起确认的一方被静默顶替
    assert a == c
    other_origin = "aiocqhttp:FriendMessage:10001"
    assert session_filter_key(("10001", other_origin)) != a  # origin 不同也必须不同
