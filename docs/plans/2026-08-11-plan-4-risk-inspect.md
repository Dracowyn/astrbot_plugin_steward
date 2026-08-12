# astrbot_plugin_steward Plan 4: 风控、滥用检测、事件通知与抽查 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 实现 DESIGN §9 风控域（入群风控 / 滥用检测 / 事件通知 / 风暴熔断）与 §10 抽查域（合并转发聊天记录抽查 / 新群自动抽查），并在 main.py 完成 notice 处理注入、`抽查` 指令与调度接入。为 Plan 5（LLM 工具 / WebUI）交付 `self.risk: RiskService` 与 `self.inspector: InspectService`。

**Architecture:** `core/risk.py` 分两层——模块级纯判定函数（`check_join` / `check_admin_toggle` / `check_quick_kick` / `check_storm` / `should_consume`，零 I/O 可单测）与 `RiskService` 执行层（采集落库、幂等滥用处置、平台副作用，全部经注入的 `client_getter` / `blacklist` / `tos` / `notifier`）。`core/inspect.py` 同构：`render_segments` / `build_forward_nodes` / `build_text_digest` 纯函数 + `InspectService` 执行层（astrbot 消息组件仅在默认 chain 构造函数内懒加载，模块导入保持无框架依赖、可注入替身）。main.py 只做装配与转发：实现 `_notice_handler` 注入 Plan 2 分流器、注册 `抽查` 指令、把 `risk.tick` 挂入统一调度循环。

**Tech Stack:** Python 3.10+, aiosqlite（经 Plan 1 Store）, pytest + pytest-asyncio

**前置：** Plan 1（store/config/texts/accounts/notify）、Plan 2（events/blacklist/approval）、Plan 3（tos/roster）均已实现合入。本计划直接消费其模块与 main.py 既有装配。工作目录 = `e:\Projects\Python\AstrBot\data\plugins\astrbot_plugin_steward`（下文简称"插件根目录"），测试命令统一 `python -m pytest tests/ -v`。

## Global Constraints

（摘自 docs/DESIGN.md，实现全程有效）

- `core/` 下所有模块**不得顶层 import astrbot**；astrbot 消息组件（`MessageChain`/`Comp.Node`）仅允许在 `core/inspect.py` 的默认 chain 构造函数**内部懒加载**，且 `InspectService` 必须支持注入替身（`chain_builder`/`plain_builder`），保证单测无需框架环境（DESIGN §4）。
- 平台调用一律经注入的 `client_getter`（同步签名 `self_id -> client | None`）；所有 `call_action` 显式带 `self_id=`；调用失败**风控 fail-open**——跳过该项检查并记日志，绝不让异常瘫痪事件处理（DESIGN §9.2 / §14；本计划无鉴权类调用，无 fail-closed 场景）。
- **采集与判定无条件执行**；`notice.*` 开关只控制"是否通知管理员/群内回应"，不 gate 数据落库与自动动作（DESIGN §9）。
- **滥用处置幂等**：所有滥用命中（admin_toggle / quick_kick / leave_loop）收敛到唯一的 `RiskService._handle_abuse`；目标已在黑名单 → 只记日志，不重复拉黑/退群/通知（DESIGN §9.1；kick_block 与 quick_kick 双命中同样由它保证只处置一次）。
- **判定纯函数化**：阈值/窗口/顺序判定全部为模块级纯函数（输入状态 → 输出结论），副作用集中在 Service 方法（DESIGN §4 分层原则、§15 可单测）。
- 所有进入模板/通知/audit 的用户可控文本（群名/昵称/消息内容）先经 `texts.truncate_untrusted` 截断净化（DESIGN §5 / §13）。
- **含抽查在内的所有敏感操作落 `audit_log`**：`abuse_block` / `risk_leave` / `ban_leave` / `kick_block` / `inspect`（新群自动抽查同样留痕），自动动作 operator=`system`、source=`auto`；指令抽查 source=`command`（DESIGN §5 / §10）。
- 后台/延迟任务：强引用集合 + done 回调移除 + `close()` 统一 cancel 并 gather（DESIGN §4.3）；main.terminate 负责调用服务 close。
- 代码规范：类型注解、frozen dataclass、早返回、不可变优先；文件 <800 行、函数 <50 行。
- 测试：pytest + pytest-asyncio（`asyncio_mode=auto`），命令统一 `python -m pytest tests/ -v`（工作目录=插件根目录）；判定层与服务分支覆盖率目标 ≥80%（DESIGN §15：滑动窗口阈值边界/窗口过期/秒踢时限/风暴熔断/双命中幂等/fail-open 全部要有用例）。

## 消费的既有契约（签名以 Plan 1 定稿文档与 Plan 2/3 约定为准，不得改动）

- `core/store.py`（Plan 1）：`add_group_event(group_id, self_id, event_type, operator_id, *, now=None)`、`count_group_events(group_id, self_id, types: list[str], since_ts: int) -> int`、`last_group_event(group_id, self_id, event_type) -> GroupEventRow | None`、`is_blacklisted(target_type, target_id) -> bool`、`upsert_black(target_type, target_id, reason, operator, source, *, now=None)`（仅测试预置数据用）、`get_tos(group_id, self_id) -> TosRow | None`、`add_audit(action, target, detail, operator, source, *, now=None)`、`list_audit(page=1, page_size=30, action=None, source=None)`。
- `core/texts.py`（Plan 1）：`render(cfg, key, **params) -> str`（模板为空返回 `""`，调用方按"空即不发"处理；params 传超集安全——`format_map` 只取模板内出现的占位符）、`truncate_untrusted(s, limit)`、`NICKNAME_LIMIT = 200` / `GROUP_NAME_LIMIT = 200`。本计划用到的模板 key 及占位符：`notice_admin_set(_reply)` / `notice_admin_unset(_reply)`（`{group_name} {group_id}`，reply 仅 `{group_name}`）、`notice_ban`（`{group_name} {group_id} {operator_id} {duration_text}`）、`notice_kick` / `notice_group_increase`（`{group_name} {group_id} {operator_id}`）、`notice_abuse`（`{group_name} {group_id} {rule} {detail}`）、`abuse_leave`（`{rule}`）、`risk_leave_blacklist` / `risk_leave_mutual`（`{group_name} {group_id}`）、`risk_leave_size`（`{group_name} {group_id} {member_count} {min_size} {max_size}`）、`risk_leave_capacity`（`{capacity}`）。
- `core/notify.py`（Plan 1 修订版）：`Notifier.send_admin(text, category="general", *, escalate_to_admins: bool = True)`、`Notifier.set_storm_mode(enabled: bool)`、常量 `STORM_CATEGORY = "storm"`。本计划所有通知均保持 `escalate_to_admins` 默认 True（风控/滥用/抽查通知需要兜底到 Bot 全局管理员；`escalate_to_admins=False` 仅属审批回执场景，见 Plan 1 Handoff Notes）。
- `core/config.py`（Plan 1）：`cfg.risk`（min_group_size / max_group_size / max_group_capacity / max_ban_days / mutual_blacklist / kick_block_user / kick_block_group / leave_loop_threshold）、`cfg.abuse`（admin_toggle_enabled / admin_toggle_threshold / admin_toggle_window_minutes / quick_kick_enabled / quick_kick_minutes / storm_window_minutes / storm_threshold）、`cfg.notice.*`、`cfg.inspect.*`（enabled / default_count / batch_size / new_group_check / delay）。
- Plan 2 `core/events.py`：`NoticeEvent(notice_type, sub_type, group_id, user_id, operator_id, duration)` frozen dataclass。本计划一律**鸭子类型消费**（测试用 `SimpleNamespace` 构造同形对象，不 import Plan 2 模块，保持测试独立）。
- Plan 2/3 main 装配：`self.blacklist: BlacklistService`（`async block_group(gid, reason, operator, source) -> str`、`async block_user(uid, reason, operator, source) -> str`——幂等，内部已实现连带退群/删好友与管理员/审批员防自锁）；`self.tos: TosService`（`async handle_join(group_id, self_id, platform_id, group_name, inviter_id)`、`get_cached(group_id, self_id) -> str | None`）；`self._notice_handler: Callable[[NoticeEvent, AstrMessageEvent], Awaitable[None]] | None`（Plan 2 分流器在收到 notice 时调用，本计划实现并注入）；统一调度循环按 `async tick(now)` 约定调用注册的各服务。

## Produces 契约（Plan 5 按此消费，不得改动）

- `main.py`：`self.risk: RiskService`、`self.inspector: InspectService`。
- `core/risk.py`：`JoinVerdict(passed, text_key, rule)`；`check_join(is_black_group, member_count, bot_group_count, mutual_hit, inviter_is_bot_admin, cfg) -> JoinVerdict`；`check_admin_toggle(count, cfg) -> bool`；`check_quick_kick(joined_at, kicked_at, cfg) -> bool`；`check_storm(hit_times, now, cfg) -> bool`；`should_consume(ev, self_id) -> bool`；`RiskService(store, cfg, notifier, client_getter, blacklist, tos, admins_getter)`，含 `async handle_notice(ev, event) -> None`、`async tick(now) -> None`、`async close() -> None`、属性注入点 `inspect_func: Callable[[str, str, int], Awaitable[None]] | None`。
- `core/inspect.py`：`FeatureUnsupportedError`；`render_segments(segments) -> str`；`build_forward_nodes(messages, batch_size) -> list[list[dict]]`；`build_text_digest(messages, max_lines=20) -> str`；`InspectService(cfg, client_getter, notifier, *, audit_func=None, chain_builder=None, plain_builder=None)`，含 `clamp_count(count) -> int`、`async fetch_history(self_id, group_id, count) -> list[dict]`、`async inspect_to_event(event, group_id, count) -> None`、`async inspect_to_admin(self_id, group_id, count) -> None`。

## Task Overview

| Task | 名称 | 交付物 |
|---|---|---|
| 1 | 风控纯判定层 | core/risk.py 模块级纯函数 + JoinVerdict（§9.1/§9.2 全部阈值判定） |
| 2 | RiskService 骨架 + 滥用统一处置 + 设/撤管理员分支 + 风暴熔断 | _handle_abuse 幂等函数、admin_toggle 检测、tick 风暴维护、任务生命周期 |
| 3 | RiskService 被踢与禁言分支 | quick_kick/kick_block 双命中幂等、超长禁言自动退群 |
| 4 | RiskService 入群分支 | §9.2 事实采集（fail-open）、风控退群、24h 退群循环拉黑、ToS 接入、延迟抽查排程 |
| 5 | core/inspect.py 抽查域 | 历史拉取 / 合并转发组装 / 文本摘要降级 / 双入口抽查 |
| 6 | main.py 装配 | _notice_handler 注入、`抽查` 指令、tick 挂入调度、terminate 清理 |

---

### Task 1: core/risk.py 纯判定层

**Files:**
- Create: `core/risk.py`（本 Task 只含常量、dataclass 与纯函数；RiskService 由 Task 2 追加到同文件）
- Test: `tests/test_risk_rules.py`

**Interfaces:**
- Consumes: `core/config.py` 的 `cfg.risk` / `cfg.abuse` 分组（鸭子类型属性访问，测试用 `StewardConfig` 真实构造）。零平台依赖、零 I/O。
- Produces（Plan 5 与本计划 Task 2-4/6 消费）:
  - `JoinVerdict`：frozen dataclass，字段 `passed: bool`、`text_key: str | None = None`（命中时为 `risk_leave_blacklist` / `risk_leave_size` / `risk_leave_capacity` / `risk_leave_mutual`）、`rule: str = ""`（审计用：blacklist / size / capacity / mutual）。
  - `check_join(is_black_group: bool, member_count: int | None, bot_group_count: int | None, mutual_hit: bool | None, inviter_is_bot_admin: bool, cfg) -> JoinVerdict`——§9.2 顺序；黑名单不可旁路；其余四项 Bot 管理员邀请跳过；探测值为 None（采集失败）→ 对应检查跳过（fail-open）。cfg = `cfg.risk` 分组。
  - `check_admin_toggle(count: int, cfg) -> bool`——窗口内 set+unset 合计（含本次）≥ 阈值即命中；cfg = `cfg.abuse` 分组。
  - `check_quick_kick(joined_at: int | None, kicked_at: int, cfg) -> bool`——踢出距入群 ≤ quick_kick_minutes 命中；joined_at 未知（None）跳过；cfg = `cfg.abuse` 分组。
  - `check_storm(hit_times: Sequence[int], now: int, cfg) -> bool`——窗口内滥用拉黑次数 ≥ storm_threshold；cfg = `cfg.abuse` 分组。
  - `should_consume(ev, self_id: str) -> bool`——本插件是否消费该 notice（§4.1：仅 §9 所列类型且与 Bot 自身相关才 stop_event）。
  - 常量：`SECONDS_PER_MINUTE = 60`、`SECONDS_PER_DAY = 86400`、`LEAVE_LOOP_WINDOW_SECONDS = 86400`、`RISK_LEAVE_EVENT = "risk_leave"`（group_events.event_type 扩展值，§9.2 退群循环计数数据源）、`MUTUAL_CHECK_MAX_MEMBERS = 2000`、`CONSUMED_NOTICE_TYPES`。

**Steps:**

- [ ] Step 1.1 写失败测试 `tests/test_risk_rules.py`（完整内容）：

```python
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
```

- [ ] Step 1.2 运行确认失败：

```bash
python -m pytest tests/test_risk_rules.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.risk'`。

- [ ] Step 1.3 创建 `core/risk.py`（本 Task 的完整内容）：

```python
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
```

- [ ] Step 1.4 运行确认通过：

```bash
python -m pytest tests/test_risk_rules.py -v
```

预期：`18 passed`。

- [ ] Step 1.5 提交：

```bash
git add core/risk.py tests/test_risk_rules.py
git commit -m "feat: 风控纯判定层（入群检查/滥用窗口/秒踢/风暴/notice 消费判定）"
```

---
### Task 2: RiskService 骨架 + 滥用统一处置 + 设/撤管理员分支 + 风暴熔断

**Files:**
- Modify: `core/risk.py`（追加 RiskService；本 Task 实现构造/生命周期/平台调用容错/_handle_abuse/group_admin 分支/tick）
- Test: `tests/test_risk_service.py`（新建；Task 3/4 继续在同文件追加）

**Interfaces:**
- Consumes: Task 1 纯函数；Store（add_group_event / count_group_events / is_blacklisted / get_tos / add_audit / list_audit）；`texts.render` / `texts.truncate_untrusted`；`Notifier.send_admin(text, category, *, escalate_to_admins=True)` / `set_storm_mode`；BlacklistService.block_group（鸭子类型）；`cfg.abuse` / `cfg.notice`。
- Produces:
  - `ClientGetter = Callable[[str], Any]`（self_id -> client | None）、`AdminsGetter = Callable[[], Sequence[str]]`、`InspectFunc = Callable[[str, str, int], Awaitable[None]]`。
  - `RiskService(store, cfg, notifier, client_getter, blacklist, tos, admins_getter)`；`async handle_notice(ev, event) -> None`（本 Task 先接 group_admin 分支，Task 3/4 扩展）；`async tick(now) -> None`（风暴窗口维护）；`async close() -> None`；`inspect_func` 属性注入点（Task 4 消费，main 装配）。
  - 内部统一幂等滥用处置 `_handle_abuse(group_id, self_id, rule, detail, *, in_group, now)`（Task 3/4 复用；不对外）。

**Steps:**

#### Cycle 2A：服务骨架 + group_admin 分支 + 滥用幂等处置

- [ ] Step 2A.1 写失败测试 `tests/test_risk_service.py`（初始内容，含全部共用 fake）：

```python
"""core/risk.py RiskService 单元测试：滥用处置幂等 / 事件分支 / 风暴熔断（DESIGN §9/§15）。

真实 Store（临时库）+ 假 notifier/client/blacklist/tos；NoticeEvent 用 SimpleNamespace
构造同形对象（鸭子类型，不依赖 Plan 2 模块，保持测试独立）。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import StewardConfig
from core.risk import RISK_LEAVE_EVENT, RiskService
from core.store import Store


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []  # (category, text)
        self.storm_modes: list[bool] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text))

    def set_storm_mode(self, enabled: bool) -> None:
        self.storm_modes.append(enabled)


class FakeClient:
    """可编程 call_action 假 client：按 action 名配置返回值或抛错。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[str, object] = {}
        self.errors: set[str] = set()

    async def call_action(self, action: str, **params: object):
        self.calls.append((action, params))
        if action in self.errors:
            raise RuntimeError(f"{action} failed")
        return self.responses.get(action)

    def actions(self) -> list[str]:
        return [name for name, _ in self.calls]


class FakeBlacklist:
    """契约同 Plan 2 BlacklistService：幂等 upsert（写穿真实 store 便于断言）。"""

    def __init__(self, store: Store) -> None:
        self._store = store
        self.group_calls: list[tuple[str, str, str, str]] = []
        self.user_calls: list[tuple[str, str, str, str]] = []

    async def block_group(self, gid: str, reason: str, operator: str, source: str) -> str:
        self.group_calls.append((gid, reason, operator, source))
        await self._store.upsert_black("group", gid, reason, operator, source)
        return f"已拉黑群 {gid}"

    async def block_user(self, uid: str, reason: str, operator: str, source: str) -> str:
        self.user_calls.append((uid, reason, operator, source))
        await self._store.upsert_black("user", uid, reason, operator, source)
        return f"已拉黑用户 {uid}"


class FakeTos:
    def __init__(self) -> None:
        self.joins: list[tuple[str, str, str, str, str]] = []
        self.cached: dict[tuple[str, str], str] = {}

    async def handle_join(
        self, group_id: str, self_id: str, platform_id: str, group_name: str, inviter_id: str
    ) -> None:
        self.joins.append((group_id, self_id, platform_id, group_name, inviter_id))

    def get_cached(self, group_id: str, self_id: str) -> str | None:
        return self.cached.get((group_id, self_id))


class FakeEvent:
    def __init__(self, self_id: str = "20000", platform_id: str = "qq_main") -> None:
        self._self_id = self_id
        self._platform_id = platform_id

    def get_self_id(self) -> str:
        return self._self_id

    def get_platform_id(self) -> str:
        return self._platform_id


def notice(
    notice_type: str,
    *,
    sub_type: str = "",
    group_id: str = "777",
    user_id: str = "20000",
    operator_id: str = "999",
    duration: int = 0,
):
    return SimpleNamespace(
        notice_type=notice_type, sub_type=sub_type, group_id=group_id,
        user_id=user_id, operator_id=operator_id, duration=duration,
    )


@pytest.fixture
async def env_factory(tmp_path: Path):
    created: list[SimpleNamespace] = []

    async def make(
        cfg_overrides: dict | None = None, admins: tuple[str, ...] = ("10001",)
    ) -> SimpleNamespace:
        store = Store()
        await store.open(tmp_path / f"steward_{len(created)}.db")
        cfg = StewardConfig(cfg_overrides or {})
        notifier = FakeNotifier()
        client = FakeClient()
        blacklist = FakeBlacklist(store)
        tos = FakeTos()
        svc = RiskService(
            store, cfg, notifier, lambda _sid: client, blacklist, tos, lambda: list(admins)
        )
        e = SimpleNamespace(
            store=store, cfg=cfg, notifier=notifier, client=client,
            blacklist=blacklist, tos=tos, svc=svc, event=FakeEvent(),
        )
        created.append(e)
        return e

    yield make
    for e in created:
        await e.svc.close()
        await e.store.close()


# ---------------- group_admin：设/撤管理员（§9.3 行 1 + §9.1 规则 1） ----------------


async def test_admin_toggle_records_event_and_notifies(env_factory) -> None:
    e = await env_factory()
    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)
    assert await e.store.count_group_events("777", "20000", ["admin_set"], 0) == 1
    assert len(e.notifier.sent) == 1
    category, text = e.notifier.sent[0]
    assert category == "admin_toggle"
    assert "777" in text
    assert e.blacklist.group_calls == []  # 未达阈值不拉黑


async def test_admin_toggle_notice_gate_off_still_records(env_factory) -> None:
    e = await env_factory({"notice": {"on_admin_set": False}})
    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)
    # 采集恒执行（§9），通知被开关关闭
    assert await e.store.count_group_events("777", "20000", ["admin_set"], 0) == 1
    assert e.notifier.sent == []


async def test_admin_toggle_abuse_hit_blocks_and_leaves(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    # 预置窗口内 3 条设/撤事件，第 4 条经 handle_notice 触发（默认阈值 4）
    for i, kind in enumerate(("admin_set", "admin_unset", "admin_set")):
        await e.store.add_group_event("777", "20000", kind, "999", now=now - 10 * (i + 1))
    await e.svc.handle_notice(notice("group_admin", sub_type="unset"), e.event)
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]
    assert await e.store.is_blacklisted("group", "777") is True
    # 群内告别文案（abuse_leave 默认非空）+ 退群兜底
    assert "send_group_msg" in e.client.actions()
    assert "set_group_leave" in e.client.actions()
    # 只发 abuse 通知，不再发常规 admin_toggle 通知（只通知一次）
    assert [c for c, _ in e.notifier.sent] == ["abuse"]
    assert len(await e.store.list_audit(action="abuse_block")) == 1


async def test_admin_toggle_window_expiry_no_abuse(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    window = e.cfg.abuse.admin_toggle_window_minutes * 60
    for i in range(3):  # 3 条全部落在窗口外
        await e.store.add_group_event("777", "20000", "admin_set", "999", now=now - window - 100 - i)
    await e.svc.handle_notice(notice("group_admin", sub_type="set"), e.event)
    assert e.blacklist.group_calls == []  # 窗口过期不计入（§9.1）
    assert await e.store.is_blacklisted("group", "777") is False


async def test_abuse_idempotent_when_already_blacklisted(env_factory) -> None:
    e = await env_factory()
    await e.store.upsert_black("group", "777", "旧原因", "10001", "manual")
    now = int(time.time())
    for i in range(4):
        await e.store.add_group_event("777", "20000", "admin_set", "999", now=now - i - 1)
    await e.svc.handle_notice(notice("group_admin", sub_type="unset"), e.event)
    # 已在黑名单：只记日志，不重复拉黑/退群/通知（§9.1 幂等）
    assert e.blacklist.group_calls == []
    assert "set_group_leave" not in e.client.actions()
    assert e.notifier.sent == []


# ---------------- 风暴熔断（§9.1）与 tick ----------------


async def test_storm_activates_after_threshold_abuse_blocks(env_factory) -> None:
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    for gid in ("g1", "g2", "g3", "g4", "g5"):  # 默认 storm_threshold=5
        await e.svc.handle_notice(notice("group_admin", sub_type="set", group_id=gid), e.event)
    assert e.notifier.storm_modes == [True]
    storm_alerts = [t for c, t in e.notifier.sent if c == "storm"]
    assert len(storm_alerts) == 1
    assert "疑似批量恶意拉群" in storm_alerts[0]


async def test_storm_not_triggered_below_threshold(env_factory) -> None:
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    for gid in ("g1", "g2", "g3", "g4"):
        await e.svc.handle_notice(notice("group_admin", sub_type="set", group_id=gid), e.event)
    assert e.notifier.storm_modes == []


async def test_tick_deactivates_storm_after_window(env_factory) -> None:
    e = await env_factory({"abuse": {"admin_toggle_threshold": 1}})
    now = int(time.time())
    for gid in ("g1", "g2", "g3", "g4", "g5"):
        await e.svc.handle_notice(notice("group_admin", sub_type="set", group_id=gid), e.event)
    assert e.notifier.storm_modes == [True]
    window = e.cfg.abuse.storm_window_minutes * 60
    await e.svc.tick(now + window + 60)   # 窗口内已无命中 -> 解除
    assert e.notifier.storm_modes == [True, False]
    await e.svc.tick(now + window + 120)  # 再次 tick：不重复解除
    assert e.notifier.storm_modes == [True, False]
```

- [ ] Step 2A.2 运行确认失败：

```bash
python -m pytest tests/test_risk_service.py -v
```

预期：收集阶段报 `ImportError: cannot import name 'RiskService' from 'core.risk'`。

- [ ] Step 2A.3 修改 `core/risk.py`：把文件顶部 import 区替换为如下内容（新增 asyncio/logging/time 与回调类型所需导入）：

```python
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any

from core import texts
from core.store import Store

logger = logging.getLogger(__name__)
```

并在常量区（`CONSUMED_NOTICE_TYPES` 之后）追加回调类型别名：

```python
ClientGetter = Callable[[str], Any]                       # self_id -> aiocqhttp client（不可用返回 None）
AdminsGetter = Callable[[], Sequence[str]]                # -> Bot 全局管理员 QQ 列表
InspectFunc = Callable[[str, str, int], Awaitable[None]]  # (self_id, group_id, count)
```

- [ ] Step 2A.4 在 `core/risk.py` 文件末尾追加 `RiskService`（本 Cycle 的完整内容）：

```python
class RiskService:
    """风控域执行层（DESIGN §9）：采集落库、幂等滥用处置、事件通知、风暴熔断。

    依赖全部注入；平台调用统一经 _call（fail-open）。
    notifier / blacklist / tos 为鸭子类型（契约见计划头部"消费的既有契约"）。
    """

    def __init__(
        self,
        store: Store,
        cfg: Any,
        notifier: Any,
        client_getter: ClientGetter,
        blacklist: Any,
        tos: Any,
        admins_getter: AdminsGetter,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._client_getter = client_getter
        self._blacklist = blacklist
        self._tos = tos
        self._admins_getter = admins_getter
        self.inspect_func: InspectFunc | None = None  # main 装配 inspector.inspect_to_admin
        self._abuse_hits: list[int] = []  # 滥用拉黑时间戳（风暴熔断数据源，进程内即可）
        self._storm_active = False
        self._tasks: set[asyncio.Task] = set()
        self._closed = False

    # ---------------- 入口与生命周期 ----------------

    async def handle_notice(self, ev: Any, event: Any) -> None:
        """§9.3 事件表分发。采集与判定恒执行；通知受 notice.* 开关。

        整体兜底 try/except：notice 处理是高频必经点，异常不得外抛（DESIGN §14）。
        """
        self_id = str(event.get_self_id())
        now = int(time.time())
        try:
            if ev.notice_type == "group_admin" and str(ev.user_id) == self_id:
                await self._on_admin_toggle(ev, self_id, now)
        except Exception:
            logger.exception("notice 处理失败: type=%s group=%s", ev.notice_type, ev.group_id)

    async def tick(self, now: int) -> None:
        """统一调度循环钩子：风暴窗口维护——窗口内已无滥用命中则解除摘要模式（§9.1）。"""
        self._prune_hits(now)
        if self._storm_active and not self._abuse_hits:
            self._storm_active = False
            self._notifier.set_storm_mode(False)

    async def close(self) -> None:
        """terminate 时调用：取消并回收全部受管理任务（DESIGN §4.3）。"""
        self._closed = True
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """受管理后台任务：强引用集合 + done 回调移除（DESIGN §4.3）。"""
        if self._closed:
            coro.close()
            return
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---------------- 平台调用（fail-open） ----------------

    async def _call(self, self_id: str, action: str, **params: Any) -> Any:
        """统一平台调用容错：client 不可用或调用失败返回 None（风控 fail-open，§9.2/§14）。"""
        client = self._client_getter(self_id)
        if client is None:
            logger.warning("账号 %s 的 client 不可用，跳过 %s", self_id, action)
            return None
        try:
            return await client.call_action(action, self_id=int(self_id), **params)
        except Exception as exc:
            logger.warning("call_action %s 失败（fail-open）：%s", action, exc)
            return None

    async def _send_group(self, self_id: str, group_id: str, text: str) -> None:
        """群内发言；文案为空不发（texts 空模板语义）。"""
        if not text:
            return
        await self._call(self_id, "send_group_msg", group_id=int(group_id), message=text)

    async def _display_group_name(
        self, self_id: str, group_id: str, *, in_group: bool = True
    ) -> str:
        """通知用群名：在群则实时查询，否则回退 tos_status 快照，最后回退群号。"""
        if in_group:
            info = await self._call(self_id, "get_group_info", group_id=int(group_id))
            if isinstance(info, dict) and info.get("group_name"):
                return texts.truncate_untrusted(str(info["group_name"]), texts.GROUP_NAME_LIMIT)
        row = await self._store.get_tos(group_id, self_id)
        if row and row.group_name:
            return row.group_name
        return group_id

    # ---------------- 滥用统一处置（§9.1，幂等唯一入口） ----------------

    async def _handle_abuse(
        self, group_id: str, self_id: str, rule: str, detail: str, *, in_group: bool, now: int
    ) -> None:
        """滥用命中统一处置：拉黑(source=abuse) -> 在群则发告别文案并退群 -> 通知。

        幂等：目标已在黑名单 -> 只记日志，不重复动作/通知。admin_toggle / quick_kick /
        leave_loop / kick_block 多规则同时命中时由此保证只处置一次（§9.1）。
        告别文案先于拉黑发送：BlacklistService.block_group 的连带动作会立刻退群，
        先发后拉黑才能保证群内告别可达（净效果与 §9.1 顺序等价）；set_group_leave
        为连带退群被关闭（on_block_group_leave=false）时的兜底，重复调用由 _call 吞掉。
        """
        if await self._store.is_blacklisted("group", group_id):
            logger.info("群 %s 已在黑名单，滥用规则 %s 幂等跳过", group_id, rule)
            return
        group_name = await self._display_group_name(self_id, group_id, in_group=in_group)
        if in_group:
            await self._send_group(
                self_id, group_id, texts.render(self._cfg, "abuse_leave", rule=rule)
            )
        await self._blacklist.block_group(
            group_id, f"滥用风控自动拉黑（规则={rule}；{detail}）", "system", "abuse"
        )
        if in_group:
            await self._call(self_id, "set_group_leave", group_id=int(group_id))
        await self._store.add_audit(
            "abuse_block", f"group:{group_id}", f"规则={rule}；{detail}", "system", "auto", now=now
        )
        await self._record_abuse_hit(now)
        await self._notifier.send_admin(
            texts.render(
                self._cfg, "notice_abuse",
                group_name=group_name, group_id=group_id, rule=rule, detail=detail,
            ),
            category="abuse",
        )

    async def _record_abuse_hit(self, now: int) -> None:
        """记一次滥用拉黑并评估风暴熔断（§9.1 跨群协同攻击）。"""
        self._abuse_hits.append(now)
        self._prune_hits(now)
        if self._storm_active or not check_storm(self._abuse_hits, now, self._cfg.abuse):
            return
        self._storm_active = True
        self._notifier.set_storm_mode(True)
        await self._notifier.send_admin(
            f"疑似批量恶意拉群：{self._cfg.abuse.storm_window_minutes} 分钟内滥用拉黑已达 "
            f"{len(self._abuse_hits)} 次，管理员通知已切换为摘要模式。",
            category="storm",
        )

    def _prune_hits(self, now: int) -> None:
        since = now - self._cfg.abuse.storm_window_minutes * SECONDS_PER_MINUTE
        self._abuse_hits = [t for t in self._abuse_hits if t >= since]

    # ---------------- group_admin：被设/撤管理员（§9.3 行 1） ----------------

    async def _on_admin_toggle(self, ev: Any, self_id: str, now: int) -> None:
        """记事件 + 滑动窗口滥用检测（命中走统一处置并不再发常规通知）+ 通知/群内回应。"""
        event_type = "admin_set" if ev.sub_type == "set" else "admin_unset"
        operator = str(ev.operator_id or "")
        await self._store.add_group_event(ev.group_id, self_id, event_type, operator, now=now)
        window_start = now - self._cfg.abuse.admin_toggle_window_minutes * SECONDS_PER_MINUTE
        count = await self._store.count_group_events(
            ev.group_id, self_id, ["admin_set", "admin_unset"], window_start
        )
        if check_admin_toggle(count, self._cfg.abuse):
            detail = f"{self._cfg.abuse.admin_toggle_window_minutes} 分钟内设/撤管理员 {count} 次"
            await self._handle_abuse(
                ev.group_id, self_id, "admin_toggle", detail, in_group=True, now=now
            )
            return
        gate = (
            self._cfg.notice.on_admin_set
            if event_type == "admin_set"
            else self._cfg.notice.on_admin_unset
        )
        if not gate:
            return
        group_name = await self._display_group_name(self_id, ev.group_id)
        key = "notice_admin_set" if event_type == "admin_set" else "notice_admin_unset"
        await self._notifier.send_admin(
            texts.render(self._cfg, key, group_name=group_name, group_id=ev.group_id),
            category="admin_toggle",
        )
        await self._send_group(
            self_id, ev.group_id, texts.render(self._cfg, f"{key}_reply", group_name=group_name)
        )
```

- [ ] Step 2A.5 运行确认通过：

```bash
python -m pytest tests/test_risk_service.py tests/test_risk_rules.py -v
```

预期：`26 passed`（本文件 8 + Task 1 的 18）。

- [ ] Step 2A.6 提交：

```bash
git add core/risk.py tests/test_risk_service.py
git commit -m "feat: RiskService 滥用统一处置与设撤管理员检测（含风暴熔断）"
```

---
### Task 3: RiskService 被踢与禁言分支

**Files:**
- Modify: `core/risk.py`（handle_notice 增加 group_ban / group_decrease 分支；新增 _on_kick_me / _on_ban / _resolve_joined_at）
- Test: `tests/test_risk_service.py`（追加）

**Interfaces:**
- Consumes: Task 2 的 `_handle_abuse` / `_call` / `_display_group_name`；`check_quick_kick`；Store（get_tos / last_group_event / is_blacklisted / add_group_event / add_audit）；BlacklistService.block_group / block_user；`cfg.risk`（max_ban_days / kick_block_user / kick_block_group）、`cfg.abuse`（quick_kick_*）、`cfg.notice`（on_ban / on_kick）。
- Produces: `handle_notice` 覆盖 group_ban（超长禁言自动退群）与 group_decrease/kick_me（秒踢检测 + kick_block 拉黑），行为契约见 DESIGN §9.3 表行 2/3。

**Steps:**

#### Cycle 3A：kick_me——秒踢/kick_block 双命中幂等

- [ ] Step 3A.1 在 `tests/test_risk_service.py` 末尾追加失败测试：

```python
# ---------------- group_decrease/kick_me：被踢（§9.3 行 3） ----------------


async def test_quick_kick_double_hit_idempotent(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    await e.store.add_group_event("777", "20000", "join", "999", now=now - 60)  # 1 分钟前入群
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    # 秒踢（abuse）与 kick_block_group（默认开）同时命中：只拉黑一次、只发一次 abuse 通知（§9.1）
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]
    assert len([t for c, t in e.notifier.sent if c == "abuse"]) == 1
    # 被踢事件通知照常（on_kick 默认开）
    assert any(c == "kick" for c, _ in e.notifier.sent)
    # 踢人者拉黑（kick_block_user 默认开）
    assert [c[3] for c in e.blacklist.user_calls] == ["kick"]
    assert e.blacklist.user_calls[0][0] == "999"
    # 已不在群：不得尝试发群消息/退群
    assert "send_group_msg" not in e.client.actions()
    assert "set_group_leave" not in e.client.actions()


async def test_kick_beyond_quick_window_uses_kick_block(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    window = e.cfg.abuse.quick_kick_minutes * 60
    await e.store.add_group_event("777", "20000", "join", "999", now=now - window - 3600)
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    assert [c[3] for c in e.blacklist.group_calls] == ["kick"]  # 非秒踢：source=kick（§9.3）
    assert [c for c, _ in e.notifier.sent] == ["kick"]
    assert await e.store.count_group_events("777", "20000", ["kick_me"], 0) == 1


async def test_kick_unknown_join_time_skips_quick_kick(env_factory) -> None:
    e = await env_factory()
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    # 无 tos 行、无 join 事件 -> 秒踢规则跳过（§9.1），走 kick_block
    assert [c[3] for c in e.blacklist.group_calls] == ["kick"]


async def test_kick_block_disabled_only_notifies(env_factory) -> None:
    e = await env_factory({"risk": {"kick_block_user": False, "kick_block_group": False}})
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    assert e.blacklist.group_calls == []
    assert e.blacklist.user_calls == []
    assert [c for c, _ in e.notifier.sent] == ["kick"]


async def test_quick_kick_uses_tos_joined_at(env_factory) -> None:
    e = await env_factory()
    now = int(time.time())
    await e.store.upsert_tos_reset("777", "20000", "qq_main", "测试群", "pending", None, now=now - 120)
    await e.svc.handle_notice(notice("group_decrease", sub_type="kick_me"), e.event)
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]  # joined_at 取 tos_status（§9.1）
```

- [ ] Step 3A.2 运行确认失败：

```bash
python -m pytest tests/test_risk_service.py -v
```

预期：新增 5 个测试 FAILED（kick_me 分支尚未接入 handle_notice，`e.blacklist.group_calls == []` 与断言不符）。

- [ ] Step 3A.3 修改 `core/risk.py`：`handle_notice` 的 try 块内、group_admin 分支之后追加分发：

```python
            elif ev.notice_type == "group_decrease" and ev.sub_type == "kick_me":
                await self._on_kick_me(ev, self_id, now)
```

并在 `_on_admin_toggle` 之后追加实现：

```python
    # ---------------- group_decrease/kick_me：被踢（§9.3 行 3） ----------------

    async def _on_kick_me(self, ev: Any, self_id: str, now: int) -> None:
        """记事件 + 秒踢检测 + kick_block 拉黑 + 通知。

        秒踢（abuse）优先评估；kick_block_group 仅在群尚未被拉黑时执行——
        双命中场景由黑名单前置检查保证只拉黑/通知一次（§9.1）。
        kick_block_user 直接走 BlacklistService（其内部已实现管理员/审批员防自锁，§8.2）。
        """
        operator = str(ev.operator_id or "")
        await self._store.add_group_event(ev.group_id, self_id, "kick_me", operator, now=now)
        joined_at = await self._resolve_joined_at(ev.group_id, self_id)
        if check_quick_kick(joined_at, now, self._cfg.abuse):
            minutes = 0 if joined_at is None else max(0, (now - joined_at) // SECONDS_PER_MINUTE)
            await self._handle_abuse(
                ev.group_id, self_id, "quick_kick", f"入群后 {minutes} 分钟内被踢",
                in_group=False, now=now,
            )
        if self._cfg.risk.kick_block_group and not await self._store.is_blacklisted(
            "group", ev.group_id
        ):
            await self._blacklist.block_group(
                ev.group_id, "机器人被移出群，自动拉黑", "system", "kick"
            )
            await self._store.add_audit(
                "kick_block", f"group:{ev.group_id}", "被踢自动拉黑群", "system", "auto", now=now
            )
        if self._cfg.risk.kick_block_user and operator:
            await self._blacklist.block_user(
                operator, f"将机器人移出群 {ev.group_id}", "system", "kick"
            )
            await self._store.add_audit(
                "kick_block", f"user:{operator}", "被踢自动拉黑操作者", "system", "auto", now=now
            )
        if not self._cfg.notice.on_kick:
            return
        group_name = await self._display_group_name(self_id, ev.group_id, in_group=False)
        await self._notifier.send_admin(
            texts.render(
                self._cfg, "notice_kick",
                group_name=group_name, group_id=ev.group_id, operator_id=operator,
            ),
            category="kick",
        )

    async def _resolve_joined_at(self, group_id: str, self_id: str) -> int | None:
        """入群时间：tos_status.joined_at -> group_events 最近 join -> None（§9.1 规则 2）。"""
        row = await self._store.get_tos(group_id, self_id)
        if row and row.joined_at:
            return row.joined_at
        last_join = await self._store.last_group_event(group_id, self_id, "join")
        return last_join.created_at if last_join else None
```

- [ ] Step 3A.4 运行确认通过：

```bash
python -m pytest tests/test_risk_service.py -v
```

预期：`13 passed`。

- [ ] Step 3A.5 提交：

```bash
git add core/risk.py tests/test_risk_service.py
git commit -m "feat: RiskService 被踢分支（秒踢检测与 kick_block 双命中幂等）"
```

#### Cycle 3B：group_ban——超长禁言自动退群

- [ ] Step 3B.1 在 `tests/test_risk_service.py` 末尾追加失败测试：

```python
# ---------------- group_ban：被禁言/解禁（§9.3 行 2） ----------------


async def test_ban_over_limit_auto_leaves(env_factory) -> None:
    e = await env_factory({"risk": {"max_ban_days": 1}})
    await e.svc.handle_notice(notice("group_ban", duration=2 * 86400), e.event)
    assert "set_group_leave" in e.client.actions()
    assert len(await e.store.list_audit(action="ban_leave")) == 1
    bans = [t for c, t in e.notifier.sent if c == "ban"]
    assert len(bans) == 1
    assert "已自动退群" in bans[0]


async def test_ban_within_limit_only_notifies(env_factory) -> None:
    e = await env_factory({"risk": {"max_ban_days": 1}})
    await e.svc.handle_notice(notice("group_ban", duration=600), e.event)
    assert "set_group_leave" not in e.client.actions()
    assert [c for c, _ in e.notifier.sent] == ["ban"]


async def test_ban_zero_limit_unlimited(env_factory) -> None:
    e = await env_factory()  # 默认 max_ban_days=0：不限
    await e.svc.handle_notice(notice("group_ban", duration=30 * 86400), e.event)
    assert "set_group_leave" not in e.client.actions()


async def test_lift_ban_notice_text(env_factory) -> None:
    e = await env_factory()
    await e.svc.handle_notice(notice("group_ban", duration=0), e.event)
    bans = [t for c, t in e.notifier.sent if c == "ban"]
    assert len(bans) == 1
    assert "解除禁言" in bans[0]


async def test_ban_leave_runs_even_with_notice_off(env_factory) -> None:
    e = await env_factory({"risk": {"max_ban_days": 1}, "notice": {"on_ban": False}})
    await e.svc.handle_notice(notice("group_ban", duration=2 * 86400), e.event)
    assert "set_group_leave" in e.client.actions()  # 判定/动作恒执行（§9）
    assert e.notifier.sent == []
```

- [ ] Step 3B.2 运行确认失败：

```bash
python -m pytest tests/test_risk_service.py -v
```

预期：新增 5 个测试 FAILED（group_ban 分支未接入，无退群/无通知）。

- [ ] Step 3B.3 修改 `core/risk.py`：`handle_notice` 分发中 group_admin 分支之后（kick_me 分支之前）插入：

```python
            elif ev.notice_type == "group_ban" and str(ev.user_id) == self_id:
                await self._on_ban(ev, self_id, now)
```

并在 `_resolve_joined_at` 之后追加实现：

```python
    # ---------------- group_ban：被禁言/解禁（§9.3 行 2） ----------------

    async def _on_ban(self, ev: Any, self_id: str, now: int) -> None:
        """超长禁言自动退群（恒执行）；通知受 on_ban 开关。duration=0 为解禁。"""
        duration = int(ev.duration or 0)
        max_days = self._cfg.risk.max_ban_days
        group_name = await self._display_group_name(self_id, ev.group_id)  # 退群前先取名
        left = False
        if duration > 0 and max_days > 0 and duration > max_days * SECONDS_PER_DAY:
            await self._call(self_id, "set_group_leave", group_id=int(ev.group_id))
            await self._store.add_audit(
                "ban_leave", f"group:{ev.group_id}",
                f"禁言 {duration} 秒超过上限 {max_days} 天，自动退群", "system", "auto", now=now,
            )
            left = True
        if not self._cfg.notice.on_ban:
            return
        if duration == 0:
            duration_text = "解除禁言"
        else:
            duration_text = f"禁言 {duration} 秒" + ("，已自动退群" if left else "")
        await self._notifier.send_admin(
            texts.render(
                self._cfg, "notice_ban",
                group_name=group_name, group_id=ev.group_id,
                operator_id=str(ev.operator_id or ""), duration_text=duration_text,
            ),
            category="ban",
        )
```

- [ ] Step 3B.4 运行确认通过：

```bash
python -m pytest tests/test_risk_service.py -v
```

预期：`18 passed`。

- [ ] Step 3B.5 提交：

```bash
git add core/risk.py tests/test_risk_service.py
git commit -m "feat: RiskService 禁言分支（超长禁言自动退群）"
```

---
### Task 4: RiskService 入群分支（§9.2 检查 + 退群循环 + ToS 接入 + 延迟抽查排程）

**Files:**
- Modify: `core/risk.py`（handle_notice 增加 group_increase 分支；新增 JoinFacts / _on_self_join / _gather_join_facts / _check_mutual / _leave_for_risk / _schedule_new_group_inspect / _delayed_inspect）
- Test: `tests/test_risk_service.py`（追加）

**Interfaces:**
- Consumes: Task 1 `check_join` / `RISK_LEAVE_EVENT` / `LEAVE_LOOP_WINDOW_SECONDS` / `MUTUAL_CHECK_MAX_MEMBERS`；Task 2 `_handle_abuse` / `_call` / `_send_group` / `_spawn`；Store（is_blacklisted / add_group_event / count_group_events / add_audit）；`tos.handle_join` / `tos.get_cached`（Plan 3 契约）；`cfg.risk` / `cfg.notice.on_group_increase` / `cfg.inspect`（enabled / new_group_check / delay / default_count）；`admins_getter`（邀请人是否 Bot 管理员）；`event.get_platform_id()`（AstrMessageEvent，透传给 tos.handle_join）。
- Produces: `handle_notice` 覆盖 group_increase（user_id=self）全流程；`inspect_func` 注入点被消费（main 在 Task 6 绑定 `inspector.inspect_to_admin`）。

**Steps:**

- [ ] Step 4.1 在 `tests/test_risk_service.py` 末尾追加失败测试（入群分支全部 11 个用例）：

```python
# ---------------- group_increase：自己入群（§9.2 / §9.3 行 4） ----------------


def _join_env_responses(client: FakeClient, member_count: int = 50, group_name: str = "新群") -> None:
    client.responses["get_group_info"] = {
        "group_id": 777, "group_name": group_name, "member_count": member_count,
    }
    client.responses["get_group_list"] = [{"group_id": 777}]
    client.responses["get_group_member_list"] = [{"user_id": 111}, {"user_id": 222}]


async def test_join_pass_flows_into_tos_and_notifies(env_factory) -> None:
    e = await env_factory()
    _join_env_responses(e.client)
    await e.svc.handle_notice(notice("group_increase", operator_id="888"), e.event)
    assert e.tos.joins == [("777", "20000", "qq_main", "新群", "888")]
    assert [c for c, _ in e.notifier.sent] == ["join"]
    assert await e.store.count_group_events("777", "20000", ["join"], 0) == 1
    assert "set_group_leave" not in e.client.actions()


async def test_join_blacklisted_group_leaves_even_for_admin_inviter(env_factory) -> None:
    e = await env_factory()
    _join_env_responses(e.client)
    await e.store.upsert_black("group", "777", "test", "10001", "manual")
    await e.svc.handle_notice(notice("group_increase", operator_id="10001"), e.event)  # 管理员邀请
    assert "send_group_msg" in e.client.actions()  # risk_leave_blacklist 默认文案非空
    assert "set_group_leave" in e.client.actions()
    assert e.tos.joins == []  # 不进入 ToS 流程
    assert await e.store.count_group_events("777", "20000", [RISK_LEAVE_EVENT], 0) == 1
    assert len(await e.store.list_audit(action="risk_leave")) == 1
    assert [c for c, _ in e.notifier.sent] == ["risk"]


async def test_join_size_check_leaves(env_factory) -> None:
    e = await env_factory({"risk": {"min_group_size": 100}})
    _join_env_responses(e.client, member_count=50)
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "set_group_leave" in e.client.actions()
    assert e.tos.joins == []


async def test_join_admin_inviter_skips_size_check(env_factory) -> None:
    e = await env_factory({"risk": {"min_group_size": 100}})
    _join_env_responses(e.client, member_count=50)
    await e.svc.handle_notice(notice("group_increase", operator_id="10001"), e.event)  # Bot 管理员
    assert "set_group_leave" not in e.client.actions()
    assert len(e.tos.joins) == 1


async def test_join_capacity_check(env_factory) -> None:
    e = await env_factory({"risk": {"max_group_capacity": 1}})
    _join_env_responses(e.client)  # get_group_list 长度 1 >= 上限 1
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "set_group_leave" in e.client.actions()


async def test_join_mutual_member_check(env_factory) -> None:
    e = await env_factory({"risk": {"mutual_blacklist": ["6666"]}})
    _join_env_responses(e.client)
    e.client.responses["get_group_member_list"] = [{"user_id": 111}, {"user_id": 6666}]
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "set_group_leave" in e.client.actions()


async def test_join_mutual_skipped_for_huge_group(env_factory) -> None:
    e = await env_factory({"risk": {"mutual_blacklist": ["6666"]}})
    _join_env_responses(e.client, member_count=2001)  # §9.2：>2000 跳过全员拉取
    await e.svc.handle_notice(notice("group_increase"), e.event)
    assert "get_group_member_list" not in e.client.actions()
    assert len(e.tos.joins) == 1  # 探测跳过 -> 该项放行


async def test_join_fail_open_when_probes_fail(env_factory) -> None:
    e = await env_factory(
        {"risk": {"min_group_size": 100, "max_group_capacity": 1, "mutual_blacklist": ["6666"]}}
    )
    e.client.errors = {"get_group_info", "get_group_list", "get_group_member_list"}
    await e.svc.handle_notice(notice("group_increase"), e.event)
    # 全部探测失败 -> 各项检查跳过（fail-open），入群继续走 ToS（§9.2/§14）
    assert len(e.tos.joins) == 1
    assert "set_group_leave" not in e.client.actions()


async def test_leave_loop_auto_blacklists(env_factory) -> None:
    e = await env_factory({"risk": {"min_group_size": 100, "leave_loop_threshold": 2}})
    _join_env_responses(e.client, member_count=50)
    await e.svc.handle_notice(notice("group_increase"), e.event)  # 第 1 次风控退群
    assert await e.store.is_blacklisted("group", "777") is False
    await e.svc.handle_notice(notice("group_increase"), e.event)  # 第 2 次 -> 达阈值自动拉黑
    assert await e.store.is_blacklisted("group", "777") is True
    assert [c[3] for c in e.blacklist.group_calls] == ["abuse"]


async def test_new_group_check_schedules_delayed_inspect(env_factory) -> None:
    e = await env_factory({"inspect": {"new_group_check": True, "delay": 0}})
    _join_env_responses(e.client)
    calls: list[tuple[str, str, int]] = []

    async def fake_inspect(self_id: str, group_id: str, count: int) -> None:
        calls.append((self_id, group_id, count))

    e.svc.inspect_func = fake_inspect
    e.tos.cached[("777", "20000")] = "agreed"
    await e.svc.handle_notice(notice("group_increase"), e.event)
    await asyncio.sleep(0.05)  # 让 delay=0 的后台任务跑完
    assert calls == [("20000", "777", e.cfg.inspect.default_count)]


async def test_new_group_check_skips_pending_tos(env_factory) -> None:
    e = await env_factory({"inspect": {"new_group_check": True, "delay": 0}})
    _join_env_responses(e.client)
    calls: list[tuple[str, str, int]] = []

    async def fake_inspect(self_id: str, group_id: str, count: int) -> None:
        calls.append((self_id, group_id, count))

    e.svc.inspect_func = fake_inspect
    e.tos.cached[("777", "20000")] = "pending"  # 条款未同意：不抽查（§10）
    await e.svc.handle_notice(notice("group_increase"), e.event)
    await asyncio.sleep(0.05)
    assert calls == []
```

- [ ] Step 4.2 运行确认失败：

```bash
python -m pytest tests/test_risk_service.py -v
```

预期：新增 11 个测试 FAILED（group_increase 分支未接入，`e.tos.joins == []` 等断言不成立）。

- [ ] Step 4.3 修改 `core/risk.py`（三处）：

① `JoinVerdict` 定义之后追加事实对象：

```python
@dataclass(frozen=True)
class JoinFacts:
    """§9.2 判定所需事实快照；探测失败的项为 None（fail-open）。"""

    is_black_group: bool
    member_count: int | None
    bot_group_count: int | None
    mutual_hit: bool | None
    group_name: str
```

② `handle_notice` 分发中 kick_me 分支之后追加：

```python
            elif ev.notice_type == "group_increase" and str(ev.user_id) == self_id:
                await self._on_self_join(ev, event, self_id, now)
```

③ `_on_ban` 之后追加实现（本 Task 全部方法）：

```python
    # ---------------- group_increase：自己入群（§9.2 / §9.3 行 4） ----------------

    async def _on_self_join(self, ev: Any, event: Any, self_id: str, now: int) -> None:
        """记事件 -> §9.2 风控 -> 通过则 ToS 流程 + 通知 + 延迟抽查排程。"""
        inviter = str(ev.operator_id or "")
        await self._store.add_group_event(ev.group_id, self_id, "join", inviter, now=now)
        facts = await self._gather_join_facts(ev.group_id, self_id)
        inviter_is_admin = inviter in {str(a) for a in self._admins_getter()}
        verdict = check_join(
            facts.is_black_group, facts.member_count, facts.bot_group_count,
            facts.mutual_hit, inviter_is_admin, self._cfg.risk,
        )
        if not verdict.passed:
            await self._leave_for_risk(ev.group_id, self_id, facts, verdict, now)
            return
        await self._tos.handle_join(
            ev.group_id, self_id, str(event.get_platform_id()), facts.group_name, inviter
        )
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                texts.render(
                    self._cfg, "notice_group_increase",
                    group_name=facts.group_name or ev.group_id,
                    group_id=ev.group_id, operator_id=inviter,
                ),
                category="join",
            )
        self._schedule_new_group_inspect(ev.group_id, self_id)

    async def _gather_join_facts(self, group_id: str, self_id: str) -> JoinFacts:
        """采集 §9.2 判定所需事实；每项探测失败 -> None（fail-open，_call 内已记日志）。"""
        is_black = await self._store.is_blacklisted("group", group_id)
        info = await self._call(self_id, "get_group_info", group_id=int(group_id))
        member_count: int | None = None
        group_name = ""
        if isinstance(info, dict):
            raw_count = info.get("member_count")
            member_count = int(raw_count) if raw_count else None
            group_name = texts.truncate_untrusted(
                str(info.get("group_name", "")), texts.GROUP_NAME_LIMIT
            )
        groups = await self._call(self_id, "get_group_list")
        bot_group_count = len(groups) if isinstance(groups, list) else None
        mutual_hit = await self._check_mutual(group_id, self_id, member_count)
        return JoinFacts(is_black, member_count, bot_group_count, mutual_hit, group_name)

    async def _check_mutual(
        self, group_id: str, self_id: str, member_count: int | None
    ) -> bool | None:
        """互斥成员探测：名单为空恒 False；巨型群跳过拉取、拉取失败 -> None（§9.2 第 5 项）。"""
        mutual = {str(x) for x in self._cfg.risk.mutual_blacklist}
        if not mutual:
            return False
        if member_count is not None and member_count > MUTUAL_CHECK_MAX_MEMBERS:
            logger.info(
                "群 %s 人数 %s 超过 %s，跳过互斥成员拉取（§9.2）",
                group_id, member_count, MUTUAL_CHECK_MAX_MEMBERS,
            )
            return None
        members = await self._call(self_id, "get_group_member_list", group_id=int(group_id))
        if not isinstance(members, list):
            return None
        return any(str(m.get("user_id")) in mutual for m in members)

    async def _leave_for_risk(
        self, group_id: str, self_id: str, facts: JoinFacts, verdict: JoinVerdict, now: int
    ) -> None:
        """§9.2 命中：发文案 -> 退群 -> 记事件/审计 -> 通知 -> 24h 循环计数拉黑。"""
        r = self._cfg.risk
        text = "" if verdict.text_key is None else texts.render(
            self._cfg, verdict.text_key,
            group_name=facts.group_name or group_id, group_id=group_id,
            member_count=facts.member_count or 0, min_size=r.min_group_size,
            max_size=r.max_group_size, capacity=r.max_group_capacity,
        )
        await self._send_group(self_id, group_id, text)
        await self._call(self_id, "set_group_leave", group_id=int(group_id))
        await self._store.add_group_event(
            group_id, self_id, RISK_LEAVE_EVENT, verdict.rule, now=now
        )
        await self._store.add_audit(
            "risk_leave", f"group:{group_id}",
            f"入群风控命中（{verdict.rule}），自动退群", "system", "auto", now=now,
        )
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                f"已按风控规则（{verdict.rule}）退出群 "
                f"{facts.group_name or group_id}（{group_id}）。",
                category="risk",
            )
        leaves = await self._store.count_group_events(
            group_id, self_id, [RISK_LEAVE_EVENT], now - LEAVE_LOOP_WINDOW_SECONDS
        )
        if leaves >= r.leave_loop_threshold:
            await self._handle_abuse(
                group_id, self_id, "leave_loop",
                f"24 小时内风控退群 {leaves} 次", in_group=False, now=now,
            )

    def _schedule_new_group_inspect(self, group_id: str, self_id: str) -> None:
        """新群延迟抽查排程（§10）：开关开启且 main 已注入 inspect_func 才排程。"""
        if not (self._cfg.inspect.enabled and self._cfg.inspect.new_group_check):
            return
        if self.inspect_func is None:
            return
        self._spawn(self._delayed_inspect(group_id, self_id))

    async def _delayed_inspect(self, group_id: str, self_id: str) -> None:
        """延迟 inspect.delay 秒后执行；到点复查 ToS 缓存，条款未同意/未豁免不抽查（§10）。

        说明：Bot 管理员邀请（admin_invite_auto_agree）与豁免群在 handle_join 后
        即为 agreed/exempt，可直接抽查；pending 群跳过（条款未同意不读聊天记录）。
        """
        await asyncio.sleep(self._cfg.inspect.delay)
        inspect_func = self.inspect_func
        if inspect_func is None:
            return
        status = self._tos.get_cached(group_id, self_id)
        if status not in ("agreed", "exempt"):
            logger.info("群 %s 条款状态 %s，跳过新群自动抽查", group_id, status)
            return
        try:
            await inspect_func(self_id, group_id, self._cfg.inspect.default_count)
        except Exception:
            logger.exception("新群自动抽查失败: group=%s", group_id)
```

- [ ] Step 4.4 运行确认通过（全套回归）：

```bash
python -m pytest tests/ -v
```

预期：`tests/test_risk_service.py` 共 `29 passed`，全套无回归。

- [ ] Step 4.5 提交：

```bash
git add core/risk.py tests/test_risk_service.py
git commit -m "feat: RiskService 入群风控与退群循环拉黑（接入 ToS 与延迟抽查排程）"
```

---
### Task 5: core/inspect.py 抽查域

**Files:**
- Create: `core/inspect.py`
- Test: `tests/test_inspect.py`

**Interfaces:**
- Consumes: `texts.truncate_untrusted` / `texts.NICKNAME_LIMIT`；`cfg.inspect`（enabled / default_count / batch_size）；`client_getter`（同 Task 2 语义）；`Notifier.send_admin`；`Store.add_audit`（经 `audit_func` 绑定注入，保持构造签名 `InspectService(cfg, client_getter, notifier)` 可用）。
- Produces（Plan 5 消费）:
  - `FeatureUnsupportedError(RuntimeError)`——协议端不支持 `get_group_msg_history`（标准 OneBot v11 端）时抛出，调用方转为用户可读提示（DESIGN §10 / §16.5）。
  - `render_segments(segments: list[dict]) -> str`——纯函数：text 段保留、at 段转 `@qq`、媒体等其余段替换占位符（`[图片]`/`[文件]`/…，失效媒体不外发）；整体截断 500 字符。
  - `build_forward_nodes(messages: list[dict], batch_size: int) -> list[list[dict]]`——纯函数：历史消息 -> 分批 node 数据（`{"uin", "name", "content"}` 普通 dict，不依赖 astrbot 组件类；空内容消息跳过；`batch_size<=0` 视为单批）。
  - `build_text_digest(messages: list[dict], max_lines: int = 20) -> str`——纯函数：纯文本摘要（合并转发失败的降级形态 / 自动抽查经 notifier 投递的形态）。
  - `InspectService(cfg, client_getter, notifier, *, audit_func: AuditFunc | None = None, chain_builder=None, plain_builder=None)`；`clamp_count(count) -> int`（<=0 用 default_count，上限 100）；`async fetch_history(self_id, group_id, count) -> list[dict]`；`async inspect_to_event(event, group_id, count) -> None`（仅限已加入的群；audit action=inspect source=command）；`async inspect_to_admin(self_id, group_id, count) -> None`（新群自动抽查；文本摘要经 notifier 降级链投递；audit source=auto；协议端不支持时静默记日志）。
  - `nodes_to_chain(batch) -> MessageChain` / `text_to_chain(text) -> MessageChain`——默认 chain 构造函数，**函数体内**懒加载 astrbot 组件（模块顶层保持无 astrbot import；测试注入替身 builder，不触发懒加载）。

**Steps:**

#### Cycle 5A：纯函数（消息段渲染 / 分批组装 / 摘要）

- [ ] Step 5A.1 写失败测试 `tests/test_inspect.py`（初始内容）：

```python
"""core/inspect.py 单元测试：消息段渲染 / 分批组装 / 摘要 / 双入口抽查（DESIGN §10）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.config import StewardConfig
from core.inspect import (
    FeatureUnsupportedError,
    InspectService,
    build_forward_nodes,
    build_text_digest,
    render_segments,
)


def _msg(user_id: int, text: str, *, nickname: str = "甲", segments: list[dict] | None = None) -> dict:
    message = segments if segments is not None else [{"type": "text", "data": {"text": text}}]
    return {"sender": {"user_id": user_id, "nickname": nickname}, "message": message}


# ---------------- 纯函数 ----------------


def test_render_segments_text_and_placeholders() -> None:
    segments = [
        {"type": "text", "data": {"text": "看这个"}},
        {"type": "image", "data": {"url": "https://expired.example/x.jpg"}},
        {"type": "file", "data": {"name": "a.zip"}},
        {"type": "at", "data": {"qq": "123"}},
        {"type": "mface", "data": {}},
    ]
    assert render_segments(segments) == "看这个[图片][文件]@123[mface]"


def test_render_segments_strips_control_chars_and_truncates() -> None:
    segments = [{"type": "text", "data": {"text": "a\x00b" + "长" * 600}}]
    out = render_segments(segments)
    assert "\x00" not in out
    assert len(out) == 500  # MESSAGE_TEXT_LIMIT 截断（truncate_untrusted 语义，末尾省略号）
    assert out.endswith("…")


def test_build_forward_nodes_batching() -> None:
    messages = [_msg(i, f"m{i}") for i in range(5)]
    batches = build_forward_nodes(messages, batch_size=2)
    assert [len(b) for b in batches] == [2, 2, 1]
    assert batches[0][0] == {"uin": "0", "name": "甲", "content": "m0"}


def test_build_forward_nodes_skips_empty_and_handles_batch_size_zero() -> None:
    messages = [_msg(1, ""), _msg(2, "有内容")]
    batches = build_forward_nodes(messages, batch_size=0)
    assert len(batches) == 1
    assert [n["content"] for n in batches[0]] == ["有内容"]


def test_build_text_digest_tail_lines() -> None:
    messages = [_msg(i, f"第{i}条") for i in range(30)]
    digest = build_text_digest(messages, max_lines=3)
    lines = digest.splitlines()
    assert len(lines) == 3
    assert lines[-1].endswith("第29条")
```

- [ ] Step 5A.2 运行确认失败：

```bash
python -m pytest tests/test_inspect.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core.inspect'`。

- [ ] Step 5A.3 创建 `core/inspect.py`（本 Cycle 的完整内容）：

```python
"""抽查域：get_group_msg_history + 分批合并转发（DESIGN §10）。

- render_segments / build_forward_nodes / build_text_digest 为纯函数，可单测。
- 模块顶层不 import astrbot；MessageChain / Comp.Node 仅在默认 chain 构造函数
  （nodes_to_chain / text_to_chain）内部懒加载，测试注入替身 builder。
- 每次抽查（含新群自动抽查）落 audit_log action=inspect——读取聊天记录必须留痕。
- get_group_msg_history 为 NapCat/Lagrange 扩展 API，标准 OneBot v11 端不可用
  （DESIGN §16.5）：失败统一抛 FeatureUnsupportedError，由入口转为可读提示。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from core import texts

logger = logging.getLogger(__name__)

MAX_INSPECT_COUNT = 100     # §10：单次抽查数量上限
MESSAGE_TEXT_LIMIT = 500    # 单条消息文本入节点/摘要前的截断上限
DIGEST_MAX_LINES = 20       # 纯文本摘要默认行数

SEGMENT_PLACEHOLDERS: dict[str, str] = {
    "image": "[图片]",
    "file": "[文件]",
    "record": "[语音]",
    "video": "[视频]",
    "forward": "[合并转发]",
    "json": "[卡片]",
    "face": "[表情]",
}

ClientGetter = Callable[[str], Any]
AuditFunc = Callable[..., Awaitable[None]]  # 绑定 Store.add_audit（action, target, detail, operator, source）


class FeatureUnsupportedError(RuntimeError):
    """协议端不支持所需 API（标准 OneBot v11 无 get_group_msg_history）。"""


def render_segments(segments: list[dict]) -> str:
    """OneBot 消息段数组 -> 展示文本：text 保留、at 转 @qq、其余段替换占位符（§10）。

    失效媒体（历史消息的图片/文件 URL 大概率已过期）不外发，统一占位。
    输出经 truncate_untrusted 截断净化（控制字符过滤 + 上限 500）。
    """
    parts: list[str] = []
    for seg in segments:
        seg_type = str(seg.get("type", ""))
        data = seg.get("data") or {}
        if seg_type == "text":
            parts.append(str(data.get("text", "")))
        elif seg_type == "at":
            parts.append(f"@{data.get('qq', '')}")
        else:
            parts.append(SEGMENT_PLACEHOLDERS.get(seg_type, f"[{seg_type}]"))
    return texts.truncate_untrusted("".join(parts), MESSAGE_TEXT_LIMIT)


def _sender_name(msg: dict) -> str:
    sender = msg.get("sender") or {}
    raw = sender.get("card") or sender.get("nickname") or sender.get("user_id") or "?"
    return texts.truncate_untrusted(str(raw), texts.NICKNAME_LIMIT)


def build_forward_nodes(messages: list[dict], batch_size: int) -> list[list[dict]]:
    """历史消息 -> 分批 node 数据（纯函数，不依赖 astrbot 组件类）。

    每个 node 为 {"uin": str, "name": str, "content": str}；空内容消息跳过；
    batch_size <= 0 视为单批。发送层再经 nodes_to_chain 转为 Comp.Node。
    """
    nodes: list[dict] = []
    for msg in messages:
        content = render_segments(msg.get("message") or [])
        if not content:
            continue
        sender = msg.get("sender") or {}
        nodes.append(
            {
                "uin": str(sender.get("user_id") or "0"),
                "name": _sender_name(msg),
                "content": content,
            }
        )
    if batch_size <= 0:
        batch_size = len(nodes) or 1
    return [nodes[i : i + batch_size] for i in range(0, len(nodes), batch_size)]


def build_text_digest(messages: list[dict], max_lines: int = DIGEST_MAX_LINES) -> str:
    """纯文本摘要：合并转发失败的降级形态 / 自动抽查经 notifier 投递的形态（§10）。"""
    lines: list[str] = []
    for msg in messages[-max_lines:]:
        content = render_segments(msg.get("message") or [])
        if content:
            lines.append(f"{_sender_name(msg)}: {content}")
    return "\n".join(lines)
```

- [ ] Step 5A.4 运行确认通过：

```bash
python -m pytest tests/test_inspect.py -v
```

预期：`5 passed`。

- [ ] Step 5A.5 提交：

```bash
git add core/inspect.py tests/test_inspect.py
git commit -m "feat: 抽查域纯函数（消息段渲染/分批组装/文本摘要）"
```

#### Cycle 5B：InspectService（历史拉取 / 双入口 / 降级 / 审计）

- [ ] Step 5B.1 在 `tests/test_inspect.py` 末尾追加失败测试：

```python
# ---------------- InspectService ----------------


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.responses: dict[str, object] = {}
        self.errors: set[str] = set()

    async def call_action(self, action: str, **params: object):
        self.calls.append((action, params))
        if action in self.errors:
            raise RuntimeError(f"{action} failed")
        return self.responses.get(action)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        self.sent.append((category, text))


class FakeAudit:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str, str, str]] = []

    async def __call__(
        self, action: str, target: str, detail: str, operator: str, source: str,
        *, now: int | None = None,
    ) -> None:
        self.rows.append((action, target, detail, operator, source))


class FakeEvent:
    def __init__(self, fail_sends: int = 0) -> None:
        self.sent: list[object] = []
        self.fail_sends = fail_sends

    def get_self_id(self) -> str:
        return "20000"

    def get_sender_id(self) -> str:
        return "10001"

    async def send(self, chain: object) -> None:
        if self.fail_sends > 0:
            self.fail_sends -= 1
            raise RuntimeError("send failed")
        self.sent.append(chain)


def _service(cfg_overrides: dict | None = None):
    cfg = StewardConfig(cfg_overrides or {})
    client = FakeClient()
    notifier = FakeNotifier()
    audit = FakeAudit()
    svc = InspectService(
        cfg,
        lambda _sid: client,
        notifier,
        audit_func=audit,
        chain_builder=lambda batch: ("nodes", tuple(n["content"] for n in batch)),
        plain_builder=lambda text: ("plain", text),
    )
    return SimpleNamespace(cfg=cfg, client=client, notifier=notifier, audit=audit, svc=svc)


def test_clamp_count() -> None:
    s = _service()
    assert s.svc.clamp_count(0) == 20     # <=0 用 inspect.default_count
    assert s.svc.clamp_count(-5) == 20
    assert s.svc.clamp_count(7) == 7
    assert s.svc.clamp_count(500) == 100  # 上限 100（§10）


async def test_fetch_history_ok_and_malformed() -> None:
    s = _service()
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(1, "hi")]}
    assert len(await s.svc.fetch_history("20000", "777", 20)) == 1
    s.client.responses["get_group_msg_history"] = {"unexpected": True}
    assert await s.svc.fetch_history("20000", "777", 20) == []


async def test_fetch_history_unsupported_raises() -> None:
    s = _service()
    s.client.errors.add("get_group_msg_history")
    with pytest.raises(FeatureUnsupportedError):
        await s.svc.fetch_history("20000", "777", 20)


async def test_inspect_to_event_happy_path_batches_and_audits() -> None:
    s = _service({"inspect": {"batch_size": 2}})
    s.client.responses["get_group_list"] = [{"group_id": 777}]
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(i, f"m{i}") for i in range(3)]}
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 3)
    assert ev.sent == [("nodes", ("m0", "m1")), ("nodes", ("m2",))]
    assert s.audit.rows == [("inspect", "group:777", "抽查最近 3 条聊天记录", "10001", "command")]


async def test_inspect_to_event_rejects_not_joined() -> None:
    s = _service()
    s.client.responses["get_group_list"] = [{"group_id": 888}]
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 5)
    assert len(ev.sent) == 1
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "未加入" in text
    assert s.audit.rows == []  # 未读取记录不落 audit


async def test_inspect_to_event_unsupported_api_prompts() -> None:
    s = _service()
    s.client.responses["get_group_list"] = [{"group_id": 777}]
    s.client.errors.add("get_group_msg_history")
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 5)
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "协议端" in text


async def test_inspect_to_event_forward_failure_falls_back_to_digest() -> None:
    s = _service()
    s.client.responses["get_group_list"] = [{"group_id": 777}]
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(1, "重要内容")]}
    ev = FakeEvent(fail_sends=1)  # 第一次（合并转发）发送失败
    await s.svc.inspect_to_event(ev, "777", 5)
    assert len(ev.sent) == 1
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "重要内容" in text  # 降级纯文本摘要（§10）


async def test_inspect_disabled() -> None:
    s = _service({"inspect": {"enabled": False}})
    ev = FakeEvent()
    await s.svc.inspect_to_event(ev, "777", 5)
    kind, text = ev.sent[0]
    assert kind == "plain"
    assert "未启用" in text
    assert s.client.calls == []


async def test_inspect_to_admin_sends_digest_via_notifier() -> None:
    s = _service()
    s.client.responses["get_group_msg_history"] = {"messages": [_msg(1, "新群消息")]}
    await s.svc.inspect_to_admin("20000", "777", 10)
    assert len(s.notifier.sent) == 1
    category, text = s.notifier.sent[0]
    assert category == "inspect"
    assert "新群消息" in text
    assert s.audit.rows == [("inspect", "group:777", "抽查最近 1 条聊天记录", "system", "auto")]


async def test_inspect_to_admin_unsupported_is_silent() -> None:
    s = _service()
    s.client.errors.add("get_group_msg_history")
    await s.svc.inspect_to_admin("20000", "777", 10)
    assert s.notifier.sent == []
    assert s.audit.rows == []
```

- [ ] Step 5B.2 运行确认失败：

```bash
python -m pytest tests/test_inspect.py -v
```

预期：收集阶段报 `ImportError: cannot import name 'InspectService' from 'core.inspect'`。

- [ ] Step 5B.3 在 `core/inspect.py` 末尾追加（本 Cycle 的完整内容）：

```python
def nodes_to_chain(batch: list[dict]) -> Any:
    """node 数据 -> astrbot 合并转发链（默认实现）。

    astrbot 组件懒加载：模块顶层保持无框架依赖（Global Constraints 的唯一豁免形态），
    aiocqhttp 端对含 Node 的链自动走 send_*_forward_msg（FRAMEWORK-NOTES §7）。
    """
    import astrbot.api.message_components as comp
    from astrbot.api.event import MessageChain

    chain = MessageChain()
    for node in batch:
        uin = int(node["uin"]) if str(node["uin"]).isdigit() else 0
        chain.chain.append(
            comp.Node(uin=uin, name=node["name"], content=[comp.Plain(node["content"])])
        )
    return chain


def text_to_chain(text: str) -> Any:
    """纯文本 -> astrbot MessageChain（默认实现，懒加载同上）。"""
    from astrbot.api.event import MessageChain

    return MessageChain().message(text)


class InspectService:
    """抽查执行层（DESIGN §10）：指令入口回消息会话，自动入口走 notifier 降级链。"""

    def __init__(
        self,
        cfg: Any,
        client_getter: ClientGetter,
        notifier: Any,
        *,
        audit_func: AuditFunc | None = None,
        chain_builder: Callable[[list[dict]], Any] | None = None,
        plain_builder: Callable[[str], Any] | None = None,
    ) -> None:
        self._cfg = cfg
        self._client_getter = client_getter
        self._notifier = notifier
        self._audit = audit_func
        self._chain_builder = chain_builder or nodes_to_chain
        self._plain_builder = plain_builder or text_to_chain

    def clamp_count(self, count: int) -> int:
        """数量参数净化：<=0 用 inspect.default_count，上限 100（§10）。"""
        if count <= 0:
            count = self._cfg.inspect.default_count
        return max(1, min(count, MAX_INSPECT_COUNT))

    async def fetch_history(self, self_id: str, group_id: str, count: int) -> list[dict]:
        """拉取最近 count 条群消息；协议端不支持/调用失败 -> FeatureUnsupportedError。"""
        client = self._client_getter(self_id)
        if client is None:
            raise FeatureUnsupportedError(f"账号 {self_id} 的协议端连接不可用")
        try:
            resp = await client.call_action(
                "get_group_msg_history",
                group_id=int(group_id), count=count, self_id=int(self_id),
            )
        except Exception as exc:
            raise FeatureUnsupportedError(
                "当前协议端不支持消息历史查询（get_group_msg_history）"
            ) from exc
        messages = (resp or {}).get("messages")
        return messages if isinstance(messages, list) else []

    async def inspect_to_event(self, event: Any, group_id: str, count: int) -> None:
        """指令抽查：仅限已加入的群；合并转发回复，失败降级纯文本摘要；落 audit。"""
        self_id = str(event.get_self_id())
        if not self._cfg.inspect.enabled:
            await self._reply(event, "抽查功能未启用（inspect.enabled=false）。")
            return
        count = self.clamp_count(count)
        if not await self._is_joined(self_id, group_id):
            await self._reply(event, f"机器人未加入群 {group_id}，仅支持抽查已加入的群。")
            return
        try:
            messages = await self.fetch_history(self_id, group_id, count)
        except FeatureUnsupportedError as exc:
            await self._reply(event, str(exc))
            return
        if not messages:
            await self._reply(event, f"群 {group_id} 未取到聊天记录。")
            return
        await self._add_audit(group_id, len(messages), str(event.get_sender_id()), "command")
        for batch in build_forward_nodes(messages, self._cfg.inspect.batch_size):
            if not await self._send_nodes(event, batch):
                await self._reply(
                    event, "合并转发发送失败，降级为纯文本摘要：\n" + build_text_digest(messages)
                )
                return

    async def inspect_to_admin(self, self_id: str, group_id: str, count: int) -> None:
        """新群自动抽查（§10）：纯文本摘要经 notifier 降级链投递；协议端不支持时静默记日志。"""
        count = self.clamp_count(count)
        try:
            messages = await self.fetch_history(self_id, group_id, count)
        except FeatureUnsupportedError as exc:
            logger.warning("新群自动抽查跳过: %s", exc)
            return
        if not messages:
            return
        await self._add_audit(group_id, len(messages), "system", "auto")
        await self._notifier.send_admin(
            f"新群 {group_id} 自动抽查（最近 {len(messages)} 条）：\n"
            + build_text_digest(messages),
            category="inspect",
        )

    # ---------------- 内部辅助 ----------------

    async def _is_joined(self, self_id: str, group_id: str) -> bool:
        """仅限已加入的群（§10）；群列表拉取失败按未加入处理（读记录场景取保守侧）。"""
        client = self._client_getter(self_id)
        if client is None:
            return False
        try:
            groups = await client.call_action("get_group_list", self_id=int(self_id))
        except Exception:
            logger.warning("get_group_list 失败，抽查前置检查按未加入处理", exc_info=True)
            return False
        if not isinstance(groups, list):
            return False
        return any(str(g.get("group_id")) == str(group_id) for g in groups)

    async def _add_audit(self, group_id: str, count: int, operator: str, source: str) -> None:
        if self._audit is None:
            return
        await self._audit(
            "inspect", f"group:{group_id}", f"抽查最近 {count} 条聊天记录", operator, source
        )

    async def _reply(self, event: Any, text: str) -> None:
        try:
            await event.send(self._plain_builder(text))
        except Exception:
            logger.exception("抽查回复发送失败")

    async def _send_nodes(self, event: Any, batch: list[dict]) -> bool:
        """发送一批合并转发节点；失败返回 False（由调用方降级为文本摘要）。"""
        try:
            await event.send(self._chain_builder(batch))
            return True
        except Exception:
            logger.warning("合并转发发送失败，将降级为纯文本摘要", exc_info=True)
            return False
```

- [ ] Step 5B.4 运行确认通过（全套回归）：

```bash
python -m pytest tests/ -v
```

预期：`tests/test_inspect.py` 共 `15 passed`，全套无回归。

- [ ] Step 5B.5 提交：

```bash
git add core/inspect.py tests/test_inspect.py
git commit -m "feat: InspectService 双入口抽查（合并转发/摘要降级/审计留痕）"
```

---
### Task 6: main.py 装配（_notice_handler 注入 / 抽查指令 / 调度接入 / 清理）

**Files:**
- Modify: `main.py`

**Interfaces:**
- Consumes: Plan 1-3 在 main 装配的 `self.store` / `self.cfg` / `self.notifier` / `self.blacklist` / `self.tos`、Plan 2 分流器的 `self._notice_handler` 注入点、统一调度循环的 tick 服务清单（下文以 `self._tick_services: list` 为基准）；`filter.permission_type(ADMIN)` / `filter.platform_adapter_type(AIOCQHTTP)` / `filter.command`（FRAMEWORK-NOTES §2）；`context.get_config()["admins_id"]`、`context.platform_manager.get_insts()` / `platform.get_client()`（FRAMEWORK-NOTES §6）。
- Produces（Plan 5 消费）: `self.risk: RiskService`、`self.inspector: InspectService`；`抽查` 指令；`self._on_notice`（已赋给 `self._notice_handler`）。

**命名说明**：本 Task 代码以 Plan 1-3 装配的属性名 `self.store` / `self.cfg` / `self.notifier` / `self.blacklist` / `self.tos` / `self._tick_services` 为基准书写；若既有 main.py 实际使用了不同属性名（如 `self._store`），按现况做同名替换——跨计划契约只约定行为：`blacklist`/`tos`/`_notice_handler` 名称固定（Plan 2/3 契约），tick 服务会被统一循环以 `await svc.tick(now)` 调用。若 Plan 2/3 已存在同语义的 `_admin_ids` / `_client_for` helper（TosService 对账同样需要），**复用现有实现并跳过对应定义**，不重复造。

**Steps:**

- [ ] Step 6.1 在 `main.py` 顶部 import 区追加（保持既有 import 不动）：

```python
from core.inspect import InspectService
from core.risk import RiskService, should_consume
```

- [ ] Step 6.2 在 `initialize()` 中、Plan 2/3 既有装配（store/cfg/notifier/blacklist/tos）完成之后、后台调度循环启动之前追加：

```python
        # ---- Plan 4：风控与抽查装配 ----
        self.inspector = InspectService(
            self.cfg,
            self._client_for,
            self.notifier,
            audit_func=self.store.add_audit,
        )
        self.risk = RiskService(
            self.store,
            self.cfg,
            self.notifier,
            self._client_for,
            self.blacklist,
            self.tos,
            self._admin_ids,
        )
        self.risk.inspect_func = self.inspector.inspect_to_admin
        self._notice_handler = self._on_notice
        self._tick_services.append(self.risk)
```

- [ ] Step 6.3 在 `Steward` 类中追加 helper（若 Plan 2/3 已有同语义实现则复用并跳过）：

```python
    def _admin_ids(self) -> list[str]:
        """Bot 全局管理员 QQ 列表（读全局配置 admins_id；core 不碰 astrbot）。"""
        return [str(x) for x in self.context.get_config().get("admins_id", [])]

    def _client_for(self, self_id: str):
        """按账号解析 aiocqhttp client；不可用返回 None（绝不静默换账号，DESIGN §4.2）。

        client 为共享 CQHttp 实例，多账号由 call_action(self_id=) 路由
        （FRAMEWORK-NOTES §6）；此处返回首个可用的 aiocqhttp 平台 client。
        """
        for platform in self.context.platform_manager.get_insts():
            meta = platform.meta()
            if meta.name != "aiocqhttp":
                continue
            try:
                return platform.get_client()
            except Exception:
                self.logger.warning("平台 %s 的 client 不可用", meta.id)
        return None
```

- [ ] Step 6.4 在 `Steward` 类中追加 notice 消费入口与 `抽查` 指令：

```python
    async def _on_notice(self, ev, event: AstrMessageEvent) -> None:
        """Plan 2 分流器注入点：消费 §9 所列 notice -> RiskService；消费后 stop_event。

        未消费的 notice（戳一戳、他人进退群等）直接 return 不 stop，
        不影响其他插件（DESIGN §4.1）。
        """
        if not should_consume(ev, str(event.get_self_id())):
            return
        await self.risk.handle_notice(ev, event)
        event.stop_event()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.command("抽查")
    async def cmd_inspect(self, event: AstrMessageEvent, group_id: str, count: int = 0):
        """抽查 [群号] [数量]：拉取群最近聊天记录并以合并转发回复（仅 Bot 管理员，§10）。"""
        await self.inspector.inspect_to_event(event, group_id, count)
```

实现纪律（DESIGN §4.1 / FRAMEWORK-NOTES §2）：若日后需为本指令指定 priority，必须写在**最内层** `@filter.command` 上（外层装饰器的 kwargs 会被框架静默丢弃）；本指令使用默认优先级，无需指定。`count` 缺省 0 由 `clamp_count` 归一到 `inspect.default_count`。

- [ ] Step 6.5 在 `terminate()` 既有清理序列中、关闭 DB 之前加入：

```python
        await self.risk.close()
```

（延迟抽查等 RiskService 受管理任务随之统一 cancel；Notifier/Store 的关闭顺序维持 Plan 1-3 现状不动。）

- [ ] Step 6.6 回归 + 语法检查（事件 handler 薄壳不做单测——DESIGN §15；main 装配正确性靠 Task 1-5 的服务层测试 + 人工联调兜底）：

```bash
python -m pytest tests/ -v
python -c "import py_compile; py_compile.compile('main.py', doraise=True)"
```

预期：全套测试通过（Task 1-5 合计 62 个用例无回归）、main.py 编译无误。

- [ ] Step 6.7 人工联调检查单（不阻塞提交，逐项记录结果）：
  - [ ] 测试群把 Bot 设为管理员 → 管理员收到 notice_admin_set 通知（关 `notice.on_admin_set` 后不再通知但 group_events 有记录）
  - [ ] 10 分钟内连续设/撤共 4 次 → Bot 发 abuse_leave、退群、群进黑名单、管理员收到 notice_abuse
  - [ ] `抽查 <群号>` → 收到合并转发；`抽查 <未加入群号>` → "仅支持抽查已加入的群"；标准 OneBot 端 → "协议端不支持"提示
  - [ ] 被拉入黑名单群 → Bot 发 risk_leave_blacklist 文案并退群（Bot 管理员邀请也一样）
  - [ ] `audit_log` 能查到 inspect / abuse_block / risk_leave / kick_block / ban_leave 记录
  - [ ] `inspect.new_group_check=true` 时被管理员拉入新群 → delay 秒后管理员收到自动抽查摘要

- [ ] Step 6.8 提交：

```bash
git add main.py
git commit -m "feat: main 接入 notice 风控处理、抽查指令与统一调度"
```

---

## 后续计划交接注意事项（Handoff Notes，Plan 5 必读）

- **Plan 5 消费面**：`self.risk: RiskService`（LLM 工具/WebUI 只需读黑名单与 audit 数据即可展示风控结果，无需直接调 risk 内部方法）；`self.inspector.inspect_to_event(event, group_id, count)` 可被 LLM 工具直接复用（内部已落 audit source=command；若 LLM 入口需要区分 source=llm，为 `inspect_to_event` 追加 keyword-only `source: str = "command"` 参数属兼容扩展，不破坏本契约）。
- **解除拉黑**（§9.1 误判兜底）由 Plan 2 的 `解除拉黑` 指令 / Plan 5 的 LLM 工具与 WebUI 承担，本计划不实现、不重复。
- **风暴计数为进程内状态**：重启清零（窗口默认 30 分钟，可接受）；如需持久化，改查 `audit_log` action=abuse_block 计数即可，本计划不做（YAGNI）。
- **InspectService 构造**：契约位置参数 `(cfg, client_getter, notifier)` 之外增加了 keyword-only `audit_func` / `chain_builder` / `plain_builder`（均有默认值，`InspectService(cfg, client_getter, notifier)` 仍可直接构造）；main 装配必须传 `audit_func=self.store.add_audit`，否则抽查不留痕。
- **notice_group_increase 通知职责在 RiskService**（§9.3 表行 4）：Plan 3 的 `TosService.handle_join` 不应重复发送入群通知，只负责条款流程；如联调发现双通知，以本计划为准移除 ToS 侧的重复发送。
- **group_events.event_type 扩展**：本计划新增 `risk_leave` 值（§9.2 退群循环计数）；DESIGN §5 注释列出的 4 个值为初始集合，清理任务按 `retention.group_events_days` 统一回收，无需迁移。
