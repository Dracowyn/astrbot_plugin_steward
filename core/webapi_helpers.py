"""WebUI 后端纯函数（DESIGN §12.2）：分页 / 请求体校验 / 行对象序列化 / 短缓存。

本模块不得顶层 import astrbot；core/webapi.py 的 handler 依赖本模块完成参数
解析与校验，自身只做 I/O 与服务调用（薄壳化，DESIGN §4 分层原则）。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_PAGE_SIZE_MAX = 100
CACHE_TTL_SECONDS = 30.0

BLACKLIST_TARGET_TYPES = ("group", "user")
TOS_SET_ACTIONS = ("agree", "exempt", "reset", "leave")
DECIDE_ACTIONS = ("approve", "reject", "block")


@dataclass(frozen=True)
class ParsedPayload:
    """POST 请求体解析结果：成功时 value 非 None 且 error 为 None，反之亦然。"""

    value: Any
    error: str | None

    @property
    def ok(self) -> bool:
        return self.error is None


def clamp_page(raw: int) -> int:
    """页码归一化：非法/小于 1 一律夹紧到 1。"""
    return raw if raw >= 1 else 1


def clamp_page_size(raw: int, default: int, maximum: int = DEFAULT_PAGE_SIZE_MAX) -> int:
    """每页条数归一化：<=0 用 default；超过 maximum 夹紧到 maximum。"""
    size = raw if raw > 0 else default
    return min(size, maximum)


def paginate(items: list[Any], page: int, page_size: int) -> tuple[list[Any], int]:
    """内存分页（用于 store 层无原生分页参数的场景，如 blacklist / self_id 过滤后的 requests）。

    Returns:
        (本页切片, 总条数)。
    """
    total = len(items)
    start = (clamp_page(page) - 1) * page_size
    return items[start : start + page_size], total


def webui_operator(username: str | None) -> str:
    """把 Dashboard 用户名格式化为 audit/decided_by 约定的 operator 字符串。

    ApprovalService.decide / BlacklistService.block_group/block_user/unblock
    不自带前缀逻辑，调用前必须经本函数格式化（DESIGN §5：'webui:<用户名>'）。
    注意 TosService.set_status_webui 相反——内部自行格式化，调用方直接传裸
    用户名，不要再套一层本函数，否则会变成 'webui:webui:xxx'。
    """
    return f"webui:{username}" if username else "webui:unknown"


_NOT_A_DICT_ERROR = "请求体必须为 JSON 对象。"


def _require_dict(body: Any) -> ParsedPayload | None:
    """请求体形状守卫：`await request.json(default={})` 对畸形请求（数组/字符串/None）

    不会报错，只会原样返回该值——所有 parse_* 函数在调用 `.get()` 前必须先过一遍
    本守卫，否则畸形请求体会在这里让 handler 抛未捕获的 AttributeError（500），
    而不是本模块设计的"校验失败 -> 明确错误信息"路径（DESIGN §14 "验证所有用户
    输入""fail fast with clear error messages"）。返回非 None 时调用方直接透传。
    """
    if not isinstance(body, dict):
        return ParsedPayload(None, _NOT_A_DICT_ERROR)
    return None


def parse_batch_payload(body: Any, id_field: str) -> ParsedPayload:
    """校验 {self_id, <id_field>} 形态的批量操作请求体（groups/leave、friends/delete 共用）。

    Args:
        body: 已解析的 JSON 值（预期 dict，畸形请求体经 _require_dict 守卫拦截）。
        id_field: "group_ids" 或 "user_ids"。

    Returns:
        value=(self_id, ids) 或 error 说明。
    """
    if (guard := _require_dict(body)) is not None:
        return guard
    self_id = str(body.get("self_id") or "").strip()
    if not self_id.isdigit():
        return ParsedPayload(None, "self_id 必填且必须为数字。")
    raw_ids = body.get(id_field)
    if not isinstance(raw_ids, list) or not raw_ids:
        return ParsedPayload(None, f"{id_field} 必须为非空数组。")
    ids = [str(x).strip() for x in raw_ids if str(x).strip()]
    if not ids:
        return ParsedPayload(None, f"{id_field} 必须为非空数组。")
    return ParsedPayload((self_id, ids), None)


def parse_tos_set_payload(body: Any) -> ParsedPayload:
    """校验 POST /tos/set 请求体：{group_id, self_id, action}（DESIGN §12.2）。"""
    if (guard := _require_dict(body)) is not None:
        return guard
    group_id = str(body.get("group_id") or "").strip()
    self_id = str(body.get("self_id") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    if not group_id or not self_id:
        return ParsedPayload(None, "group_id 与 self_id 均必填。")
    if action not in TOS_SET_ACTIONS:
        return ParsedPayload(None, f"action 必须是 {'/'.join(TOS_SET_ACTIONS)} 之一。")
    return ParsedPayload((group_id, self_id, action), None)


def parse_decide_payload(body: Any) -> ParsedPayload:
    """校验 POST /requests/decide 请求体：{id, action, reason}（DESIGN §12.2）。"""
    if (guard := _require_dict(body)) is not None:
        return guard
    raw_id = body.get("id")
    try:
        request_id = int(raw_id)
    except (TypeError, ValueError):
        return ParsedPayload(None, "id 必须为整数。")
    action = str(body.get("action") or "").strip().lower()
    if action not in DECIDE_ACTIONS:
        return ParsedPayload(None, f"action 必须是 {'/'.join(DECIDE_ACTIONS)} 之一。")
    reason = str(body.get("reason") or "")
    return ParsedPayload((request_id, action, reason), None)


def parse_blacklist_add_payload(body: Any) -> ParsedPayload:
    """校验 POST /blacklist/add 请求体：{target_type, target_id, reason}。"""
    if (guard := _require_dict(body)) is not None:
        return guard
    target_type = str(body.get("target_type") or "").strip().lower()
    target_id = str(body.get("target_id") or "").strip()
    if target_type not in BLACKLIST_TARGET_TYPES:
        return ParsedPayload(None, "target_type 必须是 group 或 user。")
    if not target_id.isdigit():
        return ParsedPayload(None, "target_id 必填且必须为数字。")
    reason = str(body.get("reason") or "")
    return ParsedPayload((target_type, target_id, reason), None)


def parse_blacklist_remove_payload(body: Any) -> ParsedPayload:
    """校验 POST /blacklist/remove 请求体：{target_type, target_id}。"""
    if (guard := _require_dict(body)) is not None:
        return guard
    target_type = str(body.get("target_type") or "").strip().lower()
    target_id = str(body.get("target_id") or "").strip()
    if target_type not in BLACKLIST_TARGET_TYPES:
        return ParsedPayload(None, "target_type 必须是 group 或 user。")
    if not target_id.isdigit():
        return ParsedPayload(None, "target_id 必填且必须为数字。")
    return ParsedPayload((target_type, target_id), None)


def tos_row_to_dict(row: Any) -> dict[str, Any]:
    """TosRow -> JSON 安全 dict（字段与 DESIGN §5 tos_status 表一一对应）。"""
    return {
        "group_id": row.group_id,
        "self_id": row.self_id,
        "platform_id": row.platform_id,
        "group_name": row.group_name,
        "status": row.status,
        "status_source": row.status_source,
        "agreed_by": row.agreed_by,
        "joined_at": row.joined_at,
        "deadline": row.deadline,
        "updated_at": row.updated_at,
    }


def request_row_to_dict(row: Any) -> dict[str, Any]:
    """RequestRow -> JSON 安全 dict。显式排除 flag 字段——绝不进入任何响应正文

    （延伸 Plan 1 "flag 只存库，不进任何消息或日志正文" 到 WebUI JSON 边界）。
    """
    return {
        "id": row.id,
        "kind": row.kind,
        "user_id": row.user_id,
        "nickname": row.nickname,
        "group_id": row.group_id,
        "group_name": row.group_name,
        "comment": row.comment,
        "status": row.status,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at,
        "reason": row.reason,
        "expires_at": row.expires_at,
        "self_id": row.self_id,
        "platform_id": row.platform_id,
        "created_at": row.created_at,
        "payload": getattr(row, "payload", ""),
    }


def mute_row_to_dict(row: Any) -> dict[str, Any]:
    """MuteRow -> JSON 安全 dict（DESIGN §17.4）。

    reason / trigger_summary 为 LLM 生成的用户可控文本，前端必须用 textContent
    渲染（DESIGN §12.1 XSS 硬性规范）。
    """
    return {
        "id": row.id,
        "user_id": row.user_id,
        "tier": row.tier,
        "until_ts": row.until_ts,
        "reason": row.reason,
        "trigger_summary": row.trigger_summary,
        "status": row.status,
        "informed": row.informed,
        "created_at": row.created_at,
        "created_by": row.created_by,
        "revoked_by": row.revoked_by,
        "revoked_at": row.revoked_at,
    }


def parse_mute_revoke_payload(body: Any) -> ParsedPayload:
    """校验 POST /mutes/revoke 请求体：{user_id}。"""
    if (guard := _require_dict(body)) is not None:
        return guard
    user_id = str(body.get("user_id") or "").strip()
    if not user_id.isdigit():
        return ParsedPayload(None, "user_id 必填且必须为数字。")
    return ParsedPayload(user_id, None)


def black_row_to_dict(row: Any) -> dict[str, Any]:
    """BlackRow -> JSON 安全 dict。"""
    return {
        "id": row.id,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "reason": row.reason,
        "operator": row.operator,
        "source": row.source,
        "created_at": row.created_at,
    }


def audit_row_to_dict(row: Any) -> dict[str, Any]:
    """AuditRow -> JSON 安全 dict。"""
    return {
        "id": row.id,
        "action": row.action,
        "target": row.target,
        "detail": row.detail,
        "operator": row.operator,
        "source": row.source,
        "created_at": row.created_at,
    }


def build_summary(
    accounts: list[tuple[str, str]],
    tos_rows: list[Any],
    pending_requests: int,
    blacklist_count: int,
) -> dict[str, Any]:
    """组装 GET /summary 响应体：账号清单 + 条款状态计数 + 待审/黑名单计数。"""
    tos_counts: dict[str, int] = {}
    for row in tos_rows:
        tos_counts[row.status] = tos_counts.get(row.status, 0) + 1
    return {
        "accounts": [{"self_id": sid, "platform_id": pid} for sid, pid in accounts],
        "tos_counts": tos_counts,
        "pending_requests": pending_requests,
        "blacklist_count": blacklist_count,
    }


@dataclass
class _CacheEntry:
    data: Any
    fetched_at: float


class ShortCache:
    """GET /groups /friends 的 30s 短缓存（DESIGN §12.2）。

    命中时返回 (data, stale)：stale=True 表示已超过 TTL，调用方按情况决定
    是否仍展示（配合超时保护：实时拉取失败时可退回展示 stale 数据）。
    """

    def __init__(
        self,
        ttl_seconds: float = CACHE_TTL_SECONDS,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._store: dict[str, _CacheEntry] = {}

    def get(self, key: str) -> tuple[Any, bool] | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        age = self._clock() - entry.fetched_at
        return entry.data, age > self._ttl

    def set(self, key: str, data: Any) -> None:
        self._store[key] = _CacheEntry(data, self._clock())
