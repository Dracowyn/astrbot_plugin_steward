"""core/notify.py 单元测试：降级链 / 节流合并 / 风暴摘要 / 异常吞噬。"""

from __future__ import annotations

import asyncio

from core.config import StewardConfig
from core.notify import Notifier


class FakeSend:
    """可编程 fake send_func：记录调用、按目标返回失败或抛异常。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.fail_targets: set[tuple[str, str]] = set()
        self.raise_targets: set[tuple[str, str]] = set()

    async def __call__(self, target_type: str, target_id: str, text: str) -> bool:
        if (target_type, target_id) in self.raise_targets:
            raise RuntimeError("network down")
        ok = (target_type, target_id) not in self.fail_targets
        self.calls.append((target_type, target_id, text))
        return ok


def _cfg(manage_group: str = "999888", approvers: tuple[str, ...] = ("10001", "10002")):
    return StewardConfig(
        {"approval": {"manage_group": manage_group, "approvers": list(approvers)}}
    )


async def test_send_admin_delivers_to_manage_group_first() -> None:
    send = FakeSend()
    n = Notifier(_cfg(), send)
    await n.send_admin("hello", category="c1")
    assert send.calls == [("group", "999888", "hello")]
    await n.close()


async def test_fallback_to_each_approver_when_group_fails() -> None:
    send = FakeSend()
    send.fail_targets.add(("group", "999888"))
    n = Notifier(_cfg(), send)
    await n.send_admin("hello")
    assert ("private", "10001", "hello") in send.calls
    assert ("private", "10002", "hello") in send.calls
    await n.close()


async def test_fallback_to_admins_when_all_else_fails() -> None:
    send = FakeSend()
    n = Notifier(_cfg(manage_group="", approvers=()), send, get_admins=lambda: ["777"])
    await n.send_admin("hello")
    assert send.calls == [("private", "777", "hello")]
    await n.close()


async def test_send_func_exception_never_propagates() -> None:
    send = FakeSend()
    send.raise_targets.add(("group", "999888"))
    n = Notifier(_cfg(approvers=("10001",)), send)
    await n.send_admin("hello")  # 不抛异常即通过前半
    assert ("private", "10001", "hello") in send.calls  # 异常后仍降级投递
    await n.close()


async def test_all_targets_fail_only_logs() -> None:
    send = FakeSend()
    send.fail_targets.add(("group", "999888"))
    send.fail_targets.add(("private", "10001"))
    n = Notifier(_cfg(approvers=("10001",)), send)
    await n.send_admin("hello")  # 全链失败：仅记日志，不抛
    await n.close()


async def test_send_admin_no_escalation_when_disabled() -> None:
    send = FakeSend()
    send.fail_targets.add(("group", "999888"))
    send.fail_targets.add(("private", "10001"))
    n = Notifier(_cfg(approvers=("10001",)), send, get_admins=lambda: ["777"])
    await n.send_admin("审批结果", escalate_to_admins=False)
    # §7.2：approval_result 仅投递审批群/审批员，不得兜底到全局管理员
    assert ("private", "777", "审批结果") not in send.calls
    await n.close()
