"""WebUI 后端路由 handler（DESIGN §12.2）。

本模块显式允许 import astrbot（astrbot.api.web 的 request/json_response/
error_response 只能在 Web handler 函数体内使用）——这是继 main.py 与
core/confirm.py（函数体内导入）之后，本插件第三处、也是唯一一处在模块顶层
import astrbot 的 core/ 文件。方法体保持薄壳：参数解析/校验交给
core/webapi_helpers.py 的纯函数，数据与副作用交给 main.py 已装配完成的域
服务（store/tos/approval/roster/blacklist/accounts），不在此实现业务逻辑。
"""

from __future__ import annotations

import asyncio
from typing import Any

from astrbot.api.web import error_response, json_response, request

from . import webapi_helpers as h
from .roster import RosterError

GROUPS_FETCH_TIMEOUT_SECONDS = 10.0


class WebApi:
    """`context.register_web_api` 路由 handler 集合；持有 Steward 实例引用。"""

    def __init__(self, steward: Any) -> None:
        self._s = steward
        self._groups_cache = h.ShortCache()
        self._friends_cache = h.ShortCache()

    def _page_size(self) -> int:
        return int(self._s.cfg.output.page_size)

    @staticmethod
    def _ok(payload: Any):
        """列表类响应统一信封（HIGH-2）。

        Dashboard Bridge（dashboard/src/views/PluginPagePage.vue）向前端交付的是
        `body.data ?? body`：当 HTTP body 顶层含非空 data 键时，只把内层 data 交
        给前端。列表 handler 的 payload 本身就带 data/page/total/stale 等键，直接
        落 body 会被 Bridge 拆成内层 data 数组，前端 resp.data/resp.page/resp.total
        /resp.stale 全变 undefined（五个标签页全空、分页 undefined、roster 失效）。
        这里把整个 payload 再包一层 {"status":"ok","data": payload}——Bridge 拆一层
        后正好还原出原 payload，前端各字段全部对得上，前端零改动。/summary 与 6 个
        POST 的 body 不含 data 键、走 Bridge 的 `?? body` 兜底，保持原样不改。
        """
        return json_response({"status": "ok", "data": payload})

    # ---------------- GET ----------------

    async def get_summary(self):
        """GET /summary：账号清单 + 条款状态计数 + 待审/黑名单计数。"""
        self_id = request.query.get("self_id") or None
        accounts = await self._s.accounts.list_accounts()
        tos_rows = await self._s.tos.list_status(self_id)
        pending_rows = await self._s.store.list_requests(status="pending", page=1, page_size=1000)
        if self_id:
            pending_rows = [r for r in pending_rows if r.self_id == self_id]
        black_rows = await self._s.store.list_black()
        summary = h.build_summary(accounts, tos_rows, len(pending_rows), len(black_rows))
        return json_response(summary)

    async def get_tos(self):
        """GET /tos：条款状态列表，支持 self_id / status 过滤。"""
        self_id = request.query.get("self_id") or None
        status = request.query.get("status") or None
        rows = await self._s.tos.list_status(self_id, status)
        return self._ok({"data": [h.tos_row_to_dict(r) for r in rows]})

    async def get_requests(self):
        """GET /requests：审批队列，支持 status/kind/self_id 过滤 + 分页。"""
        status = request.query.get("status") or None
        kind = request.query.get("kind") or None
        page = h.clamp_page(request.query.get("page", 1, type=int))
        page_size = h.clamp_page_size(request.query.get("page_size", 0, type=int), self._page_size())
        self_id = request.query.get("self_id") or None
        if self_id:
            rows = await self._s.store.list_requests(status=status, kind=kind, page=1, page_size=1000)
            filtered = [r for r in rows if r.self_id == self_id]
            page_rows, total = h.paginate(filtered, page, page_size)
        else:
            page_rows = await self._s.store.list_requests(status=status, kind=kind, page=page, page_size=page_size)
            total = None
        payload: dict[str, Any] = {
            "data": [h.request_row_to_dict(r) for r in page_rows],
            "page": page,
            "page_size": page_size,
        }
        if total is not None:
            payload["total"] = total
        return self._ok(payload)

    async def get_blacklist(self):
        """GET /blacklist：黑名单列表（全局语义，不支持 self_id 过滤），分页。"""
        page = h.clamp_page(request.query.get("page", 1, type=int))
        page_size = h.clamp_page_size(request.query.get("page_size", 0, type=int), self._page_size())
        rows = await self._s.store.list_black()
        page_rows, total = h.paginate(rows, page, page_size)
        return self._ok(
            {
                "data": [h.black_row_to_dict(r) for r in page_rows],
                "page": page,
                "page_size": page_size,
                "total": total,
            }
        )

    async def get_logs(self):
        """GET /logs：审计日志，支持 action/source 过滤 + 分页。

        audit_log 表无 self_id 列（Plan 1 定稿 schema），self_id 查询参数
        接受但忽略，不报错（已知限制，见本 Task 的 Interfaces 说明）。
        """
        action = request.query.get("action") or None
        source = request.query.get("source") or None
        page = h.clamp_page(request.query.get("page", 1, type=int))
        page_size = h.clamp_page_size(request.query.get("page_size", 0, type=int), self._page_size())
        rows = await self._s.store.list_audit(page=page, page_size=page_size, action=action, source=source)
        return self._ok(
            {"data": [h.audit_row_to_dict(r) for r in rows], "page": page, "page_size": page_size}
        )

    async def get_groups(self):
        """GET /groups：实时群列表，必带 self_id，30s 短缓存 + 超时保护。"""
        return await self._get_roster("group")

    async def get_friends(self):
        """GET /friends：实时好友列表，必带 self_id，30s 短缓存 + 超时保护。"""
        return await self._get_roster("friend")

    async def _get_roster(self, kind: str):
        self_id = (request.query.get("self_id") or "").strip()
        if not self_id.isdigit():
            return error_response("self_id 必填且必须为数字。")
        cache = self._groups_cache if kind == "group" else self._friends_cache
        fetch = self._s.roster.list_groups if kind == "group" else self._s.roster.list_friends
        try:
            data = await asyncio.wait_for(fetch(self_id), timeout=GROUPS_FETCH_TIMEOUT_SECONDS)
        except (RosterError, asyncio.TimeoutError):
            cached = cache.get(self_id)
            if cached is None:
                return error_response("账号不在线或协议端未连接，且无历史缓存。", status_code=502)
            data, _stale = cached
            return self._ok({"data": data, "stale": True})
        cache.set(self_id, data)
        return self._ok({"data": data, "stale": False})

    async def get_mutes(self):
        """GET /mutes：生效中的自主屏蔽（全局语义，不支持 self_id 过滤）。"""
        rows = await self._s.mutes.list_active()
        return self._ok({"data": [h.mute_row_to_dict(r) for r in rows], "total": len(rows)})

    # ---------------- POST ----------------

    async def post_tos_set(self):
        """POST /tos/set：{group_id, self_id, action}。"""
        body = await request.json(default={})
        parsed = h.parse_tos_set_payload(body)
        if not parsed.ok:
            return error_response(parsed.error)
        group_id, self_id, action = parsed.value
        message = await self._s.tos.set_status_webui(group_id, self_id, action, request.username or "")
        return json_response({"message": message})

    async def post_requests_decide(self):
        """POST /requests/decide：{id, action, reason}。"""
        body = await request.json(default={})
        parsed = h.parse_decide_payload(body)
        if not parsed.ok:
            return error_response(parsed.error)
        request_id, action, reason = parsed.value
        operator = h.webui_operator(request.username)
        message = await self._s.approval.decide(request_id, action, operator, "webui", reason)
        return json_response({"message": message})

    async def post_blacklist_add(self):
        """POST /blacklist/add：{target_type, target_id, reason}。"""
        body = await request.json(default={})
        parsed = h.parse_blacklist_add_payload(body)
        if not parsed.ok:
            return error_response(parsed.error)
        target_type, target_id, reason = parsed.value
        operator = h.webui_operator(request.username)
        if target_type == "group":
            message = await self._s.blacklist.block_group(target_id, reason, operator, "webui")
        else:
            message = await self._s.blacklist.block_user(target_id, reason, operator, "webui")
        return json_response({"message": message})

    async def post_blacklist_remove(self):
        """POST /blacklist/remove：{target_type, target_id}。"""
        body = await request.json(default={})
        parsed = h.parse_blacklist_remove_payload(body)
        if not parsed.ok:
            return error_response(parsed.error)
        target_type, target_id = parsed.value
        operator = h.webui_operator(request.username)
        removed = await self._s.blacklist.unblock(target_type, target_id, operator, "webui")
        return json_response({"removed": removed})

    async def post_groups_leave(self):
        """POST /groups/leave：{self_id, group_ids}——批量退群，落 audit（入口层职责）。"""
        body = await request.json(default={})
        parsed = h.parse_batch_payload(body, "group_ids")
        if not parsed.ok:
            return error_response(parsed.error)
        self_id, group_ids = parsed.value
        result = await self._s.roster.leave_groups(self_id, group_ids)
        operator = h.webui_operator(request.username)
        await self._s.store.add_audit(
            "leave_group", ",".join(group_ids), result.summary_text(), operator, "webui"
        )
        return json_response({"ok": result.ok, "failed": result.failed, "summary": result.summary_text()})

    async def post_friends_delete(self):
        """POST /friends/delete：{self_id, user_ids}——批量删好友，落 audit（入口层职责）。"""
        body = await request.json(default={})
        parsed = h.parse_batch_payload(body, "user_ids")
        if not parsed.ok:
            return error_response(parsed.error)
        self_id, user_ids = parsed.value
        result = await self._s.roster.delete_friends(self_id, user_ids)
        operator = h.webui_operator(request.username)
        await self._s.store.add_audit(
            "delete_friend", ",".join(user_ids), result.summary_text(), operator, "webui"
        )
        return json_response({"ok": result.ok, "failed": result.failed, "summary": result.summary_text()})

    async def post_mutes_revoke(self):
        """POST /mutes/revoke：{user_id}——一键撤销（DESIGN §17.5 误判兜底）。"""
        body = await request.json(default={})
        parsed = h.parse_mute_revoke_payload(body)
        if not parsed.ok:
            return error_response(parsed.error)
        operator = h.webui_operator(request.username)
        removed = await self._s.mutes.revoke(parsed.value, operator, "webui")
        return json_response({"removed": removed})
