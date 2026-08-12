"""core/risk.py 纯判定层单元测试：阈值边界 / 窗口过期 / fail-open（DESIGN §9.1/§9.2/§15）。"""

from __future__ import annotations

from types import SimpleNamespace

from core.config import StewardConfig
from core.risk import (
    JoinVerdict,
    check_admin_toggle,
    check_join,
    check_quick_kick,
    check_storm,
    should_consume,
)

RISK = StewardConfig({}).risk
ABUSE = StewardConfig({}).abuse


def _risk(**overrides: object):
    return StewardConfig({"risk": dict(overrides)}).risk


def _abuse(**overrides: object):
    return StewardConfig({"abuse": dict(overrides)}).abuse


# ---------------- check_join（§9.2） ----------------


def test_check_join_all_pass_by_default() -> None:
    assert check_join(False, 50, 3, False, False, RISK) == JoinVerdict(passed=True)


def test_blacklist_hit_cannot_be_bypassed_by_admin_inviter() -> None:
    # v2：群黑名单对任何邀请人都不跳过（DESIGN §9.2）
    v = check_join(True, 50, 3, False, True, RISK)
    assert v.passed is False
    assert v.text_key == "risk_leave_blacklist"
    assert v.rule == "blacklist"


def test_admin_inviter_skips_other_four_checks() -> None:
    cfg = _risk(min_group_size=100, max_group_size=10, max_group_capacity=1)
    # 人数/容量全违规 + 互斥命中，但 Bot 管理员邀请 → 其余四项全部跳过
    assert check_join(False, 5, 99, True, True, cfg).passed is True


def test_min_group_size_boundary() -> None:
    cfg = _risk(min_group_size=10)
    assert check_join(False, 10, None, None, False, cfg).passed is True  # 等于下限：通过
    v = check_join(False, 9, None, None, False, cfg)
    assert v.passed is False
    assert v.text_key == "risk_leave_size"
    assert v.rule == "size"


def test_max_group_size_boundary_and_zero_unlimited() -> None:
    cfg = _risk(max_group_size=100)
    assert check_join(False, 100, None, None, False, cfg).passed is True
    assert check_join(False, 101, None, None, False, cfg).passed is False
    assert check_join(False, 99999, None, None, False, RISK).passed is True  # 0=不限


def test_capacity_boundary() -> None:
    cfg = _risk(max_group_capacity=5)
    assert check_join(False, None, 4, None, False, cfg).passed is True
    v = check_join(False, None, 5, None, False, cfg)  # 已加群数达上限（≥ 判定）
    assert v.passed is False
    assert v.text_key == "risk_leave_capacity"
    assert v.rule == "capacity"


def test_mutual_hit() -> None:
    v = check_join(False, None, None, True, False, RISK)
    assert v.passed is False
    assert v.text_key == "risk_leave_mutual"
    assert v.rule == "mutual"


def test_fail_open_none_probes_skip_checks() -> None:
    cfg = _risk(
        min_group_size=10, max_group_size=20, max_group_capacity=1,
        mutual_blacklist=["6666"],
    )
    # get_group_info / get_group_list / 成员拉取全部失败 → 三项探测为 None → 跳过（§9.2 fail-open）
    assert check_join(False, None, None, None, False, cfg).passed is True


def test_check_order_blacklist_first_then_size() -> None:
    cfg = _risk(min_group_size=10)
    assert check_join(True, 5, None, None, False, cfg).rule == "blacklist"  # §9.2 顺序


# ---------------- check_admin_toggle（§9.1 规则 1） ----------------


def test_admin_toggle_threshold_boundary() -> None:
    assert check_admin_toggle(3, ABUSE) is False  # 默认阈值 4：3 次未命中
    assert check_admin_toggle(4, ABUSE) is True


def test_admin_toggle_disabled() -> None:
    assert check_admin_toggle(99, _abuse(admin_toggle_enabled=False)) is False


# ---------------- check_quick_kick（§9.1 规则 2） ----------------


def test_quick_kick_time_boundary() -> None:
    joined = 1000
    limit = ABUSE.quick_kick_minutes * 60  # 默认 10 分钟
    assert check_quick_kick(joined, joined + limit, ABUSE) is True       # 恰好压线：命中
    assert check_quick_kick(joined, joined + limit + 1, ABUSE) is False  # 超一秒：不命中


def test_quick_kick_unknown_join_time_skips() -> None:
    assert check_quick_kick(None, 99999, ABUSE) is False  # §9.1：入群时间未知跳过本规则


def test_quick_kick_disabled() -> None:
    assert check_quick_kick(1000, 1001, _abuse(quick_kick_enabled=False)) is False


# ---------------- check_storm（§9.1 熔断） ----------------


def test_storm_threshold_boundary() -> None:
    now = 10_000
    hits = [now - 10, now - 20, now - 30, now - 40]
    assert check_storm(hits, now, ABUSE) is False        # 4 < 默认阈值 5
    assert check_storm([*hits, now], now, ABUSE) is True


def test_storm_window_expiry() -> None:
    now = 100_000
    window = ABUSE.storm_window_minutes * 60  # 默认 30 分钟
    assert check_storm([now - window - 1] * 5, now, ABUSE) is False  # 全部过期不计
    assert check_storm([now - window] * 5, now, ABUSE) is True       # 恰在窗口边缘计入


# ---------------- should_consume（§4.1 消费口径） ----------------


def _notice(notice_type: str, *, sub_type: str = "", user_id: str = "20000", group_id: str = "g1"):
    return SimpleNamespace(
        notice_type=notice_type, sub_type=sub_type, group_id=group_id,
        user_id=user_id, operator_id="", duration=0,
    )


def test_should_consume_only_self_related_types() -> None:
    assert should_consume(_notice("group_admin", sub_type="set"), "20000") is True
    assert should_consume(_notice("group_admin", sub_type="unset"), "20000") is True
    assert should_consume(_notice("group_ban"), "20000") is True
    assert should_consume(_notice("group_increase"), "20000") is True
    assert should_consume(_notice("group_decrease", sub_type="kick_me"), "20000") is True


def test_should_consume_rejects_others() -> None:
    assert should_consume(_notice("notify"), "20000") is False                            # 戳一戳等不消费
    assert should_consume(_notice("group_increase", user_id="30000"), "20000") is False   # 他人入群
    assert should_consume(_notice("group_decrease", sub_type="leave"), "20000") is False  # 他人退群
    assert should_consume(_notice("group_ban", user_id="0"), "20000") is False            # 全员禁言（user_id=0）
    assert should_consume(_notice("group_admin", sub_type="set", group_id=""), "20000") is False
