"""服务条款（ToS）域：拦截判定、状态机、对账与超时后台任务（DESIGN §6）。

纯判定函数（decide_intercept 等）零副作用可单测；TosService（Task 2-4 落地）
汇集副作用，平台调用经 client_getter 依赖注入进入。
本模块不 import astrbot（DESIGN §4 分层原则）；包内引用一律相对导入。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

from . import texts
from .accounts import load_accounts_snapshot
from .store import Store, TosRow

logger = logging.getLogger(__name__)

# tos_status.status 取值（DESIGN §5/§6.1）
STATUS_PENDING = "pending"
STATUS_AGREED = "agreed"
STATUS_EXEMPT = "exempt"
STATUS_LEFT = "left"

RECONCILE_PROMPT_LIMIT_PER_TICK = 5  # 每轮补发条款上限（DESIGN §6.2，防风控/群发）
RECONCILE_PROMPT_INTERVAL_SECONDS = 2.0  # 补发间隔

_META_BOOTSTRAPPED_PREFIX = "bootstrapped:"
_META_TOS_ENABLED = "tos_enabled"


class InterceptDecision(Enum):
    """拦截器判定结果（DESIGN §6.3）。"""

    PASS = "pass"
    SWALLOW = "swallow"
    PROMPT = "prompt"
    HANDLE_AGREE = "handle_agree"
    HANDLE_REJECT = "handle_reject"
    RESET_LEFT = "reset_left"


def parse_command_aliases(raw: str, fallback: str) -> tuple[str, ...]:
    """把 "同意条款|接受条款" 解析为别名元组；空白回退默认名。"""
    names = tuple(part.strip() for part in raw.split("|") if part.strip())
    return names or (fallback,)


def strip_wake_tokens(text: str, wake_prefixes: Sequence[str]) -> str:
    """剥离前导 @ 提及（"@昵称 正文"）与唤醒前缀，循环至不动点。

    容忍 "@Bot 同意条款"、"/同意条款"、"@Bot /同意条款" 等变体（DESIGN §6.2）。
    裸 "@昵称"（无正文）原样返回——反正匹配不上命令名。
    """
    stripped = text.strip()
    while True:
        before = stripped
        if stripped.startswith("@"):
            _, sep, rest = stripped.partition(" ")
            if sep and rest.strip():
                stripped = rest.strip()
        for prefix in wake_prefixes:
            if prefix and stripped.startswith(prefix):
                stripped = stripped[len(prefix) :].strip()
        if stripped == before:
            return stripped


def match_tos_command(
    text: str, commands: Sequence[str], wake_prefixes: Sequence[str]
) -> bool:
    """剥离唤醒变体后精确等于任一命令名才算命中（"同意条款啦" 不命中）。"""
    return strip_wake_tokens(text, wake_prefixes) in tuple(commands)


def decide_intercept(
    status: str | None,
    ready: bool,
    enabled: bool,
    text: str,
    is_bot_admin: bool,
    is_approver_cmd: bool,
    is_at_or_wake: bool,
    now: int,
    last_prompt_at: int | None,
    cooldown_min: int,
    *,
    agree_commands: Sequence[str] = ("同意条款",),
    reject_commands: Sequence[str] = ("拒绝条款",),
    allow_reject: bool = True,
    wake_prefixes: Sequence[str] = ("/",),
) -> InterceptDecision:
    """DESIGN §6.3 拦截判定（纯函数，无副作用）。

    显式白名单 {agreed, exempt, 无记录} 之外一律按 pending 处理（fail-closed）；
    left 返回 RESET_LEFT，由调用方重置后按 pending 重判一次。
    条款指令匹配先于管理员放行：管理员发同意指令应闭环处理而非放行。
    """
    if not ready:
        return InterceptDecision.PASS  # 放行不计冷却，warning 由调用方记
    if not enabled:
        return InterceptDecision.PASS
    if status is None or status in (STATUS_AGREED, STATUS_EXEMPT):
        return InterceptDecision.PASS
    if status == STATUS_LEFT:
        return InterceptDecision.RESET_LEFT
    if match_tos_command(text, agree_commands, wake_prefixes):
        return InterceptDecision.HANDLE_AGREE
    if allow_reject and match_tos_command(text, reject_commands, wake_prefixes):
        return InterceptDecision.HANDLE_REJECT
    if is_bot_admin:
        return InterceptDecision.PASS
    if is_approver_cmd:
        return InterceptDecision.PASS
    if is_at_or_wake:
        if last_prompt_at is None or now - last_prompt_at >= cooldown_min * 60:
            return InterceptDecision.PROMPT
        return InterceptDecision.SWALLOW
    return InterceptDecision.SWALLOW


def collect_global_config_warnings(global_cfg: Mapping[str, Any]) -> list[str]:
    """检测与本插件冲突的框架全局配置（DESIGN §16.1-16.3）。

    initialize 时调用，返回的每条警告由 main 逐条 logger.warning。
    键位实读确认：三项均在全局配置 platform_settings 组
    （astrbot/core/config/default.py:67/94/97）。
    """
    warnings: list[str] = []
    section = global_cfg.get("platform_settings")
    ps: Mapping[str, Any] = section if isinstance(section, Mapping) else {}
    if ps.get("enable_id_white_list") and ps.get("id_whitelist"):
        warnings.append(
            "全局白名单已启用且 id_whitelist 非空：好友申请/群邀请/未加白群的 notice "
            "事件会被管道早期拦截，本插件审批与群事件功能将大面积失效（DESIGN §16.1）"
        )
    if ps.get("ignore_bot_self_message"):
        warnings.append(
            "platform_settings.ignore_bot_self_message 已开启：Bot 自身相关 notice"
            "（入群/被踢/设撤管理员/禁言）会被丢弃，本插件 notice 域整体失效，"
            "ToS 入群流程无法启动（DESIGN §16.2）"
        )
    if ps.get("empty_mention_waiting", True):
        warnings.append(
            "platform_settings.empty_mention_waiting 开启：裸 @Bot 由框架内置高优先级 "
            "handler 处理，消息拦截器拦不住，已启用 on_llm_request 兜底，"
            "仍建议关闭该配置（DESIGN §16.3）"
        )
    return warnings


# ===================== TosService（副作用层） =====================

ClientGetter = Callable[[str], Any]
"""platform_id -> OneBot client（鸭子类型：await client.call_action(...)）或 None。"""

AdminsGetter = Callable[[], Sequence[str]]
"""返回 Bot 全局管理员 ID 列表（main 绑定读全局配置 admins_id 的闭包）。"""


_UNSET: Any = object()
"""哨兵：区分“参数未传”与“显式传 None”（deadline 可以合法地是 None）。"""


@dataclass(frozen=True)
class _CacheEntry:
    status: str
    last_prompt_at: int | None


class TosService:
    """ToS 状态机与副作用执行器（DESIGN §6）。

    - 内存缓存键 (group_id, self_id)；所有写路径经 _write_status 同步缓存与库。
    - 状态迁移 CAS + per-group asyncio.Lock（DESIGN §4.3）。
    - 平台调用经 client_getter 注入；本模块不 import astrbot。
    """

    def __init__(
        self,
        store: Store,
        cfg: Any,
        notifier: Any,
        client_getter: ClientGetter,
        admins_getter: AdminsGetter,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._cfg = cfg
        self._notifier = notifier
        self._client = client_getter
        self._admins = admins_getter
        self._sleep = sleep
        self._ready = False
        self._cache: dict[tuple[str, str], _CacheEntry] = {}
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._tick_lock = asyncio.Lock()

    # ---------------- 就绪与缓存 ----------------

    @property
    def ready(self) -> bool:
        return self._ready

    def shutdown(self) -> None:
        """terminate 时调用：置就绪标志 False（防热重载后旧任务残留，DESIGN §4.3）。"""
        self._ready = False

    async def load_cache(self) -> None:
        """全表加载缓存（initialize 时调用；DESIGN §6.3）。"""
        rows = await self._store.list_tos()
        self._cache = {
            (r.group_id, r.self_id): _CacheEntry(r.status, r.last_prompt_at)
            for r in rows
        }
        self._ready = True

    def get_cached(self, group_id: str, self_id: str) -> str | None:
        entry = self._cache.get((str(group_id), str(self_id)))
        return entry.status if entry else None

    async def list_status(
        self, self_id: str | None = None, status: str | None = None
    ) -> list[TosRow]:
        return await self._store.list_tos(self_id=self_id, status=status)

    def intercept(
        self,
        group_id: str,
        self_id: str,
        text: str,
        *,
        is_bot_admin: bool,
        is_approver_cmd: bool,
        is_at_or_wake: bool,
        now: int,
        wake_prefixes: Sequence[str],
    ) -> InterceptDecision:
        """decide_intercept 的薄包装：读缓存与配置拼参数（main 不碰判定逻辑）。"""
        entry = self._cache.get((str(group_id), str(self_id)))
        return decide_intercept(
            entry.status if entry else None,
            self._ready,
            self._cfg.tos.enabled,
            text,
            is_bot_admin,
            is_approver_cmd,
            is_at_or_wake,
            now,
            entry.last_prompt_at if entry else None,
            self._cfg.tos.prompt_cooldown_minutes,
            agree_commands=self._agree_commands(),
            reject_commands=self._reject_commands(),
            allow_reject=self._cfg.tos.allow_reject_command,
            wake_prefixes=wake_prefixes,
        )

    # ---------------- 统一写路径（DESIGN §6.3 缓存纪律） ----------------

    def _lock_for(self, group_id: str, self_id: str) -> asyncio.Lock:
        return self._locks.setdefault((group_id, self_id), asyncio.Lock())

    async def _write_status(
        self,
        group_id: str,
        self_id: str,
        new_status: str,
        *,
        reset: bool = False,
        expect: str | None = None,
        platform_id: str = "",
        group_name: str = "",
        deadline: Any = _UNSET,
        status_source: Any = _UNSET,
        now: int | None = None,
        **cas_fields: Any,
    ) -> bool:
        """唯一写路径：同函数内落库并同步内存缓存。

        reset=True → store.upsert_tos_reset 整行重置（入群/重置场景）；否则 CAS
        （expect 必填，失败返回 False 不动缓存）。deadline / status_source 用 _UNSET
        哨兵区分“未传”与“显式传 None”：显式传入者在 CAS 路径并入 cas_fields 一并落库
        （Store CAS 字段白名单含二者），未传则保持原值不动——否则 WebUI 覆盖 /
        enforce 转换 / left 自愈写入的 status_source、deadline 会被静默丢弃。
        """
        if reset:
            await self._store.upsert_tos_reset(
                group_id, self_id, platform_id, group_name, new_status,
                None if deadline is _UNSET else deadline,
                status_source="event" if status_source is _UNSET else status_source,
                now=now,
            )
            self._cache[(group_id, self_id)] = _CacheEntry(new_status, None)
            return True
        if expect is None:
            raise ValueError("非 reset 写路径必须提供 expect 前置状态（CAS）")
        for name, value in (("deadline", deadline), ("status_source", status_source)):
            if value is not _UNSET:
                cas_fields[name] = value
        ok = await self._store.cas_update_tos_status(
            group_id, self_id, expect, new_status, now=now, **cas_fields
        )
        if ok:
            prev = self._cache.get((group_id, self_id))
            last_prompt = cas_fields.get(
                "last_prompt_at", prev.last_prompt_at if prev else None
            )
            self._cache[(group_id, self_id)] = _CacheEntry(new_status, last_prompt)
        return ok

    # ---------------- 平台调用薄壳（全部 try/except，DESIGN §14） ----------------

    async def _send_group(
        self, platform_id: str, self_id: str, group_id: str, text: str
    ) -> bool:
        if not text:
            return True  # 空模板 = 不发（texts 约定）
        client = self._client(platform_id)
        if client is None:
            logger.warning("平台 %s client 不可用，群 %s 消息未发送", platform_id, group_id)
            return False
        try:
            await client.call_action(
                "send_group_msg",
                group_id=int(group_id), message=text, self_id=int(self_id),
            )
            return True
        except Exception:
            logger.exception("发送群消息失败：group=%s self=%s", group_id, self_id)
            return False

    async def _leave_group(self, platform_id: str, self_id: str, group_id: str) -> bool:
        client = self._client(platform_id)
        if client is None:
            logger.warning("平台 %s client 不可用，无法退群 %s", platform_id, group_id)
            return False
        try:
            await client.call_action(
                "set_group_leave", group_id=int(group_id), self_id=int(self_id)
            )
            return True
        except Exception:
            logger.exception("退群失败：group=%s self=%s", group_id, self_id)
            return False

    async def _fetch_role(
        self, platform_id: str, self_id: str, group_id: str, user_id: str
    ) -> str | None:
        """查群内角色（no_cache=True）；任何失败返回 None（调用方 fail-closed）。"""
        client = self._client(platform_id)
        if client is None:
            return None
        try:
            info = await client.call_action(
                "get_group_member_info",
                group_id=int(group_id), user_id=int(user_id),
                no_cache=True, self_id=int(self_id),
            )
        except Exception:
            logger.exception(
                "get_group_member_info 失败：group=%s user=%s", group_id, user_id
            )
            return None
        role = info.get("role") if isinstance(info, dict) else None
        return role if isinstance(role, str) else None

    # ---------------- 渲染与派生 ----------------

    def _render(self, key: str, **params: Any) -> str:
        return texts.render(self._cfg, key, **params)

    def _deadline_from(self, now: int) -> int | None:
        hours = self._cfg.tos.timeout_hours
        return None if hours <= 0 else now + hours * 3600

    def _tos_version(self) -> str:
        """当前生效条款文本（配置覆盖或内置默认）的哈希，同意时入库审计。"""
        template = self._cfg.texts.get("tos_prompt").strip() or texts.DEFAULT_TEXTS["tos_prompt"]
        return hashlib.sha256(template.encode("utf-8")).hexdigest()[:16]

    def _agree_commands(self) -> tuple[str, ...]:
        return parse_command_aliases(self._cfg.tos.agree_command, "同意条款")

    def _reject_commands(self) -> tuple[str, ...]:
        return parse_command_aliases(self._cfg.tos.reject_command, "拒绝条款")

    async def _send_prompt(
        self, platform_id: str, self_id: str, group_id: str, group_name: str
    ) -> None:
        prompt = self._render(
            "tos_prompt",
            group_name=group_name or group_id,
            agree_command=self._agree_commands()[0],
            reject_command=self._reject_commands()[0],
            timeout_hours=self._cfg.tos.timeout_hours,
        )
        await self._send_group(platform_id, self_id, group_id, prompt)

    async def _audit(
        self,
        action: str,
        target: str,
        detail: dict[str, Any],
        now: int,
        *,
        operator: str = "auto",
        source: str = "auto",
    ) -> None:
        await self._store.add_audit(
            action, target, json.dumps(detail, ensure_ascii=False),
            operator, source, now=now,
        )

    # ---------------- 入群流程（DESIGN §6.2） ----------------

    async def handle_join(
        self,
        group_id: str,
        self_id: str,
        platform_id: str,
        group_name: str,
        inviter_id: str,
        *,
        now: int | None = None,
    ) -> None:
        """入群（风控通过后）启动 ToS 流程。

        Plan 4 接入 §9.2 风控后：风控命中即退群，不再调用本函数。
        豁免捷径（v2 收窄）：仅 Bot 全局管理员邀请 + admin_invite_auto_agree。
        审批群（approval.manage_group）强制 exempt。
        tos.enabled=false：仍整行记账 pending（重开时 tick 重算 deadline），但不发群提示。
        """
        ts = int(time.time()) if now is None else now
        gid, sid = str(group_id), str(self_id)
        name = texts.truncate_untrusted(str(group_name or ""), texts.GROUP_NAME_LIMIT)
        inviter = str(inviter_id or "")
        async with self._lock_for(gid, sid):
            await self._apply_join(gid, sid, platform_id, name, inviter, ts)
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                self._render(
                    "notice_group_increase",
                    group_name=name or gid, group_id=gid, operator_id=inviter or "未知",
                ),
                category="group_increase",
            )

    async def _apply_join(
        self, gid: str, sid: str, platform_id: str, name: str, inviter: str, ts: int
    ) -> None:
        manage_group = str(self._cfg.approval.manage_group).strip()
        if manage_group and gid == manage_group:
            await self._write_status(
                gid, sid, STATUS_EXEMPT, reset=True, platform_id=platform_id,
                group_name=name, deadline=None, status_source="event", now=ts,
            )
            await self._audit(
                "tos_exempt", f"group:{gid}",
                {"self_id": sid, "reason": "manage_group"}, ts,
            )
            return
        if (
            self._cfg.tos.admin_invite_auto_agree
            and inviter
            and inviter in {str(a) for a in self._admins()}
        ):
            await self._write_status(
                gid, sid, STATUS_AGREED, reset=True, platform_id=platform_id,
                group_name=name, deadline=None, status_source="event", now=ts,
            )
            await self._write_status(
                gid, sid, STATUS_AGREED, expect=STATUS_AGREED,
                agreed_by=inviter, tos_version=self._tos_version(), now=ts,
            )
            await self._audit(
                "tos_admin_invite_agree", f"group:{gid}",
                {"self_id": sid, "inviter": inviter}, ts,
            )
            return
        await self._write_status(
            gid, sid, STATUS_PENDING, reset=True, platform_id=platform_id,
            group_name=name, deadline=self._deadline_from(ts),
            status_source="event", now=ts,
        )
        await self._audit(
            "tos_pending", f"group:{gid}", {"self_id": sid, "inviter": inviter}, ts
        )
        if self._cfg.tos.enabled:
            await self._send_prompt(platform_id, sid, gid, name)

    # ---------------- 权限校验与冷却提示 ----------------

    async def _check_operator(self, row: TosRow, operator: str) -> tuple[bool, str]:
        """条款操作权限（DESIGN §6.2）：Bot 全局管理员直接放行；
        否则查群内角色（no_cache），查询失败 fail-closed。
        返回 (放行?, 角色快照/拒绝原因)。"""
        if operator in {str(a) for a in self._admins()}:
            return True, "bot_admin"
        role = await self._fetch_role(row.platform_id, row.self_id, row.group_id, operator)
        if role is None:
            return False, "身份校验失败，请稍后再试"
        if role in ("owner", "admin"):
            return True, role
        return False, "仅群主或群管理员可以操作服务条款"

    async def _deny_with_cooldown(self, row: TosRow, now: int, hint: str) -> None:
        """无权限/校验失败的群内提示，共用 last_prompt_at 冷却防刷（DESIGN §6.2）。"""
        cooldown = self._cfg.tos.prompt_cooldown_minutes * 60
        if row.last_prompt_at is not None and now - row.last_prompt_at < cooldown:
            return
        if await self._send_group(row.platform_id, row.self_id, row.group_id, hint):
            await self._write_status(
                row.group_id, row.self_id, STATUS_PENDING, expect=STATUS_PENDING,
                last_prompt_at=now, now=now,
            )

    # ---------------- 同意 / 拒绝（DESIGN §6.2） ----------------

    async def agree(
        self,
        group_id: str,
        self_id: str,
        operator_user_id: str,
        via: str,
        *,
        now: int | None = None,
    ) -> str:
        """同意条款。via ∈ {"command", "llm"}。群内公告由本函数直接发送。"""
        ts = int(time.time()) if now is None else now
        gid, sid, operator = str(group_id), str(self_id), str(operator_user_id)
        async with self._lock_for(gid, sid):
            row = await self._store.get_tos(gid, sid)
            if row is None:
                return "本群没有条款记录"
            if row.status == STATUS_AGREED:
                return "本群条款已同意，无需重复操作"
            if row.status != STATUS_PENDING:
                return f"当前条款状态为 {row.status}，无法执行同意"
            allowed, note = await self._check_operator(row, operator)
            await self._audit(
                "tos_agree_attempt", f"group:{gid}",
                {"self_id": sid, "operator": operator, "role": note, "allowed": allowed},
                ts, operator=operator, source=via,
            )
            if not allowed:
                await self._deny_with_cooldown(row, ts, note)
                return note
            ok = await self._write_status(
                gid, sid, STATUS_AGREED, expect=STATUS_PENDING,
                agreed_by=operator, tos_version=self._tos_version(), now=ts,
            )
            if not ok:
                return "条款状态已变化（可能已被并发处理），本次同意未生效"
            group_name = row.group_name or gid
            platform_id = row.platform_id
        await self._send_group(
            platform_id, sid, gid,
            self._render("tos_agreed", group_name=group_name, operator=operator),
        )
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                f"群 {group_name}（{gid}）服务条款已由 {operator} 同意（via {via}）",
                category="tos",
            )
        return "已同意条款，机器人功能已启用"

    async def reject(
        self,
        group_id: str,
        self_id: str,
        operator_user_id: str,
        via: str,
        *,
        now: int | None = None,
    ) -> str:
        """拒绝条款：发告别文案 → 退群成功后置 left（DESIGN §6.1/§6.2）。"""
        ts = int(time.time()) if now is None else now
        gid, sid, operator = str(group_id), str(self_id), str(operator_user_id)
        if via == "command" and not self._cfg.tos.allow_reject_command:
            return "拒绝条款指令未启用"
        async with self._lock_for(gid, sid):
            row = await self._store.get_tos(gid, sid)
            if row is None or row.status != STATUS_PENDING:
                return "本群没有待处理的条款记录"
            allowed, note = await self._check_operator(row, operator)
            await self._audit(
                "tos_reject_attempt", f"group:{gid}",
                {"self_id": sid, "operator": operator, "role": note, "allowed": allowed},
                ts, operator=operator, source=via,
            )
            if not allowed:
                await self._deny_with_cooldown(row, ts, note)
                return note
            await self._send_group(
                row.platform_id, sid, gid,
                self._render(
                    "tos_rejected_farewell",
                    group_name=row.group_name or gid, operator=operator,
                ),
            )
            if not await self._leave_group(row.platform_id, sid, gid):
                return "退群调用失败，条款保持待处理，请稍后重试"
            await self._write_status(gid, sid, STATUS_LEFT, expect=STATUS_PENDING, now=ts)
            group_name = row.group_name or gid
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                f"群 {group_name}（{gid}）服务条款被 {operator} 拒绝，已退群",
                category="tos",
            )
        return "已拒绝条款并退群"

    # ---------------- WebUI 覆盖（DESIGN §6.1） ----------------

    async def set_status_webui(
        self,
        group_id: str,
        self_id: str,
        action: Literal["agree", "exempt", "reset", "leave"],
        operator: str,
        *,
        now: int | None = None,
    ) -> str:
        """WebUI 手动覆盖：pending/agreed/exempt 间任意重置；leave 先退群成功再落 left。"""
        ts = int(time.time()) if now is None else now
        gid, sid = str(group_id), str(self_id)
        op = f"webui:{operator or 'unknown'}"
        async with self._lock_for(gid, sid):
            row = await self._store.get_tos(gid, sid)
            if row is None:
                return "无该群条款记录"
            result = await self._apply_webui_action(row, gid, sid, action, op, ts)
            if result is not None:
                await self._audit(
                    f"tos_webui_{action}", f"group:{gid}", {"self_id": sid}, ts,
                    operator=op, source="webui",
                )
                return result
        return "状态竞争或退群失败，请刷新后重试"

    async def _apply_webui_action(
        self, row: TosRow, gid: str, sid: str, action: str, op: str, ts: int
    ) -> str | None:
        """执行单个 WebUI 动作；返回 None 表示失败（CAS 竞争/退群失败）。"""
        if action == "leave":
            if not await self._leave_group(row.platform_id, sid, gid):
                return None
            if row.status != STATUS_LEFT:
                await self._write_status(gid, sid, STATUS_LEFT, expect=row.status, now=ts)
            return "已退群并置为 left"
        if action == "agree":
            if row.status == STATUS_AGREED:
                return "已是同意状态"
            ok = await self._write_status(
                gid, sid, STATUS_AGREED, expect=row.status,
                agreed_by=op, tos_version=self._tos_version(),
                status_source="webui", now=ts,
            )
            return "已标记为同意" if ok else None
        if action == "exempt":
            if row.status == STATUS_EXEMPT:
                return "已是豁免状态"
            ok = await self._write_status(
                gid, sid, STATUS_EXEMPT, expect=row.status,
                status_source="webui", now=ts,
            )
            return "已标记为豁免" if ok else None
        if action == "reset":
            await self._write_status(
                gid, sid, STATUS_PENDING, reset=True,
                platform_id=row.platform_id, group_name=row.group_name,
                deadline=self._deadline_from(ts), status_source="webui", now=ts,
            )
            if self._cfg.tos.enabled:
                await self._send_prompt(row.platform_id, sid, gid, row.group_name)
            return "已重置为待同意并重发条款"
        return f"未知操作：{action}"

    # ---------------- 拦截器副作用（DESIGN §6.3） ----------------

    async def on_prompt(self, group_id: str, self_id: str, now: int) -> None:
        """PROMPT 分支：发 tos_waiting_hint 并更新 last_prompt_at（发送成功才计冷却）。"""
        gid, sid = str(group_id), str(self_id)
        async with self._lock_for(gid, sid):
            row = await self._store.get_tos(gid, sid)
            if row is None or row.status != STATUS_PENDING:
                return
            hint = self._render(
                "tos_waiting_hint",
                group_name=row.group_name or gid,
                agree_command=self._agree_commands()[0],
            )
            if await self._send_group(row.platform_id, sid, gid, hint):
                await self._write_status(
                    gid, sid, STATUS_PENDING, expect=STATUS_PENDING,
                    last_prompt_at=now, now=now,
                )

    async def on_reset_left(
        self, group_id: str, self_id: str, *, now: int | None = None
    ) -> None:
        """left 自愈（DESIGN §6.3）：left 状态仍收到群消息 = 退群未成功，
        重置为 pending（deadline 重算）；调用方随后触发一次对账。"""
        ts = int(time.time()) if now is None else now
        gid, sid = str(group_id), str(self_id)
        async with self._lock_for(gid, sid):
            row = await self._store.get_tos(gid, sid)
            if row is None or row.status != STATUS_LEFT:
                return
            await self._write_status(
                gid, sid, STATUS_PENDING, expect=STATUS_LEFT,
                deadline=self._deadline_from(ts), reminded=0, now=ts,
            )
        await self._audit("tos_left_self_heal", f"group:{gid}", {"self_id": sid}, ts)

    # ---------------- 后台维护（DESIGN §6.2） ----------------

    async def tick(self, now: int) -> None:
        """每 300s 由 main._scheduler_loop 调度；tick 互斥防重入。

        顺序：enabled 迁移重算 → 逐账号（自举/对账/enforce 转换/提醒/超时）
        → enforce 回滚 → 数据保留清理。单账号异常不影响其他账号。
        """
        if self._tick_lock.locked():
            return
        async with self._tick_lock:
            try:
                await self._tick_enabled_transition(now)
            except Exception:
                logger.exception("ToS enabled 迁移重算异常")
            prompts_left = RECONCILE_PROMPT_LIMIT_PER_TICK
            accounts = await load_accounts_snapshot(self._store)
            for self_id, platform_id in sorted(accounts.items()):
                try:
                    prompts_left = await self._tick_account(
                        self_id, platform_id, now, prompts_left
                    )
                except Exception:
                    logger.exception("账号 %s ToS 维护异常（下轮重试）", self_id)
            try:
                await self._tick_enforce_rollback(now)
            except Exception:
                logger.exception("enforce 回滚异常")
            try:
                purged = await self._store.purge_expired(self._cfg.retention, now=now)
                if any(purged.values()):
                    logger.info("数据保留清理：%s", purged)
            except Exception:
                logger.exception("数据保留清理异常")

    async def _tick_enabled_transition(self, now: int) -> None:
        """tos.enabled false→true：过期 pending 重算 deadline、reminded=0
        （防批量误退群，DESIGN §6.1）。上次状态存 meta，跨重启可识别翻转。"""
        current = "1" if self._cfg.tos.enabled else "0"
        prev = await self._store.get_meta(_META_TOS_ENABLED)
        if prev == "0" and current == "1":
            for row in await self._store.list_tos(status=STATUS_PENDING):
                if row.deadline is not None and row.deadline <= now:
                    await self._write_status(
                        row.group_id, row.self_id, STATUS_PENDING,
                        expect=STATUS_PENDING,
                        deadline=self._deadline_from(now), reminded=0, now=now,
                    )
        if prev != current:
            await self._store.set_meta(_META_TOS_ENABLED, current)

    async def _tick_account(
        self, self_id: str, platform_id: str, now: int, prompts_left: int
    ) -> int:
        """单账号维护。get_group_list 失败 → 整轮跳过该账号
        （防把"拉不到列表"误判成"全部退群"，DESIGN §6.2）。返回剩余补发额度。"""
        client = self._client(platform_id)
        if client is None:
            logger.warning("平台 %s client 不可用，跳过账号 %s", platform_id, self_id)
            return prompts_left
        try:
            groups = await client.call_action("get_group_list", self_id=int(self_id))
        except Exception:
            logger.warning("get_group_list 失败，跳过账号 %s 本轮维护", self_id)
            return prompts_left
        if not isinstance(groups, list):
            logger.warning("get_group_list 返回非列表，跳过账号 %s", self_id)
            return prompts_left
        listed = {
            str(g["group_id"]): texts.truncate_untrusted(
                str(g.get("group_name", "")), texts.GROUP_NAME_LIMIT
            )
            for g in groups
            if isinstance(g, dict) and "group_id" in g
        }
        if await self._store.get_meta(_META_BOOTSTRAPPED_PREFIX + self_id) is None:
            await self._bootstrap_account(self_id, platform_id, listed, now)
            return prompts_left  # 自举轮不做补发/提醒，下一轮接手
        prompts_left = await self._reconcile_account(
            self_id, platform_id, listed, now, prompts_left
        )
        if self._cfg.tos.enabled:
            prompts_left = await self._enforce_convert(
                self_id, platform_id, listed, now, prompts_left
            )
            await self._remind_and_timeout(self_id, now)
        return prompts_left

    async def _bootstrap_account(
        self, self_id: str, platform_id: str, listed: dict[str, str], now: int
    ) -> None:
        """账号首次自举：所有群标 exempt（status_source=bootstrap），只补不覆盖；
        meta 标记仅在 get_group_list 成功并处理完后写（DESIGN §6.2）。"""
        for gid, gname in listed.items():
            if await self._store.get_tos(gid, self_id) is None:
                await self._write_status(
                    gid, self_id, STATUS_EXEMPT, reset=True, platform_id=platform_id,
                    group_name=gname, deadline=None, status_source="bootstrap", now=now,
                )
        await self._store.set_meta(_META_BOOTSTRAPPED_PREFIX + self_id, str(now))
        await self._audit(
            "tos_bootstrap", f"self:{self_id}", {"groups": len(listed)}, now
        )

    async def _reconcile_account(
        self,
        self_id: str,
        platform_id: str,
        listed: dict[str, str],
        now: int,
        prompts_left: int,
    ) -> int:
        """双向对账（DESIGN §6.2）：列表有库无 → pending 补发（限速）；
        库有列表无 → left；审批群强制 exempt。"""
        rows = {r.group_id: r for r in await self._store.list_tos(self_id=self_id)}
        manage_group = str(self._cfg.approval.manage_group).strip()
        for gid, gname in listed.items():
            if gid in rows:
                continue
            if manage_group and gid == manage_group:
                await self._write_status(
                    gid, self_id, STATUS_EXEMPT, reset=True, platform_id=platform_id,
                    group_name=gname, deadline=None, status_source="event", now=now,
                )
                continue
            if prompts_left <= 0:
                continue  # 超出本轮上限，留到下轮（防群发风控）
            await self._write_status(
                gid, self_id, STATUS_PENDING, reset=True, platform_id=platform_id,
                group_name=gname, deadline=self._deadline_from(now),
                status_source="event", now=now,
            )
            await self._audit(
                "tos_reconcile_pending", f"group:{gid}", {"self_id": self_id}, now
            )
            if self._cfg.tos.enabled:
                await self._send_prompt(platform_id, self_id, gid, gname)
            prompts_left -= 1
            await self._sleep(RECONCILE_PROMPT_INTERVAL_SECONDS)
        for gid, row in rows.items():
            if gid in listed or row.status == STATUS_LEFT:
                continue
            await self._write_status(
                gid, self_id, STATUS_LEFT, expect=row.status, now=now
            )
            await self._audit(
                "tos_reconcile_left", f"group:{gid}", {"self_id": self_id}, now
            )
        if (
            manage_group
            and manage_group in rows
            and rows[manage_group].status == STATUS_PENDING
        ):
            await self._write_status(
                manage_group, self_id, STATUS_EXEMPT, expect=STATUS_PENDING,
                status_source="bootstrap", now=now,
            )
        return prompts_left

    async def _enforce_convert(
        self,
        self_id: str,
        platform_id: str,
        listed: dict[str, str],
        now: int,
        prompts_left: int,
    ) -> int:
        """enforce_existing 开启：bootstrap 来源的 exempt 批量转 pending
        （status_source=enforce、deadline 重新起算；审批群除外；共享限速）。"""
        if not self._cfg.tos.enforce_existing:
            return prompts_left
        manage_group = str(self._cfg.approval.manage_group).strip()
        for row in await self._store.list_tos(self_id=self_id, status=STATUS_EXEMPT):
            if row.status_source != "bootstrap" or row.group_id == manage_group:
                continue
            if row.group_id not in listed:
                continue  # 已不在群，交由对账置 left
            if prompts_left <= 0:
                break
            ok = await self._write_status(
                row.group_id, self_id, STATUS_PENDING, expect=STATUS_EXEMPT,
                status_source="enforce", deadline=self._deadline_from(now),
                reminded=0, now=now,
            )
            if not ok:
                continue
            await self._audit(
                "tos_enforce_pending", f"group:{row.group_id}",
                {"self_id": self_id}, now,
            )
            await self._send_prompt(platform_id, self_id, row.group_id, row.group_name)
            prompts_left -= 1
            await self._sleep(RECONCILE_PROMPT_INTERVAL_SECONDS)
        return prompts_left

    async def _tick_enforce_rollback(self, now: int) -> None:
        """enforce_existing 关闭 → status_source=enforce 且仍 pending 的行回滚 exempt
        （status_source 置回 bootstrap，再次开启可重新转换；DESIGN §6.2 防丢群）。
        安全回滚不受 tos.enabled 影响，恒执行。"""
        if self._cfg.tos.enforce_existing:
            return
        for row in await self._store.list_tos(status=STATUS_PENDING):
            if row.status_source != "enforce":
                continue
            if await self._write_status(
                row.group_id, row.self_id, STATUS_EXEMPT, expect=STATUS_PENDING,
                status_source="bootstrap", now=now,
            ):
                await self._audit(
                    "tos_enforce_rollback", f"group:{row.group_id}",
                    {"self_id": row.self_id}, now,
                )

    async def _remind_and_timeout(self, self_id: str, now: int) -> None:
        """提醒与超时退群（仅 tos.enabled 时由 _tick_account 调用；DESIGN §6.2）。"""
        remind_hours = self._cfg.tos.remind_before_hours
        for row in await self._store.list_tos(self_id=self_id, status=STATUS_PENDING):
            if row.deadline is None:
                continue  # timeout_hours<=0 → 永不超时
            if now >= row.deadline:
                if self._cfg.tos.auto_leave_on_timeout:
                    await self._timeout_leave(row, now)
                continue
            if (
                remind_hours > 0
                and not row.reminded
                and row.deadline - now <= remind_hours * 3600
            ):
                await self._send_reminder(row, now)

    async def _send_reminder(self, row: TosRow, now: int) -> None:
        remaining = max((row.deadline - now) // 3600, 1) if row.deadline else 0
        text = self._render(
            "tos_reminder",
            group_name=row.group_name or row.group_id,
            agree_command=self._agree_commands()[0],
            remaining_hours=remaining,
        )
        if await self._send_group(row.platform_id, row.self_id, row.group_id, text):
            await self._write_status(
                row.group_id, row.self_id, STATUS_PENDING, expect=STATUS_PENDING,
                reminded=1, now=now,
            )

    async def _timeout_leave(self, row: TosRow, now: int) -> None:
        """超时退群：锁内复查仍 pending → 发最后提醒 → 退群成功 → CAS 置 left
        （同意先落库则本次作废，DESIGN §4.3/§6.2）。"""
        group_name = ""
        async with self._lock_for(row.group_id, row.self_id):
            fresh = await self._store.get_tos(row.group_id, row.self_id)
            if fresh is None or fresh.status != STATUS_PENDING:
                return  # 同意先落库 → 退群作废
            await self._send_group(
                fresh.platform_id, row.self_id, row.group_id,
                self._render(
                    "tos_timeout_leave",
                    group_name=fresh.group_name or row.group_id,
                    timeout_hours=self._cfg.tos.timeout_hours,
                ),
            )
            if not await self._leave_group(fresh.platform_id, row.self_id, row.group_id):
                logger.warning(
                    "超时退群失败：group=%s，保持 pending 下轮重试", row.group_id
                )
                return
            if not await self._write_status(
                row.group_id, row.self_id, STATUS_LEFT, expect=STATUS_PENDING, now=now
            ):
                return
            await self._audit(
                "tos_timeout_leave", f"group:{row.group_id}",
                {"self_id": row.self_id}, now,
            )
            group_name = fresh.group_name or row.group_id
        if self._cfg.notice.on_group_increase:
            await self._notifier.send_admin(
                f"群 {group_name}（{row.group_id}）条款超时未同意，已自动退群",
                category="tos",
            )
