"""core/roster.py 单元测试：列表规整化 / 分页 / 批量容错（DESIGN §8.2 / §14）。"""

from __future__ import annotations

import pytest

from core.config import StewardConfig
from core.roster import BatchResult, RosterError, RosterService, parse_id_list, parse_page


class FakeClient:
    """可编程 fake CQHttp：records call_action，按 action/目标 ID 注入失败。"""

    def __init__(self, *, groups=None, friends=None, fail_actions=None, fail_ids=None) -> None:
        self.groups = groups or []
        self.friends = friends or []
        self.fail_actions: dict[str, str] = fail_actions or {}
        self.fail_ids: set[int] = fail_ids or set()
        self.calls: list[tuple[str, dict]] = []

    async def call_action(self, action: str, **params):
        self.calls.append((action, params))
        if action in self.fail_actions:
            raise RuntimeError(self.fail_actions[action])
        if action == "set_group_leave" and params.get("group_id") in self.fail_ids:
            raise RuntimeError("retcode 100")
        if action == "delete_friend" and params.get("user_id") in self.fail_ids:
            raise RuntimeError("retcode 100")
        if action == "get_group_list":
            return self.groups
        if action == "get_friend_list":
            return self.friends
        return {}


def _cfg(page_size: int = 30) -> StewardConfig:
    return StewardConfig({"output": {"page_size": page_size}})


async def test_list_groups_normalizes_rows() -> None:
    client = FakeClient(groups=[{"group_id": 111, "group_name": "甲群", "member_count": 5}])
    svc = RosterService(_cfg(), lambda self_id: client)
    groups = await svc.list_groups("10000")
    assert groups == [{"group_id": "111", "group_name": "甲群", "member_count": 5}]
    assert client.calls[0] == ("get_group_list", {"self_id": 10000})


async def test_list_groups_client_unavailable_raises() -> None:
    svc = RosterService(_cfg(), lambda self_id: None)
    with pytest.raises(RosterError):
        await svc.list_groups("10000")


async def test_list_friends_api_failure_raises() -> None:
    client = FakeClient(fail_actions={"get_friend_list": "socket closed"})
    svc = RosterService(_cfg(), lambda self_id: client)
    with pytest.raises(RosterError):
        await svc.list_friends("10000")


def test_format_groups_text_paginates() -> None:
    groups = [
        {"group_id": str(i), "group_name": f"群{i}", "member_count": i} for i in range(1, 6)
    ]
    svc = RosterService(_cfg(page_size=2), lambda s: None)
    page1 = svc.format_groups_text(groups, page=1)
    assert "群1" in page1 and "群2" in page1 and "群3" not in page1
    assert "1/3" in page1  # 页码指示
    page9 = svc.format_groups_text(groups, page=9)  # 越界夹紧到末页
    assert "群5" in page9
    assert svc.format_groups_text([], page=1) == "群列表为空。"


def test_format_friends_text_prefers_remark() -> None:
    friends = [
        {"user_id": "1", "nickname": "小明", "remark": "同事"},
        {"user_id": "2", "nickname": "小红", "remark": ""},
    ]
    svc = RosterService(_cfg(), lambda s: None)
    text = svc.format_friends_text(friends, page=1)
    assert "同事" in text  # 有备注显示备注
    assert "小红" in text  # 无备注回退昵称
    assert svc.format_friends_text([], page=1) == "好友列表为空。"


async def test_leave_groups_partial_failure() -> None:
    client = FakeClient(fail_ids={222})
    svc = RosterService(_cfg(), lambda s: client)
    result = await svc.leave_groups("10000", ["111", "222", "bad-id"])
    assert result.ok == ["111"]
    assert [target for target, _ in result.failed] == ["222", "bad-id"]
    assert ("set_group_leave", {"group_id": 111, "self_id": 10000}) in client.calls


async def test_leave_groups_client_unavailable() -> None:
    svc = RosterService(_cfg(), lambda s: None)
    result = await svc.leave_groups("10000", ["111", "222"])
    assert result.ok == []
    assert len(result.failed) == 2
    assert "不在线" in result.failed[0][1]


async def test_delete_friends_partial_failure() -> None:
    client = FakeClient(fail_ids={333})
    svc = RosterService(_cfg(), lambda s: client)
    result = await svc.delete_friends("10000", ["333", "444"])
    assert result.ok == ["444"]
    assert result.failed[0][0] == "333"


def test_batch_result_summary_text() -> None:
    assert BatchResult(ok=["1", "2"], failed=[]).summary_text() == "全部成功（2 项）：1、2"
    mixed = BatchResult(ok=["1"], failed=[("2", "retcode 100")]).summary_text()
    assert "成功 1 项" in mixed and "失败 1 项" in mixed and "retcode 100" in mixed
    assert BatchResult(ok=[], failed=[]).summary_text() == "没有可执行的目标。"


def test_parse_id_list() -> None:
    assert parse_id_list("123 456,789，000") == ["123", "456", "789", "000"]
    assert parse_id_list("  ") == []
    assert parse_id_list("123 123") == ["123"]  # 去重保序
    assert parse_id_list("abc 123") == ["123"]  # 丢弃非数字


def test_parse_page() -> None:
    assert parse_page("") == 1
    assert parse_page(" 3 ") == 3
    assert parse_page("abc") == 1
    assert parse_page("0") == 1
    assert parse_page("-2") == 1
