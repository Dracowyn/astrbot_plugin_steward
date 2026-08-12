"""core/tos.py 纯判定层单元测试：DESIGN §6.3 白名单语义 + §15 用例。"""

from __future__ import annotations

from core.tos import (
    InterceptDecision as D,
)
from core.tos import (
    STATUS_AGREED,
    STATUS_EXEMPT,
    STATUS_LEFT,
    STATUS_PENDING,
    collect_global_config_warnings,
    decide_intercept,
    extract_post_type,
    is_approver_command,
    match_tos_command,
    parse_command_aliases,
    strip_wake_tokens,
)


def _decide(**overrides: object) -> D:
    """基准场景：pending 群、普通成员、非 @、缓存就绪、tos 开启、冷却已过。"""
    base: dict = dict(
        status=STATUS_PENDING,
        ready=True,
        enabled=True,
        text="随便聊聊",
        is_bot_admin=False,
        is_approver_cmd=False,
        is_at_or_wake=False,
        now=10_000,
        last_prompt_at=None,
        cooldown_min=10,
    )
    base.update(overrides)
    return decide_intercept(**base)


# ---------------- 白名单放行 ----------------


def test_not_ready_passes() -> None:
    assert _decide(ready=False) is D.PASS


def test_disabled_passes() -> None:
    assert _decide(enabled=False) is D.PASS


def test_agreed_exempt_none_pass() -> None:
    assert _decide(status=STATUS_AGREED) is D.PASS
    assert _decide(status=STATUS_EXEMPT) is D.PASS
    assert _decide(status=None) is D.PASS


def test_left_returns_reset() -> None:
    assert _decide(status=STATUS_LEFT) is D.RESET_LEFT


def test_unknown_status_treated_as_pending() -> None:
    # 显式白名单之外一律按 pending 处理（fail-closed，DESIGN §6.3）
    assert _decide(status="garbage") is D.SWALLOW


# ---------------- pending 分支 ----------------


def test_pending_plain_message_swallowed() -> None:
    assert _decide() is D.SWALLOW


def test_bot_admin_passes() -> None:
    assert _decide(is_bot_admin=True) is D.PASS


def test_approver_command_passes() -> None:
    assert _decide(is_approver_cmd=True) is D.PASS


def test_at_or_wake_prompts_when_cooldown_expired() -> None:
    assert _decide(is_at_or_wake=True, last_prompt_at=None) is D.PROMPT
    assert _decide(is_at_or_wake=True, now=10_000, last_prompt_at=10_000 - 601) is D.PROMPT


def test_at_or_wake_swallowed_within_cooldown() -> None:
    assert _decide(is_at_or_wake=True, now=10_000, last_prompt_at=10_000 - 599) is D.SWALLOW


# ---------------- 条款指令匹配 ----------------


def test_agree_command_exact_and_variants() -> None:
    assert _decide(text="同意条款") is D.HANDLE_AGREE
    assert _decide(text="  同意条款  ") is D.HANDLE_AGREE
    assert _decide(text="/同意条款") is D.HANDLE_AGREE  # 唤醒前缀
    assert _decide(text="@管家 同意条款") is D.HANDLE_AGREE  # @ 变体
    assert _decide(text="@管家 /同意条款") is D.HANDLE_AGREE  # 叠加变体


def test_agree_command_not_substring_match() -> None:
    assert _decide(text="同意条款啦") is D.SWALLOW
    assert _decide(text="我不同意条款") is D.SWALLOW


def test_agree_command_beats_admin_pass() -> None:
    # 管理员发同意指令应闭环处理，而非按管理员放行
    assert _decide(text="同意条款", is_bot_admin=True) is D.HANDLE_AGREE


def test_agree_command_aliases() -> None:
    assert (
        _decide(text="接受条款", agree_commands=("同意条款", "接受条款"))
        is D.HANDLE_AGREE
    )


def test_reject_command_and_allow_reject_switch() -> None:
    assert _decide(text="拒绝条款") is D.HANDLE_REJECT
    assert _decide(text="拒绝条款", allow_reject=False) is D.SWALLOW
    assert (
        _decide(text="拒绝条款", allow_reject=False, is_bot_admin=True) is D.PASS
    )  # 关闭后按普通文本走后续分支


# ---------------- 工具函数 ----------------


def test_parse_command_aliases() -> None:
    assert parse_command_aliases("同意条款|接受条款", "同意条款") == ("同意条款", "接受条款")
    assert parse_command_aliases("  ", "同意条款") == ("同意条款",)
    assert parse_command_aliases("同意条款", "x") == ("同意条款",)


def test_strip_wake_tokens() -> None:
    assert strip_wake_tokens("/同意条款", ("/",)) == "同意条款"
    assert strip_wake_tokens("@管家 同意条款", ("/",)) == "同意条款"
    assert strip_wake_tokens("@管家", ("/",)) == "@管家"  # 无正文的裸 @ 原样返回
    assert strip_wake_tokens("同意条款", ()) == "同意条款"


def test_match_tos_command_exact_only() -> None:
    assert match_tos_command("/同意条款", ("同意条款",), ("/",)) is True
    assert match_tos_command("同意条款了", ("同意条款",), ("/",)) is False


# ---------------- 全局配置冲突检测（DESIGN §16.1-16.3） ----------------


def test_collect_global_config_warnings_all_clear() -> None:
    cfg = {
        "platform_settings": {
            "enable_id_white_list": True,
            "id_whitelist": [],
            "ignore_bot_self_message": False,
            "empty_mention_waiting": False,
        }
    }
    assert collect_global_config_warnings(cfg) == []


def test_collect_global_config_warnings_all_hit() -> None:
    cfg = {
        "platform_settings": {
            "enable_id_white_list": True,
            "id_whitelist": ["aiocqhttp:GroupMessage:123"],
            "ignore_bot_self_message": True,
            "empty_mention_waiting": True,
        }
    }
    warnings = collect_global_config_warnings(cfg)
    assert len(warnings) == 3
    joined = "\n".join(warnings)
    assert "id_whitelist" in joined
    assert "ignore_bot_self_message" in joined
    assert "empty_mention_waiting" in joined


def test_collect_global_config_warnings_tolerates_missing_section() -> None:
    # empty_mention_waiting 框架默认 True（default.py:94），缺省视为开启
    assert len(collect_global_config_warnings({})) == 1


# ---------------- 拦截器入参辅助（DESIGN §6.3 / §4.1） ----------------


def test_is_approver_command_matches_plugin_commands() -> None:
    approvers = ("600", "601")
    commands = ("待审", "审批")
    assert is_approver_command("待审", "600", approvers, commands, ("/",)) is True
    assert is_approver_command("/审批 同意 3", "601", approvers, commands, ("/",)) is True
    assert is_approver_command("@管家 待审", "600", approvers, commands, ("/",)) is True
    assert is_approver_command("审批同意3", "600", approvers, commands, ("/",)) is True


def test_is_approver_command_rejects_non_approver_and_other_text() -> None:
    approvers = ("600",)
    commands = ("待审", "审批")
    assert is_approver_command("待审", "999", approvers, commands, ("/",)) is False
    assert is_approver_command("随便聊聊", "600", approvers, commands, ("/",)) is False
    assert is_approver_command("待审", "", approvers, commands, ("/",)) is False
    assert is_approver_command("我在等待审批", "600", approvers, commands, ("/",)) is False
    # 配置里的审批员 ID 可能是数字类型（schema list 未强制字符串）
    assert is_approver_command("待审", "600", [600], commands, ("/",)) is True


def test_extract_post_type_reads_raw_message() -> None:
    assert extract_post_type({"post_type": "message"}) == "message"
    assert extract_post_type({"post_type": "notice"}) == "notice"
    assert extract_post_type({}) == ""
    assert extract_post_type(None) == ""
    assert extract_post_type("不是 mapping") == ""


def test_extract_post_type_tolerates_broken_raw_message() -> None:
    class _Broken:
        def get(self, key: str, default: object = None) -> object:
            raise RuntimeError("raw_message 损坏")

    assert extract_post_type(_Broken()) == ""  # 取不到 → 按"非 message"放行
