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
