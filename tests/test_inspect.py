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
