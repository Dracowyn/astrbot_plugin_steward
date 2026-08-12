"""ToS 纯判定层（DESIGN §6.3）：零副作用，可单测。

从 core/tos.py 拆出（文件体量纪律 <800 行，见 Global Constraints）。
对外导入路径不变——core/tos.py 顶部按名 re-export 本模块全部公开名，
`from core.tos import decide_intercept` 与 `from .core.tos import STATUS_PENDING`
继续有效。本模块不 import astrbot，也不引用包内其他模块（无循环导入风险）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

__all__ = [
    "STATUS_AGREED",
    "STATUS_EXEMPT",
    "STATUS_LEFT",
    "STATUS_PENDING",
    "InterceptDecision",
    "collect_global_config_warnings",
    "decide_intercept",
    "match_tos_command",
    "parse_command_aliases",
    "strip_wake_tokens",
]

# tos_status.status 取值（DESIGN §5/§6.1）
STATUS_PENDING = "pending"
STATUS_AGREED = "agreed"
STATUS_EXEMPT = "exempt"
STATUS_LEFT = "left"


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
