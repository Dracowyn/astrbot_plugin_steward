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
