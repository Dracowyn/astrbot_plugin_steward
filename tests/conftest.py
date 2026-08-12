"""Plan 3 共享测试基建：fake OneBot client / fake Notifier / TosService 工厂。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from core.config import StewardConfig
from core.store import Store
from core.tos import TosService


class FakeClient:
    """可编程 OneBot client fake：记录 call_action、按 action 返回应答或抛错。"""

    def __init__(self) -> None:
        self.actions: list[tuple[str, dict[str, Any]]] = []
        self.responses: dict[str, Any] = {}
        self.errors: set[str] = set()

    async def call_action(self, action: str, **params: Any) -> Any:
        if action in self.errors:
            raise RuntimeError(f"fake: {action} 调用失败")
        self.actions.append((action, params))
        return self.responses.get(action)

    def sent_group_texts(self) -> list[str]:
        return [
            str(p.get("message", ""))
            for a, p in self.actions
            if a == "send_group_msg"
        ]

    def count(self, action: str) -> int:
        return sum(1 for a, _ in self.actions if a == action)


class FakeNotifier:
    """签名与 core/notify.Notifier.send_admin 一致（含 escalate_to_admins）。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((text, category, escalate_to_admins))


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


@pytest.fixture
def fake_client() -> FakeClient:
    return FakeClient()


@pytest.fixture
def fake_notifier() -> FakeNotifier:
    return FakeNotifier()


@pytest.fixture
def make_service(store: Store, fake_client: FakeClient, fake_notifier: FakeNotifier):
    """TosService 工厂：make_service(cfg_dict=None, admins=()) -> TosService。

    sleep 注入 fake（记录到 svc.recorded_sleeps，不真等待）；
    client_getter 恒返回同一 fake_client。
    """

    def _make(cfg_dict: dict | None = None, admins: tuple[str, ...] = ()) -> TosService:
        cfg = StewardConfig(cfg_dict or {})
        sleeps: list[float] = []

        async def _fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        svc = TosService(
            store,
            cfg,
            fake_notifier,
            client_getter=lambda platform_id: fake_client,
            admins_getter=lambda: list(admins),
            sleep=_fake_sleep,
        )
        svc.recorded_sleeps = sleeps  # type: ignore[attr-defined]  # 测试观测限速
        return svc

    return _make


@pytest.fixture
def make_mute_service(store: Store, fake_notifier: FakeNotifier):
    """MuteService 工厂：make_mute_service(cfg_dict=None, protected=(), clock=None)。"""

    def _make(
        cfg_dict: dict | None = None,
        protected: tuple[str, ...] = (),
        clock: Any = None,
    ):
        from core.mute import MuteService

        cfg = StewardConfig(cfg_dict or {"autonomy": {"enabled": True}})
        return MuteService(
            store,
            cfg,
            fake_notifier,
            lambda user_id: str(user_id) in {str(p) for p in protected},
            clock=clock or (lambda: 1_700_000_000),
        )

    return _make


class FakeProposals:
    """ProposalService 替身：只记录降级提议调用（Task 5 落地后签名保持一致）。"""

    def __init__(self, result: str = "已提交屏蔽提议 #1，等待管理员批准。") -> None:
        self.mute_calls: list[dict] = []
        self.leave_calls: list[dict] = []
        self.result = result

    async def propose_mute(self, **kwargs) -> str:
        self.mute_calls.append(kwargs)
        return self.result

    async def propose_leave_group(self, **kwargs) -> str:
        self.leave_calls.append(kwargs)
        return self.result


@pytest.fixture
def fake_proposals() -> FakeProposals:
    return FakeProposals()
