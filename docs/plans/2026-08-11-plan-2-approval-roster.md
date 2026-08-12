# astrbot_plugin_steward Plan 2: 审批与关系管理 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 Plan 1 基础设施（store / config / texts / accounts / notify）之上交付审批域与关系管理域：原始事件解析（events）、二次确认助手（confirm）、审批服务（approval：五级自动决策 + 待审队列 + 人工裁决）、群/好友管理（roster）、黑名单统一服务（blacklist），并在 main.py 完成分流器与全部管理指令的装配。

**Architecture:** `core/events.py` 纯解析模型层（dict → frozen dataclass）；`approval/roster/blacklist` 为域服务，纯决策函数（`auto_decide`）与副作用执行分离；所有平台调用经 `client_getter: Callable[[str], CQHttp | None]` 依赖注入（测试注入 fake）；黑名单/审批裁决收敛到唯一服务函数（指令/LLM/WebUI/自动共用）；main.py 只做装饰器注册、依赖装配与参数转发。审批执行走 CAS 认领（DESIGN §4.3），flag 只存库不进消息。

**Tech Stack:** Python 3.10+, aiosqlite, pytest + pytest-asyncio（Plan 1 已就绪，本计划无新增运行依赖）

## Global Constraints

（摘自 docs/DESIGN.md 与 Plan 1 Handoff Notes，实现全程有效）

- 仅支持 aiocqhttp（OneBot v11），不做多平台抽象（DESIGN §2）。
- `core/` 下所有模块**不得顶层 import astrbot**。例外边界：涉及框架对象（AstrMessageEvent / session_waiter）的仅 `main.py` 与 `core/confirm.py` 可 import；且 confirm.py 的 astrbot import 一律放**函数体内延迟导入**，保证模块本身在无 astrbot 环境下可导入、纯逻辑可单测。
- **导入纪律（运行时正确性）**：AstrBot 以 `data.plugins.astrbot_plugin_steward.main` 包路径导入插件（astrbot/core/star/star_manager.py:1114–1115），顶层 `core` 包在运行时不存在。因此 main.py 对 core 的导入一律 `from .core.x import ...`；core 内部模块互相引用一律相对导入 `from .x import ...`。tests 侧仍以顶层 `core` 导入（pyproject `pythonpath=["."]`），两种上下文对相对导入均兼容。Task 6 顺带把 Plan 1 `core/accounts.py` 中唯一一处 `from core.store import Store` 修正为 `from .store import Store`（签名不变，属勘误）。
- 服务类对平台的**全部**调用经 `client_getter` 注入（`client_getter(self_id) -> CQHttp | None`，None=账号不可用），统一使用 `await client.call_action(name, ..., self_id=int(self_id))`，绝不静默换账号（DESIGN §4.2）；测试注入 fake client。
- 用户可控文本（nickname / group_name / comment / reason）入库、入模板前必须 `texts.truncate_untrusted`（NICKNAME_LIMIT=200 / GROUP_NAME_LIMIT=200 / COMMENT_LIMIT=500，Plan 1 Handoff Notes）。
- `requests.flag` 只存库，不进任何消息、通知或日志正文（DESIGN §5）。
- 所有写操作（含自动决策、批量退群/删好友、拉黑/解除拉黑、审批裁决、审批员变更）落 `audit_log`（DESIGN §5）。roster 服务无 store 依赖（构造签名系本计划契约），其审计由入口层（main 指令 handler，本计划内；LLM/WebUI 入口在 Plan 5）调用 `store.add_audit` 完成。
- 跨 await 的状态迁移一律 CAS：审批认领 `cas_claim_request`（rowcount 判定），失败返回"已被他人处理"（DESIGN §4.3）。
- `approval_result` 类回执必须 `notifier.send_admin(..., escalate_to_admins=False)`——仅投递审批群/审批员，不兜底到 Bot 全局管理员（Plan 1 Handoff Notes / DESIGN §7.2）；待审通知（approval_notice）保持默认 `escalate_to_admins=True`。
- `initialize()` 必须调用 `texts.validate_templates(cfg)` 并对返回的每个 key 记 `logger.warning`（Plan 1 Handoff Notes / DESIGN §13）。
- **priority 必须写在最内层（最贴近函数）的 filter 装饰器上**（框架对后续装饰器 kwargs 静默丢弃，FRAMEWORK-NOTES §2）；`initialize()` 从 `star_handlers_registry` 读回分流器实际 priority 自检，不符记 `logger.error`（DESIGN §4.1）。
- 分流器/批量操作为高频或多目标路径：整体 try/except 兜底、逐项容错汇总（DESIGN §14）。
- 同一会话同一时刻只允许一个待确认操作（DESIGN §11：pending 集合互斥，键 `(sender_id, session_id)`）。
- 代码规范：类型注解、frozen dataclass 优先、早返回、不可变优先；文件 <800 行、函数 <50 行（store.py 已约 720 行，本计划仅追加一个小方法，禁止继续增肥）。
- 测试：`python -m pytest tests/ -v`（工作目录=插件根目录）；Plan 1 完成态基线 **66 passed**；本计划完成态 **131 passed**。decision 层覆盖率目标 ≥80%（DESIGN §15）。
- 本计划范围红线：ToS 拦截器归 Plan 3；notice 风控/事件通知处理归 Plan 4（本计划只留 `_notice_handler` 注入点）；LLM 工具与 WebUI 归 Plan 5。

## Task Overview

| Task | 名称 | 交付物 |
|---|---|---|
| 1 | core/events.py | request/notice 原始事件解析（frozen dataclass 联合 + parse_raw 纯函数） |
| 2 | core/confirm.py | session_waiter 二次确认助手（确认词解析 + 同会话互斥） |
| 3 | core/roster.py | 群/好友列表、批量退群/删好友（BatchResult 逐项容错） |
| 4 | core/blacklist.py | 黑名单统一服务（幂等/防自锁/连带动作/审计） |
| 5 | core/approval.py + store 扩展 | 五级自动决策、待审队列与通知、人工裁决、熔断、申请人回执 |
| 6 | main.py 增量 | 依赖装配、原始事件分流器（priority=20000）、13 条管理指令（8 关系管理 + 2 审批 + 3 审批员） |

执行约定：工作目录 = `e:\Projects\Python\AstrBot\data\plugins\astrbot_plugin_steward`（下文简称"插件根目录"）。测试命令统一 `python -m pytest tests/ -v`。

## 本计划 Produces 总契约（Plan 4/5 按此消费，定稿后不再改动）

- `core/events.py`：`FriendRequestEvent(user_id, comment, flag)` / `GroupInviteEvent(user_id, group_id, flag)` / `NoticeEvent(notice_type, sub_type, group_id, user_id, operator_id, duration)`（均 frozen dataclass）、`ParsedEvent`/`RequestEvent` 类型别名、`KNOWN_NOTICE_TYPES`、`def parse_raw(raw: dict) -> ParsedEvent | None`。
- `core/confirm.py`：`class ConfirmBusyError(RuntimeError)`、`def parse_confirm_reply(text: str) -> bool | None`、`async def confirm_action(event, prompt_text: str, timeout: int = 60) -> bool`、槽位函数 `acquire_confirm_slot/release_confirm_slot/pending_confirm_count`、`def session_filter_key(key: ConfirmKey) -> str`（供 `confirm_action` 内自定义 `SessionFilter` 复用，修复框架默认按 origin 分会话导致群内多管理员互相顶替的问题）。
- `core/roster.py`：`class RosterError(RuntimeError)`、`@dataclass BatchResult(ok: list[str], failed: list[tuple[str, str]])` + `summary_text() -> str`、`def parse_id_list(text: str) -> list[str]`、`def parse_page(text: str) -> int`、`class RosterService(cfg, client_getter)`：`async list_groups(self_id) -> list[dict]`、`async list_friends(self_id) -> list[dict]`、`format_groups_text(groups, page) -> str`、`format_friends_text(friends, page) -> str`、`async leave_groups(self_id, group_ids) -> BatchResult`、`async delete_friends(self_id, user_ids) -> BatchResult`。
- `core/blacklist.py`：`def format_blacklist_text(rows, page, page_size) -> str`、`class BlacklistService(store, cfg, notifier, roster, admins_getter, *, accounts=None)`：`async block_group(group_id, reason, operator, source) -> str`、`async block_user(user_id, reason, operator, source) -> str`、`async unblock(target_type, target_id, operator, source) -> bool`、`is_protected_user(user_id) -> bool`。
- `core/approval.py`：`AutoDecision(action, reason)`、`def auto_decide(kind, user_id, group_id, is_black_user, is_black_group, group_count, cfg) -> AutoDecision`、`def parse_decide_command(args) -> tuple[str, int, str] | None`、`def can_review(sender_id, approvers, is_admin) -> bool`、`def update_approvers(current, op, user_id) -> tuple[list[str], str]`、`class ApprovalService(store, cfg, notifier, client_getter, *, clock=time.time, welcome_delay=5.0)`（属性 `blacklist` 由 main 注入）：`async handle_request(parsed, self_id, platform_id) -> None`、`async decide(request_id, action, operator, source, reason="") -> str`、`async list_pending_text(page=1) -> str`、`async expire_stale() -> int`、`async close() -> None`。
- `core/store.py` 扩展：`async count_user_rejections(user_id: str) -> int`（Plan 1 既有签名一律不动）。
- `main.py` 属性：`self.approval: ApprovalService`、`self.roster: RosterService`、`self.blacklist: BlacklistService`、`self._notice_handler: Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]] | None`（`__init__` 置 None，Plan 4 在其 initialize 阶段注入；None 时分流器对 notice 直接 return 不 stop）。

---

### Task 1: core/events.py —— 原始事件解析

**Files:**
- Create: `core/events.py`
- Test: `tests/test_events.py`

**Interfaces:**
- Consumes: 仅标准库（**不 import astrbot**）；输入为 aiocqhttp 原始事件 dict（FRAMEWORK-NOTES §5：`event.message_obj.raw_message` 为 dict-like）。
- Produces（Plan 4/5 按此消费）:
  - `@dataclass(frozen=True) class FriendRequestEvent:` `user_id: str`、`comment: str`、`flag: str`
  - `@dataclass(frozen=True) class GroupInviteEvent:` `user_id: str`、`group_id: str`、`flag: str`
  - `@dataclass(frozen=True) class NoticeEvent:` `notice_type: str`、`sub_type: str`、`group_id: str`、`user_id: str`、`operator_id: str`、`duration: int`
  - `ParsedEvent = FriendRequestEvent | GroupInviteEvent | NoticeEvent`、`RequestEvent = FriendRequestEvent | GroupInviteEvent`
  - `KNOWN_NOTICE_TYPES: frozenset[str]` = {group_increase, group_decrease, group_admin, group_ban}（§9 消费的四类）
  - `def parse_raw(raw: dict) -> ParsedEvent | None`——非 request/notice、group 加群申请（sub_type=add，DESIGN §2 明确不做）、未知 notice_type（戳一戳等）均返回 None；纯函数无副作用。

**Steps:**

- [ ] Step 1.1 写失败测试 `tests/test_events.py`（完整内容）：

```python
"""core/events.py 单元测试：request/notice 原始事件解析（DESIGN §4.1 / FRAMEWORK-NOTES §5）。"""

from __future__ import annotations

import dataclasses

import pytest

from core.events import (
    KNOWN_NOTICE_TYPES,
    FriendRequestEvent,
    GroupInviteEvent,
    NoticeEvent,
    parse_raw,
)


def test_parse_friend_request() -> None:
    raw = {
        "post_type": "request",
        "request_type": "friend",
        "user_id": 10001,
        "comment": "我是老朋友",
        "flag": "flag-abc",
    }
    assert parse_raw(raw) == FriendRequestEvent(
        user_id="10001", comment="我是老朋友", flag="flag-abc"
    )


def test_parse_group_invite() -> None:
    raw = {
        "post_type": "request",
        "request_type": "group",
        "sub_type": "invite",
        "user_id": 10001,
        "group_id": 20002,
        "flag": "flag-xyz",
    }
    assert parse_raw(raw) == GroupInviteEvent(
        user_id="10001", group_id="20002", flag="flag-xyz"
    )


def test_group_add_request_ignored() -> None:
    # 他人申请加入 Bot 管理的群（sub_type=add）明确不做（DESIGN §2）
    raw = {
        "post_type": "request",
        "request_type": "group",
        "sub_type": "add",
        "user_id": 1,
        "group_id": 2,
        "flag": "f",
    }
    assert parse_raw(raw) is None


def test_parse_notice_group_ban() -> None:
    raw = {
        "post_type": "notice",
        "notice_type": "group_ban",
        "sub_type": "ban",
        "group_id": 20002,
        "user_id": 30003,
        "operator_id": 40004,
        "duration": 600,
    }
    assert parse_raw(raw) == NoticeEvent(
        notice_type="group_ban",
        sub_type="ban",
        group_id="20002",
        user_id="30003",
        operator_id="40004",
        duration=600,
    )


def test_parse_notice_known_types_and_missing_fields() -> None:
    assert KNOWN_NOTICE_TYPES == frozenset(
        {"group_increase", "group_decrease", "group_admin", "group_ban"}
    )
    for notice_type in sorted(KNOWN_NOTICE_TYPES):
        parsed = parse_raw(
            {"post_type": "notice", "notice_type": notice_type, "group_id": 1, "user_id": 2}
        )
        assert isinstance(parsed, NoticeEvent)
        assert parsed.notice_type == notice_type
        assert parsed.operator_id == ""  # 缺失字段容错为空串
        assert parsed.duration == 0


def test_unknown_notice_type_ignored() -> None:
    assert parse_raw({"post_type": "notice", "notice_type": "notify", "sub_type": "poke"}) is None


def test_non_request_notice_ignored() -> None:
    assert parse_raw({"post_type": "message", "message": []}) is None
    assert parse_raw({}) is None


def test_bad_duration_falls_back_to_zero() -> None:
    parsed = parse_raw({"post_type": "notice", "notice_type": "group_ban", "duration": "abc"})
    assert isinstance(parsed, NoticeEvent)
    assert parsed.duration == 0


def test_frozen_dataclasses_immutable() -> None:
    parsed = parse_raw(
        {"post_type": "request", "request_type": "friend", "user_id": 1, "flag": "f"}
    )
    assert isinstance(parsed, FriendRequestEvent)
    assert parsed.comment == ""  # comment 缺失容错为空串
    with pytest.raises(dataclasses.FrozenInstanceError):
        parsed.comment = "hack"  # type: ignore[misc]
```

- [ ] Step 1.2 运行确认失败：

```bash
python -m pytest tests/test_events.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.events'`。

- [ ] Step 1.3 创建 `core/events.py`（完整内容）：

```python
"""request/notice 原始事件解析（DESIGN §4.1 / FRAMEWORK-NOTES §5）。

纯函数模型层：dict 进、frozen dataclass 出，无任何副作用，不 import astrbot。
parse_raw 返回 None 表示"本插件不消费该事件"——分流器据此决定是否 stop_event
（DESIGN §4.1：仅当确实消费才 stop，戳一戳等未消费类型直接放行）。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FriendRequestEvent:
    """好友申请（request_type=friend）。"""

    user_id: str
    comment: str
    flag: str


@dataclass(frozen=True)
class GroupInviteEvent:
    """邀请 Bot 入群（request_type=group, sub_type=invite）。"""

    user_id: str
    group_id: str
    flag: str


@dataclass(frozen=True)
class NoticeEvent:
    """群 notice 事件（§9 消费的四类）。duration 仅 group_ban 有意义（0=解禁）。"""

    notice_type: str
    sub_type: str
    group_id: str
    user_id: str
    operator_id: str
    duration: int


ParsedEvent = FriendRequestEvent | GroupInviteEvent | NoticeEvent
RequestEvent = FriendRequestEvent | GroupInviteEvent

KNOWN_NOTICE_TYPES: frozenset[str] = frozenset(
    {"group_increase", "group_decrease", "group_admin", "group_ban"}
)


def _s(raw: dict, key: str) -> str:
    value = raw.get(key)
    return "" if value is None else str(value)


def _i(raw: dict, key: str) -> int:
    try:
        return int(raw.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def parse_raw(raw: dict) -> ParsedEvent | None:
    """解析 aiocqhttp 原始事件；非本插件消费的事件返回 None。"""
    post_type = raw.get("post_type")
    if post_type == "request":
        return _parse_request(raw)
    if post_type == "notice":
        return _parse_notice(raw)
    return None


def _parse_request(raw: dict) -> ParsedEvent | None:
    request_type = raw.get("request_type")
    if request_type == "friend":
        return FriendRequestEvent(
            user_id=_s(raw, "user_id"), comment=_s(raw, "comment"), flag=_s(raw, "flag")
        )
    if request_type == "group" and raw.get("sub_type") == "invite":
        return GroupInviteEvent(
            user_id=_s(raw, "user_id"), group_id=_s(raw, "group_id"), flag=_s(raw, "flag")
        )
    return None  # sub_type=add（他人申请入群）明确不做（DESIGN §2）


def _parse_notice(raw: dict) -> NoticeEvent | None:
    notice_type = raw.get("notice_type")
    if notice_type not in KNOWN_NOTICE_TYPES:
        return None
    return NoticeEvent(
        notice_type=str(notice_type),
        sub_type=_s(raw, "sub_type"),
        group_id=_s(raw, "group_id"),
        user_id=_s(raw, "user_id"),
        operator_id=_s(raw, "operator_id"),
        duration=_i(raw, "duration"),
    )
```

- [ ] Step 1.4 运行确认通过：

```bash
python -m pytest tests/test_events.py -v
```

预期：`9 passed`。再跑全量 `python -m pytest tests/ -v`，预期 `75 passed`（Plan 1 基线 66 + 9）。

- [ ] Step 1.5 提交：

```bash
git add core/events.py tests/test_events.py
git commit -m "feat: events 原始事件解析（request/notice → frozen dataclass）"
```

---

### Task 2: core/confirm.py —— 二次确认助手

**Files:**
- Create: `core/confirm.py`
- Test: `tests/test_confirm.py`

**Interfaces:**
- Consumes: `astrbot.core.utils.session_waiter`（FRAMEWORK-NOTES §9；**仅在 `confirm_action` 函数体内延迟 import**，模块顶层零 astrbot 依赖）。
- Produces（main 指令与 Plan 5 LLM 工具共用）:
  - `class ConfirmBusyError(RuntimeError)`——同会话已有挂起确认时抛出，message 即用户提示。
  - `def parse_confirm_reply(text: str) -> bool | None`——"确认"→True、"取消"→False、其余→None（全词匹配，strip 后比较）。
  - `ConfirmKey = tuple[str, str]`（`(sender_id, unified_msg_origin)`）、`def acquire_confirm_slot(key) -> None`（占用失败抛 ConfirmBusyError）、`def release_confirm_slot(key) -> None`（幂等）、`def pending_confirm_count() -> int`。
  - `def session_filter_key(key: ConfirmKey) -> str`——纯函数，把 `(sender_id, unified_msg_origin)` 序列化为 session_waiter 会话键字符串（`f"{sender_id}::{origin}"`）。**背景**：`session_waiter` 默认 `DefaultSessionFilter` 只按 `unified_msg_origin` 分会话（框架源码实测：`session_waiter.py:98-101`；FRAMEWORK-NOTES §9"默认按 sender 分会话"仅私聊场景成立——群聊内 `unified_msg_origin` 是群号级别，全体成员共享同一值）。若不叠加 `sender_id`，群内两个不同管理员同时发起确认会在框架全局 `USER_SESSIONS` 注册表（`session_waiter.py:131`，触发路径 `astrbot/builtin_stars/astrbot/main.py:44-51` 按 `session_filter.filter(event)` 查表转发，不校验发送者）互相覆盖：后注册者顶掉先注册者，先发起确认的管理员的等待被静默顶替、其收到的"确认/取消"回复被错路由给后来者的 waiter。`sender_id` 恒为纯数字（QQ 号），与 origin 拼接不会因内容碰撞产生歧义。
  - `async def confirm_action(event, prompt_text: str, timeout: int = 60) -> bool`——发提示 → session_waiter 等"确认/取消"；超时按取消返回 False；互斥键 = `(sender_id, unified_msg_origin)`（DESIGN §11 waiter 匹配键 (sender_id, session_id) 的落地形式）。内部向 `session_waiter` 显式传入按 `session_filter_key` 分会话的自定义 `SessionFilter` 子类（而非依赖框架默认值），使框架级会话粒度与本插件的互斥键对齐，消除上述群内多管理员互相顶替的风险。
  - 常量：`CONFIRM_WORD = "确认"`、`CANCEL_WORD = "取消"`、`CONFIRM_TIMEOUT_SECONDS = 60`。

**Steps:**

- [ ] Step 2.1 写失败测试 `tests/test_confirm.py`（完整内容）：

```python
"""core/confirm.py 单元测试：确认词解析 + 同会话互斥（DESIGN §11）。

confirm_action 本体依赖 session_waiter（平台薄壳，人工联调，DESIGN §15）；
本文件只测纯逻辑：parse_confirm_reply 与 pending 槽位互斥。
"""

from __future__ import annotations

import pytest

from core.confirm import (
    ConfirmBusyError,
    acquire_confirm_slot,
    parse_confirm_reply,
    pending_confirm_count,
    release_confirm_slot,
    session_filter_key,
)


def test_parse_confirm_reply() -> None:
    assert parse_confirm_reply("确认") is True
    assert parse_confirm_reply("  确认  ") is True
    assert parse_confirm_reply("取消") is False
    assert parse_confirm_reply("\n取消 ") is False
    assert parse_confirm_reply("好的") is None
    assert parse_confirm_reply("") is None
    assert parse_confirm_reply("确认吧") is None  # 只认全词，防误触发


def test_acquire_release_slot() -> None:
    key = ("10001", "aiocqhttp:FriendMessage:10001")
    acquire_confirm_slot(key)
    with pytest.raises(ConfirmBusyError):
        acquire_confirm_slot(key)
    release_confirm_slot(key)
    acquire_confirm_slot(key)  # 释放后可再次获取
    release_confirm_slot(key)


def test_slots_isolated_by_key() -> None:
    a = ("10001", "sess-a")
    b = ("10001", "sess-b")
    c = ("10002", "sess-a")
    acquire_confirm_slot(a)
    acquire_confirm_slot(b)  # 不同 session 不互斥
    acquire_confirm_slot(c)  # 不同 sender 不互斥
    for key in (a, b, c):
        release_confirm_slot(key)
    assert pending_confirm_count() == 0


def test_release_is_idempotent() -> None:
    key = ("10001", "sess-x")
    acquire_confirm_slot(key)
    release_confirm_slot(key)
    release_confirm_slot(key)  # 重复释放不抛错（finally 兜底安全）
    assert pending_confirm_count() == 0


def test_session_filter_key_scopes_by_sender_and_origin() -> None:
    origin = "aiocqhttp:GroupMessage:20002"
    a = session_filter_key(("10001", origin))
    b = session_filter_key(("10002", origin))  # 同一群（同一 origin）的不同管理员
    c = session_filter_key(("10001", origin))  # 相同键可重现
    assert a != b  # 群内不同发送者的会话键不得相同，否则在框架全局 USER_SESSIONS
    # 注册表中互相覆盖（session_waiter.py:131），先发起确认的一方被静默顶替
    assert a == c
    other_origin = "aiocqhttp:FriendMessage:10001"
    assert session_filter_key(("10001", other_origin)) != a  # origin 不同也必须不同
```

- [ ] Step 2.2 运行确认失败：

```bash
python -m pytest tests/test_confirm.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.confirm'`。

- [ ] Step 2.3 创建 `core/confirm.py`（完整内容）：

```python
"""session_waiter 二次确认助手（DESIGN §11 / FRAMEWORK-NOTES §9）。

同一会话同一时刻只允许一个待确认操作：模块级 pending 集合做互斥，
键 = (sender_id, unified_msg_origin)。已有挂起确认时抛 ConfirmBusyError，
调用方须把该异常转为提示回复。

**框架会话粒度陷阱（务必读）**：`session_waiter` 默认的 `DefaultSessionFilter`
只按 `unified_msg_origin` 分会话（`session_waiter.py:98-101` 源码实测），
FRAMEWORK-NOTES §9"默认按 sender 分会话"的说法只在私聊场景成立——私聊的
origin 天然就是"每个发送者一个"；群聊的 origin 是群号级别，全体成员共享同一个
值。触发路径 `astrbot/builtin_stars/astrbot/main.py:44-51` 按
`session_filter.filter(event)` 查框架全局 `USER_SESSIONS` 注册表转发触发，
不校验发送者是否与注册时一致。因此若 `confirm_action` 不显式传入按
sender+origin 分会话的自定义 `SessionFilter`，群内两个不同管理员同时发起确认
会互相覆盖 `USER_SESSIONS` 里的同一个 key：后注册者顶掉先注册者，先发起确认的
管理员的等待被静默顶替，其后续"确认/取消"回复会被错路由给后来者的 waiter。
本模块用 `session_filter_key` + 内部自定义 `SessionFilter` 子类修正此问题，
使框架级会话粒度与本模块 `ConfirmKey` 的互斥粒度对齐。

本模块是 core 下唯一允许触碰 astrbot 的例外（与 main.py 并列，见计划
Global Constraints），但为保证纯逻辑可单测，astrbot 相关 import 全部
延迟到 confirm_action 函数体内——模块顶层在无 astrbot 环境下可导入。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

CONFIRM_WORD = "确认"
CANCEL_WORD = "取消"
CONFIRM_TIMEOUT_SECONDS = 60

ConfirmKey = tuple[str, str]
"""(sender_id, unified_msg_origin)。"""

_pending: set[ConfirmKey] = set()


class ConfirmBusyError(RuntimeError):
    """同一会话已存在挂起的二次确认。"""


def parse_confirm_reply(text: str) -> bool | None:
    """确认词解析：'确认'→True，'取消'→False，其余→None（继续等待）。"""
    stripped = text.strip()
    if stripped == CONFIRM_WORD:
        return True
    if stripped == CANCEL_WORD:
        return False
    return None


def pending_confirm_count() -> int:
    """当前挂起确认数（测试与诊断用）。"""
    return len(_pending)


def acquire_confirm_slot(key: ConfirmKey) -> None:
    """占用会话确认槽位；已占用则抛 ConfirmBusyError（DESIGN §11 确认互斥）。"""
    if key in _pending:
        raise ConfirmBusyError("当前会话已有待确认操作，请先回复「确认」或「取消」。")
    _pending.add(key)


def release_confirm_slot(key: ConfirmKey) -> None:
    """释放槽位；幂等（重复释放不报错，供 finally 兜底）。"""
    _pending.discard(key)


def session_filter_key(key: ConfirmKey) -> str:
    """把互斥键 (sender_id, unified_msg_origin) 序列化为 session_waiter 会话键。

    纯函数，无 astrbot 依赖，可单测。sender_id 恒为纯数字（QQ 号）、不含分隔符，
    与 origin 拼接不会因内容碰撞产生歧义（见模块文档"框架会话粒度陷阱"）。
    """
    sender_id, origin = key
    return f"{sender_id}::{origin}"


async def confirm_action(
    event, prompt_text: str, timeout: int = CONFIRM_TIMEOUT_SECONDS
) -> bool:
    """发送确认提示并等待"确认/取消"，返回是否确认。

    - 超时（TimeoutError）视为取消，返回 False；
    - 同会话已有挂起确认 → 抛 ConfirmBusyError（不发任何消息）；
    - event 为 AstrMessageEvent（运行时鸭子类型，不做 isinstance 强约束）；
    - 向 session_waiter 显式传入按 (sender_id, unified_msg_origin) 分会话的自定义
      SessionFilter（而非依赖框架默认值），避免群内不同管理员的确认互相顶替
      （模块文档"框架会话粒度陷阱"）。
    """
    from astrbot.core.utils.session_waiter import (
        SessionController,
        SessionFilter,
        session_waiter,
    )

    key: ConfirmKey = (str(event.get_sender_id()), str(event.unified_msg_origin))
    acquire_confirm_slot(key)
    try:
        await event.send(event.plain_result(prompt_text))
        outcome = {"confirmed": False}

        class _SenderScopedSessionFilter(SessionFilter):
            """按 (sender_id, unified_msg_origin) 分会话，而非框架默认仅按 origin。"""

            def filter(self, ev) -> str:
                return session_filter_key((str(ev.get_sender_id()), str(ev.unified_msg_origin)))

        @session_waiter(timeout=timeout, record_history_chains=False)
        async def waiter(controller: SessionController, ev) -> None:
            decision = parse_confirm_reply(ev.message_str or "")
            if decision is None:
                return  # 非确认词：继续等待直至超时
            outcome["confirmed"] = decision
            controller.stop()

        try:
            await waiter(event, session_filter=_SenderScopedSessionFilter())
        except TimeoutError:
            logger.info("二次确认超时，按取消处理：key=%s", key)
            return False
        return outcome["confirmed"]
    finally:
        release_confirm_slot(key)
```

- [ ] Step 2.4 运行确认通过：

```bash
python -m pytest tests/test_confirm.py -v
```

预期：`5 passed`。全量 `python -m pytest tests/ -v`，预期 `80 passed`。

- [ ] Step 2.5 提交：

```bash
git add core/confirm.py tests/test_confirm.py
git commit -m "feat: confirm 二次确认助手（确认词解析 + 同会话互斥）"
```

---

### Task 3: core/roster.py —— 群/好友关系管理

**Files:**
- Create: `core/roster.py`
- Test: `tests/test_roster.py`

**Interfaces:**
- Consumes: `core/config.py` 的 `StewardConfig`（相对导入 `from .config import StewardConfig`；只读 `cfg.output.page_size`）。**不 import astrbot**。
- Produces（Task 4/6 与 Plan 5 按此消费）:
  - `ClientGetter = Callable[[str], Any]`——`client_getter(self_id) -> CQHttp | None`（类型注解用 Any 避免顶层依赖 aiocqhttp）。
  - `class RosterError(RuntimeError)`——列表查询失败（client 不可用/API 异常），message 为用户可读文案。
  - `@dataclass class BatchResult:` `ok: list[str]`、`failed: list[tuple[str, str]]`、`def summary_text(self) -> str`。
  - `def parse_id_list(text: str) -> list[str]`——空白/中英文逗号分隔的数字 ID，去重保序，丢弃非数字。
  - `def parse_page(text: str) -> int`——页码解析，非法/空/小于 1 一律返回 1。
  - `class RosterService:` `__init__(self, cfg: StewardConfig, client_getter: ClientGetter)`
    - `async def list_groups(self, self_id: str) -> list[dict]`——规整化 `[{group_id: str, group_name: str, member_count: int}]`；失败抛 RosterError。
    - `async def list_friends(self, self_id: str) -> list[dict]`——规整化 `[{user_id: str, nickname: str, remark: str}]`；失败抛 RosterError。
    - `def format_groups_text(self, groups: list[dict], page: int) -> str` / `def format_friends_text(self, friends: list[dict], page: int) -> str`——按 `cfg.output.page_size` 分页，页码越界夹紧，空列表返回固定文案。
    - `async def leave_groups(self, self_id: str, group_ids: list[str]) -> BatchResult` / `async def delete_friends(self, self_id: str, user_ids: list[str]) -> BatchResult`——逐项 try/except；client 不可用时全部计入 failed（不抛异常）。
  - 常量：`CLIENT_OFFLINE_REASON = "账号不在线或协议端未连接"`。

**Steps:**

- [ ] Step 3.1 写失败测试 `tests/test_roster.py`（完整内容）：

```python
"""core/roster.py 单元测试：列表规整化 / 分页 / 批量容错（DESIGN §8.2 / §14）。"""

from __future__ import annotations

import pytest

from core.config import StewardConfig
from core.roster import BatchResult, RosterError, RosterService, parse_id_list, parse_page


class FakeClient:
    """可编程 fake CQHttp：records call_action，按 action/目标 ID 注入失败。"""

    def __init__(self, *, groups=None, friends=None, fail_actions=None, fail_ids=None) -> None:
        self.groups = groups or []
        self.friends = friends or []
        self.fail_actions: dict[str, str] = fail_actions or {}
        self.fail_ids: set[int] = fail_ids or set()
        self.calls: list[tuple[str, dict]] = []

    async def call_action(self, action: str, **params):
        self.calls.append((action, params))
        if action in self.fail_actions:
            raise RuntimeError(self.fail_actions[action])
        if action == "set_group_leave" and params.get("group_id") in self.fail_ids:
            raise RuntimeError("retcode 100")
        if action == "delete_friend" and params.get("user_id") in self.fail_ids:
            raise RuntimeError("retcode 100")
        if action == "get_group_list":
            return self.groups
        if action == "get_friend_list":
            return self.friends
        return {}


def _cfg(page_size: int = 30) -> StewardConfig:
    return StewardConfig({"output": {"page_size": page_size}})


async def test_list_groups_normalizes_rows() -> None:
    client = FakeClient(groups=[{"group_id": 111, "group_name": "甲群", "member_count": 5}])
    svc = RosterService(_cfg(), lambda self_id: client)
    groups = await svc.list_groups("10000")
    assert groups == [{"group_id": "111", "group_name": "甲群", "member_count": 5}]
    assert client.calls[0] == ("get_group_list", {"self_id": 10000})


async def test_list_groups_client_unavailable_raises() -> None:
    svc = RosterService(_cfg(), lambda self_id: None)
    with pytest.raises(RosterError):
        await svc.list_groups("10000")


async def test_list_friends_api_failure_raises() -> None:
    client = FakeClient(fail_actions={"get_friend_list": "socket closed"})
    svc = RosterService(_cfg(), lambda self_id: client)
    with pytest.raises(RosterError):
        await svc.list_friends("10000")


def test_format_groups_text_paginates() -> None:
    groups = [
        {"group_id": str(i), "group_name": f"群{i}", "member_count": i} for i in range(1, 6)
    ]
    svc = RosterService(_cfg(page_size=2), lambda s: None)
    page1 = svc.format_groups_text(groups, page=1)
    assert "群1" in page1 and "群2" in page1 and "群3" not in page1
    assert "1/3" in page1  # 页码指示
    page9 = svc.format_groups_text(groups, page=9)  # 越界夹紧到末页
    assert "群5" in page9
    assert svc.format_groups_text([], page=1) == "群列表为空。"


def test_format_friends_text_prefers_remark() -> None:
    friends = [
        {"user_id": "1", "nickname": "小明", "remark": "同事"},
        {"user_id": "2", "nickname": "小红", "remark": ""},
    ]
    svc = RosterService(_cfg(), lambda s: None)
    text = svc.format_friends_text(friends, page=1)
    assert "同事" in text  # 有备注显示备注
    assert "小红" in text  # 无备注回退昵称
    assert svc.format_friends_text([], page=1) == "好友列表为空。"


async def test_leave_groups_partial_failure() -> None:
    client = FakeClient(fail_ids={222})
    svc = RosterService(_cfg(), lambda s: client)
    result = await svc.leave_groups("10000", ["111", "222", "bad-id"])
    assert result.ok == ["111"]
    assert [target for target, _ in result.failed] == ["222", "bad-id"]
    assert ("set_group_leave", {"group_id": 111, "self_id": 10000}) in client.calls


async def test_leave_groups_client_unavailable() -> None:
    svc = RosterService(_cfg(), lambda s: None)
    result = await svc.leave_groups("10000", ["111", "222"])
    assert result.ok == []
    assert len(result.failed) == 2
    assert "不在线" in result.failed[0][1]


async def test_delete_friends_partial_failure() -> None:
    client = FakeClient(fail_ids={333})
    svc = RosterService(_cfg(), lambda s: client)
    result = await svc.delete_friends("10000", ["333", "444"])
    assert result.ok == ["444"]
    assert result.failed[0][0] == "333"


def test_batch_result_summary_text() -> None:
    assert BatchResult(ok=["1", "2"], failed=[]).summary_text() == "全部成功（2 项）：1、2"
    mixed = BatchResult(ok=["1"], failed=[("2", "retcode 100")]).summary_text()
    assert "成功 1 项" in mixed and "失败 1 项" in mixed and "retcode 100" in mixed
    assert BatchResult(ok=[], failed=[]).summary_text() == "没有可执行的目标。"


def test_parse_id_list() -> None:
    assert parse_id_list("123 456,789，000") == ["123", "456", "789", "000"]
    assert parse_id_list("  ") == []
    assert parse_id_list("123 123") == ["123"]  # 去重保序
    assert parse_id_list("abc 123") == ["123"]  # 丢弃非数字


def test_parse_page() -> None:
    assert parse_page("") == 1
    assert parse_page(" 3 ") == 3
    assert parse_page("abc") == 1
    assert parse_page("0") == 1
    assert parse_page("-2") == 1
```

- [ ] Step 3.2 运行确认失败：

```bash
python -m pytest tests/test_roster.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.roster'`。

- [ ] Step 3.3 创建 `core/roster.py`（完整内容）：

```python
"""群/好友列表查询与退群/删好友批量执行（DESIGN §8.2）。

平台调用全部经 client_getter 注入（返回 aiocqhttp CQHttp 实例或 None），
本模块不 import astrbot / aiocqhttp；批量操作逐项 try/except 容错，
汇总为 BatchResult（DESIGN §14）。审计（audit_log）由入口层负责——
本服务无 store 依赖（构造签名系 Plan 2 契约）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .config import StewardConfig

logger = logging.getLogger(__name__)

ClientGetter = Callable[[str], Any]
"""client_getter(self_id) -> CQHttp | None；None 表示目标账号当前不可用。"""

CLIENT_OFFLINE_REASON = "账号不在线或协议端未连接"


class RosterError(RuntimeError):
    """列表查询失败（client 不可用 / API 异常），message 为用户可读文案。"""


@dataclass
class BatchResult:
    """批量操作结果：ok=成功 ID 列表，failed=[(ID, 失败原因)]。"""

    ok: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    def summary_text(self) -> str:
        if not self.ok and not self.failed:
            return "没有可执行的目标。"
        if not self.failed:
            return f"全部成功（{len(self.ok)} 项）：{'、'.join(self.ok)}"
        lines = [f"成功 {len(self.ok)} 项，失败 {len(self.failed)} 项。"]
        if self.ok:
            lines.append(f"成功：{'、'.join(self.ok)}")
        for target_id, reason in self.failed:
            lines.append(f"失败：{target_id}（{reason}）")
        return "\n".join(lines)


def parse_id_list(text: str) -> list[str]:
    """指令参数解析：空白/中英文逗号分隔的数字 ID，去重保序，丢弃非数字。"""
    seen: list[str] = []
    for token in text.replace("，", " ").replace(",", " ").split():
        if token.isdigit() and token not in seen:
            seen.append(token)
    return seen


def parse_page(text: str) -> int:
    """页码解析：非法/空/小于 1 一律返回 1。"""
    stripped = text.strip()
    if not stripped.isdigit():
        return 1
    return max(int(stripped), 1)


class RosterService:
    """群/好友关系查询与批量执行。"""

    def __init__(self, cfg: StewardConfig, client_getter: ClientGetter) -> None:
        self._cfg = cfg
        self._client_getter = client_getter

    def _client_or_raise(self, self_id: str) -> Any:
        client = self._client_getter(self_id)
        if client is None:
            raise RosterError(f"账号 {self_id} {CLIENT_OFFLINE_REASON}，无法执行。")
        return client

    async def list_groups(self, self_id: str) -> list[dict]:
        """返回规整化群列表：[{group_id: str, group_name: str, member_count: int}]。"""
        client = self._client_or_raise(self_id)
        try:
            rows = await client.call_action("get_group_list", self_id=int(self_id))
        except Exception as exc:  # noqa: BLE001 - 平台调用统一容错（DESIGN §14）
            logger.error("get_group_list 失败：self_id=%s err=%s", self_id, exc)
            raise RosterError(f"拉取群列表失败：{exc}") from exc
        return [
            {
                "group_id": str(row.get("group_id", "")),
                "group_name": str(row.get("group_name", "")),
                "member_count": int(row.get("member_count") or 0),
            }
            for row in rows or []
        ]

    async def list_friends(self, self_id: str) -> list[dict]:
        """返回规整化好友列表：[{user_id: str, nickname: str, remark: str}]。"""
        client = self._client_or_raise(self_id)
        try:
            rows = await client.call_action("get_friend_list", self_id=int(self_id))
        except Exception as exc:  # noqa: BLE001
            logger.error("get_friend_list 失败：self_id=%s err=%s", self_id, exc)
            raise RosterError(f"拉取好友列表失败：{exc}") from exc
        return [
            {
                "user_id": str(row.get("user_id", "")),
                "nickname": str(row.get("nickname", "")),
                "remark": str(row.get("remark", "")),
            }
            for row in rows or []
        ]

    def _paginate(self, lines: list[str], page: int, header: str) -> str:
        page_size = max(self._cfg.output.page_size, 1)
        total_pages = max((len(lines) + page_size - 1) // page_size, 1)
        current = min(max(page, 1), total_pages)
        start = (current - 1) * page_size
        body = "\n".join(lines[start : start + page_size])
        return f"{header}（第 {current}/{total_pages} 页，共 {len(lines)} 项）\n{body}"

    def format_groups_text(self, groups: list[dict], page: int) -> str:
        if not groups:
            return "群列表为空。"
        lines = [
            f"{g['group_id']}  {g['group_name']}（{g['member_count']} 人）" for g in groups
        ]
        return self._paginate(lines, page, "群列表")

    def format_friends_text(self, friends: list[dict], page: int) -> str:
        if not friends:
            return "好友列表为空。"
        lines = [f"{f['user_id']}  {f['remark'] or f['nickname']}" for f in friends]
        return self._paginate(lines, page, "好友列表")

    async def leave_groups(self, self_id: str, group_ids: list[str]) -> BatchResult:
        """逐群退群；client 不可用时全部计入 failed（不抛异常）。"""
        return await self._batch(self_id, group_ids, "set_group_leave", "group_id")

    async def delete_friends(self, self_id: str, user_ids: list[str]) -> BatchResult:
        """逐个删除好友；client 不可用时全部计入 failed（不抛异常）。"""
        return await self._batch(self_id, user_ids, "delete_friend", "user_id")

    async def _batch(
        self, self_id: str, ids: list[str], action: str, id_key: str
    ) -> BatchResult:
        result = BatchResult()
        client = self._client_getter(self_id)
        if client is None:
            result.failed = [(i, f"账号 {self_id} {CLIENT_OFFLINE_REASON}") for i in ids]
            return result
        for target_id in ids:
            if not target_id.isdigit():
                result.failed.append((target_id, "ID 必须为数字"))
                continue
            try:
                await client.call_action(
                    action, **{id_key: int(target_id)}, self_id=int(self_id)
                )
                result.ok.append(target_id)
            except Exception as exc:  # noqa: BLE001 - 逐项容错（DESIGN §14）
                logger.error(
                    "%s 失败：self_id=%s %s=%s err=%s", action, self_id, id_key, target_id, exc
                )
                result.failed.append((target_id, str(exc)))
        return result
```

- [ ] Step 3.4 运行确认通过：

```bash
python -m pytest tests/test_roster.py -v
```

预期：`11 passed`。全量 `python -m pytest tests/ -v`，预期 `91 passed`。

- [ ] Step 3.5 提交：

```bash
git add core/roster.py tests/test_roster.py
git commit -m "feat: roster 群/好友列表与批量退群删好友（BatchResult 容错汇总）"
```

---

### Task 4: core/blacklist.py —— 黑名单统一服务

**Files:**
- Create: `core/blacklist.py`
- Test: `tests/test_blacklist.py`

**Interfaces:**
- Consumes（全部相对导入，签名来自 Plan 1 / Task 3）:
  - `Store.upsert_black(target_type, target_id, reason, operator, source, *, now=None)`、`Store.remove_black(target_type, target_id) -> bool`、`Store.is_blacklisted`、`Store.list_black() -> list[BlackRow]`、`Store.add_audit(action, target, detail, operator, source, *, now=None)`（Plan 1）。
  - `texts.truncate_untrusted` / `COMMENT_LIMIT`（Plan 1）。
  - `AccountRegistry.list_accounts() -> list[tuple[str, str]]`（Plan 1）。
  - `RosterService.list_groups / list_friends / leave_groups / delete_friends`、`RosterError`（Task 3）。
  - `Notifier`（Plan 1；本计划仅持有引用，Plan 4 滥用风控路径经本服务后自行通知）。
- Produces（main / Plan 4 risk / Plan 5 按此消费）:
  - `AdminsGetter = Callable[[], Sequence[str]]`——main 绑定"读全局配置 admins_id"的闭包。
  - `def format_blacklist_text(rows: list[BlackRow], page: int, page_size: int) -> str`——纯函数分页文本。
  - `class BlacklistService:` `__init__(self, store: Store, cfg: StewardConfig, notifier: Notifier, roster: RosterService, admins_getter: AdminsGetter, *, accounts: AccountRegistry | None = None)`——位置参数保持 `BlacklistService(store, cfg, notifier, roster, admins_getter)`；`accounts` 供连带动作枚举账号，None 时跳过连带动作并 warning。
    - `def is_protected_user(self, user_id: str) -> bool`——Bot 管理员 ∪ `cfg.approval.approvers`（防自锁）。
    - `async def block_group(self, group_id: str, reason: str, operator: str, source: str) -> str`——幂等 upsert → audit → `cfg.blacklist.on_block_group_leave`（默认 true）时对**所有在群账号**退群；返回人可读结果。
    - `async def block_user(self, user_id: str, reason: str, operator: str, source: str) -> str`——防自锁拒绝 → 幂等 upsert → audit → `cfg.blacklist.on_block_user_delete_friend`（默认 false）时对所有好友账号删好友。
    - `async def unblock(self, target_type: str, target_id: str, operator: str, source: str) -> bool`——仅移除名单记录，不恢复关系；真正移除时落 audit。

**Steps:**

- [ ] Step 4.1 写失败测试 `tests/test_blacklist.py`（完整内容）：

```python
"""core/blacklist.py 单元测试：统一拉黑服务（幂等/防自锁/连带动作/审计，DESIGN §8.2）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.blacklist import BlacklistService, format_blacklist_text
from core.config import StewardConfig
from core.roster import BatchResult, RosterError
from core.store import BlackRow, Store


class FakeRoster:
    def __init__(self) -> None:
        self.groups_by_account: dict[str, list[dict]] = {}
        self.friends_by_account: dict[str, list[dict]] = {}
        self.left: list[tuple[str, list[str]]] = []
        self.deleted: list[tuple[str, list[str]]] = []
        self.fail_accounts: set[str] = set()

    async def list_groups(self, self_id: str) -> list[dict]:
        if self_id in self.fail_accounts:
            raise RosterError("账号不在线")
        return self.groups_by_account.get(self_id, [])

    async def list_friends(self, self_id: str) -> list[dict]:
        if self_id in self.fail_accounts:
            raise RosterError("账号不在线")
        return self.friends_by_account.get(self_id, [])

    async def leave_groups(self, self_id: str, group_ids: list[str]) -> BatchResult:
        self.left.append((self_id, group_ids))
        return BatchResult(ok=list(group_ids), failed=[])

    async def delete_friends(self, self_id: str, user_ids: list[str]) -> BatchResult:
        self.deleted.append((self_id, user_ids))
        return BatchResult(ok=list(user_ids), failed=[])


class FakeAccounts:
    def __init__(self, accounts: list[tuple[str, str]]) -> None:
        self._accounts = accounts

    async def list_accounts(self) -> list[tuple[str, str]]:
        return list(self._accounts)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text, escalate_to_admins))


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


def _service(store, roster, *, cfg=None, accounts=None, admins=("90001",)):
    return BlacklistService(
        store,
        cfg or StewardConfig({}),
        FakeNotifier(),
        roster,
        lambda: list(admins),
        accounts=accounts,
    )


async def test_block_user_refuses_admin_and_approver(store) -> None:
    cfg = StewardConfig({"approval": {"approvers": ["80001"]}})
    svc = _service(store, FakeRoster(), cfg=cfg)
    msg_admin = await svc.block_user("90001", "test", "10001", "command")
    msg_approver = await svc.block_user("80001", "test", "10001", "command")
    assert "不能拉黑" in msg_admin  # 防自锁（DESIGN §8.2）
    assert "不能拉黑" in msg_approver
    assert await store.is_blacklisted("user", "90001") is False
    assert await store.is_blacklisted("user", "80001") is False


async def test_block_user_persists_and_audits(store) -> None:
    svc = _service(store, FakeRoster())
    msg = await svc.block_user("30003", "捣乱", "10001", "command")
    assert await store.is_blacklisted("user", "30003") is True
    assert "30003" in msg
    logs = await store.list_audit(action="block_user")
    assert len(logs) == 1
    assert logs[0].operator == "10001"
    assert logs[0].source == "command"


async def test_block_user_deletes_friend_when_enabled(store) -> None:
    cfg = StewardConfig({"blacklist": {"on_block_user_delete_friend": True}})
    roster = FakeRoster()
    roster.friends_by_account = {
        "111": [{"user_id": "30003", "nickname": "x", "remark": ""}],
        "222": [],
    }
    accounts = FakeAccounts([("111", "aiocqhttp"), ("222", "aiocqhttp")])
    svc = _service(store, roster, cfg=cfg, accounts=accounts)
    await svc.block_user("30003", "", "10001", "command")
    assert roster.deleted == [("111", ["30003"])]  # 仅好友账号执行删除


async def test_block_user_no_delete_by_default(store) -> None:
    roster = FakeRoster()
    roster.friends_by_account = {"111": [{"user_id": "30003", "nickname": "x", "remark": ""}]}
    svc = _service(store, roster, accounts=FakeAccounts([("111", "aiocqhttp")]))
    await svc.block_user("30003", "", "10001", "command")
    assert roster.deleted == []  # on_block_user_delete_friend 默认关闭（DESIGN §8.2）


async def test_block_group_leaves_all_in_group_accounts(store) -> None:
    roster = FakeRoster()
    roster.groups_by_account = {
        "111": [{"group_id": "555", "group_name": "a", "member_count": 3}],
        "222": [{"group_id": "666", "group_name": "b", "member_count": 3}],
        "333": [{"group_id": "555", "group_name": "a", "member_count": 3}],
    }
    accounts = FakeAccounts(
        [("111", "aiocqhttp"), ("222", "aiocqhttp"), ("333", "aiocqhttp")]
    )
    svc = _service(store, roster, accounts=accounts)
    msg = await svc.block_group("555", "滥用", "10001", "command")
    assert await store.is_blacklisted("group", "555") is True
    assert roster.left == [("111", ["555"]), ("333", ["555"])]  # 所有在群账号退群
    assert "555" in msg


async def test_block_group_survives_offline_account(store) -> None:
    roster = FakeRoster()
    roster.groups_by_account = {
        "222": [{"group_id": "555", "group_name": "a", "member_count": 3}]
    }
    roster.fail_accounts = {"111"}
    accounts = FakeAccounts([("111", "aiocqhttp"), ("222", "aiocqhttp")])
    svc = _service(store, roster, accounts=accounts)
    await svc.block_group("555", "", "10001", "command")
    assert roster.left == [("222", ["555"])]  # 掉线账号跳过，不影响其余账号


async def test_block_group_leave_disabled(store) -> None:
    cfg = StewardConfig({"blacklist": {"on_block_group_leave": False}})
    roster = FakeRoster()
    roster.groups_by_account = {
        "111": [{"group_id": "555", "group_name": "a", "member_count": 3}]
    }
    svc = _service(store, roster, cfg=cfg, accounts=FakeAccounts([("111", "aiocqhttp")]))
    await svc.block_group("555", "", "10001", "command")
    assert roster.left == []
    assert await store.is_blacklisted("group", "555") is True


async def test_unblock(store) -> None:
    svc = _service(store, FakeRoster())
    await svc.block_group("555", "", "10001", "command")
    assert await svc.unblock("group", "555", "10001", "command") is True
    assert await store.is_blacklisted("group", "555") is False
    assert await svc.unblock("group", "555", "10001", "command") is False  # 幂等
    logs = await store.list_audit(action="unblock")
    assert len(logs) == 1  # 仅真正移除时落审计


async def test_block_reason_truncated(store) -> None:
    svc = _service(store, FakeRoster())
    await svc.block_user("30003", "长" * 600, "10001", "command")
    rows = await store.list_black()
    assert len(rows[0].reason) <= 500  # COMMENT_LIMIT 截断（Global Constraints）


def test_format_blacklist_text() -> None:
    rows = [
        BlackRow(
            id=1, target_type="group", target_id="555",
            reason="滥用", operator="10001", source="abuse", created_at=0,
        ),
        BlackRow(
            id=2, target_type="user", target_id="30003",
            reason="", operator="auto", source="approval", created_at=0,
        ),
    ]
    text = format_blacklist_text(rows, page=1, page_size=30)
    assert "555" in text and "30003" in text and "abuse" in text
    assert format_blacklist_text([], page=1, page_size=30) == "黑名单为空。"
```

- [ ] Step 4.2 运行确认失败：

```bash
python -m pytest tests/test_blacklist.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.blacklist'`。

- [ ] Step 4.3 创建 `core/blacklist.py`（完整内容）：

```python
"""黑名单统一服务：所有入口（指令/LLM/WebUI/自动）收敛到此（DESIGN §8.2）。

- 幂等 upsert（重复拉黑刷新原因），黑名单为全局语义（跨 self_id，DESIGN §16.8）；
- block_group 连带退群 / block_user 连带删好友受 cfg.blacklist 开关控制；
- 拒绝拉黑 Bot 管理员与审批员（防自锁）；
- 全部写操作落 audit_log。
不 import astrbot；平台副作用经 RosterService（其内部走 client_getter）。
notifier 仅持引用：Plan 4 滥用风控路径经本服务拉黑后自行通知。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence

from .accounts import AccountRegistry
from .config import StewardConfig
from .notify import Notifier
from .roster import RosterError, RosterService
from .store import BlackRow, Store
from .texts import COMMENT_LIMIT, truncate_untrusted

logger = logging.getLogger(__name__)

AdminsGetter = Callable[[], Sequence[str]]
"""返回 Bot 全局管理员 ID 列表（main 绑定读全局配置 admins_id 的闭包）。"""


def format_blacklist_text(rows: list[BlackRow], page: int, page_size: int) -> str:
    """黑名单分页文本（纯函数，供指令/LLM 复用）。"""
    if not rows:
        return "黑名单为空。"
    size = max(page_size, 1)
    total_pages = max((len(rows) + size - 1) // size, 1)
    current = min(max(page, 1), total_pages)
    lines = [f"黑名单（第 {current}/{total_pages} 页，共 {len(rows)} 项）"]
    for row in rows[(current - 1) * size : current * size]:
        kind = "群" if row.target_type == "group" else "用户"
        reason = f"，原因：{row.reason}" if row.reason else ""
        lines.append(
            f"[{kind}] {row.target_id}（来源 {row.source}，操作人 {row.operator}{reason}）"
        )
    return "\n".join(lines)


class BlacklistService:
    """黑名单统一入口服务。"""

    def __init__(
        self,
        store: Store,
        cfg: StewardConfig,
        notifier: Notifier,
        roster: RosterService,
        admins_getter: AdminsGetter,
        *,
        accounts: AccountRegistry | None = None,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._roster = roster
        self._admins_getter = admins_getter
        self._accounts = accounts

    def is_protected_user(self, user_id: str) -> bool:
        """Bot 管理员 ∪ 审批员不允许拉黑（DESIGN §8.2 防自锁）。"""
        protected = {str(a) for a in self._admins_getter()}
        protected.update(str(a) for a in self._cfg.approval.approvers)
        return str(user_id) in protected

    async def _list_account_ids(self) -> list[str]:
        if self._accounts is None:
            logger.warning("BlacklistService 未注入 AccountRegistry，跳过连带动作")
            return []
        return [self_id for self_id, _ in await self._accounts.list_accounts()]

    async def block_group(self, group_id: str, reason: str, operator: str, source: str) -> str:
        """拉黑群（幂等）→ 开关开启时对所有在群账号退群 → 落审计。"""
        clean_reason = truncate_untrusted(reason, COMMENT_LIMIT)
        await self._store.upsert_black("group", group_id, clean_reason, operator, source)
        await self._store.add_audit(
            "block_group",
            group_id,
            json.dumps({"reason": clean_reason}, ensure_ascii=False),
            operator,
            source,
        )
        left_parts: list[str] = []
        if self._cfg.blacklist.on_block_group_leave:
            left_parts = await self._leave_group_everywhere(group_id)
        suffix = f"；连带退群：{'；'.join(left_parts)}" if left_parts else ""
        return f"已拉黑群 {group_id}{suffix}"

    async def _leave_group_everywhere(self, group_id: str) -> list[str]:
        """对所有仍在该群的账号退群，返回逐账号结果摘要（逐项容错）。"""
        parts: list[str] = []
        for self_id in await self._list_account_ids():
            try:
                groups = await self._roster.list_groups(self_id)
            except RosterError as exc:
                logger.warning("拉黑群连带退群：账号 %s 群列表不可用，跳过（%s）", self_id, exc)
                continue
            if not any(g["group_id"] == group_id for g in groups):
                continue
            result = await self._roster.leave_groups(self_id, [group_id])
            parts.append(f"账号 {self_id} {result.summary_text()}")
        return parts

    async def block_user(self, user_id: str, reason: str, operator: str, source: str) -> str:
        """拉黑用户（防自锁）→ 幂等 upsert → 可选连带删好友 → 落审计。"""
        if self.is_protected_user(user_id):
            return f"不能拉黑 {user_id}：该 ID 是 Bot 管理员或审批员（防自锁）。"
        clean_reason = truncate_untrusted(reason, COMMENT_LIMIT)
        await self._store.upsert_black("user", user_id, clean_reason, operator, source)
        await self._store.add_audit(
            "block_user",
            user_id,
            json.dumps({"reason": clean_reason}, ensure_ascii=False),
            operator,
            source,
        )
        deleted_parts: list[str] = []
        if self._cfg.blacklist.on_block_user_delete_friend:
            deleted_parts = await self._delete_friend_everywhere(user_id)
        suffix = f"；连带删好友：{'；'.join(deleted_parts)}" if deleted_parts else ""
        return f"已拉黑用户 {user_id}{suffix}"

    async def _delete_friend_everywhere(self, user_id: str) -> list[str]:
        parts: list[str] = []
        for self_id in await self._list_account_ids():
            try:
                friends = await self._roster.list_friends(self_id)
            except RosterError as exc:
                logger.warning(
                    "拉黑用户连带删好友：账号 %s 好友列表不可用，跳过（%s）", self_id, exc
                )
                continue
            if not any(f["user_id"] == user_id for f in friends):
                continue
            result = await self._roster.delete_friends(self_id, [user_id])
            parts.append(f"账号 {self_id} {result.summary_text()}")
        return parts

    async def unblock(self, target_type: str, target_id: str, operator: str, source: str) -> bool:
        """仅移除名单记录，不自动恢复任何关系（DESIGN §8.2）。"""
        removed = await self._store.remove_black(target_type, target_id)
        if removed:
            await self._store.add_audit(
                "unblock", f"{target_type}:{target_id}", "", operator, source
            )
        return removed
```

- [ ] Step 4.4 运行确认通过：

```bash
python -m pytest tests/test_blacklist.py -v
```

预期：`10 passed`。全量 `python -m pytest tests/ -v`，预期 `101 passed`。

- [ ] Step 4.5 提交：

```bash
git add core/blacklist.py tests/test_blacklist.py
git commit -m "feat: blacklist 统一拉黑服务（幂等/防自锁/连带动作/审计）"
```

---

### Task 5: core/approval.py + store 扩展 —— 审批域

**Files:**
- Create: `core/approval.py`
- Modify: `core/store.py`（仅追加 `count_user_rejections`，Plan 1 既有签名不动）
- Test: `tests/test_approval.py`、`tests/test_store.py`（末尾追加）

**Interfaces:**
- Consumes（签名来自 Plan 1 / Task 1 / Task 4，逐一核对不得自造）:
  - `Store.insert_request(*, kind, flag, user_id, nickname, group_id, group_name, comment, self_id, platform_id, expires_at, now=None) -> int`（含同源旧 pending 置 expired 去重）、`Store.get_request(request_id) -> RequestRow | None`、`Store.cas_claim_request(request_id, decided_by, *, now=None) -> RequestRow | None`、`Store.finalize_request(request_id, status, reason, *, now=None)`、`Store.list_requests(status=None, kind=None, page=1, page_size=30)`、`Store.expire_stale_requests(now) -> int`、`Store.is_blacklisted`、`Store.add_audit`（Plan 1）。
  - `texts.render(cfg, key, **params)`（模板 `approval_notice` 占位符：request_id/kind_text/nickname/user_id/group_name/group_id/comment/expire_hours；`approval_result`：request_id/action_text/operator/reason）、`texts.truncate_untrusted` + `NICKNAME_LIMIT/GROUP_NAME_LIMIT/COMMENT_LIMIT`（Plan 1）。
  - `Notifier.send_admin(text, category="general", *, escalate_to_admins=True)`（Plan 1 修订版；approval_result 必须传 `escalate_to_admins=False`）。
  - `FriendRequestEvent / GroupInviteEvent`（Task 1）。
  - `BlacklistService.block_user / block_group`（Task 4；经 `self.blacklist` 属性后注入，避免构造环）。
- Produces（main / Plan 5 按此消费）:
  - `KIND_FRIEND = "friend"`、`KIND_GROUP_INVITE = "group_invite"`、`KIND_TEXTS: dict[str, str]`、`ACTION_TEXTS: dict[str, str]`、`DECIDE_WORDS: dict[str, str]`、`APPLICANT_WELCOME_TEXT: str`、`APPLICANT_WELCOME_DELAY_SECONDS = 5.0`。
  - `@dataclass(frozen=True) class AutoDecision:` `action: str`（approve/reject/queue）、`reason: str`。
  - `def auto_decide(kind: str, user_id: str, group_id: str | None, is_black_user: bool, is_black_group: bool, group_count: int, cfg: StewardConfig) -> AutoDecision`——DESIGN §7.1 五级优先级纯函数。
  - `def parse_decide_command(args: str) -> tuple[str, int, str] | None`——解析"同意|拒绝|拉黑 <编号> [理由]"为 (action, request_id, reason)。
  - `def can_review(sender_id: str, approvers: Sequence[str | int], is_admin: bool) -> bool`。
  - `class ApprovalService:` `__init__(self, store: Store, cfg: StewardConfig, notifier: Notifier, client_getter: ClientGetter, *, clock: Callable[[], float] = time.time, welcome_delay: float = APPLICANT_WELCOME_DELAY_SECONDS)`——位置参数保持 `ApprovalService(store, cfg, notifier, client_getter)`；`clock/welcome_delay` 供测试注入。
    - 属性 `blacklist`（BlacklistService | None，默认 None，main.__init__ 注入；decide(block) 与熔断依赖，未注入时记 error 跳过连带动作）。
    - `async def handle_request(self, parsed: FriendRequestEvent | GroupInviteEvent, self_id: str, platform_id: str) -> None`。
    - `async def decide(self, request_id: int, action: Literal["approve", "reject", "block"], operator: str, source: str, reason: str = "") -> str`。
    - `async def list_pending_text(self, page: int = 1) -> str`。
    - `async def expire_stale(self) -> int`——调 `store.expire_stale_requests(now)`（§7.2 后台任务的服务入口，main 周期调用）。
    - `async def close(self) -> None`——取消挂起的延迟欢迎任务（terminate 生命周期）。
  - `Store.count_user_rejections(user_id: str) -> int`（本 Task 扩展；统计 status ∈ {rejected, blocked} 的行数，§7.1 熔断支撑）。

**Steps:**

#### Cycle 5A：store 扩展 count_user_rejections

- [ ] Step 5A.1 在 `tests/test_store.py` 末尾追加失败测试：

```python
# ---------------- Plan 2 扩展：count_user_rejections ----------------


async def test_count_user_rejections(store: Store) -> None:
    a = await store.insert_request(**_req_kwargs(user_id="u1", flag="f1"))
    b = await store.insert_request(
        **_req_kwargs(user_id="u1", flag="f2", kind="group_invite", group_id="g1")
    )
    c = await store.insert_request(**_req_kwargs(user_id="u2", flag="f3"))
    await store.finalize_request(a, "rejected", "")
    await store.finalize_request(b, "blocked", "")
    await store.finalize_request(c, "rejected", "")
    assert await store.count_user_rejections("u1") == 2  # rejected + blocked 都计入
    assert await store.count_user_rejections("u2") == 1
    assert await store.count_user_rejections("u9") == 0
```

- [ ] Step 5A.2 运行确认失败：

```bash
python -m pytest tests/test_store.py -v
```

预期：新增 1 个 FAILED（`AttributeError: 'Store' object has no attribute 'count_user_rejections'`），其余通过。

- [ ] Step 5A.3 在 `core/store.py` 的 `Store` 类 requests 方法区末尾（`expire_stale_requests` 之后）追加实现：

```python
    async def count_user_rejections(self, user_id: str) -> int:
        """Plan 2 扩展：统计某用户被拒/被拉黑的申请数（DESIGN §7.1 可选熔断）。"""
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM requests "
            "WHERE user_id = ? AND status IN ('rejected', 'blocked')",
            (user_id,),
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0
```

- [ ] Step 5A.4 运行确认通过：`python -m pytest tests/test_store.py -v`，预期 `22 passed`；全量 `python -m pytest tests/ -v`，预期 `102 passed`。

- [ ] Step 5A.5 提交：

```bash
git add core/store.py tests/test_store.py
git commit -m "feat: store 增加 count_user_rejections（审批熔断支撑）"
```

#### Cycle 5B：纯决策函数 auto_decide + 指令解析助手

- [ ] Step 5B.1 写失败测试 `tests/test_approval.py`（初始内容）：

```python
"""core/approval.py 单元测试：自动决策 / 队列与通知 / 人工裁决（DESIGN §7）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.approval import (
    ApprovalService,
    AutoDecision,
    auto_decide,
    can_review,
    parse_decide_command,
)
from core.config import StewardConfig
from core.events import FriendRequestEvent, GroupInviteEvent
from core.store import Store


def test_auto_decide_priority_1_global_reject() -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True, "auto_agree_friend": True}})
    decision = auto_decide("friend", "u1", None, False, False, 0, cfg)
    assert decision.action == "reject"  # 全局拒绝优先于全局同意（§7.1 第 1 级）


def test_auto_decide_priority_2_blacklist() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True, "auto_agree_group": True}})
    assert auto_decide("friend", "u1", None, True, False, 0, cfg).action == "reject"
    assert auto_decide("group_invite", "u1", "g1", False, True, 0, cfg).action == "reject"
    # 邀请人在黑名单同样拒绝（§7.1：群邀请查 group 与邀请人 user）
    assert auto_decide("group_invite", "u1", "g1", True, False, 0, cfg).action == "reject"


def test_auto_decide_priority_3_capacity() -> None:
    cfg = StewardConfig(
        {"risk": {"max_group_capacity": 5}, "approval": {"auto_agree_group": True}}
    )
    assert auto_decide("group_invite", "u1", "g1", False, False, 5, cfg).action == "reject"
    assert auto_decide("group_invite", "u1", "g1", False, False, 4, cfg).action == "approve"
    # 0=不限；容量风控只作用于群邀请
    cfg0 = StewardConfig(
        {"risk": {"max_group_capacity": 0}, "approval": {"auto_agree_group": True}}
    )
    assert auto_decide("group_invite", "u1", "g1", False, False, 999, cfg0).action == "approve"
    cfg_friend = StewardConfig(
        {"risk": {"max_group_capacity": 1}, "approval": {"auto_agree_friend": True}}
    )
    assert auto_decide("friend", "u1", None, False, False, 99, cfg_friend).action == "approve"


def test_auto_decide_priority_4_agree_and_5_queue() -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg).action == "approve"
    default = auto_decide("friend", "u1", None, False, False, 0, StewardConfig({}))
    assert default == AutoDecision(action="queue", reason="")


def test_auto_decide_reject_reason_is_human_readable() -> None:
    cfg = StewardConfig({"approval": {"auto_reject_friend": True}})
    assert auto_decide("friend", "u1", None, False, False, 0, cfg).reason != ""


def test_parse_decide_command() -> None:
    assert parse_decide_command("同意 3") == ("approve", 3, "")
    assert parse_decide_command("拒绝 12 看着不像好人") == ("reject", 12, "看着不像好人")
    assert parse_decide_command("拉黑 7 广告机") == ("block", 7, "广告机")
    assert parse_decide_command("同意 abc") is None
    assert parse_decide_command("驳回 3") is None
    assert parse_decide_command("") is None
    assert parse_decide_command("同意") is None


def test_can_review() -> None:
    assert can_review("10001", ["10001"], is_admin=False) is True
    assert can_review("10002", ["10001"], is_admin=True) is True
    assert can_review("10002", ["10001"], is_admin=False) is False
    assert can_review("10001", [10001], is_admin=False) is True  # 兼容 int 配置项
```

- [ ] Step 5B.2 运行确认失败：

```bash
python -m pytest tests/test_approval.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.approval'`。

- [ ] Step 5B.3 创建 `core/approval.py`（本 Cycle 的完整内容）：

```python
"""审批域：自动规则决策 + 待审队列 + set_*_request 执行（DESIGN §7）。

- auto_decide 为纯决策函数（输入状态 → AutoDecision，可单测，DESIGN §4 分层原则）；
- 副作用（调 API/写库/通知）集中在 ApprovalService（Cycle 5C/5D 交付）；
- 执行流程 CAS 认领（§4.3）：pending → processing → 终态 / 回滚 pending；
- flag 只存库，不进任何消息或日志正文（DESIGN §5）。
不 import astrbot；平台调用经 client_getter（返回 CQHttp 或 None）注入。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from . import texts
from .config import StewardConfig
from .events import FriendRequestEvent, GroupInviteEvent
from .notify import Notifier
from .store import RequestRow, Store

logger = logging.getLogger(__name__)

ClientGetter = Callable[[str], Any]
"""client_getter(self_id) -> CQHttp | None；None 表示目标账号当前不可用。"""

KIND_FRIEND = "friend"
KIND_GROUP_INVITE = "group_invite"
KIND_TEXTS: dict[str, str] = {KIND_FRIEND: "好友申请", KIND_GROUP_INVITE: "群邀请"}
ACTION_TEXTS: dict[str, str] = {"approve": "同意", "reject": "拒绝", "block": "拉黑"}
DECIDE_WORDS: dict[str, str] = {"同意": "approve", "拒绝": "reject", "拉黑": "block"}

APPLICANT_WELCOME_TEXT = "你的好友申请已通过，现在可以直接和我对话啦。"
APPLICANT_WELCOME_DELAY_SECONDS = 5.0


@dataclass(frozen=True)
class AutoDecision:
    """自动决策结果：action ∈ approve/reject/queue，reason 为人可读原因。"""

    action: str
    reason: str


def auto_decide(
    kind: str,
    user_id: str,
    group_id: str | None,
    is_black_user: bool,
    is_black_group: bool,
    group_count: int,
    cfg: StewardConfig,
) -> AutoDecision:
    """DESIGN §7.1 五级优先级（含群邀请前置容量风控）。纯函数。"""
    is_invite = kind == KIND_GROUP_INVITE
    # 1. 全局拒绝
    if (kind == KIND_FRIEND and cfg.approval.auto_reject_friend) or (
        is_invite and cfg.approval.auto_reject_group
    ):
        return AutoDecision("reject", "配置了全局拒绝")
    # 2. 黑名单（好友申请查 user；群邀请查 group 与邀请人 user）
    if is_black_user:
        return AutoDecision("reject", f"用户 {user_id} 在黑名单中")
    if is_invite and is_black_group:
        return AutoDecision("reject", f"群 {group_id} 在黑名单中")
    # 3. 群邀请前置容量风控（v2 前移：避免同意→入群→风控退群→再邀请死循环）
    capacity = cfg.risk.max_group_capacity
    if is_invite and capacity > 0 and group_count >= capacity:
        return AutoDecision("reject", f"已加群数 {group_count} 达到容量上限 {capacity}")
    # 4. 全局同意
    if (kind == KIND_FRIEND and cfg.approval.auto_agree_friend) or (
        is_invite and cfg.approval.auto_agree_group
    ):
        return AutoDecision("approve", "配置了全局同意")
    # 5. 入待审队列
    return AutoDecision("queue", "")


def parse_decide_command(args: str) -> tuple[str, int, str] | None:
    """解析 `审批 同意|拒绝|拉黑 <编号> [理由]` 的参数部分；非法返回 None。"""
    parts = args.strip().split(maxsplit=2)
    if len(parts) < 2 or parts[0] not in DECIDE_WORDS or not parts[1].isdigit():
        return None
    reason = parts[2].strip() if len(parts) == 3 else ""
    return DECIDE_WORDS[parts[0]], int(parts[1]), reason


def can_review(sender_id: str, approvers: Sequence[str | int], is_admin: bool) -> bool:
    """待审/审批权限：审批员 ∪ Bot 全局管理员（DESIGN §7.2 / §8.1）。"""
    return is_admin or str(sender_id) in {str(a) for a in approvers}
```

- [ ] Step 5B.4 运行确认通过：`python -m pytest tests/test_approval.py -v`，预期 `7 passed`；全量预期 `109 passed`。

- [ ] Step 5B.5 提交：

```bash
git add core/approval.py tests/test_approval.py
git commit -m "feat: approval 纯决策 auto_decide 与指令解析助手"
```

#### Cycle 5C：ApprovalService.handle_request（入队/通知/自动执行）

- [ ] Step 5C.1 在 `tests/test_approval.py` 末尾追加失败测试（含共享 fakes，后续 Cycle 复用）：

```python
# ---------------- ApprovalService fakes ----------------


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.stranger_names: dict[int, str] = {}
        self.group_names: dict[int, str] = {}
        self.group_list: list[dict] = []
        self.fail_actions: set[str] = set()

    async def call_action(self, action: str, **params):
        self.calls.append((action, params))
        if action in self.fail_actions:
            raise RuntimeError(f"{action} failed")
        if action == "get_stranger_info":
            return {"nickname": self.stranger_names.get(params["user_id"], "")}
        if action == "get_group_info":
            return {"group_name": self.group_names.get(params["group_id"], "")}
        if action == "get_group_list":
            return self.group_list
        return {}


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text, escalate_to_admins))


class FakeBlacklist:
    def __init__(self) -> None:
        self.blocked_users: list[str] = []
        self.blocked_groups: list[str] = []

    async def block_user(self, user_id: str, reason: str, operator: str, source: str) -> str:
        self.blocked_users.append(user_id)
        return f"已拉黑用户 {user_id}"

    async def block_group(self, group_id: str, reason: str, operator: str, source: str) -> str:
        self.blocked_groups.append(group_id)
        return f"已拉黑群 {group_id}"


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


def _make_service(store, client, *, cfg=None, clock=None):
    notifier = FakeNotifier()
    svc = ApprovalService(
        store,
        cfg or StewardConfig({}),
        notifier,
        lambda self_id: client,
        clock=clock or (lambda: 1_000_000.0),
        welcome_delay=0.0,
    )
    svc.blacklist = FakeBlacklist()
    return svc, notifier


# ---------------- handle_request ----------------


async def test_handle_request_queues_and_notifies(store) -> None:
    client = FakeClient()
    client.stranger_names[30003] = "小明"
    svc, notifier = _make_service(store, client)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="加个好友", flag="fg-1"),
        "111",
        "aiocqhttp",
    )
    rows = await store.list_requests(status="pending")
    assert len(rows) == 1
    assert rows[0].nickname == "小明"
    assert rows[0].flag == "fg-1"
    assert rows[0].self_id == "111" and rows[0].platform_id == "aiocqhttp"
    assert len(notifier.sent) == 1
    category, text, escalate = notifier.sent[0]
    assert category == "approval"
    assert escalate is True  # 待审通知可兜底到 Bot 管理员
    assert "小明" in text and "30003" in text and f"#{rows[0].id}" in text
    assert "fg-1" not in text  # flag 不进任何消息（DESIGN §5）


async def test_handle_request_renotify_cooldown(store) -> None:
    client = FakeClient()
    now = {"t": 1000.0}
    svc, notifier = _make_service(store, client, clock=lambda: now["t"])
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )
    now["t"] += 60  # 冷却期内（默认 renotify_cooldown_minutes=30）
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-2"), "111", "aiocqhttp"
    )
    assert len(notifier.sent) == 1  # 只更新记录不重复通知（§7.1）
    rows = await store.list_requests(status="pending")
    assert len(rows) == 1 and rows[0].flag == "fg-2"  # 旧行已 expired，新 flag 生效
    now["t"] += 31 * 60  # 冷却过期
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-3"), "111", "aiocqhttp"
    )
    assert len(notifier.sent) == 2


async def test_handle_request_auto_approve_calls_api(store) -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    client = FakeClient()
    svc, notifier = _make_service(store, client, cfg=cfg)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )
    assert "set_friend_add_request" in [a for a, _ in client.calls]
    row = (await store.list_requests(status="approved"))[0]
    assert row.decided_by == "auto"  # §7.1 自动决策同样落 requests
    assert notifier.sent == []  # 自动通过不发待审通知
    logs = await store.list_audit(action="approval_auto_approve")
    assert len(logs) == 1 and logs[0].source == "auto"


async def test_handle_request_blacklist_reject(store) -> None:
    await store.upsert_black("group", "555", "", "10001", "manual")
    client = FakeClient()
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )
    params = dict(client.calls)  # action -> params（取最后一次）
    assert "set_group_add_request" in params
    assert params["set_group_add_request"]["approve"] is False
    assert params["set_group_add_request"]["sub_type"] == "invite"
    row = (await store.list_requests(status="rejected"))[0]
    assert row.decided_by == "auto"


async def test_handle_request_capacity_precheck(store) -> None:
    cfg = StewardConfig({"risk": {"max_group_capacity": 1}})
    client = FakeClient()
    client.group_list = [{"group_id": 1}]
    svc, _ = _make_service(store, client, cfg=cfg)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-1"), "111", "aiocqhttp"
    )
    assert len(await store.list_requests(status="rejected")) == 1  # §7.1 第 3 级前置容量风控


async def test_handle_request_api_failure_marks_failed(store) -> None:
    cfg = StewardConfig({"approval": {"auto_agree_friend": True}})
    client = FakeClient()
    client.fail_actions.add("set_friend_add_request")
    svc, _ = _make_service(store, client, cfg=cfg)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="", flag="fg-1"), "111", "aiocqhttp"
    )
    assert len(await store.list_requests(status="failed")) == 1


async def test_handle_request_untrusted_text_truncated(store) -> None:
    client = FakeClient()
    client.stranger_names[30003] = "名" * 300
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        FriendRequestEvent(user_id="30003", comment="评" * 600, flag="fg-1"),
        "111",
        "aiocqhttp",
    )
    row = (await store.list_requests(status="pending"))[0]
    assert len(row.nickname) <= 200 and len(row.comment) <= 500  # 入库前截断（DESIGN §5）
```

- [ ] Step 5C.2 运行确认失败：

```bash
python -m pytest tests/test_approval.py -v
```

预期：新增 7 个 FAILED（`AttributeError: 'ApprovalService' object has no attribute ...` 或 `NameError: name 'ApprovalService' is not defined`——取决于导入路径；若为 ImportError 属同类失败）。

- [ ] Step 5C.3 在 `core/approval.py` 末尾追加 `ApprovalService`（本 Cycle 交付构造器 + handle_request 链路）：

```python
class ApprovalService:
    """审批执行服务：入队/通知/自动执行/人工裁决（DESIGN §7）。"""

    def __init__(
        self,
        store: Store,
        cfg: StewardConfig,
        notifier: Notifier,
        client_getter: ClientGetter,
        *,
        clock: Callable[[], float] = time.time,
        welcome_delay: float = APPLICANT_WELCOME_DELAY_SECONDS,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._client_getter = client_getter
        self._clock = clock
        self._welcome_delay = welcome_delay
        self._last_notified: dict[tuple[str, str, str, str], float] = {}
        self._tasks: set[asyncio.Task] = set()
        # BlacklistService，由 main.__init__ 注入（避免构造环）；
        # 未注入时 decide(block)/熔断记 error 并跳过连带拉黑。
        self.blacklist: Any = None

    async def close(self) -> None:
        """取消挂起的延迟任务（terminate 生命周期，DESIGN §4.3）。"""
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # ---------------- 入队与自动执行 ----------------

    async def handle_request(
        self,
        parsed: FriendRequestEvent | GroupInviteEvent,
        self_id: str,
        platform_id: str,
    ) -> None:
        """处理原始申请事件：auto_decide → 自动执行 或 入队+通知（§7.1）。"""
        kind = KIND_FRIEND if isinstance(parsed, FriendRequestEvent) else KIND_GROUP_INVITE
        group_id = parsed.group_id if isinstance(parsed, GroupInviteEvent) else None
        is_black_user = await self._store.is_blacklisted("user", parsed.user_id)
        is_black_group = bool(group_id) and await self._store.is_blacklisted(
            "group", group_id or ""
        )
        group_count = await self._count_groups(self_id) if kind == KIND_GROUP_INVITE else 0
        decision = auto_decide(
            kind, parsed.user_id, group_id, is_black_user, is_black_group, group_count, self._cfg
        )
        nickname, group_name = await self._enrich(parsed, self_id)
        now = int(self._clock())
        request_id = await self._store.insert_request(
            kind=kind,
            flag=parsed.flag,
            user_id=parsed.user_id,
            nickname=nickname,
            group_id=group_id,
            group_name=group_name,
            comment=texts.truncate_untrusted(
                getattr(parsed, "comment", ""), texts.COMMENT_LIMIT
            ),
            self_id=self_id,
            platform_id=platform_id,
            expires_at=now + self._cfg.approval.flag_ttl_hours * 3600,
            now=now,
        )
        row = await self._store.get_request(request_id)
        if row is None:  # 理论不可达，防御
            return
        if decision.action == "queue":
            await self._notify_pending(row)
            return
        await self._execute_auto(row, decision)

    async def _count_groups(self, self_id: str) -> int:
        """容量风控探测；失败按 0 计（探测类失败跳过该项，DESIGN §9.2/§14）。"""
        client = self._client_getter(self_id)
        if client is None:
            return 0
        try:
            groups = await client.call_action("get_group_list", self_id=int(self_id))
            return len(groups or [])
        except Exception as exc:  # noqa: BLE001
            logger.warning("get_group_list 失败，容量风控跳过：self_id=%s err=%s", self_id, exc)
            return 0

    async def _enrich(
        self, parsed: FriendRequestEvent | GroupInviteEvent, self_id: str
    ) -> tuple[str, str]:
        """拉取昵称/群名（逐项容错，失败留空）；返回值已截断净化。"""
        client = self._client_getter(self_id)
        nickname = ""
        group_name = ""
        if client is not None:
            try:
                info = await client.call_action(
                    "get_stranger_info", user_id=int(parsed.user_id), self_id=int(self_id)
                )
                nickname = str((info or {}).get("nickname", ""))
            except Exception as exc:  # noqa: BLE001
                logger.warning("get_stranger_info 失败：%s", exc)
            if isinstance(parsed, GroupInviteEvent):
                try:
                    info = await client.call_action(
                        "get_group_info", group_id=int(parsed.group_id), self_id=int(self_id)
                    )
                    group_name = str((info or {}).get("group_name", ""))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("get_group_info 失败：%s", exc)
        return (
            texts.truncate_untrusted(nickname, texts.NICKNAME_LIMIT),
            texts.truncate_untrusted(group_name, texts.GROUP_NAME_LIMIT),
        )

    async def _notify_pending(self, row: RequestRow) -> None:
        """待审通知：模板 approval_notice；同源冷却内不重复通知（§7.1 去重）。"""
        key = (row.kind, row.user_id, row.group_id or "", row.self_id)
        now = self._clock()
        cooldown = self._cfg.approval.renotify_cooldown_minutes * 60
        last = self._last_notified.get(key)
        if last is not None and now - last < cooldown:
            logger.info("待审通知冷却中，跳过：%s", key)
            return
        self._last_notified[key] = now
        text = texts.render(
            self._cfg,
            "approval_notice",
            request_id=row.id,
            kind_text=KIND_TEXTS[row.kind],
            nickname=row.nickname or "未知",
            user_id=row.user_id,
            group_name=row.group_name or "-",
            group_id=row.group_id or "-",
            comment=row.comment or "-",
            expire_hours=self._cfg.approval.flag_ttl_hours,
        )
        await self._notifier.send_admin(text, category="approval")

    async def _execute_auto(self, row: RequestRow, decision: AutoDecision) -> None:
        """自动同意/拒绝：CAS 认领 → 调 API → 落终态与审计（decided_by='auto'）。"""
        claimed = await self._store.cas_claim_request(row.id, "auto", now=int(self._clock()))
        if claimed is None:
            return
        approve = decision.action == "approve"
        error = await self._call_set_request(claimed, approve, decision.reason)
        status = ("approved" if approve else "rejected") if error is None else "failed"
        reason = decision.reason if error is None else f"{decision.reason}；执行失败：{error}"
        await self._store.finalize_request(row.id, status, reason, now=int(self._clock()))
        await self._store.add_audit(
            f"approval_auto_{decision.action}",
            self._request_target(claimed),
            json.dumps({"reason": decision.reason}, ensure_ascii=False),
            "auto",
            "auto",
        )
        if status == "rejected":
            await self._maybe_auto_block(claimed.user_id)

    async def _call_set_request(self, row: RequestRow, approve: bool, reason: str) -> str | None:
        """用行内 self_id 调 set_*_request（§7.2）；成功返回 None，失败返回原因。"""
        client = self._client_getter(row.self_id)
        if client is None:
            return f"账号 {row.self_id} 不在线"
        try:
            if row.kind == KIND_FRIEND:
                await client.call_action(
                    "set_friend_add_request",
                    flag=row.flag,
                    approve=approve,
                    self_id=int(row.self_id),
                )
            else:
                await client.call_action(
                    "set_group_add_request",
                    flag=row.flag,
                    sub_type="invite",
                    approve=approve,
                    reason="" if approve else reason,
                    self_id=int(row.self_id),
                )
            return None
        except Exception as exc:  # noqa: BLE001 - 平台调用统一容错（DESIGN §14）
            logger.error("set_*_request 失败：request_id=%s err=%s", row.id, exc)
            return str(exc)

    def _request_target(self, row: RequestRow) -> str:
        if row.kind == KIND_FRIEND:
            return f"user:{row.user_id}"
        return f"group:{row.group_id}(inviter:{row.user_id})"

    async def _maybe_auto_block(self, user_id: str) -> None:
        """§7.1 可选熔断：累计被拒达到阈值自动拉黑（默认 0=关闭）。"""
        threshold = self._cfg.approval.auto_block_after_rejects
        if threshold <= 0:
            return
        if self.blacklist is None:
            logger.error("ApprovalService.blacklist 未注入，熔断跳过：user=%s", user_id)
            return
        count = await self._store.count_user_rejections(user_id)
        if count >= threshold:
            await self.blacklist.block_user(
                user_id, f"累计被拒 {count} 次，自动拉黑", "auto", "approval"
            )
```

- [ ] Step 5C.4 运行确认通过：`python -m pytest tests/test_approval.py -v`，预期 `14 passed`；全量预期 `116 passed`。

- [ ] Step 5C.5 提交：

```bash
git add core/approval.py tests/test_approval.py
git commit -m "feat: approval 申请入队与自动执行（去重冷却/截断净化）"
```

#### Cycle 5D：decide 人工裁决 + list_pending_text + expire_stale + 回执

- [ ] Step 5D.1 在 `tests/test_approval.py` 末尾追加失败测试：

```python
# ---------------- decide / list_pending_text / expire_stale ----------------


async def _queue_friend(svc, store, *, user_id="30003", flag="fg-1") -> int:
    await svc.handle_request(
        FriendRequestEvent(user_id=user_id, comment="", flag=flag), "111", "aiocqhttp"
    )
    return (await store.list_requests(status="pending"))[0].id


async def test_decide_approve_success(store) -> None:
    client = FakeClient()
    svc, notifier = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "同意" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "approved" and row.decided_by == "10001"
    params = dict(client.calls)
    assert params["set_friend_add_request"] == {"flag": "fg-1", "approve": True, "self_id": 111}
    # approval_result 回执：仅投递审批群/审批员，不兜底到全局管理员（Plan 1 Handoff）
    assert any(
        cat == "approval" and "已同意" in text and escalate is False
        for cat, text, escalate in notifier.sent
    )
    logs = await store.list_audit(action="approval_approve")
    assert len(logs) == 1 and logs[0].source == "command"


async def test_decide_double_claim(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    second = await svc.decide(rid, "reject", "10002", "command")
    assert "已被" in second  # CAS 认领失败（DESIGN §4.3 / §15 并发用例）


async def test_decide_not_found(store) -> None:
    svc, _ = _make_service(store, FakeClient())
    assert "不存在" in await svc.decide(999, "approve", "10001", "command")


async def test_decide_expired(store) -> None:
    client = FakeClient()
    now = {"t": 1000.0}
    svc, _ = _make_service(store, client, clock=lambda: now["t"])
    rid = await _queue_friend(svc, store)
    now["t"] += 73 * 3600  # 超过 flag_ttl_hours=72
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "过期" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "expired"
    assert "set_friend_add_request" not in dict(client.calls)  # 不再调用 API


async def test_decide_client_offline_rolls_back(store) -> None:
    svc, _ = _make_service(store, None)  # client_getter 恒返回 None
    rid = await _queue_friend(svc, store)
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "不在线" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "pending"  # 回滚，可再次认领（§7.2）
    retry = await svc.decide(rid, "approve", "10001", "command")
    assert "不在线" in retry


async def test_decide_api_failure_marks_failed(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    client.fail_actions.add("set_friend_add_request")
    result = await svc.decide(rid, "approve", "10001", "command")
    assert "失败" in result
    row = await store.get_request(rid)
    assert row is not None and row.status == "failed"


async def test_decide_block_friend_blacklists_user(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    result = await svc.decide(rid, "block", "10001", "command", reason="广告机")
    row = await store.get_request(rid)
    assert row is not None and row.status == "blocked"
    assert svc.blacklist.blocked_users == ["30003"]  # 拉黑 = 拒绝 + 黑名单（§7.2）
    params = dict(client.calls)
    assert params["set_friend_add_request"]["approve"] is False
    assert "拉黑" in result


async def test_decide_block_group_invite_blacklists_group(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    await svc.handle_request(
        GroupInviteEvent(user_id="30003", group_id="555", flag="fg-9"), "111", "aiocqhttp"
    )
    rid = (await store.list_requests(status="pending"))[0].id
    await svc.decide(rid, "block", "10001", "command")
    assert svc.blacklist.blocked_groups == ["555"]
    assert svc.blacklist.blocked_users == []  # 群邀请拉黑对象是群；邀请人另用「拉黑用户」


async def test_auto_block_after_rejects(store) -> None:
    cfg = StewardConfig({"approval": {"auto_block_after_rejects": 2}})
    client = FakeClient()
    svc, _ = _make_service(store, client, cfg=cfg)
    rid1 = await _queue_friend(svc, store, flag="f1")
    await svc.decide(rid1, "reject", "10001", "command")
    assert svc.blacklist.blocked_users == []  # 1 次未达阈值
    rid2 = await _queue_friend(svc, store, flag="f2")
    await svc.decide(rid2, "reject", "10001", "command")
    assert svc.blacklist.blocked_users == ["30003"]  # 达阈值自动拉黑（§7.1 熔断）


async def test_notify_applicant_welcome(store) -> None:
    cfg = StewardConfig({"approval": {"notify_applicant": True}})
    client = FakeClient()
    svc, _ = _make_service(store, client, cfg=cfg)  # welcome_delay=0 → 同步投递（测试确定性）
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    params = dict(client.calls)
    assert "send_private_msg" in params
    assert params["send_private_msg"]["user_id"] == 30003


async def test_notify_applicant_disabled_by_default(store) -> None:
    client = FakeClient()
    svc, _ = _make_service(store, client)
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    assert "send_private_msg" not in dict(client.calls)  # v2 默认 false（§7.2）


async def test_close_cancels_delayed_welcome(store) -> None:
    cfg = StewardConfig({"approval": {"notify_applicant": True}})
    client = FakeClient()
    svc = ApprovalService(
        store, cfg, FakeNotifier(), lambda s: client, clock=lambda: 1000.0, welcome_delay=60.0
    )
    svc.blacklist = FakeBlacklist()
    rid = await _queue_friend(svc, store)
    await svc.decide(rid, "approve", "10001", "command")
    await svc.close()  # 取消挂起的延迟欢迎任务（terminate 生命周期）
    assert "send_private_msg" not in dict(client.calls)


async def test_list_pending_text(store) -> None:
    client = FakeClient()
    client.stranger_names[30003] = "小明"
    now = {"t": 1000.0}
    svc, _ = _make_service(store, client, clock=lambda: now["t"])
    assert await svc.list_pending_text() == "当前没有待审申请。"
    await _queue_friend(svc, store)
    await svc.handle_request(
        GroupInviteEvent(user_id="40004", group_id="555", flag="fg-2"), "111", "aiocqhttp"
    )
    text = await svc.list_pending_text(page=1)
    assert "小明" in text and "555" in text and "剩余" in text
    assert "fg-" not in text  # flag 不进任何消息


async def test_expire_stale(store) -> None:
    client = FakeClient()
    now = {"t": 1000.0}
    svc, _ = _make_service(store, client, clock=lambda: now["t"])
    await _queue_friend(svc, store)
    now["t"] += 73 * 3600
    assert await svc.expire_stale() == 1  # §7.2 后台任务入口
    assert await store.list_requests(status="pending") == []
```

- [ ] Step 5D.2 运行确认失败：`python -m pytest tests/test_approval.py -v`，预期新增 14 个 FAILED（`AttributeError: 'ApprovalService' object has no attribute 'decide'`）。

- [ ] Step 5D.3 在 `core/approval.py` 的 `ApprovalService` 类末尾追加实现：

```python
    # ---------------- 人工裁决 ----------------

    async def decide(
        self,
        request_id: int,
        action: Literal["approve", "reject", "block"],
        operator: str,
        source: str,
        reason: str = "",
    ) -> str:
        """人工/LLM/WebUI 裁决统一入口，返回人可读结果（§7.2）。"""
        claimed = await self._store.cas_claim_request(
            request_id, operator, now=int(self._clock())
        )
        if claimed is None:
            return await self._describe_unclaimable(request_id)
        now = int(self._clock())
        if now > claimed.expires_at:
            await self._store.finalize_request(request_id, "expired", "认领时已过期", now=now)
            return f"审批 #{request_id} 已过期（flag 失效），未执行任何操作。"
        if self._client_getter(claimed.self_id) is None:
            await self._store.finalize_request(request_id, "pending", "", now=now)
            return f"账号 {claimed.self_id} 当前不在线，审批 #{request_id} 已放回待审，稍后再试。"
        error = await self._call_set_request(claimed, action == "approve", reason)
        if error is not None:
            await self._store.finalize_request(request_id, "failed", error, now=now)
            return f"审批 #{request_id} 执行失败：{error}"
        return await self._finalize_success(claimed, action, operator, source, reason)

    async def _describe_unclaimable(self, request_id: int) -> str:
        row = await self._store.get_request(request_id)
        if row is None:
            return f"审批 #{request_id} 不存在。"
        return f"审批 #{request_id} 已被 {row.decided_by or '系统'} 处理（当前状态：{row.status}）。"

    async def _finalize_success(
        self, row: RequestRow, action: str, operator: str, source: str, reason: str
    ) -> str:
        now = int(self._clock())
        status = {"approve": "approved", "reject": "rejected", "block": "blocked"}[action]
        await self._store.finalize_request(row.id, status, reason, now=now)
        await self._store.add_audit(
            f"approval_{action}",
            self._request_target(row),
            json.dumps({"reason": reason}, ensure_ascii=False),
            operator,
            source,
        )
        action_text = ACTION_TEXTS[action]
        # 回执仅投递审批群/审批员，不兜底到全局管理员（Plan 1 Handoff / §7.2）
        await self._notifier.send_admin(
            texts.render(
                self._cfg,
                "approval_result",
                request_id=row.id,
                action_text=action_text,
                operator=operator,
                reason=reason,
            ),
            category="approval",
            escalate_to_admins=False,
        )
        if action == "block":
            await self._block_request_target(row, operator, reason)
        if action == "reject":
            await self._maybe_auto_block(row.user_id)
        if (
            action == "approve"
            and row.kind == KIND_FRIEND
            and self._cfg.approval.notify_applicant
        ):
            await self._schedule_welcome(row)
        target = row.nickname or row.user_id if row.kind == KIND_FRIEND else row.group_id
        return f"审批 #{row.id} 已{action_text}（{KIND_TEXTS[row.kind]}：{target}）。"

    async def _block_request_target(self, row: RequestRow, operator: str, reason: str) -> None:
        """拉黑 = 拒绝 + 黑名单（source=approval，§7.2）。

        好友申请拉黑申请人；群邀请拉黑目标群（邀请人可另用「拉黑用户」处理）。
        """
        if self.blacklist is None:
            logger.error("ApprovalService.blacklist 未注入，跳过连带拉黑：request_id=%s", row.id)
            return
        block_reason = reason or f"审批 #{row.id} 拉黑"
        if row.kind == KIND_FRIEND:
            await self.blacklist.block_user(row.user_id, block_reason, operator, "approval")
        else:
            await self.blacklist.block_group(row.group_id or "", block_reason, operator, "approval")

    # ---------------- 申请人回执（§7.2，默认关闭） ----------------

    async def _schedule_welcome(self, row: RequestRow) -> None:
        """好友申请同意后延迟私聊欢迎语；失败仅记日志（好友关系建立有延迟）。

        welcome_delay<=0 时同步执行（测试确定性）；否则创建受管延迟任务。
        文案为内置常量：texts 模板集已随 Plan 1 冻结为 22 个 key，
        自定义欢迎语留待后续版本扩展模板时提供。
        """
        if self._welcome_delay <= 0:
            await self._send_welcome(row)
            return
        task = asyncio.create_task(self._delayed_welcome(row))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _delayed_welcome(self, row: RequestRow) -> None:
        await asyncio.sleep(self._welcome_delay)
        await self._send_welcome(row)

    async def _send_welcome(self, row: RequestRow) -> None:
        client = self._client_getter(row.self_id)
        if client is None:
            logger.info("欢迎语投递跳过：账号 %s 不在线", row.self_id)
            return
        try:
            await client.call_action(
                "send_private_msg",
                user_id=int(row.user_id),
                message=APPLICANT_WELCOME_TEXT,
                self_id=int(row.self_id),
            )
        except Exception as exc:  # noqa: BLE001 - 拒绝场景不可达、失败仅记日志（§7.2）
            logger.info("欢迎语投递失败（可忽略）：%s", exc)

    # ---------------- 查询与后台入口 ----------------

    async def list_pending_text(self, page: int = 1) -> str:
        """待审清单分页文本，含剩余有效期（§7.2）。不含 flag。"""
        rows = await self._store.list_requests(
            status="pending", page=page, page_size=self._cfg.output.page_size
        )
        if not rows:
            return "当前没有待审申请。" if page <= 1 else f"第 {page} 页没有待审申请。"
        now = self._clock()
        lines = [f"待审申请（第 {page} 页）："]
        for row in rows:
            remaining = max(int((row.expires_at - now) // 3600), 0)
            body = f"#{row.id} {KIND_TEXTS[row.kind]} {row.nickname or '未知'}（{row.user_id}）"
            if row.kind == KIND_GROUP_INVITE:
                body += f" → 群 {row.group_name or '-'}（{row.group_id}）"
            lines.append(f"{body}，剩余 {remaining} 小时")
        lines.append("回复「审批 同意/拒绝/拉黑 <编号> [理由]」处理。")
        return "\n".join(lines)

    async def expire_stale(self) -> int:
        """把已过 expires_at 的 pending 批量置 expired（§7.2 后台任务入口）。"""
        return await self._store.expire_stale_requests(int(self._clock()))
```

- [ ] Step 5D.4 运行确认通过：`python -m pytest tests/test_approval.py -v`，预期 `28 passed`（7+7+14）；全量 `python -m pytest tests/ -v`，预期 `130 passed`。

- [ ] Step 5D.5 提交：

```bash
git add core/approval.py tests/test_approval.py
git commit -m "feat: approval 人工裁决 decide 与待审清单（CAS/回滚/熔断/回执）"
```

---

### Task 6: main.py 增量 —— 装配、分流器与管理指令

**Files:**
- Modify: `main.py`（整文件重写，替换 Plan 1 骨架）
- Modify: `core/approval.py`（追加纯函数 `update_approvers`）
- Modify: `core/accounts.py`（`from core.store import Store` → `from .store import Store`，运行时导入勘误，签名不变）
- Test: `tests/test_approval.py`（追加 `update_approvers` 单测）；main.py 的 handler 装配不强测（DESIGN §15：事件 handler/平台调用薄壳靠人工联调），语法由既有 `tests/test_smoke.py::test_main_py_compiles` 守卫

**Interfaces:**
- Consumes:
  - astrbot（仅 main.py）：`Star/Context/StarTools`、`AstrBotConfig`、`filter`（`platform_adapter_type(AIOCQHTTP)` / `permission_type(ADMIN)` / `event_message_type(ALL, priority=...)` / `command`）、`AstrMessageEvent`（`get_self_id/get_sender_id/get_platform_id/is_admin/message_str/plain_result/image_result`）、`MessageChain`、`context.get_platform_inst(platform_id)`（context.py:655）、`context.send_message(session, chain)`、`context.get_config()["admins_id"]`、`star_handlers_registry.get_handlers_by_module_name`（自检）、`self.text_to_image`。
  - Plan 1：`Store.open/close/add_audit/list_black`、`StewardConfig(raw)/reload()/save()`、`AccountRegistry(store).register/list_accounts`、`Notifier(cfg, send_func, *, get_admins=...)`/`close()`、`texts.validate_templates(cfg)`。
  - 本计划 Task 1–5 全部 Produces。
- Produces（Plan 3/4/5 按此消费，定稿）:
  - `self.store: Store`、`self.cfg: StewardConfig`、`self.accounts: AccountRegistry`、`self.notifier: Notifier`（`__init__` 构造完成）。
  - `self.approval: ApprovalService`、`self.roster: RosterService`、`self.blacklist: BlacklistService`（`__init__` 构造完成，`approval.blacklist` 已注入）。
  - `self._notice_handler: Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]] | None`（`__init__` 置 None；Plan 4 注入；None 时分流器对 notice 直接 return 不 stop）。
  - `def _get_client(self, self_id: str) -> CQHttp | None`、`def _get_admins(self) -> list[str]`、`async def _send_notice(target_type, target_id, text) -> bool`（Plan 3/4 复用的注入闭包）。
  - `RAW_DISPATCH_PRIORITY = 20000`。
  - `core/approval.py` 追加：`def update_approvers(current: Sequence[str | int], op: str, user_id: str) -> tuple[list[str], str]`——纯函数，不修改入参，op ∈ {"add", "remove"}。

**Steps:**

#### Cycle 6A：update_approvers 纯函数

- [ ] Step 6A.1 在 `tests/test_approval.py` 头部导入列表增加 `update_approvers,`（`from core.approval import (...)` 内），并在文件末尾追加失败测试：

```python
# ---------------- update_approvers（Task 6 指令支撑） ----------------


def test_update_approvers() -> None:
    lst, msg = update_approvers([], "add", "10001")
    assert lst == ["10001"] and "已添加" in msg
    lst2, msg2 = update_approvers(lst, "add", "10001")
    assert lst2 == ["10001"] and "已是" in msg2
    lst3, msg3 = update_approvers([10001, "10002"], "remove", "10001")
    assert lst3 == ["10002"] and "已移除" in msg3
    _, msg4 = update_approvers([], "remove", "10001")
    assert "不是审批员" in msg4
    _, msg5 = update_approvers([], "add", "abc")
    assert "数字" in msg5
    original = ["10001"]
    update_approvers(original, "add", "10002")
    assert original == ["10001"]  # 不修改入参（不可变约定）
```

- [ ] Step 6A.2 运行确认失败：`python -m pytest tests/test_approval.py -v`，预期收集阶段报 `ImportError: cannot import name 'update_approvers' from 'core.approval'`。

- [ ] Step 6A.3 在 `core/approval.py` 的模块级函数区（`can_review` 之后、`ApprovalService` 之前）追加：

```python
def update_approvers(
    current: Sequence[str | int], op: str, user_id: str
) -> tuple[list[str], str]:
    """加/减审批员纯逻辑：返回（新列表, 人可读结果），不修改入参（不可变约定）。"""
    normalized = [str(a) for a in current]
    if not user_id.isdigit():
        return normalized, "QQ 号必须为数字。"
    if op == "add":
        if user_id in normalized:
            return normalized, f"{user_id} 已是审批员。"
        return [*normalized, user_id], f"已添加审批员 {user_id}。"
    if user_id not in normalized:
        return normalized, f"{user_id} 不是审批员。"
    return [a for a in normalized if a != user_id], f"已移除审批员 {user_id}。"
```

- [ ] Step 6A.4 运行确认通过：`python -m pytest tests/test_approval.py -v`，预期 `29 passed`；全量预期 `131 passed`。

- [ ] Step 6A.5 提交：

```bash
git add core/approval.py tests/test_approval.py
git commit -m "feat: approval 审批员列表变更纯函数 update_approvers"
```

#### Cycle 6B：main.py 装配 + 分流器 + 指令（薄壳，不强测）

- [ ] Step 6B.1 修正 `core/accounts.py` 导入（运行时勘误，见 Global Constraints）：把

```python
from core.store import Store
```

改为

```python
from .store import Store
```

跑回归确认无破坏：`python -m pytest tests/test_accounts.py -v`，预期 `5 passed`。

- [ ] Step 6B.2 重写 `main.py`（完整内容）：

```python
"""astrbot_plugin_steward —— QQ 管家插件入口。

main.py 只做装饰器注册、依赖装配与参数转发，业务逻辑在 core/ 各域模块（DESIGN §4）。
Plan 2 装配：store / config / accounts / notifier + 原始事件分流器 + 审批与关系管理指令。
ToS 拦截器（Plan 3）、notice 风控（Plan 4）、LLM 工具与 WebUI（Plan 5）后续接入。

运行时以 data.plugins.astrbot_plugin_steward.main 包路径导入（star_manager.py:1114），
因此对 core 的导入必须使用包内相对导入。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, MutableMapping

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools

from .core import texts
from .core.accounts import AccountRegistry
from .core.approval import (
    ApprovalService,
    can_review,
    parse_decide_command,
    update_approvers,
)
from .core.blacklist import BlacklistService, format_blacklist_text
from .core.config import StewardConfig
from .core.confirm import ConfirmBusyError, confirm_action
from .core.events import NoticeEvent, parse_raw
from .core.notify import Notifier
from .core.roster import BatchResult, RosterError, RosterService, parse_id_list, parse_page
from .core.store import Store

RAW_DISPATCH_PRIORITY = 20000
EXPIRE_SWEEP_INTERVAL_SECONDS = 600

NoticeHandler = Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]]


class Steward(Star):
    """QQ 管家：审批 / 关系管理 / 群事件通知 / ToS / 风控。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        self._raw_config: MutableMapping = config if config is not None else {}
        self.cfg = StewardConfig(self._raw_config)
        self.store = Store()
        self.accounts = AccountRegistry(self.store)
        self.notifier = Notifier(self.cfg, self._send_notice, get_admins=self._get_admins)
        self.roster = RosterService(self.cfg, self._get_client)
        self.blacklist = BlacklistService(
            self.store,
            self.cfg,
            self.notifier,
            self.roster,
            self._get_admins,
            accounts=self.accounts,
        )
        self.approval = ApprovalService(self.store, self.cfg, self.notifier, self._get_client)
        self.approval.blacklist = self.blacklist
        # Plan 4 在其装配阶段注入；None 表示 notice 暂不消费（分流器不 stop）
        self._notice_handler: NoticeHandler | None = None
        self._platform_by_self: dict[str, str] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    # ---------------- 生命周期 ----------------

    async def initialize(self) -> None:
        """插件激活：开库、预热账号映射、模板校验、priority 自检、后台过期清理。"""
        data_dir = StarTools.get_data_dir("astrbot_plugin_steward")
        await self.store.open(data_dir / "steward.db")
        for self_id, platform_id in await self.accounts.list_accounts():
            self._platform_by_self[self_id] = platform_id
        for bad_key in texts.validate_templates(self.cfg):
            self.logger.warning("配置文案模板含非法占位符：%s", bad_key)
        self._verify_dispatch_priority()
        self._spawn_bg(self._expire_sweep_loop())

    async def terminate(self) -> None:
        """插件禁用/重载：停后台任务与延迟任务、冲刷通知缓冲，最后关库。"""
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        await self.approval.close()
        await self.notifier.close()
        await self.store.close()

    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _expire_sweep_loop(self) -> None:
        """§7.2 后台任务：周期把过期 pending 置 expired；异常捕获后继续下轮。"""
        while True:
            await asyncio.sleep(EXPIRE_SWEEP_INTERVAL_SECONDS)
            try:
                changed = await self.approval.expire_stale()
                if changed:
                    self.logger.info("过期待审清理：%s 条置 expired", changed)
            except Exception as exc:  # noqa: BLE001 - 后台任务不因单轮异常退出（DESIGN §14）
                self.logger.error("过期待审清理异常：%s", exc)

    def _verify_dispatch_priority(self) -> None:
        """DESIGN §4.1：读回注册表校验分流器实际 priority（防装饰器 kwargs 静默丢弃）。"""
        try:
            from astrbot.core.star.star_handler import star_handlers_registry

            handlers = star_handlers_registry.get_handlers_by_module_name(self.__module__)
            for handler in handlers:
                if handler.handler_name != "on_raw_event":
                    continue
                actual = handler.extras_configs.get("priority", 0)
                if actual != RAW_DISPATCH_PRIORITY:
                    self.logger.error(
                        "分流器 priority 自检失败：期望 %s 实际 %s——priority 必须写在最内层装饰器",
                        RAW_DISPATCH_PRIORITY,
                        actual,
                    )
                return
            self.logger.error("分流器 priority 自检失败：注册表中未找到 on_raw_event")
        except Exception as exc:  # noqa: BLE001 - 自检失败不阻断启动
            self.logger.warning("priority 自检异常（跳过）：%s", exc)

    # ---------------- 依赖注入闭包（core 不 import astrbot 的边界，DESIGN §4.2） ----------------

    def _get_admins(self) -> list[str]:
        return [str(a) for a in self.context.get_config().get("admins_id", [])]

    def _get_client(self, self_id: str):
        """client_getter：self_id → CQHttp；未知账号或平台不可用返回 None（不静默换号）。"""
        platform_id = self._platform_by_self.get(self_id)
        if platform_id is None:
            return None
        platform = self.context.get_platform_inst(platform_id)
        if platform is None:
            return None
        try:
            return platform.get_client()
        except Exception as exc:  # noqa: BLE001
            self.logger.error("get_client 失败：platform_id=%s err=%s", platform_id, exc)
            return None

    async def _send_notice(self, target_type: str, target_id: str, text: str) -> bool:
        """Notifier 的 send_func：构造 session 串逐平台投递，任一成功即 True。"""
        message_type = "GroupMessage" if target_type == "group" else "FriendMessage"
        platform_ids = list(dict.fromkeys(self._platform_by_self.values())) or ["aiocqhttp"]
        for platform_id in platform_ids:
            session = f"{platform_id}:{message_type}:{target_id}"
            try:
                await self.context.send_message(session, MessageChain().message(text))
                return True
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("通知投递失败：session=%s err=%s", session, exc)
        return False

    # ---------------- 原始事件分流器（DESIGN §4.1 第 1 条） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(filter.EventMessageType.ALL, priority=RAW_DISPATCH_PRIORITY)
    async def on_raw_event(self, event: AstrMessageEvent):
        """request/notice 原始事件入口：解析 → 分流 → 仅消费时 stop_event。"""
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            if not isinstance(raw, dict):
                return
            if raw.get("post_type") not in ("request", "notice"):
                return
            parsed = parse_raw(raw)
            if parsed is None:
                return  # 未消费的类型（戳一戳等）不 stop，不影响其他插件
            await self._register_account(event)
            if isinstance(parsed, NoticeEvent):
                if self._notice_handler is None:
                    return  # Plan 4 注入前不消费 notice，也不 stop
                await self._notice_handler(parsed, event)
                event.stop_event()
                return
            await self.approval.handle_request(
                parsed, str(event.get_self_id()), event.get_platform_id()
            )
            event.stop_event()
        except Exception as exc:  # noqa: BLE001 - 高频必经点，异常放行（DESIGN §14）
            self.logger.error("分流器异常（事件已放行）：%s", exc, exc_info=True)

    async def _register_account(self, event: AstrMessageEvent) -> None:
        """账号注册表：首次见到即登记（DESIGN §4.2）。"""
        self_id = str(event.get_self_id())
        platform_id = event.get_platform_id()
        self._platform_by_self[self_id] = platform_id
        await self.accounts.register(self_id, platform_id)

    # ---------------- 指令公共小工具 ----------------

    @staticmethod
    def _args_after(event: AstrMessageEvent, command: str) -> str:
        text = (event.message_str or "").strip()
        return text[len(command):].strip() if text.startswith(command) else text

    async def _text_reply(self, event: AstrMessageEvent, text: str):
        """列表类输出：render_as_image=true 时转图片，失败回退纯文本（DESIGN §8.2）。"""
        if self.cfg.output.render_as_image:
            try:
                url = await self.text_to_image(text)
                return event.image_result(url)
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("text_to_image 失败，回退纯文本：%s", exc)
        return event.plain_result(text)

    async def _group_names(self, self_id: str) -> dict[str, str]:
        try:
            return {g["group_id"]: g["group_name"] for g in await self.roster.list_groups(self_id)}
        except RosterError:
            return {}

    async def _friend_names(self, self_id: str) -> dict[str, str]:
        try:
            return {
                f["user_id"]: (f["remark"] or f["nickname"])
                for f in await self.roster.list_friends(self_id)
            }
        except RosterError:
            return {}

    async def _confirmed_batch(
        self,
        event: AstrMessageEvent,
        action: str,
        prompt: str,
        runner: Callable[[str], Awaitable[BatchResult]],
        targets: list[str],
    ):
        """退群/删好友公共流程：确认 → 执行 → 审计 → 汇总（DESIGN §8.2）。"""
        try:
            confirmed = await confirm_action(event, prompt)
        except ConfirmBusyError as exc:
            yield event.plain_result(str(exc))
            return
        if not confirmed:
            yield event.plain_result("已取消。")
            return
        result = await runner(str(event.get_self_id()))
        await self.store.add_audit(
            action,
            ",".join(targets),
            json.dumps({"ok": result.ok, "failed": result.failed}, ensure_ascii=False),
            str(event.get_sender_id()),
            "command",
        )
        yield event.plain_result(result.summary_text())

    # ---------------- 关系管理指令（DESIGN §8.1：Bot 全局管理员） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("群列表")
    async def cmd_list_groups(self, event: AstrMessageEvent):
        """群列表 [页码]"""
        page = parse_page(self._args_after(event, "群列表"))
        try:
            groups = await self.roster.list_groups(str(event.get_self_id()))
        except RosterError as exc:
            yield event.plain_result(str(exc))
            return
        yield await self._text_reply(event, self.roster.format_groups_text(groups, page))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("好友列表")
    async def cmd_list_friends(self, event: AstrMessageEvent):
        """好友列表 [页码]"""
        page = parse_page(self._args_after(event, "好友列表"))
        try:
            friends = await self.roster.list_friends(str(event.get_self_id()))
        except RosterError as exc:
            yield event.plain_result(str(exc))
            return
        yield await self._text_reply(event, self.roster.format_friends_text(friends, page))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("退群")
    async def cmd_leave_groups(self, event: AstrMessageEvent):
        """退群 <群号...>：列出目标详情 → 二次确认 → 批量执行（DESIGN §8.2）。"""
        group_ids = parse_id_list(self._args_after(event, "退群"))
        if not group_ids:
            yield event.plain_result("用法：退群 <群号> [群号...]")
            return
        names = await self._group_names(str(event.get_self_id()))
        details = "、".join(f"{gid}（{names.get(gid, '未知群名')}）" for gid in group_ids)
        prompt = (
            f"将退出 {len(group_ids)} 个群：{details}\n"
            "回复「确认」执行，「取消」放弃（60 秒超时）。"
        )
        async for res in self._confirmed_batch(
            event,
            "leave_group",
            prompt,
            lambda sid: self.roster.leave_groups(sid, group_ids),
            group_ids,
        ):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("删好友")
    async def cmd_delete_friends(self, event: AstrMessageEvent):
        """删好友 <QQ...>：列出目标详情 → 二次确认 → 批量执行（DESIGN §8.2）。"""
        user_ids = parse_id_list(self._args_after(event, "删好友"))
        if not user_ids:
            yield event.plain_result("用法：删好友 <QQ> [QQ...]")
            return
        names = await self._friend_names(str(event.get_self_id()))
        details = "、".join(f"{uid}（{names.get(uid, '未知昵称')}）" for uid in user_ids)
        prompt = (
            f"将删除 {len(user_ids)} 个好友：{details}\n"
            "回复「确认」执行，「取消」放弃（60 秒超时）。"
        )
        async for res in self._confirmed_batch(
            event,
            "delete_friend",
            prompt,
            lambda sid: self.roster.delete_friends(sid, user_ids),
            user_ids,
        ):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("拉黑群")
    async def cmd_block_group(self, event: AstrMessageEvent):
        """拉黑群 <群号> [理由]"""
        parts = self._args_after(event, "拉黑群").split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            yield event.plain_result("用法：拉黑群 <群号> [理由]")
            return
        reason = parts[1] if len(parts) > 1 else ""
        yield event.plain_result(
            await self.blacklist.block_group(
                parts[0], reason, str(event.get_sender_id()), "command"
            )
        )

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("拉黑用户")
    async def cmd_block_user(self, event: AstrMessageEvent):
        """拉黑用户 <QQ> [理由]"""
        parts = self._args_after(event, "拉黑用户").split(maxsplit=1)
        if not parts or not parts[0].isdigit():
            yield event.plain_result("用法：拉黑用户 <QQ> [理由]")
            return
        reason = parts[1] if len(parts) > 1 else ""
        yield event.plain_result(
            await self.blacklist.block_user(
                parts[0], reason, str(event.get_sender_id()), "command"
            )
        )

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("解除拉黑")
    async def cmd_unblock(self, event: AstrMessageEvent):
        """解除拉黑 <群|用户> <ID>"""
        parts = self._args_after(event, "解除拉黑").split()
        target_types = {"群": "group", "用户": "user"}
        if len(parts) != 2 or parts[0] not in target_types or not parts[1].isdigit():
            yield event.plain_result("用法：解除拉黑 <群|用户> <ID>")
            return
        removed = await self.blacklist.unblock(
            target_types[parts[0]], parts[1], str(event.get_sender_id()), "command"
        )
        yield event.plain_result("已解除拉黑。" if removed else "该目标不在黑名单中。")

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("黑名单")
    async def cmd_list_blacklist(self, event: AstrMessageEvent):
        """黑名单 [页码]"""
        page = parse_page(self._args_after(event, "黑名单"))
        rows = await self.store.list_black()
        yield await self._text_reply(
            event, format_blacklist_text(rows, page, self.cfg.output.page_size)
        )

    # ---------------- 审批指令（审批员 ∪ Bot 管理员，函数体校验，DESIGN §8.1） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("待审")
    async def cmd_pending(self, event: AstrMessageEvent):
        """待审 [页码]"""
        if not can_review(
            str(event.get_sender_id()), self.cfg.approval.approvers, event.is_admin()
        ):
            return  # 无权限静默忽略（不暴露指令存在）
        page = parse_page(self._args_after(event, "待审"))
        yield await self._text_reply(event, await self.approval.list_pending_text(page))

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("审批")
    async def cmd_decide(self, event: AstrMessageEvent):
        """审批 同意|拒绝|拉黑 <编号> [理由]"""
        if not can_review(
            str(event.get_sender_id()), self.cfg.approval.approvers, event.is_admin()
        ):
            return
        parsed = parse_decide_command(self._args_after(event, "审批"))
        if parsed is None:
            yield event.plain_result("用法：审批 同意|拒绝|拉黑 <编号> [理由]")
            return
        action, request_id, reason = parsed
        yield event.plain_result(
            await self.approval.decide(
                request_id, action, str(event.get_sender_id()), "command", reason
            )
        )

    # ---------------- 审批员管理（Bot 全局管理员） ----------------

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("加审批员")
    async def cmd_add_approver(self, event: AstrMessageEvent):
        """加审批员 <QQ>"""
        async for res in self._mutate_approvers(event, "add", "加审批员"):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("减审批员")
    async def cmd_remove_approver(self, event: AstrMessageEvent):
        """减审批员 <QQ>"""
        async for res in self._mutate_approvers(event, "remove", "减审批员"):
            yield res

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("审批员列表")
    async def cmd_list_approvers(self, event: AstrMessageEvent):
        """审批员列表"""
        approvers = [str(a) for a in self.cfg.approval.approvers]
        yield event.plain_result(
            f"审批员（{len(approvers)}）：{'、'.join(approvers)}"
            if approvers
            else "尚未配置审批员。"
        )

    async def _mutate_approvers(self, event: AstrMessageEvent, op: str, command: str):
        """审批员增删：存 cfg.approval.approvers 并 save（DESIGN §5：配置不进库）。"""
        user_id = self._args_after(event, command).strip()
        current = [str(a) for a in self.cfg.approval.approvers]
        new_list, message = update_approvers(current, op, user_id)
        if new_list != current:
            approval_group = self._raw_config.setdefault("approval", {})
            approval_group["approvers"] = new_list
            self.cfg.reload()
            self.cfg.save()
            await self.store.add_audit(
                f"approver_{op}", user_id, "", str(event.get_sender_id()), "command"
            )
        yield event.plain_result(message)
```

- [ ] Step 6B.3 语法与回归验证（main 装配不做 handler 级单测，DESIGN §15）：

```bash
python -m pytest tests/ -v
```

预期：`131 passed`（含 `test_smoke.py::test_main_py_compiles` 对新 main.py 的语法守卫）。

- [ ] Step 6B.4 提交：

```bash
git add main.py core/accounts.py
git commit -m "feat: main 装配分流器与审批/关系管理指令（Plan 2 增量）"
```

---

## Final Verification（Plan 2 完成门槛）

- [ ] `python -m pytest tests/ -v` 全绿（131 passed，0 failed/skipped）。
- [ ] 覆盖率（DESIGN §15：decision 层 ≥80%）：

```bash
python -m pytest tests/ --cov=core --cov-report=term-missing --cov-fail-under=80
```

预期：exit 0，TOTAL ≥80%（confirm.confirm_action / 各服务的纯平台调用行允许未覆盖，但 events/auto_decide/blacklist 决策路径必须覆盖）。

- [ ] `git log --oneline` 本计划新增 10 个 commit（Task 1–4 各 1、Task 5 ×4、Task 6 ×2），全部符合 conventional commits。
- [ ] 越界检查（git bash）：`grep -rnE "^(from|import) astrbot" core/` 应无输出（confirm.py 的 astrbot import 在函数体内，带缩进不匹配行首）。PowerShell 等价：`Get-ChildItem core -Recurse -Filter *.py | Select-String -Pattern "^(from|import) astrbot"` 应无输出。
- [ ] 相对导入检查（git bash）：`grep -rn "^from core" core/` 应无输出（core 内部全部相对导入）。
- [ ] flag 泄漏检查：`python -m pytest tests/test_approval.py -v -k "notifies or list_pending"` 通过（两处断言 `fg-` 不出现在任何通知/清单文本）。
- [ ] 未完成标记检查（git bash）：`grep -rnE "T[O]DO|FIX[M]E|X[X]X" core/ tests/ main.py` 应无输出。
- [ ] 行数与函数长度检查：复用 Plan 1 Final Verification 的 AST 脚本，追加 `main.py` 到扫描列表（`pathlib.Path("core").rglob("*.py")` 之外再检查 `pathlib.Path("main.py")`），预期输出 `OK`。
- [ ] 交付物清单核对：`core/{events,confirm,roster,blacklist,approval}.py`、`core/store.py`（+count_user_rejections）、`core/accounts.py`（相对导入勘误）、`main.py`（分流器 + 13 条指令 + 装配）、`tests/` 新增 5 个测试文件 + 2 处追加。
- [ ] 人工联调冒烟（无法自动化，走真实 NapCat/Lagrange 端）：好友申请入队与通知 → `待审` → `审批 同意 <编号>`；群邀请黑名单自动拒绝；`退群` 确认流程（含"取消"与 60s 超时）；`审批员列表` 持久化重启后仍在。

## Handoff Notes（Plan 3/4/5 交接注意事项）

- **notice 注入点**：Plan 4 实现 notice 处理后，在其装配阶段设置 `plugin._notice_handler = handler`（签名 `Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]]`）；分流器已保证只对四类已知 notice 调用、调用后 stop_event、None 时放行不 stop。
- **ToS 豁免捷径依赖**：Plan 3 处理 `group_increase` 时可用 `approval.KIND_TEXTS` 之外的本计划服务（roster/blacklist）；群邀请"同意审批"≠"同意条款"，入群后仍走 ToS（DESIGN §16.9）。
- **renotify 冷却为内存态**：`ApprovalService._last_notified` 不持久化，重启后同源申请会再通知一次（可接受，DESIGN 未要求持久化）。
- **欢迎语文案**：`APPLICANT_WELCOME_TEXT` 为内置常量（texts 模板集已冻结 22 key）；后续版本如需自定义，扩展 schema 与 DEFAULT_TEXTS 时一并迁移。
- **confirm 互斥供 LLM 工具复用**：Plan 5 的操作类工具直接调 `confirm_action`，捕获 `ConfirmBusyError` 返回"请先处理当前待确认操作"；确认提示必须回显目标 ID/名称/操作详情（DESIGN §11）。`confirm_action` 内部已用自定义 `SessionFilter`（`session_filter_key`）修正框架默认按 origin 分会话导致群内多管理员互相顶替的问题，Plan 5 直接调用即可，无需重复处理。
- **session_waiter 框架陷阱（通用，非 confirm.py 专属）**：`session_waiter` 默认 `DefaultSessionFilter` 只按 `unified_msg_origin` 分会话，群聊内所有成员共享同一 origin——FRAMEWORK-NOTES §9"默认按 sender 分会话"只在私聊成立。若 Plan 3/4 有其他地方需要用到 `session_waiter`（当前均无），必须同样显式传入按 sender+origin 复合键的自定义 `SessionFilter`，否则群内不同用户会互相顶替彼此的等待会话（`session_waiter.py:98-101,131`；触发路径 `astrbot/builtin_stars/astrbot/main.py:44-51`）。
- **审计入口约定**：roster 的退群/删好友由入口层落 audit（main 指令已落，action=`leave_group`/`delete_friend`）；Plan 5 的 LLM/WebUI 入口各自负责，source 分别为 `llm`/`webui`。
- **store 体量**：store.py 现约 730 行；Plan 3/4 再扩展时按 Plan 1 Handoff 拆分为 `core/store/` 包（导入路径不变）。
