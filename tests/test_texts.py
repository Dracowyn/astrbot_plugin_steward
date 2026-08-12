"""core/texts.py 单元测试：默认文案覆盖率 / 截断净化 / 安全渲染。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from core.config import StewardConfig
from core.texts import (
    COMMENT_LIMIT,
    DEFAULT_TEXTS,
    GROUP_NAME_LIMIT,
    NICKNAME_LIMIT,
    truncate_untrusted,
)

ROOT = Path(__file__).resolve().parents[1]

REPLY_KEYS = {"notice_admin_set_reply", "notice_admin_unset_reply"}


def test_default_texts_cover_all_keys() -> None:
    assert len(DEFAULT_TEXTS) == 22
    for key, value in DEFAULT_TEXTS.items():
        if key in REPLY_KEYS:
            assert value == "", key  # §9.3：reply 文案默认留空不发
        else:
            assert value.strip(), f"主模板 {key} 必须有内置默认文案"


def test_schema_texts_keys_match_default_texts() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert set(schema["texts"]["items"]) == set(DEFAULT_TEXTS)


def test_truncate_limits_constants() -> None:
    assert NICKNAME_LIMIT == 200
    assert GROUP_NAME_LIMIT == 200
    assert COMMENT_LIMIT == 500


def test_truncate_untrusted_strips_control_chars() -> None:
    s = "abc\x00\x1b[31mdef\n尾\x9c"
    cleaned = truncate_untrusted(s, 200)
    assert "\x00" not in cleaned
    assert "\x1b" not in cleaned
    assert "\x9c" not in cleaned  # C1 控制字符同样过滤
    assert "\n" in cleaned  # 换行保留


def test_truncate_untrusted_truncates_with_ellipsis() -> None:
    long = "长" * 300
    out = truncate_untrusted(long, NICKNAME_LIMIT)
    assert len(out) == NICKNAME_LIMIT
    assert out.endswith("…")
    assert truncate_untrusted("短", 200) == "短"
