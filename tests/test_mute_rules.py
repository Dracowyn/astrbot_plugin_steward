"""core/mute.py 纯判定层单元测试（DESIGN §17.1/§17.5/§17.8）。"""

from __future__ import annotations

import logging
import re

from core.mute import (
    DEFAULT_GUIDELINES,
    MAX_MUTE_SECONDS,
    MIN_MUTE_SECONDS,
    TOOL_CONSTRAINT,
    Tier,
    build_system_injection,
    check_rate_limit,
    clamp_seconds,
    format_mute_list,
    format_until,
    parse_duration,
    parse_tiers,
    resolve_tier,
)

NOW = 1_700_000_000
HOUR = 3600


class _Row:
    """MuteRow 鸭子替身（format_mute_list 只读这几个属性）。"""

    def __init__(self, user_id: str, tier: str, until_ts: int, reason: str = "") -> None:
        self.user_id = user_id
        self.tier = tier
        self.until_ts = until_ts
        self.reason = reason


# ---------------- 时长解析 ----------------


def test_parse_duration_units() -> None:
    assert parse_duration("30m") == 1800
    assert parse_duration("1h") == 3600
    assert parse_duration("7d") == 7 * 86400
    assert parse_duration("24") == 24 * 3600  # 裸数字按小时
    assert parse_duration(" 2H ") == 7200     # 容忍空白与大写


def test_parse_duration_rejects_garbage() -> None:
    for bad in ("", "   ", "abc", "-1h", "1.5h", "h", "1h2m", "０h"):
        assert parse_duration(bad) is None, bad


def test_clamp_seconds_bounds() -> None:
    assert clamp_seconds(1) == MIN_MUTE_SECONDS
    assert clamp_seconds(MAX_MUTE_SECONDS + 1) == MAX_MUTE_SECONDS
    assert clamp_seconds(HOUR) == HOUR


# ---------------- 档位解析 ----------------


def test_parse_tiers_default_and_sorted() -> None:
    tiers = parse_tiers("1h,24h,168h")
    assert [t.label for t in tiers] == ["1h", "24h", "168h"]
    assert [t.seconds for t in tiers] == [HOUR, 24 * HOUR, 168 * HOUR]


def test_parse_tiers_sorts_ascending_and_dedups() -> None:
    tiers = parse_tiers("24h, 1h ，1h, 7d")  # 含全角逗号与重复项
    assert [t.label for t in tiers] == ["1h", "24h", "7d"]


def test_parse_tiers_clamps_each_entry() -> None:
    tiers = parse_tiers("1m,999d")
    assert tiers[0].seconds == MIN_MUTE_SECONDS
    assert tiers[-1].seconds == MAX_MUTE_SECONDS


def test_parse_tiers_drops_illegal_entries_with_warning(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        tiers = parse_tiers("1h,啥,24h")
    assert [t.label for t in tiers] == ["1h", "24h"]
    assert any("啥" in r.getMessage() for r in caplog.records)


def test_parse_tiers_all_illegal_falls_back_to_default() -> None:
    assert [t.label for t in parse_tiers("啥,呀")] == ["1h", "24h", "168h"]
    assert [t.label for t in parse_tiers("")] == ["1h", "24h", "168h"]
    assert [t.label for t in parse_tiers(None)] == ["1h", "24h", "168h"]  # type: ignore[arg-type]


# ---------------- 档位选择（白名单校验） ----------------


def test_resolve_tier_by_label_and_index() -> None:
    tiers = parse_tiers("1h,24h,168h")
    assert resolve_tier("24h", tiers).seconds == 24 * HOUR
    assert resolve_tier(" 168H ", tiers).seconds == 168 * HOUR
    assert resolve_tier("2", tiers).label == "24h"   # 1 起序号
    assert resolve_tier("1", tiers).label == "1h"


def test_resolve_tier_illegal_falls_back_to_smallest() -> None:
    tiers = parse_tiers("1h,24h,168h")
    for bad in ("", "   ", "0", "4", "-1", "99h", "forever", "永久"):
        assert resolve_tier(bad, tiers).label == "1h", bad


def test_resolve_tier_with_empty_tier_list_uses_default() -> None:
    assert resolve_tier("24h", ()).label == "24h"     # 空档位表回退内置默认档位
    assert resolve_tier("乱来", ()).label == "1h"


def test_tier_is_frozen_dataclass() -> None:
    tier = Tier("1h", HOUR)
    assert (tier.label, tier.seconds) == ("1h", HOUR)


# ---------------- 熔断窗口 ----------------


def test_check_rate_limit_within_limits() -> None:
    assert check_rate_limit(0, 0, 3, 10) is None
    assert check_rate_limit(2, 9, 3, 10) is None  # 边界内侧


def test_check_rate_limit_hourly_boundary() -> None:
    text = check_rate_limit(3, 0, 3, 10)
    assert text is not None and "3" in text


def test_check_rate_limit_daily_boundary() -> None:
    text = check_rate_limit(0, 10, 3, 10)
    assert text is not None and "10" in text


def test_check_rate_limit_zero_means_unlimited() -> None:
    assert check_rate_limit(999, 999, 0, 0) is None
    assert check_rate_limit(999, 0, 0, 10) is None
    assert check_rate_limit(0, 999, 3, 0) is None


# ---------------- 准则注入 ----------------


def test_build_system_injection_uses_default_when_blank() -> None:
    text = build_system_injection("")
    assert DEFAULT_GUIDELINES in text
    assert TOOL_CONSTRAINT in text
    assert build_system_injection("   ") == text


def test_build_system_injection_prefers_custom_guidelines() -> None:
    text = build_system_injection("自定义准则")
    assert "自定义准则" in text
    assert DEFAULT_GUIDELINES not in text
    assert TOOL_CONSTRAINT in text  # 工具约束恒附加，用户不可覆盖掉


# ---------------- 渲染 ----------------


def test_format_until_shape() -> None:
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", format_until(NOW))


def test_format_mute_list_empty() -> None:
    assert format_mute_list([], NOW, 1, 30) == "当前没有生效中的自主屏蔽。"


def test_format_mute_list_renders_rows_and_pagination() -> None:
    rows = [_Row(str(10000 + i), "24h", NOW + HOUR, "连续辱骂") for i in range(5)]
    text = format_mute_list(rows, NOW, 1, 2)
    assert "第 1/3 页" in text
    assert "共 5 条" in text
    assert "10000" in text and "10001" in text
    assert "10002" not in text
    assert "剩余" in text


def test_format_mute_list_clamps_page_and_truncates_reason() -> None:
    rows = [_Row("10001", "1h", NOW + HOUR, "长" * 900)]
    text = format_mute_list(rows, NOW, 99, 30)
    assert "第 1/1 页" in text
    assert "…" in text  # reason 经 truncate_untrusted 截断
