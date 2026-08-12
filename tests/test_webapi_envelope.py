"""core/webapi.py 响应信封契约测试（HIGH-2）。

core/webapi.py 顶层 `from astrbot.api.web import ...`，而测试环境缺 fastapi，
真实模块导入不了——本文件在导入 webapi 前向 sys.modules 注入一套轻量 stub
（json_response 原样返回 body dict），从而能真正调用 handler 并断言 body 形状。

关键契约（对照 dashboard/src/views/PluginPagePage.vue）：Dashboard Bridge 向
前端交付 `body.data ?? body`——body 顶层含非空 data 键时只交付内层 data。故本文
件对每个响应做同款 unwrap，断言前端可见字段（resp.data/resp.page/resp.total/
resp.stale）在信封改造后全部对得上，同时 /summary 不被双重包裹。
"""

from __future__ import annotations

import sys
import types

import pytest

# ---- 在导入 core.webapi 之前注入 astrbot.api.web 桩 ----


class _Resp:
    """模拟 JSONResponse：body 即 handler 交给框架的 dict。"""

    def __init__(self, body, status_code: int = 200) -> None:
        self.body = body
        self.status_code = status_code


def _json_response(data=None, *, status_code: int = 200, headers=None) -> _Resp:
    return _Resp({} if data is None else data, status_code)


def _error_response(message, *, status_code: int = 400, data=None, headers=None) -> _Resp:
    return _Resp({"status": "error", "message": message, "data": data}, status_code)


class _Query:
    def __init__(self, data=None) -> None:
        self._d = dict(data or {})

    def get(self, key, default=None, type=None):  # noqa: A002 - 对齐框架签名
        if key not in self._d:
            return default
        value = self._d[key]
        return type(value) if type is not None else value


class _Request:
    def __init__(self) -> None:
        self.query = _Query()
        self.username = "admin"
        self._body = None

    async def json(self, default=None):
        return self._body if self._body is not None else default


_web = types.ModuleType("astrbot.api.web")
_web.json_response = _json_response
_web.error_response = _error_response
_web.request = _Request()
# 只桩叶子模块 astrbot.api.web（真实版依赖未安装的 fastapi），保留真实的
# astrbot / astrbot.api 包——否则会切断 core/confirm.py 的延迟导入
# `astrbot.core.utils.session_waiter`，污染其它测试。
sys.modules["astrbot.api.web"] = _web

from core.webapi import WebApi  # noqa: E402 - 必须在桩注入之后导入


def _unwrap(resp: _Resp):
    """模拟 Dashboard Bridge：body.data ?? body（内层非空则只交付内层）。"""
    body = resp.body
    inner = body.get("data") if isinstance(body, dict) else None
    return inner if inner is not None else body


class _FakeTos:
    async def list_status(self, self_id=None, status=None):
        return []


class _FakeStore:
    async def list_requests(self, **kwargs):
        return []

    async def list_black(self):
        return []

    async def list_audit(self, **kwargs):
        return []


class _FakeRoster:
    async def list_groups(self, self_id):
        return [{"group_id": "1", "group_name": "g", "member_count": 3}]

    async def list_friends(self, self_id):
        return [{"user_id": "2", "nickname": "n", "remark": ""}]


class _FakeCfg:
    class output:  # noqa: N801 - 鸭子类型属性容器
        page_size = 30


class _FakeAccounts:
    async def list_accounts(self):
        return [("111", "aiocqhttp")]


class _FakeMutes:
    def __init__(self, revoke_result: bool = True) -> None:
        self.revoke_calls: list[tuple[str, str, str]] = []
        self._revoke_result = revoke_result

    async def list_active(self):
        return [
            types.SimpleNamespace(
                id=1, user_id="10001", tier="1h", until_ts=999, reason="连续辱骂",
                trigger_summary="辱骂内容摘要", status="active", informed=1,
                created_at=100, created_by="auto", revoked_by=None, revoked_at=None,
            )
        ]

    async def revoke(self, user_id, operator, source):
        self.revoke_calls.append((user_id, operator, source))
        return self._revoke_result


class _FakeSteward:
    def __init__(self) -> None:
        self.tos = _FakeTos()
        self.store = _FakeStore()
        self.roster = _FakeRoster()
        self.accounts = _FakeAccounts()
        self.cfg = _FakeCfg()
        self.mutes = _FakeMutes()


def _api_with(query: dict | None = None, body: dict | list | None = None) -> WebApi:
    _web.request.query = _Query(query or {})
    _web.request._body = body
    return WebApi(_FakeSteward())


# ---------------- 六个列表 GET：Bridge 拆一层后前端字段仍对得上 ----------------


async def test_get_tos_envelope_exposes_data() -> None:
    unwrapped = _unwrap(await _api_with().get_tos())
    assert unwrapped["data"] == []  # 前端 tosResp.data


async def test_get_requests_envelope_exposes_page() -> None:
    unwrapped = _unwrap(await _api_with({"page": "1", "page_size": "20"}).get_requests())
    assert unwrapped["data"] == []  # resp.data
    assert unwrapped["page"] == 1   # resp.page（原先 undefined）


async def test_get_blacklist_envelope_exposes_total() -> None:
    unwrapped = _unwrap(await _api_with({"page": "1", "page_size": "20"}).get_blacklist())
    assert unwrapped["data"] == []
    assert unwrapped["page"] == 1
    assert unwrapped["total"] == 0  # resp.total（分页文案依赖）


async def test_get_logs_envelope_exposes_page() -> None:
    unwrapped = _unwrap(await _api_with({"page": "1", "page_size": "20"}).get_logs())
    assert unwrapped["data"] == []
    assert unwrapped["page"] == 1


async def test_get_groups_envelope_exposes_stale_and_data() -> None:
    unwrapped = _unwrap(await _api_with({"self_id": "111"}).get_groups())
    assert unwrapped["stale"] is False               # resp.stale（roster 徽标）
    assert unwrapped["data"][0]["group_id"] == "1"   # resp.data


async def test_get_friends_envelope_exposes_stale_and_data() -> None:
    unwrapped = _unwrap(await _api_with({"self_id": "111"}).get_friends())
    assert unwrapped["stale"] is False
    assert unwrapped["data"][0]["user_id"] == "2"


async def test_get_mutes_envelope_exposes_data_and_total() -> None:
    unwrapped = _unwrap(await _api_with().get_mutes())
    assert isinstance(unwrapped["data"], list)
    assert unwrapped["data"][0]["user_id"] == "10001"  # resp.data
    assert isinstance(unwrapped["total"], int)  # resp.total


# ---------------- POST /mutes/revoke：body 不含 data 键，走 Bridge `?? body` 兜底 ----------------


async def test_post_mutes_revoke_valid_returns_removed_true() -> None:
    api = _api_with(body={"user_id": "10001"})
    unwrapped = _unwrap(await api.post_mutes_revoke())
    assert unwrapped["removed"] is True


async def test_post_mutes_revoke_malformed_body_returns_400() -> None:
    api = _api_with(body=["not", "a", "dict"])
    resp = await api.post_mutes_revoke()
    assert resp.status_code == 400


# ---------------- /summary 不被双重包裹（走 Bridge 的 ?? 兜底，保持原样） ----------------


async def test_get_summary_not_double_wrapped() -> None:
    unwrapped = _unwrap(await _api_with().get_summary())
    # summary body 无 data 键 → Bridge 走 `?? body` 兜底 → 前端直接读 summary.accounts
    assert unwrapped["accounts"] == [{"self_id": "111", "platform_id": "aiocqhttp"}]
    assert "tos_counts" in unwrapped


# ---------------- 错误信封不受影响（self_id 缺失） ----------------


async def test_get_roster_error_envelope_unchanged() -> None:
    resp = await _api_with({}).get_groups()  # self_id 缺失
    assert resp.body["status"] == "error"  # Bridge 据此抛错，前端 showError
