"""core/webapi_helpers.py 单元测试：分页 / 请求体校验 / 序列化 / 短缓存（DESIGN §12.2）。"""

from __future__ import annotations

from types import SimpleNamespace

from core.webapi_helpers import (
    ShortCache,
    audit_row_to_dict,
    black_row_to_dict,
    build_summary,
    clamp_page,
    clamp_page_size,
    mute_row_to_dict,
    paginate,
    parse_batch_payload,
    parse_blacklist_add_payload,
    parse_blacklist_remove_payload,
    parse_decide_payload,
    parse_mute_revoke_payload,
    parse_tos_set_payload,
    request_row_to_dict,
    tos_row_to_dict,
    webui_operator,
)


# ---------------- 分页 ----------------


def test_clamp_page_valid() -> None:
    assert clamp_page(1) == 1
    assert clamp_page(5) == 5


def test_clamp_page_invalid_or_below_one() -> None:
    assert clamp_page(0) == 1
    assert clamp_page(-3) == 1


def test_clamp_page_size_uses_default_when_non_positive() -> None:
    assert clamp_page_size(0, default=30) == 30
    assert clamp_page_size(-1, default=30) == 30


def test_clamp_page_size_caps_at_maximum() -> None:
    assert clamp_page_size(999, default=30, maximum=100) == 100


def test_clamp_page_size_within_bounds() -> None:
    assert clamp_page_size(20, default=30) == 20


def test_paginate_returns_slice_and_total() -> None:
    items = list(range(25))
    page_items, total = paginate(items, page=2, page_size=10)
    assert page_items == list(range(10, 20))
    assert total == 25


def test_paginate_out_of_range_page_returns_empty() -> None:
    items = list(range(5))
    page_items, total = paginate(items, page=9, page_size=10)
    assert page_items == []
    assert total == 5


def test_paginate_clamps_page_below_one() -> None:
    items = list(range(5))
    page_items, _ = paginate(items, page=0, page_size=10)
    assert page_items == items


# ---------------- webui_operator ----------------


def test_webui_operator_with_username() -> None:
    assert webui_operator("alice") == "webui:alice"


def test_webui_operator_empty_or_none() -> None:
    assert webui_operator("") == "webui:unknown"
    assert webui_operator(None) == "webui:unknown"


# ---------------- POST 请求体校验 ----------------


def test_parse_batch_payload_valid() -> None:
    result = parse_batch_payload({"self_id": "10000", "group_ids": ["1", "2", "2"]}, "group_ids")
    assert result.ok
    assert result.value == ("10000", ["1", "2", "2"])


def test_parse_batch_payload_missing_self_id() -> None:
    result = parse_batch_payload({"group_ids": ["1"]}, "group_ids")
    assert not result.ok
    assert "self_id" in result.error


def test_parse_batch_payload_non_digit_self_id() -> None:
    result = parse_batch_payload({"self_id": "abc", "group_ids": ["1"]}, "group_ids")
    assert not result.ok


def test_parse_batch_payload_empty_ids() -> None:
    result = parse_batch_payload({"self_id": "10000", "group_ids": []}, "group_ids")
    assert not result.ok
    assert "group_ids" in result.error


def test_parse_batch_payload_non_list_ids() -> None:
    result = parse_batch_payload({"self_id": "10000", "user_ids": "10001"}, "user_ids")
    assert not result.ok


def test_parse_tos_set_payload_valid() -> None:
    result = parse_tos_set_payload({"group_id": "1001", "self_id": "10000", "action": "AGREE"})
    assert result.ok
    assert result.value == ("1001", "10000", "agree")


def test_parse_tos_set_payload_invalid_action() -> None:
    result = parse_tos_set_payload({"group_id": "1001", "self_id": "10000", "action": "delete"})
    assert not result.ok


def test_parse_tos_set_payload_missing_fields() -> None:
    result = parse_tos_set_payload({"action": "agree"})
    assert not result.ok


def test_parse_decide_payload_valid() -> None:
    result = parse_decide_payload({"id": "12", "action": "approve", "reason": "ok"})
    assert result.ok
    assert result.value == (12, "approve", "ok")


def test_parse_decide_payload_invalid_id() -> None:
    result = parse_decide_payload({"id": "abc", "action": "approve"})
    assert not result.ok


def test_parse_decide_payload_invalid_action() -> None:
    result = parse_decide_payload({"id": 1, "action": "delete"})
    assert not result.ok


def test_parse_blacklist_add_payload_valid() -> None:
    result = parse_blacklist_add_payload({"target_type": "group", "target_id": "1001", "reason": "spam"})
    assert result.ok
    assert result.value == ("group", "1001", "spam")


def test_parse_blacklist_add_payload_invalid_type() -> None:
    result = parse_blacklist_add_payload({"target_type": "bot", "target_id": "1001"})
    assert not result.ok


def test_parse_blacklist_add_payload_invalid_target_id() -> None:
    result = parse_blacklist_add_payload({"target_type": "user", "target_id": "abc"})
    assert not result.ok


def test_parse_blacklist_remove_payload_valid() -> None:
    result = parse_blacklist_remove_payload({"target_type": "user", "target_id": "10001"})
    assert result.ok
    assert result.value == ("user", "10001")


def test_parse_blacklist_remove_payload_invalid() -> None:
    result = parse_blacklist_remove_payload({"target_type": "user", "target_id": ""})
    assert not result.ok


# ---------------- parse_mute_revoke_payload ----------------


def test_parse_mute_revoke_payload_valid_strips_whitespace() -> None:
    result = parse_mute_revoke_payload({"user_id": " 10001 "})
    assert result.ok
    assert result.value == "10001"


def test_parse_mute_revoke_payload_missing_user_id() -> None:
    result = parse_mute_revoke_payload({})
    assert not result.ok
    assert "user_id" in result.error


def test_parse_mute_revoke_payload_non_digit_user_id() -> None:
    result = parse_mute_revoke_payload({"user_id": "abc"})
    assert not result.ok
    assert "user_id" in result.error


def test_parse_mute_revoke_payload_rejects_non_dict_body() -> None:
    result = parse_mute_revoke_payload(["not", "a", "dict"])
    assert not result.ok
    assert "JSON 对象" in result.error


# ---------------- 畸形请求体（非 dict）守卫：request.json(default={}) 对数组/字符串/None 不报错 ----------------


def test_parse_batch_payload_rejects_non_dict_body() -> None:
    result = parse_batch_payload(["not", "a", "dict"], "group_ids")
    assert not result.ok
    assert "JSON 对象" in result.error


def test_parse_tos_set_payload_rejects_non_dict_body() -> None:
    result = parse_tos_set_payload("agree")
    assert not result.ok
    assert "JSON 对象" in result.error


def test_parse_decide_payload_rejects_non_dict_body() -> None:
    result = parse_decide_payload(None)
    assert not result.ok
    assert "JSON 对象" in result.error


def test_parse_blacklist_add_payload_rejects_non_dict_body() -> None:
    result = parse_blacklist_add_payload(42)
    assert not result.ok
    assert "JSON 对象" in result.error


def test_parse_blacklist_remove_payload_rejects_non_dict_body() -> None:
    result = parse_blacklist_remove_payload([{"target_type": "group"}])
    assert not result.ok
    assert "JSON 对象" in result.error


# ---------------- 行对象序列化 ----------------


def test_tos_row_to_dict() -> None:
    row = SimpleNamespace(
        group_id="1001", self_id="10000", platform_id="aiocqhttp", group_name="甲群",
        status="agreed", status_source="event", agreed_by="10001", tos_version="h",
        joined_at=100, deadline=200, last_prompt_at=None, reminded=0, updated_at=300,
    )
    d = tos_row_to_dict(row)
    assert d["group_id"] == "1001" and d["status"] == "agreed" and d["group_name"] == "甲群"


def test_request_row_to_dict_excludes_flag() -> None:
    row = SimpleNamespace(
        id=1, kind="friend", flag="secret-flag-value", user_id="10001", nickname="老王",
        group_id=None, group_name="", comment="你好", status="pending", decided_by=None,
        decided_at=None, reason="", expires_at=999, self_id="10000", platform_id="aiocqhttp",
        created_at=100, payload="",
    )
    d = request_row_to_dict(row)
    assert "flag" not in d
    assert "secret-flag-value" not in str(d)
    assert d["id"] == 1 and d["nickname"] == "老王"


def test_request_row_to_dict_includes_payload_excludes_flag() -> None:
    row = SimpleNamespace(
        id=2, kind="mute_user", flag="secret-flag-value", user_id="10001", nickname="老王",
        group_id=None, group_name="", comment="", status="pending", decided_by=None,
        decided_at=None, reason="", expires_at=999, self_id="10000", platform_id="aiocqhttp",
        created_at=100, payload='{"tier": "1h"}',
    )
    d = request_row_to_dict(row)
    assert "flag" not in d
    assert d["payload"] == '{"tier": "1h"}'


def test_black_row_to_dict() -> None:
    row = SimpleNamespace(
        id=1, target_type="group", target_id="1001", reason="spam", operator="10000",
        source="manual", created_at=100,
    )
    d = black_row_to_dict(row)
    assert d == {
        "id": 1, "target_type": "group", "target_id": "1001", "reason": "spam",
        "operator": "10000", "source": "manual", "created_at": 100,
    }


def test_mute_row_to_dict_has_expected_fields_only() -> None:
    row = SimpleNamespace(
        id=1, user_id="10001", tier="1h", until_ts=999, reason="连续辱骂",
        trigger_summary="辱骂内容摘要", status="active", informed=1,
        created_at=100, created_by="auto", revoked_by=None, revoked_at=None,
    )
    d = mute_row_to_dict(row)
    assert d == {
        "id": 1, "user_id": "10001", "tier": "1h", "until_ts": 999,
        "reason": "连续辱骂", "trigger_summary": "辱骂内容摘要", "status": "active",
        "informed": 1, "created_at": 100, "created_by": "auto",
        "revoked_by": None, "revoked_at": None,
    }


def test_audit_row_to_dict() -> None:
    row = SimpleNamespace(
        id=1, action="block_group", target="1001", detail="{}", operator="10000",
        source="webui", created_at=100,
    )
    d = audit_row_to_dict(row)
    assert d["action"] == "block_group" and d["source"] == "webui"


# ---------------- build_summary ----------------


def test_build_summary_counts_by_status() -> None:
    tos_rows = [
        SimpleNamespace(status="pending"),
        SimpleNamespace(status="pending"),
        SimpleNamespace(status="agreed"),
    ]
    summary = build_summary([("10000", "aiocqhttp")], tos_rows, pending_requests=3, blacklist_count=2)
    assert summary["accounts"] == [{"self_id": "10000", "platform_id": "aiocqhttp"}]
    assert summary["tos_counts"] == {"pending": 2, "agreed": 1}
    assert summary["pending_requests"] == 3
    assert summary["blacklist_count"] == 2


def test_build_summary_empty() -> None:
    summary = build_summary([], [], pending_requests=0, blacklist_count=0)
    assert summary["accounts"] == []
    assert summary["tos_counts"] == {}


# ---------------- ShortCache ----------------


def test_short_cache_miss_returns_none() -> None:
    cache = ShortCache()
    assert cache.get("groups:10000") is None


def test_short_cache_hit_fresh_not_stale() -> None:
    clock = iter([100.0, 110.0]).__next__
    cache = ShortCache(ttl_seconds=30.0, clock=clock)
    cache.set("groups:10000", ["g1"])
    data, stale = cache.get("groups:10000")
    assert data == ["g1"]
    assert stale is False


def test_short_cache_hit_expired_is_stale() -> None:
    clock = iter([100.0, 140.0]).__next__
    cache = ShortCache(ttl_seconds=30.0, clock=clock)
    cache.set("groups:10000", ["g1"])
    data, stale = cache.get("groups:10000")
    assert data == ["g1"]
    assert stale is True


def test_short_cache_set_overwrites() -> None:
    clock = iter([100.0, 100.0, 100.0]).__next__
    cache = ShortCache(clock=clock)
    cache.set("k", "a")
    cache.set("k", "b")
    data, _ = cache.get("k")
    assert data == "b"
