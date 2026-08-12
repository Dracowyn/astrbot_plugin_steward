"""core/llm_tools.py 单元测试：权限校验 / 注入防护 / 结果文案 / 确认提示（DESIGN §11）。"""

from __future__ import annotations

from types import SimpleNamespace

from core.llm_tools import (
    CONFIRM_BUSY_TEXT,
    CONFIRM_INSTRUCTION,
    NOT_ADMIN_TEXT,
    NOT_AIOCQHTTP_TEXT,
    UNTRUSTED_EMPTY_PLACEHOLDER,
    build_block_group_confirm_text,
    build_block_user_confirm_text,
    build_decide_confirm_text,
    build_delete_friend_confirm_text,
    build_leave_group_confirm_text,
    build_tos_status_text,
    build_unblock_confirm_text,
    check_access,
    check_platform,
    normalize_decide_action,
    wrap_untrusted,
)


def _row(group_id: str, group_name: str, status: str) -> SimpleNamespace:
    return SimpleNamespace(group_id=group_id, group_name=group_name, status=status)


# ---------------- check_access ----------------


def test_check_access_ok() -> None:
    assert check_access(True, "aiocqhttp") is None


def test_check_access_not_admin() -> None:
    assert check_access(False, "aiocqhttp") == NOT_ADMIN_TEXT


def test_check_access_wrong_platform() -> None:
    assert check_access(True, "wecom") == NOT_AIOCQHTTP_TEXT


def test_check_access_not_admin_takes_precedence_over_platform() -> None:
    # 非管理员 + 错误平台：先报权限问题（更根本的拒绝理由）
    assert check_access(False, "wecom") == NOT_ADMIN_TEXT


# ---------------- check_platform（Plan 6：自主决策域两工具的唯一前置校验） ----------------


def test_check_platform_ok() -> None:
    assert check_platform("aiocqhttp") is None


def test_check_platform_wrong_platform() -> None:
    assert check_platform("telegram") == NOT_AIOCQHTTP_TEXT


def test_check_platform_empty_rejected() -> None:
    assert check_platform("") == NOT_AIOCQHTTP_TEXT


# ---------------- wrap_untrusted ----------------


def test_wrap_untrusted_empty_returns_placeholder() -> None:
    assert wrap_untrusted("") == UNTRUSTED_EMPTY_PLACEHOLDER
    assert wrap_untrusted("   \n\t  ") == UNTRUSTED_EMPTY_PLACEHOLDER


def test_wrap_untrusted_wraps_with_warning_and_delimiters() -> None:
    out = wrap_untrusted("群列表：甲群 / 乙群")
    assert "群列表：甲群 / 乙群" in out
    assert "<<<UNTRUSTED_START>>>" in out
    assert "<<<UNTRUSTED_END>>>" in out
    assert "不可信" in out
    assert out.index("<<<UNTRUSTED_START>>>") < out.index("群列表：甲群 / 乙群")
    assert out.index("群列表：甲群 / 乙群") < out.index("<<<UNTRUSTED_END>>>")


def test_wrap_untrusted_truncates_long_text() -> None:
    out = wrap_untrusted("长" * 5000)
    body_start = out.index("<<<UNTRUSTED_START>>>") + len("<<<UNTRUSTED_START>>>\n")
    body_end = out.index("\n<<<UNTRUSTED_END>>>")
    body = out[body_start:body_end]
    assert len(body) <= 4000
    assert body.endswith("…")


def test_wrap_untrusted_strips_control_chars() -> None:
    out = wrap_untrusted("a\x00b\x01c")
    assert "\x00" not in out
    assert "\x01" not in out


# ---------------- build_tos_status_text ----------------


def test_build_tos_status_text_specific_group_found() -> None:
    rows = [_row("1001", "甲群", "agreed"), _row("1002", "乙群", "pending")]
    text = build_tos_status_text(rows, "1001")
    assert "1001" in text and "甲群" in text and "已同意" in text


def test_build_tos_status_text_specific_group_missing() -> None:
    rows = [_row("1001", "甲群", "agreed")]
    text = build_tos_status_text(rows, "9999")
    assert "未找到" in text and "9999" in text


def test_build_tos_status_text_summary_counts() -> None:
    rows = [
        _row("1001", "甲群", "agreed"),
        _row("1002", "乙群", "pending"),
        _row("1003", "丙群", "pending"),
    ]
    text = build_tos_status_text(rows, None)
    assert "共 3 个群" in text
    assert "待同意 2 个" in text
    assert "已同意 1 个" in text


def test_build_tos_status_text_empty_rows() -> None:
    assert "暂无" in build_tos_status_text([], None)


# ---------------- 二次确认提示 build_* ----------------


def test_build_leave_group_confirm_text() -> None:
    text = build_leave_group_confirm_text("1001", "甲群")
    assert "1001" in text and "甲群" in text and CONFIRM_INSTRUCTION in text


def test_build_leave_group_confirm_text_no_name() -> None:
    text = build_leave_group_confirm_text("1001", "")
    assert "1001" in text
    assert "（）" not in text  # 空名不残留空括号


def test_build_delete_friend_confirm_text() -> None:
    text = build_delete_friend_confirm_text("10001", "老王")
    assert "10001" in text and "老王" in text


def test_build_block_group_confirm_text_with_reason() -> None:
    text = build_block_group_confirm_text("1001", "甲群", "恶意拉群")
    assert "恶意拉群" in text and "退群" in text


def test_build_block_group_confirm_text_without_reason() -> None:
    text = build_block_group_confirm_text("1001", "甲群", "")
    assert "理由" not in text


def test_build_block_user_confirm_text() -> None:
    text = build_block_user_confirm_text("10001", "老王", "骚扰")
    assert "10001" in text and "骚扰" in text


def test_build_unblock_confirm_text_group() -> None:
    text = build_unblock_confirm_text("group", "1001")
    assert "群" in text and "1001" in text and "不自动恢复" in text


def test_build_unblock_confirm_text_user() -> None:
    text = build_unblock_confirm_text("user", "10001")
    assert "用户" in text and "10001" in text


def test_build_decide_confirm_text() -> None:
    text = build_decide_confirm_text(12, "好友申请", "老王", "")
    assert "#12" in text and "好友申请" in text and "老王" in text


def test_build_decide_confirm_text_control_chars_stripped() -> None:
    text = build_decide_confirm_text(1, "群邀请", "老王\x00", "甲群")
    assert "\x00" not in text
    assert "甲群" in text


# ---------------- normalize_decide_action ----------------


def test_normalize_decide_action_valid() -> None:
    assert normalize_decide_action("approve") == "approve"
    assert normalize_decide_action("reject") == "reject"
    assert normalize_decide_action("block") == "block"


def test_normalize_decide_action_invalid() -> None:
    assert normalize_decide_action("同意") is None
    assert normalize_decide_action("") is None
    assert normalize_decide_action("approved") is None


def test_normalize_decide_action_case_insensitive_and_strips() -> None:
    assert normalize_decide_action("  APPROVE  ") == "approve"
    assert normalize_decide_action("Reject") == "reject"


def test_confirm_busy_text_is_fixed_literal() -> None:
    # DESIGN §11 / Plan 2 Handoff Notes 明确要求固定文案，不依赖异常自带 message
    assert CONFIRM_BUSY_TEXT == "请先处理当前待确认操作。"
