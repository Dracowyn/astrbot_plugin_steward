"""core/onebot.py 单元测试：no_cache 强刷探测 / 缓存回退 / QQ 等级提取。"""

from __future__ import annotations

from typing import Any

import pytest
from core.onebot import extract_qq_level, fetch_group_info, fetch_stranger_info


class RecordingClient:
    """按调用序返回预置应答，并记录每次的完整参数。"""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = responses or []

    async def call_action(self, action: str, **params: Any) -> Any:
        self.calls.append({"action": action, **params})
        index = len(self.calls) - 1
        result = self.responses[index] if index < len(self.responses) else {}
        if isinstance(result, Exception):
            raise result
        return result


async def test_fetch_group_info_uses_cache_first() -> None:
    """缓存查得到就到此为止：已经在的群不该为一条通知多付一次服务器往返。"""
    client = RecordingClient([{"group_name": "测试群"}])

    info = await fetch_group_info(client, "111", "555")

    assert info["group_name"] == "测试群"
    assert len(client.calls) == 1  # 一次拿到就不再强刷
    assert client.calls[0] == {"action": "get_group_info", "self_id": 111, "group_id": 555}


async def test_fetch_group_info_escalates_to_no_cache_when_name_empty() -> None:
    """未加入的群不在协议端缓存里，缓存查询返回空群名 → 升级为 no_cache 强刷。"""
    client = RecordingClient([{"group_id": 555, "group_name": ""}, {"group_name": "测试群"}])

    info = await fetch_group_info(client, "111", "555")

    assert info["group_name"] == "测试群"
    assert len(client.calls) == 2
    assert client.calls[1]["no_cache"] is True


async def test_fetch_group_info_escalates_when_cached_call_raises() -> None:
    """部分协议端对未加入的群直接报错而非返回空，同样要升级为强刷。"""
    client = RecordingClient([RuntimeError("group not found"), {"group_name": "测试群"}])

    info = await fetch_group_info(client, "111", "555")

    assert info["group_name"] == "测试群"
    assert len(client.calls) == 2


async def test_fetch_group_info_returns_first_dict_when_all_empty() -> None:
    client = RecordingClient([{"group_id": 555}, {"group_id": 555}])

    assert await fetch_group_info(client, "111", "555") == {"group_id": 555}


async def test_fetch_group_info_fail_open() -> None:
    assert await fetch_group_info(None, "111", "555") == {}  # 账号不在线
    client = RecordingClient([RuntimeError("boom"), RuntimeError("boom")])
    assert await fetch_group_info(client, "111", "555") == {}  # 两次都失败
    assert await fetch_group_info(RecordingClient(), "111", "g1") == {}  # 非数字群号


async def test_fetch_stranger_info_probes_nickname() -> None:
    client = RecordingClient([{"nickname": "小明", "level": 32}])

    info = await fetch_stranger_info(client, "111", "30003")

    assert info["nickname"] == "小明"
    assert client.calls[0]["user_id"] == 30003


async def test_fetch_stranger_info_escalates_to_no_cache() -> None:
    """陌生人（非好友）不在缓存里，昵称查空后升级为强刷，等级也随之拿到。"""
    client = RecordingClient([{"user_id": 30003}, {"nickname": "小明", "level": 32}])

    info = await fetch_stranger_info(client, "111", "30003")

    assert info["nickname"] == "小明" and info["level"] == 32
    assert client.calls[1]["no_cache"] is True


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ({"level": 32}, 32),
        ({"level": "32"}, 32),
        ({"qq_level": 8}, 8),
        ({"qqLevel": 8}, 8),
        ({}, None),
        ({"level": 0}, None),  # 协议端不上报时普遍填 0，按"未知"处理而非"0 级"
        ({"level": None}, None),
        ({"level": "abc"}, None),
        ({"level": True}, None),  # bool 不是等级
    ],
)
def test_extract_qq_level(info: dict[str, Any], expected: int | None) -> None:
    assert extract_qq_level(info) == expected
