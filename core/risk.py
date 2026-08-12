"""入群风控 + 滥用行为检测 + 群事件通知（DESIGN §9）。

分层（DESIGN §4）：
- 模块级纯判定函数（check_* / should_consume）：输入状态 -> 输出结论，零 I/O 可单测。
- RiskService（执行层，见下）：采集落库与平台副作用，依赖全部注入。

约定：
- 采集与判定无条件执行；notice.* 开关只控通知（DESIGN §9）。
- 风控探测失败 -> 对应检查跳过（fail-open，DESIGN §9.2/§14）。
- 不顶层 import astrbot。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

SECONDS_PER_MINUTE = 60
SECONDS_PER_DAY = 86400
LEAVE_LOOP_WINDOW_SECONDS = SECONDS_PER_DAY  # §9.2：近 24h 风控退群循环窗口
RISK_LEAVE_EVENT = "risk_leave"              # group_events.event_type 扩展值（退群循环计数）
MUTUAL_CHECK_MAX_MEMBERS = 2000              # §9.2：群人数超过则跳过全员拉取
CONSUMED_NOTICE_TYPES = frozenset(
    {"group_admin", "group_ban", "group_decrease", "group_increase"}
)


@dataclass(frozen=True)
class JoinVerdict:
    """§9.2 被拉群检查结论。命中时 text_key 为退群文案模板 key，rule 为审计用规则名。"""

    passed: bool
    text_key: str | None = None
    rule: str = ""


def check_join(
    is_black_group: bool,
    member_count: int | None,
    bot_group_count: int | None,
    mutual_hit: bool | None,
    inviter_is_bot_admin: bool,
    cfg: Any,
) -> JoinVerdict:
    """被拉群检查（DESIGN §9.2 顺序）。

    - 群黑名单命中不可旁路（对任何邀请人，v2）。
    - 其余四项在邀请人为 Bot 全局管理员时跳过。
    - member_count / bot_group_count / mutual_hit 为 None 表示探测失败，
      对应检查跳过（风控 fail-open）。
    - cfg 为 StewardConfig.risk 分组（鸭子类型）。
    """
    if is_black_group:
        return JoinVerdict(passed=False, text_key="risk_leave_blacklist", rule="blacklist")
    if inviter_is_bot_admin:
        return JoinVerdict(passed=True)
    if member_count is not None:
        if cfg.min_group_size > 0 and member_count < cfg.min_group_size:
            return JoinVerdict(passed=False, text_key="risk_leave_size", rule="size")
        if cfg.max_group_size > 0 and member_count > cfg.max_group_size:
            return JoinVerdict(passed=False, text_key="risk_leave_size", rule="size")
    if (
        bot_group_count is not None
        and cfg.max_group_capacity > 0
        and bot_group_count >= cfg.max_group_capacity
    ):
        return JoinVerdict(passed=False, text_key="risk_leave_capacity", rule="capacity")
    if mutual_hit:
        return JoinVerdict(passed=False, text_key="risk_leave_mutual", rule="mutual")
    return JoinVerdict(passed=True)


def check_admin_toggle(count: int, cfg: Any) -> bool:
    """反复设/撤管理员滥用判定（§9.1 规则 1）。

    count 为滑动窗口内 admin_set + admin_unset 合计次数（含本次事件）。
    cfg 为 StewardConfig.abuse 分组。
    """
    return bool(cfg.admin_toggle_enabled) and count >= cfg.admin_toggle_threshold


def check_quick_kick(joined_at: int | None, kicked_at: int, cfg: Any) -> bool:
    """拉群秒踢判定（§9.1 规则 2）。joined_at 未知（None）-> 跳过本规则。"""
    if not cfg.quick_kick_enabled or joined_at is None:
        return False
    return kicked_at - joined_at <= cfg.quick_kick_minutes * SECONDS_PER_MINUTE


def check_storm(hit_times: Sequence[int], now: int, cfg: Any) -> bool:
    """跨群协同攻击熔断判定（§9.1）：窗口内滥用拉黑次数 >= storm_threshold。"""
    since = now - cfg.storm_window_minutes * SECONDS_PER_MINUTE
    return sum(1 for t in hit_times if t >= since) >= cfg.storm_threshold


def should_consume(ev: Any, self_id: str) -> bool:
    """本插件是否消费该 notice（§4.1：仅 §9 所列且与 Bot 自身相关的事件才 stop_event）。

    ev 鸭子类型 = Plan 2 core/events.py 的 NoticeEvent。
    group_decrease 仅消费 sub_type=kick_me（他人退群/被踢不归本插件）；
    其余类型要求 user_id == self_id（全员禁言 user_id=0 不消费）。
    """
    if ev.notice_type not in CONSUMED_NOTICE_TYPES or not ev.group_id:
        return False
    if ev.notice_type == "group_decrease":
        return ev.sub_type == "kick_me"
    return str(ev.user_id) == str(self_id)
