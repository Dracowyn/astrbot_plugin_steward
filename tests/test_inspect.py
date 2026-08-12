"""core/inspect.py 单元测试：消息段渲染 / 分批组装 / 摘要 / 双入口抽查（DESIGN §10）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.config import StewardConfig
from core.inspect import (
    FeatureUnsupportedError,
    InspectService,
    build_forward_nodes,
    build_text_digest,
    render_segments,
)


def _msg(user_id: int, text: str, *, nickname: str = "甲", segments: list[dict] | None = None) -> dict:
    message = segments if segments is not None else [{"type": "text", "data": {"text": text}}]
    return {"sender": {"user_id": user_id, "nickname": nickname}, "message": message}


# ---------------- 纯函数 ----------------


def test_render_segments_text_and_placeholders() -> None:
    segments = [
        {"type": "text", "data": {"text": "看这个"}},
        {"type": "image", "data": {"url": "https://expired.example/x.jpg"}},
        {"type": "file", "data": {"name": "a.zip"}},
        {"type": "at", "data": {"qq": "123"}},
        {"type": "mface", "data": {}},
    ]
    assert render_segments(segments) == "看这个[图片][文件]@123[mface]"


def test_render_segments_strips_control_chars_and_truncates() -> None:
    segments = [{"type": "text", "data": {"text": "a\x00b" + "长" * 600}}]
    out = render_segments(segments)
    assert "\x00" not in out
    assert len(out) == 500  # MESSAGE_TEXT_LIMIT 截断（truncate_untrusted 语义，末尾省略号）
    assert out.endswith("…")


def test_build_forward_nodes_batching() -> None:
    messages = [_msg(i, f"m{i}") for i in range(5)]
    batches = build_forward_nodes(messages, batch_size=2)
    assert [len(b) for b in batches] == [2, 2, 1]
    assert batches[0][0] == {"uin": "0", "name": "甲", "content": "m0"}


def test_build_forward_nodes_skips_empty_and_handles_batch_size_zero() -> None:
    messages = [_msg(1, ""), _msg(2, "有内容")]
    batches = build_forward_nodes(messages, batch_size=0)
    assert len(batches) == 1
    assert [n["content"] for n in batches[0]] == ["有内容"]


def test_build_text_digest_tail_lines() -> None:
    messages = [_msg(i, f"第{i}条") for i in range(30)]
    digest = build_text_digest(messages, max_lines=3)
    lines = digest.splitlines()
    assert len(lines) == 3
    assert lines[-1].endswith("第29条")


# ---------------- InspectService ----------------


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[str, object] = {}
        self.errors: set[str] = set()

    async def call_action(self, action: str, **params: object):
        self.calls.append((action, params))
        if action in self.errors:
            raise RuntimeError(f"{action} failed")
        return self.responses.get(action)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text))


class FakeAudit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, str, str]] = []

    async def __call__(
        self, action: str, target: str, detail: str, operator: str, source: str,
        *, now: int | None = None,
    ) -> None:
        self.rows.append((action, target, detail, operator, source))


class FakeEvent:
    def __init__(self, fail_sends: int = 0) -> None:
        self.sent: list[object] = []
        self.fail_sends = fail_sends

    def get_self_id(self) -> str:
        return "20000"

    def get_sender_id(self) -> str:
        return "10001"

    async def send(self, chain: object) -> None:
        if self.fail_sends > 0:
            self.fail_sends -= 1
            raise RuntimeError("send failed")
        self.sent.append(chain)


def _service(cfg_overrides: dict | None = None):
    cfg = StewardConfig(cfg_overrides or {})
    client = FakeClient()
    notifier = FakeNotifier()
    audit = FakeAudit()
    svc = InspectService(
        cfg,
        lambda _sid: client,
        notifier,
        audit_func=audit,
        chain_builder=lambda batch: ("nodes", tuple(n["content"] for n in batch)),
        plain_builder=lambda text: ("plain", text),
    )
    return SimpleNamespace(cfg=cfg, client=client, notifier=notifier, audit=audit, svc=svc)


def test_clamp_count() -> None:
    s = _service()
    assert s.svc.clamp_count(0) == 20     # <=0 用 inspect.default_count
    assert s.svc.clamp_count(-5) == 20
    assert s.svc.clamp_count(7) == 7
    assert s.svc.clamp_count(500) == 100  # 上限 100（§10）


async def test_fetch_history_ok_and_malformed() -> None:
    s = _service()
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(1, "hi")]}
    assert len(await s.svc.fetch_history("20000", "777", 20)) == 1
    s.client.responses["get_group_msg_history"] = {"unexpected": True}
    assert await s.svc.fetch_history("20000", "777", 20) == []


async def test_fetch_history_unsupported_raises() -> None:
    s = _service()
    s.client.errors.add("get_group_msg_history")
    with pytest.raises(FeatureUnsupportedError):
        await s.svc.fetch_history("20000", "777", 20)


async def test_inspect_to_event_happy_path_batches_and_audits() -> None:
    s = _service({"inspect": {"batch_size": 2}})
    s.client.responses["get_group_list"] = [{"group_id": 777}]
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(i, f"m{i}") for i in range(3)]}
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 3)
    assert ev.sent == [("nodes", ("m0", "m1")), ("nodes", ("m2",))]
    assert s.audit.rows == [("inspect", "group:777", "抽查最近 3 条聊天记录", "10001", "command")]


async def test_inspect_to_event_rejects_not_joined() -> None:
    s = _service()
    s.client.responses["get_group_list"] = [{"group_id": 888}]
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 5)
    assert len(ev.sent) == 1
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "未加入" in text
    assert s.audit.rows == []  # 未读取记录不落 audit


async def test_inspect_to_event_unsupported_api_prompts() -> None:
    s = _service()
    s.client.responses["get_group_list"] = [{"group_id": 777}]
    s.client.errors.add("get_group_msg_history")
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 5)
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "协议端" in text


async def test_inspect_to_event_forward_failure_falls_back_to_digest() -> None:
    s = _service()
    s.client.responses["get_group_list"] = [{"group_id": 777}]
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(1, "重要内容")]}
    ev = FakeEvent(fail_sends=1)  # 第一次（合并转发）发送失败
    await s.svc.inspect_to_event(ev, "777", 5)
    assert len(ev.sent) == 1
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "重要内容" in text  # 降级纯文本摘要（§10）


async def test_inspect_disabled() -> None:
    s = _service({"inspect": {"enabled": False}})
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 5)
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "未启用" in text
    assert s.client.calls == []


async def test_inspect_to_admin_sends_digest_via_notifier() -> None:
    s = _service()
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(1, "新群消息")]}
    await s.svc.inspect_to_admin("20000", "777", 10)
    assert len(s.notifier.sent) == 1
    category, text = s.notifier.sent[0]
    assert category == "inspect"
    assert "新群消息" in text
    assert s.audit.rows == [("inspect", "group:777", "抽查最近 1 条聊天记录", "system", "auto")]


async def test_inspect_to_admin_unsupported_is_silent() -> None:
    s = _service()
    s.client.errors.add("get_group_msg_history")
    await s.svc.inspect_to_admin("20000", "777", 10)
    assert s.notifier.sent == []
    assert s.audit.rows == []
