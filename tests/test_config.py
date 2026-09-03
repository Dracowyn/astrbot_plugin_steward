"""core/config.py 单元测试：默认值 / 覆盖 / 类型容错 / 夹紧 / save。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from core.config import StewardConfig

ROOT = Path(__file__).resolve().parents[1]


def test_defaults_from_empty_mapping() -> None:
    cfg = StewardConfig({})
    assert cfg.tos.enabled is True
    assert cfg.tos.timeout_hours == 72
    assert cfg.tos.auto_leave_on_timeout is True
    assert cfg.tos.remind_before_hours == 12
    assert cfg.tos.prompt_cooldown_minutes == 10
    assert cfg.tos.enforce_existing is False
    assert cfg.tos.admin_invite_auto_agree is True
    assert cfg.tos.allow_reject_command is True
    assert cfg.tos.agree_command == "同意条款"
    assert cfg.tos.reject_command == "拒绝条款"
    assert cfg.approval.manage_group == ""
    assert cfg.approval.approvers == []
    assert cfg.approval.auto_agree_friend is False
    assert cfg.approval.notify_applicant is False
    assert cfg.approval.notify_auto_decision is True   # 自动处理默认也通知管理员
    assert cfg.approval.friend_min_level == 0          # 0=不启用 QQ 等级门槛
    assert cfg.approval.friend_low_level_action == "queue"
    assert cfg.approval.flag_ttl_hours == 72
    assert cfg.approval.renotify_cooldown_minutes == 30
    assert cfg.approval.auto_block_after_rejects == 0
    assert cfg.risk.min_group_size == 0
    assert cfg.risk.mutual_blacklist == []
    assert cfg.risk.kick_block_user is True
    assert cfg.risk.leave_loop_threshold == 3
    assert cfg.abuse.admin_toggle_threshold == 4
    assert cfg.abuse.admin_toggle_window_minutes == 10
    assert cfg.abuse.quick_kick_minutes == 10
    assert cfg.abuse.storm_window_minutes == 30
    assert cfg.abuse.storm_threshold == 5
    assert cfg.notice.on_admin_set is True
    assert cfg.notice.on_kick is True
    assert cfg.blacklist.on_block_group_leave is True
    assert cfg.blacklist.on_block_user_delete_friend is False
    assert cfg.inspect.default_count == 20
    assert cfg.inspect.batch_size == 50
    assert cfg.inspect.new_group_check is False
    assert cfg.inspect.delay == 30
    assert cfg.output.render_as_image is False
    assert cfg.output.page_size == 30
    assert cfg.retention.audit_log_days == 90
    assert cfg.retention.requests_days == 30
    assert cfg.retention.group_events_days == 7
    assert cfg.autonomy.enabled is False          # 保守发布（DESIGN §17.7）
    assert cfg.autonomy.terminate_enabled is True
    assert cfg.autonomy.leave_proposal_enabled is True
    assert cfg.autonomy.guidelines == ""
    assert cfg.autonomy.tiers == "1h,24h,168h"
    assert cfg.autonomy.hourly_limit == 3
    assert cfg.autonomy.daily_limit == 10
    assert cfg.autonomy.proposal_cooldown_hours == 24
    assert cfg.texts.get("tos_prompt") == ""


def test_autonomy_overrides_and_type_fallback() -> None:
    cfg = StewardConfig(
        {"autonomy": {"enabled": True, "tiers": "30m,2h", "hourly_limit": "5", "daily_limit": "x"}}
    )
    assert cfg.autonomy.enabled is True
    assert cfg.autonomy.tiers == "30m,2h"
    assert cfg.autonomy.hourly_limit == 5     # 数字字符串可解析
    assert cfg.autonomy.daily_limit == 10     # 非法值回退默认


def test_overrides_and_type_coercion() -> None:
    cfg = StewardConfig(
        {
            "tos": {"enabled": False, "timeout_hours": "48"},
            "approval": {"approvers": [10001, "10002"], "manage_group": 123456},
            "texts": {"tos_prompt": "自定义条款文案"},
        }
    )
    assert cfg.tos.enabled is False
    assert cfg.tos.timeout_hours == 48
    assert cfg.approval.approvers == ["10001", "10002"]
    assert cfg.approval.manage_group == "123456"
    assert cfg.texts.get("tos_prompt") == "自定义条款文案"


def test_bad_types_fall_back_to_defaults() -> None:
    cfg = StewardConfig({"tos": {"timeout_hours": "abc"}, "approval": "not-a-mapping"})
    assert cfg.tos.timeout_hours == 72
    assert cfg.approval.approvers == []


def test_remind_before_hours_clamped(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = StewardConfig({"tos": {"timeout_hours": 10, "remind_before_hours": 24}})
    assert cfg.tos.remind_before_hours == 9
    assert any("remind_before_hours" in r.getMessage() for r in caplog.records)


def test_no_clamp_when_never_timeout() -> None:
    cfg = StewardConfig({"tos": {"timeout_hours": 0, "remind_before_hours": 24}})
    assert cfg.tos.remind_before_hours == 24  # 永不超时则不夹紧


def test_save_calls_save_config_when_available() -> None:
    class FakeAstrBotConfig(dict):
        def __init__(self) -> None:
            super().__init__()
            self.saved = 0

        def save_config(self) -> None:
            self.saved += 1

    raw = FakeAstrBotConfig()
    cfg = StewardConfig(raw)
    cfg.save()
    assert raw.saved == 1


def test_save_noop_on_plain_dict() -> None:
    StewardConfig({}).save()  # 不抛异常即通过


def test_reload_picks_up_raw_changes() -> None:
    raw: dict = {"output": {"page_size": 30}}
    cfg = StewardConfig(raw)
    raw["output"]["page_size"] = 50
    assert cfg.output.page_size == 30  # 快照语义
    cfg.reload()
    assert cfg.output.page_size == 50


TEXT_KEYS = {
    "tos_prompt",
    "tos_agreed",
    "tos_rejected_farewell",
    "tos_reminder",
    "tos_timeout_leave",
    "tos_waiting_hint",
    "approval_notice",
    "approval_waiting",
    "approval_auto_result",
    "approval_result",
    "notice_admin_set",
    "notice_admin_set_reply",
    "notice_admin_unset",
    "notice_admin_unset_reply",
    "notice_ban",
    "notice_kick",
    "notice_group_increase",
    "notice_abuse",
    "abuse_leave",
    "risk_leave_blacklist",
    "risk_leave_size",
    "risk_leave_capacity",
    "risk_leave_mutual",
    "autonomy_mute_inform",
    "autonomy_mute_notice",
    "autonomy_leave_proposal_notice",
    "autonomy_mute_proposal_notice",
}


def test_conf_schema_covers_all_groups_and_keys() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    cfg = StewardConfig({})
    expected_groups = {
        "tos", "approval", "risk", "abuse", "notice",
        "blacklist", "inspect", "output", "retention", "autonomy", "texts",
    }
    assert set(schema) == expected_groups
    for group in expected_groups:
        assert schema[group]["type"] == "object", group
        assert "items" in schema[group], group
    for group in sorted(expected_groups - {"texts"}):
        attrs = {k for k in vars(getattr(cfg, group)) if not k.startswith("_")}
        assert set(schema[group]["items"]) == attrs, f"schema.{group} 与 StewardConfig 不一致"
    assert set(schema["texts"]["items"]) == TEXT_KEYS
    for key, item in schema["texts"]["items"].items():
        assert item["type"] == "text", key
        assert item["default"] == "", key  # 留空用内置默认
        assert "description" in item, key


def test_friend_low_level_action_accepts_allowed_values() -> None:
    for value in ("queue", "reject"):
        cfg = StewardConfig({"approval": {"friend_low_level_action": value}})
        assert cfg.approval.friend_low_level_action == value
    spaced = StewardConfig({"approval": {"friend_low_level_action": "  reject "}})
    assert spaced.approval.friend_low_level_action == "reject"


def test_friend_low_level_action_falls_back_on_illegal_value(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        cfg = StewardConfig({"approval": {"friend_low_level_action": "block"}})
    assert cfg.approval.friend_low_level_action == "queue"  # 未知取值回退默认（系统边界验证）
    assert any("friend_low_level_action" in r.getMessage() for r in caplog.records)
