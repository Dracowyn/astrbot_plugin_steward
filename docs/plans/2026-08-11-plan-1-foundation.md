# astrbot_plugin_steward Plan 1: 基础设施 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 搭建插件仓库骨架与 5 个零平台依赖的 core 基础模块（store / config / texts / accounts / notify），为后续 4 份计划（ToS、审批、风控/关系、LLM 工具/WebUI）提供稳定的持久化、配置、文案、账号与通知底座。

**Architecture:** `main.py` 仅为 Star 入口骨架；`core/` 下各模块纯 Python（aiosqlite + 标准库），不 import astrbot，平台副作用一律经依赖注入（notify 的 send_func 回调）进入。数据层为单文件 SQLite（WAL + `PRAGMA user_version` 迁移），跨 await 的状态迁移一律走 CAS 方法（rowcount 判定）。

**Tech Stack:** Python 3.10+, aiosqlite, pytest + pytest-asyncio

## Global Constraints

（摘自 docs/DESIGN.md，实现全程有效）

- 仅支持 aiocqhttp（OneBot v11），不做多平台抽象（DESIGN §2）。
- `core/` 下所有模块**不得顶层 import astrbot**（main.py 除外）；平台副作用经依赖注入进入 core（DESIGN §4）。
- SQLite：aiosqlite + WAL + `PRAGMA user_version` 迁移；单连接只保证单条 SQL 原子，跨 await 的读-改-写一律 CAS（`UPDATE ... WHERE status=?` + rowcount 判定）（DESIGN §4.3）。
- 所有用户可控文本入库/入模板前截断 + 控制字符过滤：nickname/group_name ≤200、comment ≤500（DESIGN §5/§13）。
- `requests.flag` 只存库，不进任何消息或日志正文（DESIGN §5）。
- 所有写操作落 `audit_log`（store 提供 `add_audit`，各域执行函数负责调用；本计划只交付能力，不产生业务写入）（DESIGN §5）。
- 文案渲染单遍 `format_map`，缺失占位符原样保留并 warning，防跨字段注入（DESIGN §13）。
- 通知投递失败降级记日志，绝不向调用方抛异常；私聊投递失败逐个容错（DESIGN §14）。
- 黑名单为全局语义（跨 self_id 生效）；tos/requests 按 self_id 隔离（DESIGN §16.8）。
- 代码规范：类型注解、dataclass 行对象、早返回、不可变优先；文件 <800 行、函数 <50 行。
- 测试：pytest + pytest-asyncio（`asyncio_mode=auto`），命令统一 `python -m pytest tests/ -v`（工作目录=插件根目录）；store/texts/config 层覆盖率 ≥80%，用 pytest-cov 在 Final Verification 中以 `--cov-fail-under=80` 强制（DESIGN §15）。

## Task Overview

| Task | 名称 | 交付物 |
|---|---|---|
| 1 | 插件仓库初始化 | git 仓库、metadata.yaml、requirements、pytest 基建、最小 main.py、首次 commit |
| 2 | core/store.py | SQLite 访问层（全部建表 SQL、迁移框架、CRUD/CAS/清理） |
| 3 | core/config.py + _conf_schema.json | 强类型配置封装 + 完整配置 schema |
| 4 | core/texts.py | 内置默认文案 + 安全渲染 + 截断净化工具 |
| 5 | core/accounts.py | 账号注册表（meta 表持久化） |
| 6 | core/notify.py | 管理员通知统一投递（降级链/节流合并/风暴摘要） |

执行约定：工作目录 = `e:\Projects\Python\AstrBot\data\plugins\astrbot_plugin_steward`（下文简称"插件根目录"，所有相对路径基于它）。测试命令统一 `python -m pytest tests/ -v`。

---

### Task 1: 插件仓库初始化

**Files:**
- Create: `.gitignore`
- Create: `metadata.yaml`
- Create: `requirements.txt`
- Create: `requirements-dev.txt`
- Create: `pyproject.toml`（pytest 配置：asyncio_mode=auto）
- Create: `main.py`
- Test: `tests/test_smoke.py`
- 首次 commit 包含：`docs/DESIGN.md`、`docs/FRAMEWORK-NOTES.md`、`docs/plans/2026-08-11-plan-1-foundation.md`

**Interfaces:**
- Consumes: `astrbot.api.star.Star / Context`、`astrbot.api.AstrBotConfig`（仅 main.py；FRAMEWORK-NOTES §1：`register` 装饰器已废弃，框架自动识别 Star 子类）。
- Produces: `class Steward(Star)`，`__init__(self, context: Context, config: AstrBotConfig | None = None)`、`async def initialize(self) -> None`、`async def terminate(self) -> None`（后续计划在这两个方法内装配/关闭基础设施）。

**Steps:**

- [ ] Step 1.1 初始化 git 仓库并确认干净状态：

```bash
git init
git status
```

预期：`Initialized empty Git repository ...`，untracked 仅有 `docs/`。

- [ ] Step 1.2 写失败测试 `tests/test_smoke.py`（完整内容）：

```python
"""Task 1 冒烟测试：插件骨架文件齐备且 main.py 语法合法。"""

from __future__ import annotations

import py_compile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_FILES = (
    ".gitignore",
    "metadata.yaml",
    "requirements.txt",
    "requirements-dev.txt",
    "pyproject.toml",
    "main.py",
)


def test_required_files_exist() -> None:
    for name in REQUIRED_FILES:
        assert (ROOT / name).is_file(), f"缺少必需文件: {name}"


def test_metadata_declares_plugin_identity() -> None:
    content = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    assert "name: astrbot_plugin_steward" in content
    assert "version: 0.1.0" in content
    assert "author: Dracowyn" in content
    assert "aiocqhttp" in content


def test_gitignore_covers_db_artifacts() -> None:
    content = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("__pycache__/", "*.db", "*.db-wal", "*.db-shm"):
        assert pattern in content, f".gitignore 缺少: {pattern}"


def test_main_py_compiles() -> None:
    py_compile.compile(str(ROOT / "main.py"), doraise=True)
```

- [ ] Step 1.3 安装开发依赖并运行测试，确认失败：

```bash
python -m pip install "pytest>=8" "pytest-asyncio>=0.23" "pytest-cov>=4.1" "aiosqlite>=0.19"
python -m pytest tests/ -v
```

预期：`test_required_files_exist` FAILED（`AssertionError: 缺少必需文件: .gitignore`）。

- [ ] Step 1.4 创建 `.gitignore`（完整内容）：

```
__pycache__/
*.db
*.db-wal
*.db-shm
.pytest_cache/
```

- [ ] Step 1.5 创建 `metadata.yaml`（完整内容；repo 为占位，发布前替换为真实仓库地址）：

```yaml
name: astrbot_plugin_steward
display_name: QQ 管家
desc: QQ 管家：好友申请/群邀请审批、群与好友关系管理、群事件通知、服务条款（ToS）与入群风控。
version: 0.1.0
author: Dracowyn
repo: https://github.com/Dracowyn/astrbot_plugin_steward
support_platforms:
  - aiocqhttp
```

- [ ] Step 1.6 创建 `requirements.txt`（锁定主版本下限）：

```
aiosqlite>=0.19
```

创建 `requirements-dev.txt`：

```
pytest>=8
pytest-asyncio>=0.23
pytest-cov>=4.1
aiosqlite>=0.19
```

创建 `pyproject.toml`（pytest 配置：异步测试免装饰器；`pythonpath = ["."]` 保证从 tests/ 内能 `import core`）：

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
pythonpath = ["."]
```

- [ ] Step 1.7 创建最小 `main.py`（完整内容）：

```python
"""astrbot_plugin_steward —— QQ 管家插件入口。

main.py 只做装饰器注册与转发，不写业务逻辑（DESIGN §4）。
Plan 1 阶段仅提供 Star 骨架；事件 handler 与业务装配在后续计划接入。
"""

from __future__ import annotations

from astrbot.api import AstrBotConfig
from astrbot.api.star import Context, Star


class Steward(Star):
    """QQ 管家：审批 / 关系管理 / 群事件通知 / ToS / 风控。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config

    async def initialize(self) -> None:
        """插件激活时调用。后续计划在此装配 Store / StewardConfig / 后台任务。"""

    async def terminate(self) -> None:
        """插件禁用/重载时调用。后续计划在此 cancel 后台任务并关闭 DB 连接。"""
```

- [ ] Step 1.8 运行测试确认全部通过：

```bash
python -m pytest tests/ -v
```

预期：`4 passed`。

- [ ] Step 1.9 首次提交（包含 docs/ 下设计文档、框架事实清单与本计划）：

```bash
git add .gitignore metadata.yaml requirements.txt requirements-dev.txt pyproject.toml main.py tests/ docs/
git commit -m "chore: 插件仓库初始化（骨架、元数据、pytest 基建）"
```

---
### Task 2: core/store.py —— SQLite 访问层

**Files:**
- Create: `core/__init__.py`
- Create: `core/store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: 仅 `aiosqlite` + 标准库（**不 import astrbot**）。
- Produces（后续计划按此签名消费，不得改动）:
  - 行对象 dataclass：`TosRow` / `RequestRow` / `BlackRow` / `GroupEventRow` / `AuditRow`（GroupEventRow 为 `last_group_event` 的返回行对象，与 DESIGN §5 group_events 列一一对应）。
  - `class Store:`
    - `async def open(self, db_path: Path) -> None` / `async def close(self) -> None` / `async def user_version(self) -> int`
    - meta：`async def get_meta(self, key: str) -> str | None`、`async def set_meta(self, key: str, value: str) -> None`
    - tos：`async def get_tos(self, group_id: str, self_id: str) -> TosRow | None`、`async def upsert_tos_reset(self, group_id: str, self_id: str, platform_id: str, group_name: str, status: str, deadline: int | None, *, status_source: str = "event", now: int | None = None) -> None`、`async def cas_update_tos_status(self, group_id: str, self_id: str, expect: str, new: str, *, now: int | None = None, **fields) -> bool`、`async def list_tos(self, self_id: str | None = None, status: str | None = None) -> list[TosRow]`
    - requests：`async def insert_request(self, *, kind: str, flag: str, user_id: str, nickname: str, group_id: str | None, group_name: str, comment: str, self_id: str, platform_id: str, expires_at: int, now: int | None = None) -> int`（含同源旧 pending 置 expired）、`async def get_request(self, request_id: int) -> RequestRow | None`、`async def cas_claim_request(self, request_id: int, decided_by: str, *, now: int | None = None) -> RequestRow | None`、`async def finalize_request(self, request_id: int, status: str, reason: str, *, now: int | None = None) -> None`、`async def list_requests(self, status: str | None = None, kind: str | None = None, page: int = 1, page_size: int = 30) -> list[RequestRow]`、`async def expire_stale_requests(self, now: int) -> int`
    - blacklist：`async def upsert_black(self, target_type: str, target_id: str, reason: str, operator: str, source: str, *, now: int | None = None) -> None`、`async def remove_black(self, target_type: str, target_id: str) -> bool`、`async def is_blacklisted(self, target_type: str, target_id: str) -> bool`、`async def list_black(self) -> list[BlackRow]`
    - events：`async def add_group_event(self, group_id: str, self_id: str, event_type: str, operator_id: str, *, now: int | None = None) -> None`、`async def count_group_events(self, group_id: str, self_id: str, types: list[str], since_ts: int) -> int`、`async def last_group_event(self, group_id: str, self_id: str, event_type: str) -> GroupEventRow | None`
    - audit：`async def add_audit(self, action: str, target: str, detail: str, operator: str, source: str, *, now: int | None = None) -> None`、`async def list_audit(self, page: int = 1, page_size: int = 30, action: str | None = None, source: str | None = None) -> list[AuditRow]`
    - 清理：`async def purge_expired(self, retention_cfg, *, now: int | None = None) -> dict[str, int]`（retention_cfg 鸭子类型：`audit_log_days` / `requests_days` / `group_events_days` 三个 int 属性）
  - 时间参数约定：所有写方法带 `now: int | None = None`（None 时取 `int(time.time())`），测试传显式时间戳保证确定性。

体量控制：本任务完成后 `core/store.py` 约 700–720 行（<800，**已接近阈值**）。后续计划若需在 store 上扩展，应优先考虑按表拆分为 `core/store/` 包（`__init__.py` 保持 `from core.store import Store, TosRow, ...` 导入路径不变），而不是继续往单文件里加。

净化约定（后续计划消费 store 时必须遵守）：所有来自 OneBot 侧的用户可控文本（nickname / group_name / comment / 黑名单 reason / audit detail 中的引用文本）**由调用方先经 `texts.truncate_untrusted` 截断净化后再传入 store 写入方法**——store 层不重复清洗（单一职责，也避免双重截断掩盖调用方遗漏）。

**Steps:**

#### Cycle 2A：建表迁移 + meta 表

- [ ] Step 2A.1 写失败测试 `tests/test_store.py`（初始内容）：

```python
"""core/store.py 单元测试：临时库测建表迁移 / CRUD / CAS / 清理（DESIGN §15）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core.store import Store


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


async def test_open_creates_schema_and_sets_user_version(tmp_path: Path) -> None:
    s = Store()
    await s.open(tmp_path / "steward.db")
    assert await s.user_version() == 1
    await s.close()
    # 二次 open 幂等：迁移不重跑、不报"表已存在"
    s2 = Store()
    await s2.open(tmp_path / "steward.db")
    assert await s2.user_version() == 1
    await s2.close()


async def test_wal_mode_enabled(store: Store) -> None:
    cursor = await store.db.execute("PRAGMA journal_mode")
    row = await cursor.fetchone()
    assert row[0].lower() == "wal"


async def test_all_tables_created(store: Store) -> None:
    cursor = await store.db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    )
    names = {row["name"] for row in await cursor.fetchall()}
    assert {"meta", "tos_status", "requests", "blacklist", "group_events", "audit_log"} <= names


async def test_meta_roundtrip(store: Store) -> None:
    assert await store.get_meta("bootstrapped:10001") is None
    await store.set_meta("bootstrapped:10001", "1")
    assert await store.get_meta("bootstrapped:10001") == "1"
    await store.set_meta("bootstrapped:10001", "2")  # 覆盖写
    assert await store.get_meta("bootstrapped:10001") == "2"
```

- [ ] Step 2A.2 运行确认失败：

```bash
python -m pytest tests/test_store.py -v
```

预期：收集阶段报 `ModuleNotFoundError: No module named 'core'`。

- [ ] Step 2A.3 创建 `core/__init__.py`：

```python
"""astrbot_plugin_steward 核心域模块。

本包内所有模块不得顶层 import astrbot（DESIGN §4 分层原则）；
平台副作用一律经依赖注入进入。
"""
```

- [ ] Step 2A.4 创建 `core/store.py`（本 Cycle 的完整内容；建表 SQL 逐字来自 DESIGN §5）：

```python
"""SQLite 访问层：建表 / 迁移 / CRUD / 清理（DESIGN §5）。

纯 aiosqlite + 标准库实现，不 import astrbot。
单连接只保证单条 SQL 原子，跨 await 的状态迁移一律走 CAS 方法
（UPDATE ... WHERE 前置状态 + rowcount 判定，DESIGN §4.3）。
所有写方法带 now 参数（None 取当前时间），测试传显式时间戳。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

FINAL_REQUEST_STATUSES: tuple[str, ...] = (
    "approved",
    "rejected",
    "blocked",
    "expired",
    "failed",
)

_SCHEMA_V1 = """
CREATE TABLE meta (              -- 键值杂项：bootstrapped:<self_id>、账号注册表等
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE tos_status (
  group_id     TEXT NOT NULL,
  self_id      TEXT NOT NULL,
  platform_id  TEXT NOT NULL,
  group_name   TEXT DEFAULT '',
  status       TEXT NOT NULL,          -- pending / agreed / exempt / left
  status_source TEXT DEFAULT 'event',  -- bootstrap / enforce / event / webui（供回滚区分）
  agreed_by    TEXT,                   -- 同意人 QQ；WebUI 操作记 'webui:<用户名>'
  tos_version  TEXT DEFAULT '',        -- 同意时条款文本哈希（审计用）
  joined_at    INTEGER,
  deadline     INTEGER,                -- NULL = 永不超时（timeout_hours<=0 时）
  last_prompt_at INTEGER,
  reminded     INTEGER DEFAULT 0,
  updated_at   INTEGER NOT NULL,
  PRIMARY KEY (group_id, self_id)
);

CREATE TABLE requests (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,   -- 审批编号，对用户可见
  kind       TEXT NOT NULL,            -- friend / group_invite
  flag       TEXT NOT NULL,            -- OneBot 审批凭据（只在库里，不进任何消息）
  user_id    TEXT NOT NULL,
  nickname   TEXT DEFAULT '',          -- 入库前截断（≤200 字符）+ 控制字符过滤
  group_id   TEXT,
  group_name TEXT DEFAULT '',          -- 同上截断
  comment    TEXT DEFAULT '',          -- 同上截断（≤500 字符）
  status     TEXT NOT NULL,            -- pending / processing / approved / rejected /
                                       -- blocked / expired / failed
  decided_by TEXT,                     -- QQ / 'auto' / 'webui:<用户名>' / 'llm'
  decided_at INTEGER,
  reason     TEXT DEFAULT '',
  expires_at INTEGER NOT NULL,         -- created_at + approval.flag_ttl_hours
  self_id    TEXT NOT NULL,
  platform_id TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_requests_status ON requests (status, created_at);
CREATE INDEX idx_requests_ident  ON requests (kind, user_id, group_id, self_id);

CREATE TABLE blacklist (               -- 全局语义（跨 self_id 生效）
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  target_type TEXT NOT NULL,           -- user / group
  target_id   TEXT NOT NULL,
  reason      TEXT DEFAULT '',
  operator    TEXT NOT NULL,
  source      TEXT NOT NULL,           -- manual / kick / abuse / llm / webui / approval
  created_at  INTEGER NOT NULL,
  UNIQUE (target_type, target_id)      -- 重复拉黑 = ON CONFLICT DO UPDATE（幂等，刷新原因）
);

CREATE TABLE group_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id   TEXT NOT NULL,
  self_id    TEXT NOT NULL,
  event_type TEXT NOT NULL,            -- admin_set / admin_unset / join / kick_me
  operator_id TEXT DEFAULT '',
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_group_events ON group_events (group_id, self_id, event_type, created_at);

CREATE TABLE audit_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  action     TEXT NOT NULL,
  target     TEXT NOT NULL,
  detail     TEXT DEFAULT '',          -- JSON；写入攻击者可控文本前截断
  operator   TEXT NOT NULL,            -- WebUI username 为空时记 'webui:unknown'
  source     TEXT NOT NULL,            -- command / llm / webui / auto
  created_at INTEGER NOT NULL
);
CREATE INDEX idx_audit_created ON audit_log (created_at);
CREATE INDEX idx_audit_action  ON audit_log (action);
"""

# 迁移框架：_MIGRATIONS[i] 把 user_version=i 升到 i+1。
# 后续 schema 变更 = 追加一段 SQL 脚本，禁止修改已发布的历史段。
_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1,)


@dataclass(frozen=True)
class TosRow:
    group_id: str
    self_id: str
    platform_id: str
    group_name: str
    status: str
    status_source: str
    agreed_by: str | None
    tos_version: str
    joined_at: int | None
    deadline: int | None
    last_prompt_at: int | None
    reminded: int
    updated_at: int


@dataclass(frozen=True)
class RequestRow:
    id: int
    kind: str
    flag: str
    user_id: str
    nickname: str
    group_id: str | None
    group_name: str
    comment: str
    status: str
    decided_by: str | None
    decided_at: int | None
    reason: str
    expires_at: int
    self_id: str
    platform_id: str
    created_at: int


@dataclass(frozen=True)
class BlackRow:
    id: int
    target_type: str
    target_id: str
    reason: str
    operator: str
    source: str
    created_at: int


@dataclass(frozen=True)
class GroupEventRow:
    id: int
    group_id: str
    self_id: str
    event_type: str
    operator_id: str
    created_at: int


@dataclass(frozen=True)
class AuditRow:
    id: int
    action: str
    target: str
    detail: str
    operator: str
    source: str
    created_at: int


def _tos_row(row: aiosqlite.Row) -> TosRow:
    return TosRow(
        group_id=row["group_id"],
        self_id=row["self_id"],
        platform_id=row["platform_id"],
        group_name=row["group_name"],
        status=row["status"],
        status_source=row["status_source"],
        agreed_by=row["agreed_by"],
        tos_version=row["tos_version"],
        joined_at=row["joined_at"],
        deadline=row["deadline"],
        last_prompt_at=row["last_prompt_at"],
        reminded=row["reminded"],
        updated_at=row["updated_at"],
    )


def _request_row(row: aiosqlite.Row) -> RequestRow:
    return RequestRow(
        id=row["id"],
        kind=row["kind"],
        flag=row["flag"],
        user_id=row["user_id"],
        nickname=row["nickname"],
        group_id=row["group_id"],
        group_name=row["group_name"],
        comment=row["comment"],
        status=row["status"],
        decided_by=row["decided_by"],
        decided_at=row["decided_at"],
        reason=row["reason"],
        expires_at=row["expires_at"],
        self_id=row["self_id"],
        platform_id=row["platform_id"],
        created_at=row["created_at"],
    )


def _black_row(row: aiosqlite.Row) -> BlackRow:
    return BlackRow(
        id=row["id"],
        target_type=row["target_type"],
        target_id=row["target_id"],
        reason=row["reason"],
        operator=row["operator"],
        source=row["source"],
        created_at=row["created_at"],
    )


def _group_event_row(row: aiosqlite.Row) -> GroupEventRow:
    return GroupEventRow(
        id=row["id"],
        group_id=row["group_id"],
        self_id=row["self_id"],
        event_type=row["event_type"],
        operator_id=row["operator_id"],
        created_at=row["created_at"],
    )


def _audit_row(row: aiosqlite.Row) -> AuditRow:
    return AuditRow(
        id=row["id"],
        action=row["action"],
        target=row["target"],
        detail=row["detail"],
        operator=row["operator"],
        source=row["source"],
        created_at=row["created_at"],
    )


def _now_or(now: int | None) -> int:
    return int(time.time()) if now is None else now


class Store:
    """steward.db 的唯一访问入口。"""

    def __init__(self) -> None:
        self._db: aiosqlite.Connection | None = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Store 尚未 open()")
        return self._db

    async def open(self, db_path: Path) -> None:
        db = await aiosqlite.connect(db_path)
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")
        self._db = db
        await self._migrate()

    async def close(self) -> None:
        if self._db is None:
            return
        await self._db.close()
        self._db = None

    async def user_version(self) -> int:
        cursor = await self.db.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def _migrate(self) -> None:
        version = await self.user_version()
        for target in range(version, len(_MIGRATIONS)):
            await self.db.executescript(_MIGRATIONS[target])
            await self.db.execute(f"PRAGMA user_version = {target + 1}")
            await self.db.commit()

    # ---------------- meta ----------------

    async def get_meta(self, key: str) -> str | None:
        cursor = await self.db.execute("SELECT value FROM meta WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return row["value"] if row else None

    async def set_meta(self, key: str, value: str) -> None:
        await self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        await self.db.commit()
```

- [ ] Step 2A.5 运行确认通过：

```bash
python -m pytest tests/test_store.py -v
```

预期：`4 passed`。

- [ ] Step 2A.6 提交：

```bash
git add core/ tests/test_store.py
git commit -m "feat: store 骨架——DESIGN §5 建表迁移与 meta 表"
```

#### Cycle 2B：tos_status 方法（整行重置 upsert + CAS 状态迁移）

- [ ] Step 2B.1 在 `tests/test_store.py` 末尾追加失败测试：

```python
# ---------------- tos_status ----------------


async def test_upsert_tos_reset_and_get(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "测试群", "pending", 1000, now=100)
    row = await store.get_tos("g1", "bot1")
    assert row is not None
    assert row.status == "pending"
    assert row.status_source == "event"
    assert row.joined_at == 100
    assert row.deadline == 1000
    assert row.reminded == 0
    assert await store.get_tos("g1", "bot2") is None  # self_id 隔离


async def test_upsert_tos_reset_clears_stale_fields(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "测试群", "pending", 1000, now=100)
    ok = await store.cas_update_tos_status(
        "g1", "bot1", "pending", "agreed", agreed_by="123", reminded=1
    )
    assert ok is True
    # 退群重入：整行重置，不残留 agreed_by / reminded（DESIGN §6.2）
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "测试群2", "pending", 2000, now=200)
    row = await store.get_tos("g1", "bot1")
    assert row is not None
    assert row.status == "pending"
    assert row.agreed_by is None
    assert row.reminded == 0
    assert row.joined_at == 200
    assert row.group_name == "测试群2"


async def test_cas_update_tos_status_rejects_wrong_expect(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "", "pending", None)
    assert await store.cas_update_tos_status("g1", "bot1", "pending", "agreed") is True
    # 已是 agreed，按 pending 前置状态 CAS 必须失败（同意 vs 超时退群竞态，DESIGN §4.3）
    assert await store.cas_update_tos_status("g1", "bot1", "pending", "left") is False
    row = await store.get_tos("g1", "bot1")
    assert row is not None and row.status == "agreed"


async def test_cas_update_tos_status_rejects_illegal_field(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "", "pending", None)
    with pytest.raises(ValueError):
        await store.cas_update_tos_status("g1", "bot1", "pending", "agreed", status="hack")


async def test_list_tos_filters(store: Store) -> None:
    await store.upsert_tos_reset("g1", "bot1", "aiocqhttp", "", "pending", None)
    await store.upsert_tos_reset("g2", "bot1", "aiocqhttp", "", "agreed", None)
    await store.upsert_tos_reset("g3", "bot2", "aiocqhttp", "", "pending", None)
    assert len(await store.list_tos()) == 3
    assert len(await store.list_tos(self_id="bot1")) == 2
    assert [r.group_id for r in await store.list_tos(status="pending")] == ["g1", "g3"]
    assert [r.group_id for r in await store.list_tos(self_id="bot2", status="pending")] == ["g3"]
```

- [ ] Step 2B.2 运行确认失败：

```bash
python -m pytest tests/test_store.py -v
```

预期：新增 5 个测试 FAILED（`AttributeError: 'Store' object has no attribute 'upsert_tos_reset'`）。

- [ ] Step 2B.3 在 `core/store.py` 的 `Store` 类末尾追加实现：

```python
    # ---------------- tos_status ----------------

    _TOS_CAS_FIELDS = frozenset(
        {
            "agreed_by",
            "tos_version",
            "deadline",
            "reminded",
            "last_prompt_at",
            "status_source",
            "group_name",
        }
    )

    async def get_tos(self, group_id: str, self_id: str) -> TosRow | None:
        cursor = await self.db.execute(
            "SELECT * FROM tos_status WHERE group_id = ? AND self_id = ?",
            (group_id, self_id),
        )
        row = await cursor.fetchone()
        return _tos_row(row) if row else None

    async def upsert_tos_reset(
        self,
        group_id: str,
        self_id: str,
        platform_id: str,
        group_name: str,
        status: str,
        deadline: int | None,
        *,
        status_source: str = "event",
        now: int | None = None,
    ) -> None:
        """整行重置式 upsert（DESIGN §6.2）。

        joined_at=now、reminded=0、last_prompt_at/agreed_by/tos_version 清空，
        防止退群重入后残留旧字段吞掉提醒。
        group_name 为用户可控文本，必须由调用方先经 texts.truncate_untrusted 净化。
        """
        ts = _now_or(now)
        await self.db.execute(
            """
            INSERT INTO tos_status (
              group_id, self_id, platform_id, group_name, status, status_source,
              agreed_by, tos_version, joined_at, deadline, last_prompt_at,
              reminded, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, NULL, '', ?, ?, NULL, 0, ?)
            ON CONFLICT(group_id, self_id) DO UPDATE SET
              platform_id = excluded.platform_id,
              group_name = excluded.group_name,
              status = excluded.status,
              status_source = excluded.status_source,
              agreed_by = NULL,
              tos_version = '',
              joined_at = excluded.joined_at,
              deadline = excluded.deadline,
              last_prompt_at = NULL,
              reminded = 0,
              updated_at = excluded.updated_at
            """,
            (group_id, self_id, platform_id, group_name, status, status_source, ts, deadline, ts),
        )
        await self.db.commit()

    async def cas_update_tos_status(
        self,
        group_id: str,
        self_id: str,
        expect: str,
        new: str,
        *,
        now: int | None = None,
        **fields: Any,
    ) -> bool:
        """CAS 状态迁移：仅当当前 status == expect 才更新，返回是否成功。

        fields 只允许 _TOS_CAS_FIELDS 白名单内的列名（防拼接注入）。
        """
        illegal = set(fields) - self._TOS_CAS_FIELDS
        if illegal:
            raise ValueError(f"不允许的 tos_status 字段: {sorted(illegal)}")
        ts = _now_or(now)
        assignments = ["status = ?", "updated_at = ?"]
        params: list[Any] = [new, ts]
        for key in sorted(fields):
            assignments.append(f"{key} = ?")
            params.append(fields[key])
        params.extend([group_id, self_id, expect])
        cursor = await self.db.execute(
            f"UPDATE tos_status SET {', '.join(assignments)} "
            "WHERE group_id = ? AND self_id = ? AND status = ?",
            params,
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def list_tos(
        self, self_id: str | None = None, status: str | None = None
    ) -> list[TosRow]:
        clauses: list[str] = []
        params: list[Any] = []
        if self_id is not None:
            clauses.append("self_id = ?")
            params.append(self_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = await self.db.execute(
            f"SELECT * FROM tos_status{where} ORDER BY group_id", params
        )
        rows = await cursor.fetchall()
        return [_tos_row(r) for r in rows]
```

- [ ] Step 2B.4 运行确认通过：`python -m pytest tests/test_store.py -v`，预期 `9 passed`。

- [ ] Step 2B.5 提交：

```bash
git add core/store.py tests/test_store.py
git commit -m "feat: store 增加 tos_status 访问方法（整行重置 upsert + CAS 迁移）"
```

#### Cycle 2C：requests 审批队列（去重 / CAS 认领 / 过期）

- [ ] Step 2C.1 在 `tests/test_store.py` 末尾追加失败测试：

```python
# ---------------- requests ----------------


def _req_kwargs(**overrides: object) -> dict:
    base: dict = dict(
        kind="friend",
        flag="flag-1",
        user_id="u1",
        nickname="申请人",
        group_id=None,
        group_name="",
        comment="你好",
        self_id="bot1",
        platform_id="aiocqhttp",
        expires_at=1000,
        now=100,
    )
    base.update(overrides)
    return base


async def test_insert_request_expires_same_source_pending(store: Store) -> None:
    first = await store.insert_request(**_req_kwargs(flag="flag-1"))
    second = await store.insert_request(**_req_kwargs(flag="flag-2", now=200))
    assert second == first + 1
    old = await store.get_request(first)
    new = await store.get_request(second)
    assert old is not None and old.status == "expired"  # 旧 flag 已作废（DESIGN §7.1）
    assert new is not None and new.status == "pending"


async def test_insert_request_different_source_untouched(store: Store) -> None:
    a = await store.insert_request(**_req_kwargs(user_id="u1"))
    b = await store.insert_request(**_req_kwargs(user_id="u2", flag="flag-2"))
    row_a = await store.get_request(a)
    row_b = await store.get_request(b)
    assert row_a is not None and row_a.status == "pending"
    assert row_b is not None and row_b.status == "pending"


async def test_cas_claim_request_single_winner(store: Store) -> None:
    rid = await store.insert_request(**_req_kwargs())
    claimed = await store.cas_claim_request(rid, "10001", now=150)
    assert claimed is not None
    assert claimed.status == "processing"
    assert claimed.decided_by == "10001"
    assert claimed.flag == "flag-1"  # 执行审批 API 需要 flag 与行内 self_id
    assert claimed.self_id == "bot1"
    # 双审批员认领同一编号：后到者拿 None（DESIGN §4.3 / §15 并发用例）
    assert await store.cas_claim_request(rid, "10002") is None


async def test_finalize_request(store: Store) -> None:
    rid = await store.insert_request(**_req_kwargs())
    await store.cas_claim_request(rid, "10001")
    await store.finalize_request(rid, "approved", "看着不错", now=300)
    row = await store.get_request(rid)
    assert row is not None
    assert row.status == "approved"
    assert row.reason == "看着不错"
    assert row.decided_at == 300


async def test_list_requests_filter_and_pagination(store: Store) -> None:
    for i in range(5):
        await store.insert_request(**_req_kwargs(user_id=f"u{i}", flag=f"f{i}"))
    page1 = await store.list_requests(status="pending", page=1, page_size=2)
    page2 = await store.list_requests(status="pending", page=2, page_size=2)
    assert [r.user_id for r in page1] == ["u4", "u3"]  # 新 → 旧
    assert [r.user_id for r in page2] == ["u2", "u1"]
    assert await store.list_requests(kind="group_invite") == []


async def test_expire_stale_requests(store: Store) -> None:
    a = await store.insert_request(**_req_kwargs(expires_at=1000))
    b = await store.insert_request(**_req_kwargs(user_id="u2", flag="f2", expires_at=5000))
    changed = await store.expire_stale_requests(now=2000)
    assert changed == 1
    row_a = await store.get_request(a)
    row_b = await store.get_request(b)
    assert row_a is not None and row_a.status == "expired"
    assert row_b is not None and row_b.status == "pending"
```

- [ ] Step 2C.2 运行确认失败：`python -m pytest tests/test_store.py -v`，预期新增 6 个 FAILED（`AttributeError: 'Store' object has no attribute 'insert_request'`）。

- [ ] Step 2C.3 在 `Store` 类末尾追加实现：

```python
    # ---------------- requests ----------------

    async def _expire_same_source_pending(
        self, kind: str, user_id: str, group_id: str | None, self_id: str
    ) -> None:
        """同源 (kind, user_id, group_id, self_id) 的旧 pending 行置 expired。

        新申请携带新 flag，旧 flag 已作废（DESIGN §7.1 去重）。
        """
        await self.db.execute(
            "UPDATE requests SET status = 'expired' "
            "WHERE status = 'pending' AND kind = ? AND user_id = ? "
            "AND COALESCE(group_id, '') = COALESCE(?, '') AND self_id = ?",
            (kind, user_id, group_id, self_id),
        )

    async def insert_request(
        self,
        *,
        kind: str,
        flag: str,
        user_id: str,
        nickname: str,
        group_id: str | None,
        group_name: str,
        comment: str,
        self_id: str,
        platform_id: str,
        expires_at: int,
        now: int | None = None,
    ) -> int:
        """插入新申请，返回审批编号；先把同源旧 pending 置 expired。

        注意：文本字段（nickname/group_name/comment）**必须由调用方先经
        texts.truncate_untrusted 截断净化后再入库**（store 层不重复清洗）。
        """
        ts = _now_or(now)
        await self._expire_same_source_pending(kind, user_id, group_id, self_id)
        cursor = await self.db.execute(
            """
            INSERT INTO requests (
              kind, flag, user_id, nickname, group_id, group_name, comment,
              status, decided_by, decided_at, reason, expires_at, self_id,
              platform_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, '', ?, ?, ?, ?)
            """,
            (kind, flag, user_id, nickname, group_id, group_name, comment,
             expires_at, self_id, platform_id, ts),
        )
        await self.db.commit()
        if cursor.lastrowid is None:
            raise RuntimeError("INSERT requests 未返回 rowid")
        return cursor.lastrowid

    async def get_request(self, request_id: int) -> RequestRow | None:
        cursor = await self.db.execute(
            "SELECT * FROM requests WHERE id = ?", (request_id,)
        )
        row = await cursor.fetchone()
        return _request_row(row) if row else None

    async def cas_claim_request(
        self, request_id: int, decided_by: str, *, now: int | None = None
    ) -> RequestRow | None:
        """CAS 认领（DESIGN §4.3）：pending → processing；抢不到返回 None。"""
        ts = _now_or(now)
        cursor = await self.db.execute(
            "UPDATE requests SET status = 'processing', decided_by = ?, decided_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (decided_by, ts, request_id),
        )
        await self.db.commit()
        if cursor.rowcount == 0:
            return None
        return await self.get_request(request_id)

    async def finalize_request(
        self, request_id: int, status: str, reason: str, *, now: int | None = None
    ) -> None:
        """落终态（approved/rejected/blocked/failed）或回滚为 pending。"""
        ts = _now_or(now)
        await self.db.execute(
            "UPDATE requests SET status = ?, reason = ?, decided_at = ? WHERE id = ?",
            (status, reason, ts, request_id),
        )
        await self.db.commit()

    async def list_requests(
        self,
        status: str | None = None,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 30,
    ) -> list[RequestRow]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        offset = max(page - 1, 0) * page_size
        params.extend([page_size, offset])
        cursor = await self.db.execute(
            f"SELECT * FROM requests{where} ORDER BY id DESC LIMIT ? OFFSET ?", params
        )
        rows = await cursor.fetchall()
        return [_request_row(r) for r in rows]

    async def expire_stale_requests(self, now: int) -> int:
        """把已过 expires_at 的 pending 批量置 expired，返回影响行数（§7.2 后台任务）。"""
        cursor = await self.db.execute(
            "UPDATE requests SET status = 'expired' "
            "WHERE status = 'pending' AND expires_at < ?",
            (now,),
        )
        await self.db.commit()
        return cursor.rowcount
```

- [ ] Step 2C.4 运行确认通过：`python -m pytest tests/test_store.py -v`，预期 `15 passed`。

- [ ] Step 2C.5 提交：

```bash
git add core/store.py tests/test_store.py
git commit -m "feat: store 增加 requests 审批队列（去重/CAS 认领/过期）"
```

#### Cycle 2D：blacklist + group_events

- [ ] Step 2D.1 在 `tests/test_store.py` 末尾追加失败测试：

```python
# ---------------- blacklist ----------------


async def test_upsert_black_idempotent_refreshes_reason(store: Store) -> None:
    await store.upsert_black("group", "g1", "滥用", "10001", "abuse", now=100)
    await store.upsert_black("group", "g1", "手动补充", "10002", "manual", now=200)
    rows = await store.list_black()
    assert len(rows) == 1
    assert rows[0].reason == "手动补充"
    assert rows[0].operator == "10002"
    assert rows[0].source == "manual"
    assert rows[0].created_at == 100  # 保留首次拉黑时间


async def test_is_blacklisted_and_remove(store: Store) -> None:
    assert await store.is_blacklisted("user", "u1") is False
    await store.upsert_black("user", "u1", "", "10001", "manual")
    assert await store.is_blacklisted("user", "u1") is True
    assert await store.is_blacklisted("group", "u1") is False  # 类型隔离
    assert await store.remove_black("user", "u1") is True
    assert await store.remove_black("user", "u1") is False  # 重复删除
    assert await store.is_blacklisted("user", "u1") is False


# ---------------- group_events ----------------


async def test_group_events_count_window(store: Store) -> None:
    for ts in (100, 200, 300, 400):
        await store.add_group_event("g1", "bot1", "admin_set", "op1", now=ts)
    await store.add_group_event("g1", "bot1", "admin_unset", "op1", now=350)
    await store.add_group_event("g2", "bot1", "admin_set", "op1", now=380)  # 其他群不计入
    n = await store.count_group_events(
        "g1", "bot1", ["admin_set", "admin_unset"], since_ts=250
    )
    assert n == 3  # set@300/400 + unset@350（滑动窗口，§9.1）
    assert await store.count_group_events("g1", "bot1", [], since_ts=0) == 0


async def test_last_group_event(store: Store) -> None:
    assert await store.last_group_event("g1", "bot1", "join") is None
    await store.add_group_event("g1", "bot1", "join", "inviter1", now=100)
    await store.add_group_event("g1", "bot1", "join", "inviter2", now=200)
    last = await store.last_group_event("g1", "bot1", "join")
    assert last is not None
    assert last.operator_id == "inviter2"
    assert last.created_at == 200
```

- [ ] Step 2D.2 运行确认失败：`python -m pytest tests/test_store.py -v`，预期新增 4 个 FAILED（`AttributeError: ... 'upsert_black'`）。

- [ ] Step 2D.3 在 `Store` 类末尾追加实现：

```python
    # ---------------- blacklist ----------------

    async def upsert_black(
        self,
        target_type: str,
        target_id: str,
        reason: str,
        operator: str,
        source: str,
        *,
        now: int | None = None,
    ) -> None:
        """幂等拉黑：重复拉黑刷新 reason/operator/source，保留首次 created_at。

        reason 若引用了用户可控文本，必须由调用方先经 texts.truncate_untrusted 净化。
        """
        ts = _now_or(now)
        await self.db.execute(
            """
            INSERT INTO blacklist (target_type, target_id, reason, operator, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(target_type, target_id) DO UPDATE SET
              reason = excluded.reason,
              operator = excluded.operator,
              source = excluded.source
            """,
            (target_type, target_id, reason, operator, source, ts),
        )
        await self.db.commit()

    async def remove_black(self, target_type: str, target_id: str) -> bool:
        cursor = await self.db.execute(
            "DELETE FROM blacklist WHERE target_type = ? AND target_id = ?",
            (target_type, target_id),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def is_blacklisted(self, target_type: str, target_id: str) -> bool:
        cursor = await self.db.execute(
            "SELECT 1 FROM blacklist WHERE target_type = ? AND target_id = ?",
            (target_type, target_id),
        )
        return await cursor.fetchone() is not None

    async def list_black(self) -> list[BlackRow]:
        cursor = await self.db.execute(
            "SELECT * FROM blacklist ORDER BY created_at DESC, id DESC"
        )
        rows = await cursor.fetchall()
        return [_black_row(r) for r in rows]

    # ---------------- group_events ----------------

    async def add_group_event(
        self,
        group_id: str,
        self_id: str,
        event_type: str,
        operator_id: str,
        *,
        now: int | None = None,
    ) -> None:
        ts = _now_or(now)
        await self.db.execute(
            "INSERT INTO group_events (group_id, self_id, event_type, operator_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (group_id, self_id, event_type, operator_id, ts),
        )
        await self.db.commit()

    async def count_group_events(
        self, group_id: str, self_id: str, types: list[str], since_ts: int
    ) -> int:
        """滑动窗口计数（§9.1 滥用检测）。types 为空直接返回 0。"""
        if not types:
            return 0
        placeholders = ", ".join("?" for _ in types)
        cursor = await self.db.execute(
            f"SELECT COUNT(*) AS n FROM group_events "
            f"WHERE group_id = ? AND self_id = ? AND event_type IN ({placeholders}) "
            f"AND created_at >= ?",
            [group_id, self_id, *types, since_ts],
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    async def last_group_event(
        self, group_id: str, self_id: str, event_type: str
    ) -> GroupEventRow | None:
        cursor = await self.db.execute(
            "SELECT * FROM group_events "
            "WHERE group_id = ? AND self_id = ? AND event_type = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (group_id, self_id, event_type),
        )
        row = await cursor.fetchone()
        return _group_event_row(row) if row else None
```

- [ ] Step 2D.4 运行确认通过：`python -m pytest tests/test_store.py -v`，预期 `19 passed`。

- [ ] Step 2D.5 提交：

```bash
git add core/store.py tests/test_store.py
git commit -m "feat: store 增加 blacklist 与 group_events 方法"
```

#### Cycle 2E：audit_log + 保留清理

- [ ] Step 2E.1 在 `tests/test_store.py` 末尾追加失败测试：

```python
# ---------------- audit_log / purge ----------------


async def test_add_and_list_audit_with_filters(store: Store) -> None:
    await store.add_audit("block_group", "g1", "{}", "10001", "command", now=100)
    await store.add_audit("approve", "req:1", "{}", "auto", "auto", now=200)
    await store.add_audit("block_user", "u1", "{}", "webui:admin", "webui", now=300)
    all_rows = await store.list_audit(page=1, page_size=10)
    assert [r.action for r in all_rows] == ["block_user", "approve", "block_group"]  # 新 → 旧
    only_webui = await store.list_audit(page=1, page_size=10, source="webui")
    assert [r.source for r in only_webui] == ["webui"]
    only_approve = await store.list_audit(page=1, page_size=10, action="approve")
    assert [r.target for r in only_approve] == ["req:1"]
    page2 = await store.list_audit(page=2, page_size=2)
    assert [r.action for r in page2] == ["block_group"]


async def test_purge_expired(store: Store) -> None:
    class Retention:
        audit_log_days = 90
        requests_days = 30
        group_events_days = 7

    day = 86400
    now = 1_000_000_000
    await store.add_audit("old", "t", "", "op", "auto", now=now - 91 * day)
    await store.add_audit("new", "t", "", "op", "auto", now=now - 89 * day)
    await store.add_group_event("g1", "bot1", "join", "", now=now - 8 * day)
    await store.add_group_event("g1", "bot1", "join", "", now=now - 6 * day)
    old_req = await store.insert_request(
        **_req_kwargs(expires_at=now, now=now - 31 * day)
    )
    await store.finalize_request(old_req, "rejected", "", now=now - 31 * day)
    keep_req = await store.insert_request(
        **_req_kwargs(user_id="u9", flag="f9", expires_at=now, now=now - 31 * day)
    )
    # keep_req 仍 pending → 不清理（只清已决行，DESIGN §5 数据保留）
    result = await store.purge_expired(Retention(), now=now)
    assert result == {"audit_log": 1, "requests": 1, "group_events": 1}
    assert await store.get_request(old_req) is None
    assert await store.get_request(keep_req) is not None
    assert len(await store.list_audit(page=1, page_size=10)) == 1
```

- [ ] Step 2E.2 运行确认失败：`python -m pytest tests/test_store.py -v`，预期新增 2 个 FAILED（`AttributeError: ... 'add_audit'`）。

- [ ] Step 2E.3 在 `Store` 类末尾追加实现：

```python
    # ---------------- audit_log ----------------

    async def add_audit(
        self,
        action: str,
        target: str,
        detail: str,
        operator: str,
        source: str,
        *,
        now: int | None = None,
    ) -> None:
        """落审计日志。

        detail 为 JSON 字符串；其中引用的攻击者可控文本必须由调用方先经
        texts.truncate_untrusted 截断净化（audit detail 是注入文本的二次落地面）。
        """
        ts = _now_or(now)
        await self.db.execute(
            "INSERT INTO audit_log (action, target, detail, operator, source, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (action, target, detail, operator, source, ts),
        )
        await self.db.commit()

    async def list_audit(
        self,
        page: int = 1,
        page_size: int = 30,
        action: str | None = None,
        source: str | None = None,
    ) -> list[AuditRow]:
        clauses: list[str] = []
        params: list[Any] = []
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        offset = max(page - 1, 0) * page_size
        params.extend([page_size, offset])
        cursor = await self.db.execute(
            f"SELECT * FROM audit_log{where} ORDER BY id DESC LIMIT ? OFFSET ?", params
        )
        rows = await cursor.fetchall()
        return [_audit_row(r) for r in rows]

    # ---------------- 数据保留清理 ----------------

    async def purge_expired(
        self, retention_cfg: Any, *, now: int | None = None
    ) -> dict[str, int]:
        """按保留策略清理（DESIGN §5）：audit_log / 已决 requests / group_events。

        retention_cfg 鸭子类型：audit_log_days / requests_days / group_events_days。
        tos_status 与 blacklist 永久保留，不在此清理。
        """
        ts = _now_or(now)
        day = 86400
        result: dict[str, int] = {}
        cursor = await self.db.execute(
            "DELETE FROM audit_log WHERE created_at < ?",
            (ts - int(retention_cfg.audit_log_days) * day,),
        )
        result["audit_log"] = cursor.rowcount
        placeholders = ", ".join("?" for _ in FINAL_REQUEST_STATUSES)
        cursor = await self.db.execute(
            f"DELETE FROM requests WHERE status IN ({placeholders}) "
            "AND COALESCE(decided_at, created_at) < ?",
            [*FINAL_REQUEST_STATUSES, ts - int(retention_cfg.requests_days) * day],
        )
        result["requests"] = cursor.rowcount
        cursor = await self.db.execute(
            "DELETE FROM group_events WHERE created_at < ?",
            (ts - int(retention_cfg.group_events_days) * day,),
        )
        result["group_events"] = cursor.rowcount
        await self.db.commit()
        return result
```

- [ ] Step 2E.4 运行全量测试确认通过：`python -m pytest tests/ -v`，预期 `25 passed`（冒烟 4 + store 21）。

- [ ] Step 2E.5 提交：

```bash
git add core/store.py tests/test_store.py
git commit -m "feat: store 增加 audit_log 与保留清理 purge_expired"
```

---
### Task 3: core/config.py + _conf_schema.json —— 强类型配置封装

**Files:**
- Create: `core/config.py`
- Create: `_conf_schema.json`
- Test: `tests/test_config.py`

**Interfaces:**
- Consumes: 任意 `Mapping`（测试传普通 dict；运行时 main.py 传 AstrBotConfig——它继承 dict，天然满足）。**不 import astrbot**，`save()` 通过 `getattr(raw, "save_config", None)` 鸭子类型探测。
- Produces（后续计划按此消费）:
  - `class StewardConfig:` `__init__(self, raw: Mapping[str, Any])`、`reload() -> None`（从 raw 重读）、`save() -> None`（底层对象有 `save_config` 才调用，否则 no-op）。
  - 分组属性（全部带类型默认值，schema 缺项回退默认）：
    - `cfg.tos`：`enabled: bool` `timeout_hours: int` `auto_leave_on_timeout: bool` `remind_before_hours: int` `prompt_cooldown_minutes: int` `enforce_existing: bool` `admin_invite_auto_agree: bool` `allow_reject_command: bool` `agree_command: str` `reject_command: str`
    - `cfg.approval`：`manage_group: str` `approvers: list[str]` `auto_agree_friend: bool` `auto_reject_friend: bool` `auto_agree_group: bool` `auto_reject_group: bool` `notify_applicant: bool` `flag_ttl_hours: int` `renotify_cooldown_minutes: int` `auto_block_after_rejects: int`
    - `cfg.risk`：`min_group_size: int` `max_group_size: int` `max_group_capacity: int` `max_ban_days: int` `mutual_blacklist: list[str]` `kick_block_user: bool` `kick_block_group: bool` `leave_loop_threshold: int`
    - `cfg.abuse`：`admin_toggle_enabled: bool` `admin_toggle_threshold: int` `admin_toggle_window_minutes: int` `quick_kick_enabled: bool` `quick_kick_minutes: int` `storm_window_minutes: int` `storm_threshold: int`
    - `cfg.notice`：`on_admin_set` `on_admin_unset` `on_ban` `on_kick` `on_group_increase`（均 bool）
    - `cfg.blacklist`：`on_block_group_leave: bool` `on_block_user_delete_friend: bool`
    - `cfg.inspect`：`enabled: bool` `default_count: int` `batch_size: int` `new_group_check: bool` `delay: int`
    - `cfg.output`：`render_as_image: bool` `page_size: int`
    - `cfg.retention`：`audit_log_days: int` `requests_days: int` `group_events_days: int`（可直接作为 `Store.purge_expired` 的 retention_cfg 传入）
    - `cfg.texts`：`get(key: str) -> str`（无覆盖返回 `""`）
  - 校验：`timeout_hours > 0` 且 `remind_before_hours >= timeout_hours` 时夹紧为 `timeout_hours - 1`（下限 0）并 `logging.warning`（DESIGN §13）。

**Steps:**

#### Cycle 3A：StewardConfig 强类型封装

- [ ] Step 3A.1 写失败测试 `tests/test_config.py`（初始内容）：

```python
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
    assert cfg.texts.get("tos_prompt") == ""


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
```

- [ ] Step 3A.2 运行确认失败：

```bash
python -m pytest tests/test_config.py -v
```

预期：`ModuleNotFoundError: No module named 'core.config'`。

- [ ] Step 3A.3 创建 `core/config.py`（完整内容）：

```python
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


class ApprovalConfig:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.manage_group: str = _get_str(raw, "manage_group", "")
        self.approvers: list[str] = _get_str_list(raw, "approvers")
        self.auto_agree_friend: bool = _get_bool(raw, "auto_agree_friend", False)
        self.auto_reject_friend: bool = _get_bool(raw, "auto_reject_friend", False)
        self.auto_agree_group: bool = _get_bool(raw, "auto_agree_group", False)
        self.auto_reject_group: bool = _get_bool(raw, "auto_reject_group", False)
        self.notify_applicant: bool = _get_bool(raw, "notify_applicant", False)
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
        self.texts = TextsConfig(_section(raw, "texts"))

    def save(self) -> None:
        """底层对象有 save_config（AstrBotConfig）才调用；普通 dict no-op。"""
        save_config = getattr(self._raw, "save_config", None)
        if callable(save_config):
            save_config()
```

- [ ] Step 3A.4 运行确认通过：`python -m pytest tests/test_config.py -v`，预期 `8 passed`。

- [ ] Step 3A.5 提交：

```bash
git add core/config.py tests/test_config.py
git commit -m "feat: 强类型配置封装 StewardConfig（默认值/类型容错/夹紧/save）"
```

#### Cycle 3B：完整 _conf_schema.json（DESIGN §13 全分组）

- [ ] Step 3B.1 在 `tests/test_config.py` 末尾追加失败测试（schema 与代码一致性守卫）：

```python
TEXT_KEYS = {
    "tos_prompt",
    "tos_agreed",
    "tos_rejected_farewell",
    "tos_reminder",
    "tos_timeout_leave",
    "tos_waiting_hint",
    "approval_notice",
    "approval_waiting",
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
}


def test_conf_schema_covers_all_groups_and_keys() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    cfg = StewardConfig({})
    expected_groups = {
        "tos", "approval", "risk", "abuse", "notice",
        "blacklist", "inspect", "output", "retention", "texts",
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
```

- [ ] Step 3B.2 运行确认失败：`python -m pytest tests/test_config.py -v`，预期 `FileNotFoundError: ... _conf_schema.json`。

- [ ] Step 3B.3 创建 `_conf_schema.json`（完整内容，交付物之一）：

```json
{
  "tos": {
    "type": "object",
    "description": "服务条款（ToS）",
    "items": {
      "enabled": { "type": "bool", "description": "启用条款机制。关闭后消息拦截器放行，后台任务只对账、不提醒、不退群", "default": true },
      "timeout_hours": { "type": "int", "description": "同意条款的超时时长（小时）。小于等于 0 为永不超时", "default": 72 },
      "auto_leave_on_timeout": { "type": "bool", "description": "条款超时后自动退群（退群前发最后提醒）。关闭则永久等待", "default": true },
      "remind_before_hours": { "type": "int", "description": "到期前多少小时发提醒。0 为不提前提醒。必须小于 timeout_hours，否则启动时夹紧并告警", "default": 12 },
      "prompt_cooldown_minutes": { "type": "int", "description": "未同意条款的群内提示文案冷却（分钟），防刷", "default": 10 },
      "enforce_existing": { "type": "bool", "description": "强制存量群走条款流程。开启：bootstrap 豁免群批量转 pending（每轮限速）；关闭：enforce 来源且仍 pending 的行回滚为 exempt", "default": false },
      "admin_invite_auto_agree": { "type": "bool", "description": "Bot 全局管理员邀请入群时自动视为已同意条款（仅限全局管理员，审批员无此豁免）", "default": true },
      "allow_reject_command": { "type": "bool", "description": "允许群主/群管理员用拒绝指令让 Bot 退群", "default": true },
      "agree_command": { "type": "string", "description": "同意条款的指令文本（群内裸发，由拦截器匹配）", "default": "同意条款" },
      "reject_command": { "type": "string", "description": "拒绝条款的指令文本", "default": "拒绝条款" }
    }
  },
  "approval": {
    "type": "object",
    "description": "审批",
    "items": {
      "manage_group": { "type": "string", "description": "审批群群号。审批通知投递到该群；该群自动豁免条款。必须是仅含受信审批员的私密群", "default": "" },
      "approvers": { "type": "list", "description": "审批员 QQ 号列表（多账号共用，不分账号）", "default": [] },
      "auto_agree_friend": { "type": "bool", "description": "自动同意全部好友申请", "default": false },
      "auto_reject_friend": { "type": "bool", "description": "自动拒绝全部好友申请（优先于自动同意）", "default": false },
      "auto_agree_group": { "type": "bool", "description": "自动同意全部群邀请", "default": false },
      "auto_reject_group": { "type": "bool", "description": "自动拒绝全部群邀请（优先于自动同意）", "default": false },
      "notify_applicant": { "type": "bool", "description": "好友申请同意成功后延迟数秒尝试私聊欢迎语（失败仅记日志；拒绝场景不可达不尝试）", "default": false },
      "flag_ttl_hours": { "type": "int", "description": "待审申请有效期（小时），过期自动置 expired（OneBot flag 会失效）", "default": 72 },
      "renotify_cooldown_minutes": { "type": "int", "description": "同一来源重复申请的通知冷却（分钟），冷却内只更新记录不重复通知", "default": 30 },
      "auto_block_after_rejects": { "type": "int", "description": "同一用户被拒绝达到该次数后自动拉黑。0 为关闭", "default": 0 }
    }
  },
  "risk": {
    "type": "object",
    "description": "入群风控",
    "items": {
      "min_group_size": { "type": "int", "description": "允许加入的最小群人数。0 为不限", "default": 0 },
      "max_group_size": { "type": "int", "description": "允许加入的最大群人数。0 为不限", "default": 0 },
      "max_group_capacity": { "type": "int", "description": "Bot 可管理的群数量上限（审批阶段前置判定 + 入群兜底）。0 为不限", "default": 0 },
      "max_ban_days": { "type": "int", "description": "被禁言超过该天数自动退群。0 为不限", "default": 0 },
      "mutual_blacklist": { "type": "list", "description": "互斥成员 QQ 号列表：新群含任一成员则退群（群人数大于 2000 时跳过检查）", "default": [] },
      "kick_block_user": { "type": "bool", "description": "被踢出群时自动拉黑操作人", "default": true },
      "kick_block_group": { "type": "bool", "description": "被踢出群时自动拉黑该群", "default": true },
      "leave_loop_threshold": { "type": "int", "description": "近 24 小时因风控退同一群达到该次数后自动拉黑该群（防邀请循环）", "default": 3 }
    }
  },
  "abuse": {
    "type": "object",
    "description": "滥用行为风控（自动拉黑群）",
    "items": {
      "admin_toggle_enabled": { "type": "bool", "description": "启用反复设/撤管理员检测", "default": true },
      "admin_toggle_threshold": { "type": "int", "description": "窗口内设/撤管理员合计达到该次数即判定滥用（4 = 两个完整来回）", "default": 4 },
      "admin_toggle_window_minutes": { "type": "int", "description": "设/撤管理员检测的滑动窗口（分钟）", "default": 10 },
      "quick_kick_enabled": { "type": "bool", "description": "启用拉群秒踢检测", "default": true },
      "quick_kick_minutes": { "type": "int", "description": "入群后多少分钟内被踢判定为秒踢", "default": 10 },
      "storm_window_minutes": { "type": "int", "description": "跨群协同攻击熔断的统计窗口（分钟）", "default": 30 },
      "storm_threshold": { "type": "int", "description": "窗口内滥用拉黑达到该次数后通知进入摘要模式并告警", "default": 5 }
    }
  },
  "notice": {
    "type": "object",
    "description": "群事件通知开关（只控通知，不控采集与自动动作）",
    "items": {
      "on_admin_set": { "type": "bool", "description": "被设为管理员时通知管理员", "default": true },
      "on_admin_unset": { "type": "bool", "description": "被取消管理员时通知管理员", "default": true },
      "on_ban": { "type": "bool", "description": "被禁言/解禁时通知管理员", "default": true },
      "on_kick": { "type": "bool", "description": "被踢出群时通知管理员", "default": true },
      "on_group_increase": { "type": "bool", "description": "加入新群时通知管理员", "default": true }
    }
  },
  "blacklist": {
    "type": "object",
    "description": "黑名单连带动作",
    "items": {
      "on_block_group_leave": { "type": "bool", "description": "拉黑群时若任一账号在群，所有在群账号退群", "default": true },
      "on_block_user_delete_friend": { "type": "bool", "description": "拉黑用户时若是好友则删除好友", "default": false }
    }
  },
  "inspect": {
    "type": "object",
    "description": "抽查聊天记录（依赖 NapCat/Lagrange 扩展 API）",
    "items": {
      "enabled": { "type": "bool", "description": "启用抽查指令", "default": true },
      "default_count": { "type": "int", "description": "抽查默认拉取条数（上限 100）", "default": 20 },
      "batch_size": { "type": "int", "description": "合并转发分批大小", "default": 50 },
      "new_group_check": { "type": "bool", "description": "新群条款豁免/同意后自动延迟抽查", "default": false },
      "delay": { "type": "int", "description": "新群自动抽查延迟（秒）", "default": 30 }
    }
  },
  "output": {
    "type": "object",
    "description": "输出",
    "items": {
      "render_as_image": { "type": "bool", "description": "列表类输出用 text_to_image 渲染为图片", "default": false },
      "page_size": { "type": "int", "description": "列表分页大小", "default": 30 }
    }
  },
  "retention": {
    "type": "object",
    "description": "数据保留（天）",
    "items": {
      "audit_log_days": { "type": "int", "description": "审计日志保留天数", "default": 90 },
      "requests_days": { "type": "int", "description": "已决审批记录保留天数（pending 不清理）", "default": 30 },
      "group_events_days": { "type": "int", "description": "群事件记录保留天数", "default": 7 }
    }
  },
  "texts": {
    "type": "object",
    "description": "文案模板（留空使用内置默认；占位符用 {name} 形式，缺失时原样保留并告警）",
    "items": {
      "tos_prompt": { "type": "text", "description": "入群后群内条款提示。占位符：{group_name} {group_id} {timeout_hours} {agree_command} {reject_command}", "default": "" },
      "tos_agreed": { "type": "text", "description": "条款同意后的群内确认。占位符：{group_name} {operator}", "default": "" },
      "tos_rejected_farewell": { "type": "text", "description": "条款被拒绝后的告别文案。占位符：{group_name} {operator}", "default": "" },
      "tos_reminder": { "type": "text", "description": "条款到期前提醒。占位符：{group_name} {remaining_hours} {agree_command}", "default": "" },
      "tos_timeout_leave": { "type": "text", "description": "条款超时退群前的最后提醒。占位符：{group_name} {timeout_hours}", "default": "" },
      "tos_waiting_hint": { "type": "text", "description": "pending 群内被 @ 或唤醒时的提示（带冷却）。占位符：{agree_command} {timeout_hours}", "default": "" },
      "approval_notice": { "type": "text", "description": "新待审申请通知（不含 flag）。占位符：{request_id} {kind_text} {nickname} {user_id} {group_name} {group_id} {comment} {expire_hours}", "default": "" },
      "approval_waiting": { "type": "text", "description": "待审数量摘要。占位符：{count}", "default": "" },
      "approval_result": { "type": "text", "description": "审批结果回执（投递给审批群/审批员）。占位符：{request_id} {action_text} {operator} {reason}", "default": "" },
      "notice_admin_set": { "type": "text", "description": "被设为管理员的管理员通知。占位符：{group_name} {group_id}", "default": "" },
      "notice_admin_set_reply": { "type": "text", "description": "被设为管理员时的群内回应。留空不发（内置默认即空）。占位符：{group_name}", "default": "" },
      "notice_admin_unset": { "type": "text", "description": "被取消管理员的管理员通知。占位符：{group_name} {group_id}", "default": "" },
      "notice_admin_unset_reply": { "type": "text", "description": "被取消管理员时的群内回应。留空不发（内置默认即空）。占位符：{group_name}", "default": "" },
      "notice_ban": { "type": "text", "description": "被禁言/解禁的管理员通知。占位符：{group_name} {group_id} {operator_id} {duration_text}", "default": "" },
      "notice_kick": { "type": "text", "description": "被踢出群的管理员通知。占位符：{group_name} {group_id} {operator_id}", "default": "" },
      "notice_group_increase": { "type": "text", "description": "加入新群的管理员通知。占位符：{group_name} {group_id} {operator_id}", "default": "" },
      "notice_abuse": { "type": "text", "description": "滥用风控触发的管理员通知。占位符：{group_name} {group_id} {rule} {detail}", "default": "" },
      "abuse_leave": { "type": "text", "description": "滥用风控退群前的群内文案。占位符：{rule}", "default": "" },
      "risk_leave_blacklist": { "type": "text", "description": "群黑名单命中退群文案。占位符：{group_name} {group_id}", "default": "" },
      "risk_leave_size": { "type": "text", "description": "群人数不符退群文案。占位符：{group_name} {group_id} {member_count} {min_size} {max_size}", "default": "" },
      "risk_leave_capacity": { "type": "text", "description": "群容量上限退群文案。占位符：{capacity}", "default": "" },
      "risk_leave_mutual": { "type": "text", "description": "互斥成员命中退群文案。占位符：{group_name} {group_id}", "default": "" }
    }
  }
}
```

- [ ] Step 3B.4 运行确认通过：`python -m pytest tests/test_config.py -v`，预期 `9 passed`；再跑全量 `python -m pytest tests/ -v`，预期 `34 passed`。

- [ ] Step 3B.5 提交：

```bash
git add _conf_schema.json tests/test_config.py
git commit -m "feat: 完整 _conf_schema.json（DESIGN §13 全分组与文案占位符说明）"
```

---
### Task 4: core/texts.py —— 内置文案与安全渲染

**Files:**
- Create: `core/texts.py`
- Test: `tests/test_texts.py`

**Interfaces:**
- Consumes: `core/config.py` 的 `StewardConfig`（仅经 `cfg.texts.get(key)` 鸭子类型访问，Protocol 定义在 texts.py 内）。
- Produces（后续计划按此消费）:
  - `DEFAULT_TEXTS: dict[str, str]`——22 个模板 key（§13 texts 组：20 个主模板给出中文默认文案；`notice_admin_set_reply` / `notice_admin_unset_reply` 内置默认为空字符串，对应 §9.3"reply 文案留空不发"）。
  - `def render(cfg, key: str, **params) -> str`——配置覆盖（空白视为未覆盖）→ 内置默认 → 单遍 `format_map`；缺失占位符原样保留 `{key}` 并 `logging.warning`；模板为空返回 `""`（调用方按"空即不发"处理）；未知 key 抛 `KeyError`（编码错误 fail-fast）。
  - `def truncate_untrusted(s: str, limit: int) -> str`——过滤控制字符（Unicode Cc，保留 `\n`）+ 超限截断（末尾 `…`）。
  - `def validate_templates(cfg) -> list[str]`——遍历所有非空配置覆盖模板，对照"内置默认模板中正则提取的合法占位符集合"（两个 `*_reply` 键因内置默认为空，合法集合由 `_REPLY_EXTRA_ALLOWED` 显式补充，与 schema description 一致），返回使用了非法占位符的 key **排序列表**；纯函数无副作用，供后续计划 `initialize()` 调用并逐 key `logger.warning`（DESIGN §13"启动时校验配置模板占位符合法性并 warning"的交付物）。
  - 常量：`NICKNAME_LIMIT = 200`、`GROUP_NAME_LIMIT = 200`、`COMMENT_LIMIT = 500`（入库/入模板前的截断上限，DESIGN §5）。

**Steps:**

#### Cycle 4A：默认文案字典 + 截断净化工具

- [ ] Step 4A.1 写失败测试 `tests/test_texts.py`（初始内容）：

```python
"""core/texts.py 单元测试：默认文案覆盖率 / 截断净化 / 安全渲染。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from core.config import StewardConfig
from core.texts import (
    COMMENT_LIMIT,
    DEFAULT_TEXTS,
    GROUP_NAME_LIMIT,
    NICKNAME_LIMIT,
    truncate_untrusted,
)

ROOT = Path(__file__).resolve().parents[1]

REPLY_KEYS = {"notice_admin_set_reply", "notice_admin_unset_reply"}


def test_default_texts_cover_all_keys() -> None:
    assert len(DEFAULT_TEXTS) == 22
    for key, value in DEFAULT_TEXTS.items():
        if key in REPLY_KEYS:
            assert value == "", key  # §9.3：reply 文案默认留空不发
        else:
            assert value.strip(), f"主模板 {key} 必须有内置默认文案"


def test_schema_texts_keys_match_default_texts() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    assert set(schema["texts"]["items"]) == set(DEFAULT_TEXTS)


def test_truncate_limits_constants() -> None:
    assert NICKNAME_LIMIT == 200
    assert GROUP_NAME_LIMIT == 200
    assert COMMENT_LIMIT == 500


def test_truncate_untrusted_strips_control_chars() -> None:
    s = "abc\x00\x1b[31mdef\n尾\x9c"
    cleaned = truncate_untrusted(s, 200)
    assert "\x00" not in cleaned
    assert "\x1b" not in cleaned
    assert "\x9c" not in cleaned  # C1 控制字符同样过滤
    assert "\n" in cleaned  # 换行保留


def test_truncate_untrusted_truncates_with_ellipsis() -> None:
    long = "长" * 300
    out = truncate_untrusted(long, NICKNAME_LIMIT)
    assert len(out) == NICKNAME_LIMIT
    assert out.endswith("…")
    assert truncate_untrusted("短", 200) == "短"
```

- [ ] Step 4A.2 运行确认失败：`python -m pytest tests/test_texts.py -v`，预期 `ModuleNotFoundError: No module named 'core.texts'`。

- [ ] Step 4A.3 创建 `core/texts.py`（本 Cycle 的完整内容）：

```python
"""文案模板：内置默认 + 配置覆盖 + 占位符安全渲染（DESIGN §13）。

渲染为单遍 format_map：已替换进来的值不会被二次扫描，昵称/群名中构造
"{operator}" 之类字面量无法做跨字段注入。缺失占位符原样保留并 warning。
所有进入模板的用户可控值须先经 truncate_untrusted 截断净化。
"""

from __future__ import annotations

import logging
import unicodedata
from typing import Any, Protocol

logger = logging.getLogger(__name__)

NICKNAME_LIMIT = 200
GROUP_NAME_LIMIT = 200
COMMENT_LIMIT = 500

# 22 个模板 key 与 _conf_schema.json texts 组一一对应（有一致性测试守卫）。
# notice_admin_set_reply / notice_admin_unset_reply 内置默认为空：
# §9.3 "群内回应 reply 文案留空不发"，配置非空才启用群内回应。
DEFAULT_TEXTS: dict[str, str] = {
    # ---- ToS ----
    "tos_prompt": (
        "大家好，我是机器人管家。本群（{group_name}）启用消息功能前，"
        "需群主或群管理员发送「{agree_command}」同意服务条款；"
        "发送「{reject_command}」则我将退出本群。"
        "请在 {timeout_hours} 小时内处理，逾期我将自动退群。"
    ),
    "tos_agreed": "服务条款已由 {operator} 同意，机器人功能已在本群启用，感谢支持！",
    "tos_rejected_farewell": "已收到 {operator} 的拒绝，机器人将退出本群，后会有期。",
    "tos_reminder": (
        "提醒：本群服务条款尚未同意，剩余约 {remaining_hours} 小时。"
        "请群主或管理员发送「{agree_command}」，逾期机器人将自动退群。"
    ),
    "tos_timeout_leave": (
        "服务条款在 {timeout_hours} 小时内未获同意，机器人现在退出本群。"
        "如需继续使用，可重新邀请并同意条款。"
    ),
    "tos_waiting_hint": (
        "本群尚未同意服务条款，机器人功能暂不可用。"
        "请群主或管理员发送「{agree_command}」启用。"
    ),
    # ---- 审批 ----
    "approval_notice": (
        "【待审 #{request_id}】{kind_text}\n"
        "昵称：{nickname}（{user_id}）\n"
        "群：{group_name}（{group_id}）\n"
        "验证信息：{comment}\n"
        "回复「审批 同意/拒绝/拉黑 {request_id}」处理，{expire_hours} 小时后失效。"
    ),
    "approval_waiting": "当前共有 {count} 条待审申请，发送「待审」查看详情。",
    "approval_result": "【审批 #{request_id}】已{action_text}，操作人：{operator}。{reason}",
    # ---- 群事件通知 ----
    "notice_admin_set": "机器人在群 {group_name}（{group_id}）被设为管理员。",
    "notice_admin_set_reply": "",
    "notice_admin_unset": "机器人在群 {group_name}（{group_id}）被取消管理员。",
    "notice_admin_unset_reply": "",
    "notice_ban": "机器人在群 {group_name}（{group_id}）被 {operator_id} 禁言（{duration_text}）。",
    "notice_kick": "机器人被 {operator_id} 移出群 {group_name}（{group_id}）。",
    "notice_group_increase": (
        "机器人加入了新群 {group_name}（{group_id}），"
        "邀请/操作人：{operator_id}，服务条款流程已启动。"
    ),
    "notice_abuse": (
        "【风控】群 {group_name}（{group_id}）触发滥用规则「{rule}」（{detail}），"
        "已自动拉黑并退群。误判可用「解除拉黑」恢复。"
    ),
    # ---- 风控退群文案 ----
    "abuse_leave": "检测到针对机器人的滥用行为（{rule}），已将本群拉黑，再见。",
    "risk_leave_blacklist": "本群在黑名单中，机器人将退出。",
    "risk_leave_size": (
        "本群人数（{member_count}）不满足接入条件（允许范围 {min_size}~{max_size}），"
        "机器人将退出。"
    ),
    "risk_leave_capacity": "机器人管理的群数量已达上限（{capacity}），暂无法加入本群，将自动退出。",
    "risk_leave_mutual": "本群包含互斥名单成员，机器人将退出。",
}


class _TextsSection(Protocol):
    def get(self, key: str) -> str: ...


class ConfigLike(Protocol):
    """render 只依赖 cfg.texts.get(key)，测试可传任意满足该形状的对象。"""

    texts: _TextsSection


def truncate_untrusted(s: str, limit: int) -> str:
    """用户可控文本入库/入模板前的净化：过滤控制字符（保留换行）+ 截断。"""
    cleaned = "".join(ch for ch in s if ch == "\n" or unicodedata.category(ch) != "Cc")
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 0)] + "…"
```

（`Any` 导入在本 Cycle 暂未使用，Cycle 4B 的 render 会用到，保留即可。）

- [ ] Step 4A.4 运行确认通过：`python -m pytest tests/test_texts.py -v`，预期 `5 passed`。

- [ ] Step 4A.5 提交：

```bash
git add core/texts.py tests/test_texts.py
git commit -m "feat: texts 内置默认文案字典与截断净化工具"
```

#### Cycle 4B：render 渲染行为（覆盖/回退/单遍替换/注入防护）

- [ ] Step 4B.1 修改 `tests/test_texts.py` 头部导入（在 `from core.texts import (` 列表中增加 `render,`），并在文件末尾追加失败测试：

```python
def test_render_uses_builtin_default() -> None:
    cfg = StewardConfig({})
    out = render(cfg, "tos_agreed", group_name="测试群", operator="10001")
    assert "10001" in out
    assert "{operator}" not in out


def test_render_prefers_config_override() -> None:
    cfg = StewardConfig({"texts": {"tos_agreed": "条款OK，感谢 {operator}"}})
    assert render(cfg, "tos_agreed", operator="10001") == "条款OK，感谢 10001"


def test_render_blank_override_falls_back_to_default() -> None:
    blank = StewardConfig({"texts": {"tos_agreed": "   "}})
    plain = StewardConfig({})
    assert render(blank, "tos_agreed", group_name="g", operator="op") == render(
        plain, "tos_agreed", group_name="g", operator="op"
    )


def test_render_missing_param_kept_verbatim_with_warning(caplog) -> None:
    cfg = StewardConfig({"texts": {"tos_agreed": "{operator} 同意了 {unknown_key}"}})
    with caplog.at_level(logging.WARNING):
        out = render(cfg, "tos_agreed", operator="op")
    assert out == "op 同意了 {unknown_key}"
    assert any("unknown_key" in r.getMessage() for r in caplog.records)


def test_render_single_pass_no_cross_field_injection() -> None:
    # 昵称里构造 {operator} 字面量，单遍 format_map 不得二次展开（DESIGN §13）
    cfg = StewardConfig({"texts": {"approval_result": "申请人 {nickname}，操作人 {operator}"}})
    out = render(cfg, "approval_result", nickname="{operator}", operator="admin1")
    assert out == "申请人 {operator}，操作人 admin1"


def test_render_empty_reply_template_returns_empty() -> None:
    cfg = StewardConfig({})
    assert render(cfg, "notice_admin_set_reply", group_name="g") == ""
    # 配置后启用群内回应
    cfg2 = StewardConfig({"texts": {"notice_admin_set_reply": "收到，感谢授权！"}})
    assert render(cfg2, "notice_admin_set_reply") == "收到，感谢授权！"


def test_render_unknown_key_raises() -> None:
    with pytest.raises(KeyError):
        render(StewardConfig({}), "no_such_template")


def test_render_int_params_coerced_to_str() -> None:
    out = render(StewardConfig({}), "approval_waiting", count=3)
    assert "3" in out
```

- [ ] Step 4B.2 运行确认失败：`python -m pytest tests/test_texts.py -v`。

预期：收集阶段报 `ImportError: cannot import name 'render' from 'core.texts'`。

- [ ] Step 4B.3 在 `core/texts.py` 末尾追加实现（完整内容）：

```python
class _SafeFormatDict(dict):
    """format_map 用：缺失占位符原样保留 {key} 并记 warning（DESIGN §13）。"""

    def __missing__(self, key: str) -> str:
        logger.warning("文案模板缺少占位符参数：{%s}", key)
        return "{" + key + "}"


def render(cfg: ConfigLike, key: str, **params: Any) -> str:
    """渲染文案：配置覆盖（空白视为未覆盖）→ 内置默认 → 单遍 format_map。

    未知 key 抛 KeyError（属编码错误，fail-fast）；
    模板为空字符串（如 *_reply 默认）返回 ""，调用方按"空即不发"处理。
    """
    if key not in DEFAULT_TEXTS:
        raise KeyError(f"未知文案模板 key: {key}")
    override = cfg.texts.get(key)
    template = override if override.strip() else DEFAULT_TEXTS[key]
    if not template:
        return ""
    values = _SafeFormatDict({k: str(v) for k, v in params.items()})
    return template.format_map(values)
```

- [ ] Step 4B.4 运行全量测试：`python -m pytest tests/ -v`，预期 `47 passed`（冒烟 4 + store 21 + config 9 + texts 13）。

- [ ] Step 4B.5 提交：

```bash
git add core/texts.py tests/test_texts.py
git commit -m "feat: texts 安全渲染 render（单遍 format_map/覆盖回退/注入防护）"
```

#### Cycle 4C：validate_templates 配置模板占位符校验

- [ ] Step 4C.1 修改 `tests/test_texts.py` 头部导入（在 `from core.texts import (` 列表中增加 `validate_templates,`），并在文件末尾追加失败测试：

```python
def test_validate_templates_ok_for_default_and_legal_overrides() -> None:
    assert validate_templates(StewardConfig({})) == []  # 无覆盖 → 无告警
    cfg = StewardConfig({"texts": {"tos_agreed": "感谢 {operator}！"}})
    assert validate_templates(cfg) == []


def test_validate_templates_flags_illegal_placeholder() -> None:
    cfg = StewardConfig(
        {
            "texts": {
                "tos_agreed": "{operator} 同意（凭据 {flag}）",  # {flag} 非法
                "approval_waiting": "共 {count} 条",  # 合法
                "notice_kick": "{no_such} 把我踢了",  # {no_such} 非法
            }
        }
    )
    assert validate_templates(cfg) == ["notice_kick", "tos_agreed"]  # 按 key 排序


def test_validate_templates_reply_allows_documented_placeholders() -> None:
    ok = StewardConfig({"texts": {"notice_admin_set_reply": "收到，{group_name}！"}})
    assert validate_templates(ok) == []
    bad = StewardConfig({"texts": {"notice_admin_unset_reply": "{operator} 撤了我"}})
    assert validate_templates(bad) == ["notice_admin_unset_reply"]
```

- [ ] Step 4C.2 运行确认失败：`python -m pytest tests/test_texts.py -v`，预期收集阶段报 `ImportError: cannot import name 'validate_templates' from 'core.texts'`。

- [ ] Step 4C.3 修改 `core/texts.py`：头部 import 区加入 `import re`（置于 `import logging` 之前，按字母序），并在文件末尾追加实现（完整内容）：

```python
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

# *_reply 模板内置默认为空，合法占位符无法从默认模板提取，在此显式补充
# （与 _conf_schema.json 中对应 description 声明的占位符保持一致）。
_REPLY_EXTRA_ALLOWED: dict[str, frozenset[str]] = {
    "notice_admin_set_reply": frozenset({"group_name"}),
    "notice_admin_unset_reply": frozenset({"group_name"}),
}


def validate_templates(cfg: ConfigLike) -> list[str]:
    """校验所有非空配置覆盖模板的占位符合法性（DESIGN §13 启动时校验）。

    合法集合 = 对应内置默认模板中正则提取的占位符 ∪ _REPLY_EXTRA_ALLOWED 补充。
    返回使用了非法占位符的 key 排序列表；纯函数无副作用，
    由后续计划的 initialize() 调用并对每个 key 记 logger.warning。
    """
    invalid: list[str] = []
    for key in sorted(DEFAULT_TEXTS):
        override = cfg.texts.get(key)
        if not override.strip():
            continue
        allowed = set(_PLACEHOLDER_RE.findall(DEFAULT_TEXTS[key]))
        allowed |= _REPLY_EXTRA_ALLOWED.get(key, frozenset())
        used = set(_PLACEHOLDER_RE.findall(override))
        if used - allowed:
            invalid.append(key)
    return invalid
```

- [ ] Step 4C.4 运行全量测试：`python -m pytest tests/ -v`，预期 `50 passed`（冒烟 4 + store 21 + config 9 + texts 16）。

- [ ] Step 4C.5 提交：

```bash
git add core/texts.py tests/test_texts.py
git commit -m "feat: texts 配置模板占位符合法性校验 validate_templates"
```

---
### Task 5: core/accounts.py —— 账号注册表

**Files:**
- Create: `core/accounts.py`
- Test: `tests/test_accounts.py`

**Interfaces:**
- Consumes: `core/store.py` 的 `Store.get_meta / set_meta`（持久化载体：meta 表单键 `accounts`，值为 JSON 对象 `{self_id: platform_id}`）。
- Produces（后续计划按此消费；DESIGN §4.2——自举、对账、WebUI 账号列表均以本注册表为准）:
  - `class AccountRegistry:` `__init__(self, store: Store)`
  - `async def register(self, self_id: str, platform_id: str) -> None`——幂等；相同映射不重复写库；`asyncio.Lock` 保护读-改-写（事件 handler 并发调用安全）
  - `async def list_accounts(self) -> list[tuple[str, str]]`——按 self_id 排序的 `(self_id, platform_id)` 列表
  - `async def get_platform_id(self, self_id: str) -> str | None`

**Steps:**

- [ ] Step 5.1 写失败测试 `tests/test_accounts.py`（完整内容）：

```python
"""core/accounts.py 单元测试：登记 / 幂等 / 持久化恢复 / 损坏容错。"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from core.accounts import AccountRegistry
from core.store import Store


@pytest.fixture
async def store(tmp_path: Path):
    s = Store()
    await s.open(tmp_path / "steward.db")
    yield s
    await s.close()


async def test_register_and_get(store: Store) -> None:
    reg = AccountRegistry(store)
    assert await reg.get_platform_id("10001") is None
    await reg.register("10001", "aiocqhttp")
    assert await reg.get_platform_id("10001") == "aiocqhttp"


async def test_register_idempotent_and_persistent(tmp_path: Path) -> None:
    db = tmp_path / "steward.db"
    s1 = Store()
    await s1.open(db)
    reg1 = AccountRegistry(s1)
    await reg1.register("10001", "aiocqhttp")
    await reg1.register("10001", "aiocqhttp")  # 幂等：不报错、不重复
    await s1.close()
    s2 = Store()
    await s2.open(db)
    reg2 = AccountRegistry(s2)  # 新实例：从 meta 表恢复
    assert await reg2.get_platform_id("10001") == "aiocqhttp"
    await s2.close()


async def test_list_accounts_sorted(store: Store) -> None:
    reg = AccountRegistry(store)
    await reg.register("20002", "aiocqhttp_b")
    await reg.register("10001", "aiocqhttp_a")
    assert await reg.list_accounts() == [
        ("10001", "aiocqhttp_a"),
        ("20002", "aiocqhttp_b"),
    ]


async def test_register_updates_platform_id(store: Store) -> None:
    reg = AccountRegistry(store)
    await reg.register("10001", "old_platform")
    await reg.register("10001", "new_platform")  # 协议端迁移：覆盖更新
    assert await reg.get_platform_id("10001") == "new_platform"


async def test_corrupt_meta_json_falls_back_to_empty(store: Store, caplog) -> None:
    await store.set_meta("accounts", "{not json")
    reg = AccountRegistry(store)
    with caplog.at_level(logging.WARNING):
        assert await reg.list_accounts() == []
    assert any("accounts" in r.getMessage() for r in caplog.records)
    await reg.register("10001", "aiocqhttp")  # 损坏后仍可正常登记
    assert await reg.get_platform_id("10001") == "aiocqhttp"
```

- [ ] Step 5.2 运行确认失败：`python -m pytest tests/test_accounts.py -v`，预期 `ModuleNotFoundError: No module named 'core.accounts'`。

- [ ] Step 5.3 创建 `core/accounts.py`（完整内容）：

```python
"""账号注册表：已知 (self_id, platform_id) 的登记与查询（DESIGN §4.2）。

框架无公开 API 枚举在线账号（_wsr_api_clients 属私有实现，不依赖），
自举、对账、WebUI 账号列表均以本注册表为准。
持久化：meta 表单键 "accounts"，值为 JSON 对象 {self_id: platform_id}。
读-改-写跨 await，用 asyncio.Lock 保护（事件 handler 并发登记安全）。
"""

from __future__ import annotations

import asyncio
import json
import logging

from core.store import Store

logger = logging.getLogger(__name__)

_META_KEY = "accounts"


class AccountRegistry:
    def __init__(self, store: Store) -> None:
        self._store = store
        self._lock = asyncio.Lock()
        self._cache: dict[str, str] | None = None

    async def register(self, self_id: str, platform_id: str) -> None:
        """登记账号（幂等）。相同映射不重复写库；platform_id 变化时覆盖更新。"""
        async with self._lock:
            accounts = dict(await self._load())
            if accounts.get(self_id) == platform_id:
                return
            accounts[self_id] = platform_id
            await self._store.set_meta(_META_KEY, json.dumps(accounts, ensure_ascii=False))
            self._cache = accounts

    async def list_accounts(self) -> list[tuple[str, str]]:
        async with self._lock:
            return sorted((await self._load()).items())

    async def get_platform_id(self, self_id: str) -> str | None:
        async with self._lock:
            return (await self._load()).get(self_id)

    async def _load(self) -> dict[str, str]:
        """惰性加载 + 内存缓存；meta 内容损坏时回退空表并告警（不炸注册流程）。"""
        if self._cache is not None:
            return self._cache
        raw = await self._store.get_meta(_META_KEY)
        data: dict[str, str] = {}
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = {str(k): str(v) for k, v in parsed.items()}
                else:
                    logger.warning("meta.accounts 内容不是 JSON 对象，已重置为空表")
            except json.JSONDecodeError:
                logger.warning("meta.accounts 内容损坏（非法 JSON），已重置为空表")
        self._cache = data
        return data
```

- [ ] Step 5.4 运行确认通过：`python -m pytest tests/test_accounts.py -v`，预期 `5 passed`。

- [ ] Step 5.5 提交：

```bash
git add core/accounts.py tests/test_accounts.py
git commit -m "feat: accounts 账号注册表（meta 表持久化/幂等登记/损坏容错）"
```

---

### Task 6: core/notify.py —— 管理员通知统一投递

**Files:**
- Create: `core/notify.py`
- Test: `tests/test_notify.py`

**Interfaces:**
- Consumes: `core/config.py` 的 `StewardConfig`（只读 `cfg.approval.manage_group` / `cfg.approval.approvers`，鸭子类型）。**不 import astrbot**——`send_func` 由 main.py 在后续计划绑定 `context.send_message`（构造 `platform_id:GroupMessage|FriendMessage:目标号` session 串并逐账号路由）；测试注入 fake。
- Produces（后续计划按此消费；DESIGN §9.1 / §14）:
  - `SendFunc = Callable[[str, str, str], Awaitable[bool]]`——参数 `(target_type: "group"|"private", target_id, text)`，返回是否投递成功。
  - `class Notifier:` `__init__(self, cfg, send_func: SendFunc, *, get_admins: Callable[[], Sequence[str]] | None = None, merge_window: float = 60.0, clock: Callable[[], float] = time.monotonic)`——位置参数保持 `Notifier(cfg, send_func)`；`get_admins` 由 main 绑定"读全局配置 admins_id"的闭包（core 不碰 astrbot），缺省空；`merge_window`/`clock` 供测试注入。
  - `async def send_admin(self, text: str, category: str = "general", *, escalate_to_admins: bool = True) -> None`——投递链：审批群 → 审批员逐个私聊（任一成功即视为送达）→ Bot 全局管理员；`escalate_to_admins=False` 时链止于审批员、不兜底到全局管理员（DESIGN §7.2：approval_result 仅投递给审批群/审批员，后续计划回执场景用此开关）。全链失败仅记 error。同 category 在合并窗口内：首条立即发，后续缓冲，窗口到期合并为一条发出（全局节流）；合并投递时缓冲内任一条允许兜底即兜底（any 语义）。
  - `def set_storm_mode(self, enabled: bool) -> None`——风暴摘要模式：开启后除 `category="storm"` 外全部按类计数缓冲；关闭时投递统计摘要。
  - `async def close(self) -> None`——取消延迟 flush 任务、等待后台投递、把缓冲区合并投递（terminate 时调用，不丢通知）。
  - 常量：`STORM_CATEGORY = "storm"`、`DEFAULT_MERGE_WINDOW_SECONDS = 60.0`。

**Steps:**

#### Cycle 6A：降级投递链 + 异常吞噬

- [ ] Step 6A.1 写失败测试 `tests/test_notify.py`（初始内容）：

```python
"""core/notify.py 单元测试：降级链 / 节流合并 / 风暴摘要 / 异常吞噬。"""

from __future__ import annotations

import asyncio

from core.config import StewardConfig
from core.notify import Notifier


class FakeSend:
    """可编程 fake send_func：记录调用、按目标返回失败或抛异常。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self.fail_targets: set[tuple[str, str]] = set()
        self.raise_targets: set[tuple[str, str]] = set()

    async def __call__(self, target_type: str, target_id: str, text: str) -> bool:
        if (target_type, target_id) in self.raise_targets:
            raise RuntimeError("network down")
        ok = (target_type, target_id) not in self.fail_targets
        self.calls.append((target_type, target_id, text))
        return ok


def _cfg(manage_group: str = "999888", approvers: tuple[str, ...] = ("10001", "10002")):
    return StewardConfig(
        {"approval": {"manage_group": manage_group, "approvers": list(approvers)}}
    )


async def test_send_admin_delivers_to_manage_group_first() -> None:
    send = FakeSend()
    n = Notifier(_cfg(), send)
    await n.send_admin("hello", category="c1")
    assert send.calls == [("group", "999888", "hello")]
    await n.close()


async def test_fallback_to_each_approver_when_group_fails() -> None:
    send = FakeSend()
    send.fail_targets.add(("group", "999888"))
    n = Notifier(_cfg(), send)
    await n.send_admin("hello")
    assert ("private", "10001", "hello") in send.calls
    assert ("private", "10002", "hello") in send.calls
    await n.close()


async def test_fallback_to_admins_when_all_else_fails() -> None:
    send = FakeSend()
    n = Notifier(_cfg(manage_group="", approvers=()), send, get_admins=lambda: ["777"])
    await n.send_admin("hello")
    assert send.calls == [("private", "777", "hello")]
    await n.close()


async def test_send_func_exception_never_propagates() -> None:
    send = FakeSend()
    send.raise_targets.add(("group", "999888"))
    n = Notifier(_cfg(approvers=("10001",)), send)
    await n.send_admin("hello")  # 不抛异常即通过前半
    assert ("private", "10001", "hello") in send.calls  # 异常后仍降级投递
    await n.close()


async def test_all_targets_fail_only_logs() -> None:
    send = FakeSend()
    send.fail_targets.add(("group", "999888"))
    send.fail_targets.add(("private", "10001"))
    n = Notifier(_cfg(approvers=("10001",)), send)
    await n.send_admin("hello")  # 全链失败：仅记日志，不抛
    await n.close()


async def test_send_admin_no_escalation_when_disabled() -> None:
    send = FakeSend()
    send.fail_targets.add(("group", "999888"))
    send.fail_targets.add(("private", "10001"))
    n = Notifier(_cfg(approvers=("10001",)), send, get_admins=lambda: ["777"])
    await n.send_admin("审批结果", escalate_to_admins=False)
    # §7.2：approval_result 仅投递审批群/审批员，不得兜底到全局管理员
    assert ("private", "777", "审批结果") not in send.calls
    await n.close()
```

- [ ] Step 6A.2 运行确认失败：`python -m pytest tests/test_notify.py -v`，预期 `ModuleNotFoundError: No module named 'core.notify'`。

- [ ] Step 6A.3 创建 `core/notify.py`（本 Cycle 的完整内容）：

```python
"""管理员通知统一投递：审批群 → 审批员私聊 → Bot 管理员（DESIGN §9.1 / §14）。

- 依赖注入：send_func 由 main.py 绑定 context.send_message；测试注入 fake。
- 全局节流：同 category 通知在合并窗口内首条立即发，其余合并为一条延迟投递。
- 风暴摘要模式：set_storm_mode(True) 后除 "storm" 类别外全部按类计数缓冲，
  关闭时投递统计摘要（§9.1 跨群协同攻击熔断的通知侧）。
- 投递失败降级记日志，绝不向调用方抛异常。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import Any

logger = logging.getLogger(__name__)

SendFunc = Callable[[str, str, str], Awaitable[bool]]
"""(target_type: "group"|"private", target_id, text) -> 是否投递成功。"""

STORM_CATEGORY = "storm"
DEFAULT_MERGE_WINDOW_SECONDS = 60.0


class Notifier:
    def __init__(
        self,
        cfg: Any,
        send_func: SendFunc,
        *,
        get_admins: Callable[[], Sequence[str]] | None = None,
        merge_window: float = DEFAULT_MERGE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._send = send_func
        self._get_admins = get_admins or (lambda: ())
        self._window = merge_window
        self._clock = clock
        self._storm_mode = False
        self._storm_counts: dict[str, int] = {}
        self._last_sent: dict[str, float] = {}
        self._pending: dict[str, list[tuple[str, bool]]] = {}
        self._flush_tasks: dict[str, asyncio.Task] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        await self._deliver(text, escalate_to_admins)

    async def close(self) -> None:
        """terminate 时调用：停掉延迟任务、等待后台投递、不丢缓冲通知。"""
        for task in list(self._flush_tasks.values()):
            task.cancel()
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks.values(), return_exceptions=True)
        self._flush_tasks.clear()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        for category in sorted(self._pending):
            entries = self._pending.pop(category)
            if entries:
                await self._deliver(
                    self._merge([text for text, _ in entries]),
                    any(escalate for _, escalate in entries),
                )

    # ---------------- 投递链 ----------------

    async def _deliver(self, text: str, escalate_to_admins: bool = True) -> None:
        """审批群 → 审批员逐个私聊 →（可选）Bot 管理员；全链失败仅记 error。"""
        try:
            if await self._deliver_group(text):
                return
            if await self._deliver_privates(text, list(self._cfg.approval.approvers)):
                return
            if escalate_to_admins and await self._deliver_privates(
                text, list(self._get_admins())
            ):
                return
            logger.error("管理员通知全部投递失败，正文（截断）：%.200s", text)
        except Exception:
            logger.exception("管理员通知投递异常（已吞掉）")

    async def _deliver_group(self, text: str) -> bool:
        group_id = str(self._cfg.approval.manage_group).strip()
        if not group_id:
            return False
        return await self._send_one("group", group_id, text)

    async def _deliver_privates(self, text: str, targets: Sequence[str]) -> bool:
        delivered = False
        for target in targets:
            if await self._send_one("private", str(target), text):
                delivered = True
        return delivered

    async def _send_one(self, target_type: str, target_id: str, text: str) -> bool:
        try:
            return bool(await self._send(target_type, target_id, text))
        except Exception:
            logger.exception("通知投递失败：%s %s", target_type, target_id)
            return False

    @staticmethod
    def _merge(texts: list[str]) -> str:
        if len(texts) == 1:
            return texts[0]
        return f"【合并通知 ×{len(texts)}】\n" + "\n---\n".join(texts)
```

- [ ] Step 6A.4 运行确认通过：`python -m pytest tests/test_notify.py -v`，预期 `6 passed`。

- [ ] Step 6A.5 提交：

```bash
git add core/notify.py tests/test_notify.py
git commit -m "feat: notify 管理员通知降级投递链（异常吞噬/逐个容错）"
```

#### Cycle 6B：同类合并节流 + 风暴摘要模式

- [ ] Step 6B.1 在 `tests/test_notify.py` 末尾追加失败测试：

```python
async def test_same_category_merged_within_window() -> None:
    send = FakeSend()
    n = Notifier(_cfg(approvers=()), send, merge_window=0.05)
    await n.send_admin("第一条", category="kick")
    await n.send_admin("第二条", category="kick")
    await n.send_admin("第三条", category="kick")
    assert len(send.calls) == 1  # 首条立即发，后两条进入合并缓冲
    await asyncio.sleep(0.12)
    assert len(send.calls) == 2
    merged = send.calls[1][2]
    assert "第二条" in merged and "第三条" in merged
    await n.close()


async def test_categories_throttled_independently() -> None:
    send = FakeSend()
    n = Notifier(_cfg(approvers=()), send, merge_window=60)
    await n.send_admin("a", category="kick")
    await n.send_admin("b", category="ban")
    assert len(send.calls) == 2  # 不同类互不节流
    await n.close()


async def test_close_flushes_pending_buffer() -> None:
    send = FakeSend()
    n = Notifier(_cfg(approvers=()), send, merge_window=60)
    await n.send_admin("第一条", category="kick")
    await n.send_admin("第二条", category="kick")
    assert len(send.calls) == 1
    await n.close()  # 窗口未到期也不丢通知
    assert len(send.calls) == 2
    assert "第二条" in send.calls[1][2]


async def test_storm_mode_buffers_then_summarizes() -> None:
    send = FakeSend()
    n = Notifier(_cfg(approvers=()), send, merge_window=0)
    n.set_storm_mode(True)
    await n.send_admin("x", category="abuse")
    await n.send_admin("y", category="abuse")
    await n.send_admin("告警：疑似批量恶意拉群", category="storm")
    assert len(send.calls) == 1  # 仅 storm 类别直通
    assert "疑似批量恶意拉群" in send.calls[0][2]
    n.set_storm_mode(False)
    await n.close()  # close 等待摘要后台投递完成
    assert len(send.calls) == 2
    summary = send.calls[1][2]
    assert "abuse" in summary and "2" in summary


async def test_storm_mode_toggle_idempotent() -> None:
    send = FakeSend()
    n = Notifier(_cfg(approvers=()), send, merge_window=0)
    n.set_storm_mode(False)  # 未开启时关闭：no-op
    n.set_storm_mode(True)
    n.set_storm_mode(True)  # 重复开启：no-op
    n.set_storm_mode(False)  # 无计数：不发摘要
    await n.close()
    assert send.calls == []
```

- [ ] Step 6B.2 运行确认失败：`python -m pytest tests/test_notify.py -v`，预期新增测试 FAILED（`AttributeError: 'Notifier' object has no attribute 'set_storm_mode'`；合并类用例断言 `len(send.calls) == 1` 失败——当前逐条直发）。

- [ ] Step 6B.3 修改 `core/notify.py`：替换 `send_admin` 方法并新增 `set_storm_mode` / `_spawn` / `_flush_later`（完整内容）：

```python
    def set_storm_mode(self, enabled: bool) -> None:
        """风暴摘要模式（§9.1）：开启后除 storm 类别外全部按类计数缓冲。"""
        if enabled == self._storm_mode:
            return
        self._storm_mode = enabled
        if enabled:
            self._storm_counts = {}
            return
        counts, self._storm_counts = self._storm_counts, {}
        if not counts:
            return
        lines = [f"- {category}: {count} 条" for category, count in sorted(counts.items())]
        summary = "【风暴模式结束，期间被合并的通知】\n" + "\n".join(lines)
        self._spawn(self._deliver(summary))

    async def send_admin(
        self, text: str, category: str = "general", *, escalate_to_admins: bool = True
    ) -> None:
        if self._storm_mode and category != STORM_CATEGORY:
            self._storm_counts[category] = self._storm_counts.get(category, 0) + 1
            return
        now = self._clock()
        last = self._last_sent.get(category)
        if last is None or now - last >= self._window:
            self._last_sent[category] = now
            await self._deliver(text, escalate_to_admins)
            return
        self._pending.setdefault(category, []).append((text, escalate_to_admins))
        if category not in self._flush_tasks:
            delay = self._window - (now - last)
            self._flush_tasks[category] = asyncio.create_task(
                self._flush_later(category, delay)
            )

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _flush_later(self, category: str, delay: float) -> None:
        await asyncio.sleep(delay)
        self._flush_tasks.pop(category, None)
        entries = self._pending.pop(category, [])
        if not entries:
            return
        self._last_sent[category] = self._clock()
        await self._deliver(
            self._merge([text for text, _ in entries]),
            any(escalate for _, escalate in entries),
        )
```

- [ ] Step 6B.4 运行全量测试：`python -m pytest tests/ -v`，预期 `66 passed`（冒烟 4 + store 21 + config 9 + texts 16 + accounts 5 + notify 11）。

- [ ] Step 6B.5 提交：

```bash
git add core/notify.py tests/test_notify.py
git commit -m "feat: notify 同类合并节流与风暴摘要模式"
```

---

## Final Verification（Plan 1 完成门槛）

- [ ] `python -m pytest tests/ -v` 全绿（66 passed，0 failed/skipped）。
- [ ] 覆盖率门槛（DESIGN §15：store/texts/config 层 ≥80%）：

```bash
python -m pytest tests/ --cov=core --cov-report=term-missing --cov-fail-under=80
```

预期：exit 0，TOTAL 覆盖率 ≥80%。

- [ ] `git log --oneline` 共 14 个 commit（Task 1 ×1、Task 2 ×5、Task 3 ×2、Task 4 ×3、Task 5 ×1、Task 6 ×2），全部符合 conventional commits。
- [ ] `git status` 干净（无未跟踪的 *.db / __pycache__，.gitignore 生效）。
- [ ] 越界检查（git bash 执行）：`grep -rn "import astrbot" core/` 应无输出（core 零 astrbot 依赖）。PowerShell 等价：`Get-ChildItem core -Recurse -Filter *.py | Select-String "import astrbot"` 应无输出。
- [ ] 未完成标记检查（git bash 执行）：`grep -rnE "T[O]DO|FIX[M]E|X[X]X" core/ tests/` 应无输出。PowerShell 等价：`Get-ChildItem core,tests -Recurse -Include *.py | Select-String -Pattern "T[O]DO|FIX[M]E|X[X]X"` 应无输出。
- [ ] 行数与函数长度检查（可执行脚本，git bash 执行；PowerShell 下可把 heredoc 内的 Python 脚本存成临时 .py 文件后 `python 临时文件.py` 运行）：

```bash
python - <<'PYEOF'
import ast
import pathlib
import sys

bad: list[str] = []
for p in sorted(pathlib.Path("core").rglob("*.py")):
    src = p.read_text(encoding="utf-8")
    total = src.count("\n") + 1
    if total > 800:
        bad.append(f"{p}: 文件 {total} 行 > 800")
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            span = node.end_lineno - node.lineno + 1
            if span > 50:
                bad.append(f"{p}:{node.lineno} {node.name}() {span} 行 > 50")
print("\n".join(bad) or "OK")
sys.exit(1 if bad else 0)
PYEOF
```

预期输出 `OK`（exit 0）。

- [ ] 交付物清单核对：`main.py`（Star 骨架）、`metadata.yaml`、`_conf_schema.json`（10 组配置 + 22 个文案模板）、`core/{store,config,texts,accounts,notify}.py`、`tests/` 5 个测试文件。

## 后续计划交接注意事项（Handoff Notes）

- **截断净化检查项**：所有把 OneBot 侧文本写入 store 的调用点——`insert_request` 的 nickname/group_name/comment、`upsert_tos_reset` 的 group_name、`upsert_black` 的 reason（引用用户文本时）、`add_audit` 的 detail（引用用户文本时）——落库前必须先经 `texts.truncate_untrusted`（nickname/group_name 用 `NICKNAME_LIMIT`/`GROUP_NAME_LIMIT`，comment 用 `COMMENT_LIMIT`）。store 层不做清洗；后续计划的 code review 按此逐调用点检查。
- **启动校验**：`initialize()` 必须调用 `texts.validate_templates(cfg)`，对返回的每个 key 记 `logger.warning`（DESIGN §13）。
- **审批回执投递**：`approval_result` 类回执必须用 `notifier.send_admin(..., escalate_to_admins=False)`——仅投递审批群/审批员，不兜底到 Bot 全局管理员（DESIGN §7.2）。
- **store 体量**：store.py 已约 700–720 行，后续扩展优先按表拆分为 `core/store/` 包（保持导入路径不变），不要继续增肥单文件。

**Out of Scope（留给后续计划，禁止在本计划内实现）**：events.py 事件解析、tos.py 状态机与拦截器、approval.py 审批流、roster/blacklist/risk/inspect 域、llm_tools.py、webapi.py 与 pages/、main.py 中的任何 handler 注册与 initialize 装配、README.md。
