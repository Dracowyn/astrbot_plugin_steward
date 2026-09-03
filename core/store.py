"""SQLite 访问层：建表 / 迁移 / CRUD / 清理（DESIGN §5）。

纯 aiosqlite + 标准库实现，不 import astrbot。
单连接只保证单条 SQL 原子，跨 await 的状态迁移一律走 CAS 方法
（UPDATE ... WHERE 前置状态 + rowcount 判定，DESIGN §4.3）。
所有写方法带 now 参数（None 取当前时间），测试传显式时间戳。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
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

MUTE_ACTIVE = "active"
MUTE_REVOKED = "revoked"
MUTE_EXPIRED = "expired"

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

_SCHEMA_V2 = """
CREATE TABLE mutes (                   -- 自主屏蔽（全局语义，跨 self_id；DESIGN §17.4）
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id         TEXT NOT NULL,
  tier            TEXT NOT NULL,       -- 档位标签（如 24h），审计与文案展示用
  until_ts        INTEGER NOT NULL,    -- 解除时间戳
  reason          TEXT DEFAULT '',     -- LLM 给出的理由（入库前截断净化）
  trigger_summary TEXT DEFAULT '',     -- 触发摘要（入库前截断净化）
  status          TEXT NOT NULL,       -- active / revoked / expired
  informed        INTEGER DEFAULT 0,   -- 是否已向被屏蔽者发过一次性告知
  created_at      INTEGER NOT NULL,
  created_by      TEXT NOT NULL,       -- 'auto' / 'approval:<编号>' / 'webui:<用户名>'
  revoked_by      TEXT,
  revoked_at      INTEGER
);
CREATE INDEX idx_mutes_user    ON mutes (user_id, status);
CREATE INDEX idx_mutes_expire  ON mutes (status, until_ts);
CREATE INDEX idx_mutes_created ON mutes (created_at);

-- 行载荷（按 kind 分流的结构化参数，各 kind 的键互不重叠）：
--   leave_group / mute_user -> 提议参数（reason/tier/trigger_summary，DESIGN §17.6）
--   friend / group_invite   -> {"qq_level": N} 申请人 QQ 等级（DESIGN §7.1 等级门槛）
ALTER TABLE requests ADD COLUMN payload TEXT DEFAULT '';
"""

# 迁移框架：_MIGRATIONS[i] 把 user_version=i 升到 i+1。
# 后续 schema 变更 = 追加一段 SQL 脚本，禁止修改已发布的历史段。
_MIGRATIONS: tuple[str, ...] = (_SCHEMA_V1, _SCHEMA_V2)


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
    payload: str = ""


@dataclass(frozen=True)
class MuteRow:
    id: int
    user_id: str
    tier: str
    until_ts: int
    reason: str
    trigger_summary: str
    status: str
    informed: int
    created_at: int
    created_by: str
    revoked_by: str | None
    revoked_at: int | None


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
        payload=row["payload"] or "",
    )


def _mute_row(row: aiosqlite.Row) -> MuteRow:
    return MuteRow(
        id=row["id"],
        user_id=row["user_id"],
        tier=row["tier"],
        until_ts=row["until_ts"],
        reason=row["reason"],
        trigger_summary=row["trigger_summary"],
        status=row["status"],
        informed=row["informed"],
        created_at=row["created_at"],
        created_by=row["created_by"],
        revoked_by=row["revoked_by"],
        revoked_at=row["revoked_at"],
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
        payload: str = "",
        now: int | None = None,
    ) -> int:
        """插入新申请，返回审批编号；先把同源旧 pending 置 expired。

        注意：文本字段（nickname/group_name/comment）**必须由调用方先经
        texts.truncate_untrusted 截断净化后再入库**（store 层不重复清洗）。
        payload 为结构化提议参数（JSON 字符串），DESIGN §17.6。
        """
        ts = _now_or(now)
        await self._expire_same_source_pending(kind, user_id, group_id, self_id)
        cursor = await self.db.execute(
            """
            INSERT INTO requests (
              kind, flag, user_id, nickname, group_id, group_name, comment,
              status, decided_by, decided_at, reason, expires_at, self_id,
              platform_id, created_at, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, '', ?, ?, ?, ?, ?)
            """,
            (kind, flag, user_id, nickname, group_id, group_name, comment,
             expires_at, self_id, platform_id, ts, payload),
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

    async def last_request(
        self,
        kind: str,
        *,
        group_id: str | None = None,
        user_id: str | None = None,
        self_id: str | None = None,
        statuses: Sequence[str] = (),
    ) -> RequestRow | None:
        """按 kind + 目标 + 状态取最近一条申请（提议去重与冷却查询，DESIGN §17.6）。"""
        clauses = ["kind = ?"]
        params: list[Any] = [kind]
        for column, value in (("group_id", group_id), ("user_id", user_id), ("self_id", self_id)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if statuses:
            clauses.append(f"status IN ({', '.join('?' for _ in statuses)})")
            params.extend(statuses)
        cursor = await self.db.execute(
            f"SELECT * FROM requests WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT 1",
            params,
        )
        row = await cursor.fetchone()
        return _request_row(row) if row else None

    async def count_user_rejections(self, user_id: str) -> int:
        """Plan 2 扩展：统计某用户被拒/被拉黑的申请数（DESIGN §7.1 可选熔断）。

        M-4：Plan 6 起 mute_user 屏蔽提议同样带 user_id 落进本表，但被驳回的
        屏蔽提议不属于"申请"语义，必须排除，否则会污染好友申请的自动拉黑熔断。
        kind 值硬编码为 'friend'/'group_invite'（即 approval.REQUEST_KINDS）——
        store 层不反向 import approval（避免循环导入），两处常量需保持同步。
        """
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM requests "
            "WHERE user_id = ? AND status IN ('rejected', 'blocked') "
            "AND kind IN ('friend', 'group_invite')",
            (user_id,),
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    # ---------------- mutes（自主屏蔽，DESIGN §17.4） ----------------

    async def insert_mute(
        self,
        *,
        user_id: str,
        tier: str,
        until_ts: int,
        reason: str,
        trigger_summary: str,
        created_by: str,
        now: int | None = None,
    ) -> int:
        """新建 active 屏蔽，返回主键。

        reason / trigger_summary 为 LLM 生成的用户可控文本，**必须由调用方先经
        texts.truncate_untrusted 截断净化**（store 层不重复清洗，与 requests 同规）。
        """
        ts = _now_or(now)
        cursor = await self.db.execute(
            """
            INSERT INTO mutes (
              user_id, tier, until_ts, reason, trigger_summary, status,
              informed, created_at, created_by, revoked_by, revoked_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, NULL)
            """,
            (user_id, tier, until_ts, reason, trigger_summary, MUTE_ACTIVE, ts, created_by),
        )
        await self.db.commit()
        if cursor.lastrowid is None:
            raise RuntimeError("INSERT mutes 未返回 rowid")
        return cursor.lastrowid

    async def get_active_mute(self, user_id: str) -> MuteRow | None:
        """取该用户当前 active 屏蔽（多行时取 until_ts 最大者）。"""
        cursor = await self.db.execute(
            "SELECT * FROM mutes WHERE user_id = ? AND status = ? "
            "ORDER BY until_ts DESC, id DESC LIMIT 1",
            (str(user_id), MUTE_ACTIVE),
        )
        row = await cursor.fetchone()
        return _mute_row(row) if row else None

    async def cas_extend_mute(self, mute_id: int, until_ts: int) -> bool:
        """幂等刷新：只延长不缩短（WHERE until_ts < ? 即 max(旧, 新)，DESIGN §17.4）。"""
        cursor = await self.db.execute(
            "UPDATE mutes SET until_ts = ? WHERE id = ? AND status = ? AND until_ts < ?",
            (until_ts, mute_id, MUTE_ACTIVE, until_ts),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def cas_mark_mute_informed(self, mute_id: int) -> bool:
        """抢占一次性告知资格：并发下只有一个调用者返回 True（inform 只发一次）。"""
        cursor = await self.db.execute(
            "UPDATE mutes SET informed = 1 WHERE id = ? AND status = ? AND informed = 0",
            (mute_id, MUTE_ACTIVE),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def cas_revoke_mute(
        self, user_id: str, operator: str, *, now: int | None = None
    ) -> bool:
        """撤销该用户的 active 屏蔽；无 active 行返回 False。"""
        ts = _now_or(now)
        cursor = await self.db.execute(
            "UPDATE mutes SET status = ?, revoked_by = ?, revoked_at = ? "
            "WHERE user_id = ? AND status = ?",
            (MUTE_REVOKED, operator, ts, str(user_id), MUTE_ACTIVE),
        )
        await self.db.commit()
        return cursor.rowcount > 0

    async def expire_mutes(self, now: int) -> int:
        """到期 CAS（DESIGN §17.5）：active 且 until_ts <= now → expired，返回行数。"""
        cursor = await self.db.execute(
            "UPDATE mutes SET status = ? WHERE status = ? AND until_ts <= ?",
            (MUTE_EXPIRED, MUTE_ACTIVE, now),
        )
        await self.db.commit()
        return cursor.rowcount

    async def list_mutes(self, status: str | None = None) -> list[MuteRow]:
        where = " WHERE status = ?" if status is not None else ""
        params: list[Any] = [status] if status is not None else []
        cursor = await self.db.execute(
            f"SELECT * FROM mutes{where} ORDER BY until_ts DESC, id DESC", params
        )
        rows = await cursor.fetchall()
        return [_mute_row(r) for r in rows]

    async def count_mutes_since(
        self, since_ts: int, *, created_by: str = "auto"
    ) -> int:
        """熔断窗口计数（DESIGN §17.5）：直接查 created_at，不引入新状态。

        统计**创建**次数而非当前 active 数——撤销与到期都不应把配额还回去。
        """
        cursor = await self.db.execute(
            "SELECT COUNT(*) AS n FROM mutes WHERE created_at >= ? AND created_by = ?",
            (since_ts, created_by),
        )
        row = await cursor.fetchone()
        return int(row["n"]) if row else 0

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
