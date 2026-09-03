"""强类型配置封装：把 dict-like 配置映射为带类型默认值的属性访问（DESIGN §13）。

- 鸭子类型：构造函数接受任意 Mapping（测试用普通 dict，运行时传 AstrBotConfig）。
- schema 缺项 / 类型不符 → 回退默认值（外部数据不可信，系统边界验证）。
- 不 import astrbot；save() 经 getattr 探测底层 save_config。
- 快照语义：属性在构造 / reload() 时从 raw 读取；运行期修改 raw 后需
  reload() + save()（后续计划的"加/减审批员"走此路径）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)


def _section(raw: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = raw.get(key)
    return value if isinstance(value, Mapping) else {}


def _get_bool(raw: Mapping[str, Any], key: str, default: bool) -> bool:
    value = raw.get(key, default)
    if isinstance(value, bool):
        return value
    return default


def _get_int(raw: Mapping[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            logger.warning("配置 %s=%r 不是合法整数，回退默认值 %s", key, value, default)
            return default
    return default


def _get_str(raw: Mapping[str, Any], key: str, default: str) -> str:
    value = raw.get(key, default)
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


def _get_choice(
    raw: Mapping[str, Any], key: str, allowed: frozenset[str], default: str
) -> str:
    """枚举型字符串配置：不在允许集合内回退默认值并 warning（系统边界验证）。"""
    value = _get_str(raw, key, default).strip()
    if value in allowed:
        return value
    logger.warning(
        "配置 %s=%r 不在允许取值 %s 内，回退默认值 %r",
        key, value, sorted(allowed), default,
    )
    return default


def _get_str_list(raw: Mapping[str, Any], key: str) -> list[str]:
    value = raw.get(key)
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if isinstance(v, (str, int)) and not isinstance(v, bool)]


class TosConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.enabled: bool = _get_bool(raw, "enabled", True)
        self.timeout_hours: int = _get_int(raw, "timeout_hours", 72)
        self.auto_leave_on_timeout: bool = _get_bool(raw, "auto_leave_on_timeout", True)
        self.remind_before_hours: int = _get_int(raw, "remind_before_hours", 12)
        self.prompt_cooldown_minutes: int = _get_int(raw, "prompt_cooldown_minutes", 10)
        self.enforce_existing: bool = _get_bool(raw, "enforce_existing", False)
        self.admin_invite_auto_agree: bool = _get_bool(raw, "admin_invite_auto_agree", True)
        self.allow_reject_command: bool = _get_bool(raw, "allow_reject_command", True)
        self.agree_command: str = _get_str(raw, "agree_command", "同意条款")
        self.reject_command: str = _get_str(raw, "reject_command", "拒绝条款")
        if self.timeout_hours > 0 and self.remind_before_hours >= self.timeout_hours:
            clamped = max(self.timeout_hours - 1, 0)
            logger.warning(
                "tos.remind_before_hours(%s) 须小于 timeout_hours(%s)，已夹紧为 %s",
                self.remind_before_hours,
                self.timeout_hours,
                clamped,
            )
            self.remind_before_hours = clamped


LOW_LEVEL_ACTIONS: frozenset[str] = frozenset({"reject", "queue"})
"""QQ 等级不达标时的处置方式：直接拒绝 / 转人工审核（DESIGN §7.1 第 4 级）。"""


class ApprovalConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.manage_group: str = _get_str(raw, "manage_group", "")
        self.approvers: list[str] = _get_str_list(raw, "approvers")
        self.auto_agree_friend: bool = _get_bool(raw, "auto_agree_friend", False)
        self.auto_reject_friend: bool = _get_bool(raw, "auto_reject_friend", False)
        self.auto_agree_group: bool = _get_bool(raw, "auto_agree_group", False)
        self.auto_reject_group: bool = _get_bool(raw, "auto_reject_group", False)
        self.notify_applicant: bool = _get_bool(raw, "notify_applicant", False)
        self.notify_auto_decision: bool = _get_bool(raw, "notify_auto_decision", True)
        self.friend_min_level: int = _get_int(raw, "friend_min_level", 0)
        self.friend_low_level_action: str = _get_choice(
            raw, "friend_low_level_action", LOW_LEVEL_ACTIONS, "queue"
        )
        self.flag_ttl_hours: int = _get_int(raw, "flag_ttl_hours", 72)
        self.renotify_cooldown_minutes: int = _get_int(raw, "renotify_cooldown_minutes", 30)
        self.auto_block_after_rejects: int = _get_int(raw, "auto_block_after_rejects", 0)


class RiskConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.min_group_size: int = _get_int(raw, "min_group_size", 0)
        self.max_group_size: int = _get_int(raw, "max_group_size", 0)
        self.max_group_capacity: int = _get_int(raw, "max_group_capacity", 0)
        self.max_ban_days: int = _get_int(raw, "max_ban_days", 0)
        self.mutual_blacklist: list[str] = _get_str_list(raw, "mutual_blacklist")
        self.kick_block_user: bool = _get_bool(raw, "kick_block_user", True)
        self.kick_block_group: bool = _get_bool(raw, "kick_block_group", True)
        self.leave_loop_threshold: int = _get_int(raw, "leave_loop_threshold", 3)


class AbuseConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.admin_toggle_enabled: bool = _get_bool(raw, "admin_toggle_enabled", True)
        self.admin_toggle_threshold: int = _get_int(raw, "admin_toggle_threshold", 4)
        self.admin_toggle_window_minutes: int = _get_int(raw, "admin_toggle_window_minutes", 10)
        self.quick_kick_enabled: bool = _get_bool(raw, "quick_kick_enabled", True)
        self.quick_kick_minutes: int = _get_int(raw, "quick_kick_minutes", 10)
        self.storm_window_minutes: int = _get_int(raw, "storm_window_minutes", 30)
        self.storm_threshold: int = _get_int(raw, "storm_threshold", 5)


class NoticeConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.on_admin_set: bool = _get_bool(raw, "on_admin_set", True)
        self.on_admin_unset: bool = _get_bool(raw, "on_admin_unset", True)
        self.on_ban: bool = _get_bool(raw, "on_ban", True)
        self.on_kick: bool = _get_bool(raw, "on_kick", True)
        self.on_group_increase: bool = _get_bool(raw, "on_group_increase", True)


class BlacklistConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.on_block_group_leave: bool = _get_bool(raw, "on_block_group_leave", True)
        self.on_block_user_delete_friend: bool = _get_bool(
            raw, "on_block_user_delete_friend", False
        )


class InspectConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.enabled: bool = _get_bool(raw, "enabled", True)
        self.default_count: int = _get_int(raw, "default_count", 20)
        self.batch_size: int = _get_int(raw, "batch_size", 50)
        self.new_group_check: bool = _get_bool(raw, "new_group_check", False)
        self.delay: int = _get_int(raw, "delay", 30)


class OutputConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.render_as_image: bool = _get_bool(raw, "render_as_image", False)
        self.page_size: int = _get_int(raw, "page_size", 30)


class RetentionConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.audit_log_days: int = _get_int(raw, "audit_log_days", 90)
        self.requests_days: int = _get_int(raw, "requests_days", 30)
        self.group_events_days: int = _get_int(raw, "group_events_days", 7)


class AutonomyConfig:
    """自主决策域（DESIGN §17.7）。默认 enabled=False——保守发布，需显式开启。"""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.enabled: bool = _get_bool(raw, "enabled", False)
        self.terminate_enabled: bool = _get_bool(raw, "terminate_enabled", True)
        self.leave_proposal_enabled: bool = _get_bool(raw, "leave_proposal_enabled", True)
        self.guidelines: str = _get_str(raw, "guidelines", "")
        self.tiers: str = _get_str(raw, "tiers", "1h,24h,168h")
        self.hourly_limit: int = _get_int(raw, "hourly_limit", 3)
        self.daily_limit: int = _get_int(raw, "daily_limit", 10)
        self.proposal_cooldown_hours: int = _get_int(raw, "proposal_cooldown_hours", 24)


class TextsConfig:
    """文案覆盖组：只存用户配置，内置默认在 core/texts.py。"""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        self._raw: dict[str, Any] = dict(raw)

    def get(self, key: str) -> str:
        value = self._raw.get(key, "")
        return value if isinstance(value, str) else ""


class StewardConfig:
    """插件配置唯一入口：cfg.<组>.<字段> 强类型属性访问。"""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        self._raw = raw
        self.reload()

    def reload(self) -> None:
        raw = self._raw
        self.tos = TosConfig(_section(raw, "tos"))
        self.approval = ApprovalConfig(_section(raw, "approval"))
        self.risk = RiskConfig(_section(raw, "risk"))
        self.abuse = AbuseConfig(_section(raw, "abuse"))
        self.notice = NoticeConfig(_section(raw, "notice"))
        self.blacklist = BlacklistConfig(_section(raw, "blacklist"))
        self.inspect = InspectConfig(_section(raw, "inspect"))
        self.output = OutputConfig(_section(raw, "output"))
        self.retention = RetentionConfig(_section(raw, "retention"))
        self.autonomy = AutonomyConfig(_section(raw, "autonomy"))
        self.texts = TextsConfig(_section(raw, "texts"))

    def save(self) -> None:
        """底层对象有 save_config（AstrBotConfig）才调用；普通 dict no-op。"""
        save_config = getattr(self._raw, "save_config", None)
        if callable(save_config):
            save_config()
