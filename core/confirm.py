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
