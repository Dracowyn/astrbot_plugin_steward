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
    render,
    truncate_untrusted,
    validate_templates,
)

ROOT = Path(__file__).resolve().parents[1]

REPLY_KEYS = {"notice_admin_set_reply", "notice_admin_unset_reply"}


def test_default_texts_cover_all_keys() -> None:
    assert len(DEFAULT_TEXTS) == 26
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


def test_render_uses_builtin_default() -> None:
    cfg = StewardConfig({})
    out = render(cfg, "tos_agreed", group_name="测试群", operator="10001")
    assert "10001" in out
    assert "{operator}" not in out


def test_render_prefers_config_override() -> None:
    cfg = StewardConfig({"texts": {"tos_agreed": "条款OK，感谢 {operator}"}})
    assert render(cfg, "tos_agreed", operator="10001") == "条款OK，感谢 10001"


def test_render_blank_override_falls_back_to_default() -> None:
    blank = StewardConfig({"texts": {"tos_agreed": "   "}})
    plain = StewardConfig({})
    assert render(blank, "tos_agreed", group_name="g", operator="op") == render(
        plain, "tos_agreed", group_name="g", operator="op"
    )


def test_render_missing_param_kept_verbatim_with_warning(caplog) -> None:
    cfg = StewardConfig({"texts": {"tos_agreed": "{operator} 同意了 {unknown_key}"}})
    with caplog.at_level(logging.WARNING):
        out = render(cfg, "tos_agreed", operator="op")
    assert out == "op 同意了 {unknown_key}"
    assert any("unknown_key" in r.getMessage() for r in caplog.records)


def test_render_single_pass_no_cross_field_injection() -> None:
    # 昵称里构造 {operator} 字面量，单遍 format_map 不得二次展开（DESIGN §13）
    cfg = StewardConfig({"texts": {"approval_result": "申请人 {nickname}，操作人 {operator}"}})
    out = render(cfg, "approval_result", nickname="{operator}", operator="admin1")
    assert out == "申请人 {operator}，操作人 admin1"


def test_render_empty_reply_template_returns_empty() -> None:
    cfg = StewardConfig({})
    assert render(cfg, "notice_admin_set_reply", group_name="g") == ""
    # 配置后启用群内回应
    cfg2 = StewardConfig({"texts": {"notice_admin_set_reply": "收到，感谢授权！"}})
    assert render(cfg2, "notice_admin_set_reply") == "收到，感谢授权！"


def test_render_unknown_key_raises() -> None:
    with pytest.raises(KeyError):
        render(StewardConfig({}), "no_such_template")


def test_render_int_params_coerced_to_str() -> None:
    out = render(StewardConfig({}), "approval_waiting", count=3)
    assert "3" in out


def test_validate_templates_ok_for_default_and_legal_overrides() -> None:
    assert validate_templates(StewardConfig({})) == []  # 无覆盖 → 无告警
    cfg = StewardConfig({"texts": {"tos_agreed": "感谢 {operator}！"}})
    assert validate_templates(cfg) == []


def test_validate_templates_flags_illegal_placeholder() -> None:
    cfg = StewardConfig(
        {
            "texts": {
                "tos_agreed": "{operator} 同意（凭据 {flag}）",  # {flag} 非法
                "approval_waiting": "共 {count} 条",  # 合法
                "notice_kick": "{no_such} 把我踢了",  # {no_such} 非法
            }
        }
    )
    assert validate_templates(cfg) == ["notice_kick", "tos_agreed"]  # 按 key 排序


def test_validate_templates_reply_allows_documented_placeholders() -> None:
    ok = StewardConfig({"texts": {"notice_admin_set_reply": "收到，{group_name}！"}})
    assert validate_templates(ok) == []
    bad = StewardConfig({"texts": {"notice_admin_unset_reply": "{operator} 撤了我"}})
    assert validate_templates(bad) == ["notice_admin_unset_reply"]


def test_autonomy_templates_render_with_documented_placeholders() -> None:
    cfg = StewardConfig({})
    inform = render(cfg, "autonomy_mute_inform", tier="24h", until_text="2026-08-14 10:00")
    assert "24h" in inform and "2026-08-14 10:00" in inform
    notice = render(
        cfg, "autonomy_mute_notice", user_id="10001", tier="24h",
        until_text="2026-08-14 10:00", reason="连续辱骂", trigger_summary="（摘要）",
    )
    assert "10001" in notice and "连续辱骂" in notice
    assert "{" not in notice  # 全部占位符都被填满，无遗漏


def test_autonomy_proposal_templates_render() -> None:
    cfg = StewardConfig({})
    leave = render(
        cfg, "autonomy_leave_proposal_notice", request_id=7, group_id="1001",
        group_name="测试群", reason="持续骚扰", trigger_summary="（摘要）",
    )
    assert "#7" in leave or "7" in leave
    mute = render(
        cfg, "autonomy_mute_proposal_notice", request_id=8, user_id="10001",
        tier="1h", reason="r", trigger_summary="s", limit_text="每小时上限 3",
    )
    assert "每小时上限 3" in mute
    assert "{" not in leave and "{" not in mute
