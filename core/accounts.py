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
