"""OneBot 协议端探测调用的共用小工具（DESIGN §4.2 / §14）。

协议端（go-cqhttp / NapCat / Lagrange）的 `get_group_info` / `get_stranger_info`
默认读本地缓存，而缓存里只有"已经认识"的对象：

- **群邀请**：Bot 还没进群，群不在缓存里 → `group_name` 返回空；
- **刚被拉进新群**：入群 notice 到达时缓存往往还没刷新 → 同样返回空；
- **陌生人好友申请**：申请人不是好友，`nickname`/`level` 也可能是空的。

三处"通知里没有群名/昵称"都是同一个根因。故统一做两级探测：先走便宜的缓存查询，
**查不到再带 `no_cache=True` 强刷**（OneBot v11 标准参数，三家协议端都支持），
两次都拿不到就返回最后一次的字典（或 `{}`）。缓存优先是刻意的——已经在的群、
已经是好友的人不该为了一条通知多付一次服务器往返，见 `_probe` 注释。

不 import astrbot：client 由调用方注入（鸭子类型，只要求有 `call_action`）。
探测类调用失败一律 fail-open 返回 `{}`，绝不向上抛（DESIGN §9.2 / §14）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

QQ_LEVEL_KEYS: tuple[str, ...] = ("level", "qq_level", "qqLevel")
"""QQ 等级字段名：OneBot v11 未标准化该字段，各协议端命名不一，逐个尝试。"""


async def _probe(
    client: Any, action: str, expect_key: str, self_id: str, **ids: Any
) -> dict[str, Any]:
    """先走缓存、缓存落空再 no_cache 强刷的探测调用；全失败返回 {}。

    expect_key 是"这次探测到底想要什么"——拿到非空值才算成功并立即返回，
    否则继续下一种调用方式，最后回落到首个拿到的字典（可能只有 user_id 之类）。

    顺序刻意是"缓存优先"而非"强刷优先"：Bot 已经在的群、已经是好友的人，
    协议端缓存本来就是对的，一上来就强刷等于给每条 notice 都加一次服务器往返
    ——而 notice 恰恰是滥用检测（反复设/撤管理员刷屏）的热路径。缓存查得到就
    直接用，查不到（未加入的群 / 刚入的新群 / 陌生人）才升级为强刷，两种场景
    都拿到正确结果，且常见路径只有一次调用。
    """
    if client is None:
        return {}
    try:
        call_params = {"self_id": int(self_id), **{k: int(v) for k, v in ids.items()}}
    except (TypeError, ValueError):
        logger.warning("%s 参数非法，跳过探测：self_id=%r ids=%r", action, self_id, ids)
        return {}
    fallback: dict[str, Any] = {}
    for extra in ({}, {"no_cache": True}):
        try:
            info = await client.call_action(action, **call_params, **extra)
        except Exception as exc:  # noqa: BLE001 - 探测失败换下一种调用方式（§14）
            logger.warning(
                "%s 失败（%s）：%s", action, "no_cache" if extra else "cached", exc
            )
            continue
        if not isinstance(info, dict):
            continue
        if info.get(expect_key):
            return info
        fallback = fallback or info
    return fallback


async def fetch_group_info(client: Any, self_id: str, group_id: str) -> dict[str, Any]:
    """群信息探测；未加入的群靠 no_cache 才查得到群名。失败返回 {}。"""
    return await _probe(client, "get_group_info", "group_name", self_id, group_id=group_id)


async def fetch_stranger_info(client: Any, self_id: str, user_id: str) -> dict[str, Any]:
    """陌生人信息探测（昵称 + QQ 等级）。失败返回 {}。"""
    return await _probe(client, "get_stranger_info", "nickname", self_id, user_id=user_id)


def extract_qq_level(info: Mapping[str, Any]) -> int | None:
    """从陌生人信息里取 QQ 等级；字段缺失/非法/非正数一律按"未知"返回 None。

    QQ 等级最低为 1，协议端不上报时普遍填 0——把 0 当作"1 级以下"会让等级门槛
    误伤全部申请人，故 <=0 一律视为未知，交由调用方按未知路径处理。
    """
    for key in QQ_LEVEL_KEYS:
        raw = info.get(key)
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            level = int(raw)
        except (TypeError, ValueError):
            continue
        if level > 0:
            return level
    return None
