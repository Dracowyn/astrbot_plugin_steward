"""文案模板：内置默认 + 配置覆盖 + 占位符安全渲染（DESIGN §13）。

渲染为单遍 format_map：已替换进来的值不会被二次扫描，昵称/群名中构造
"{operator}" 之类字面量无法做跨字段注入。缺失占位符原样保留并 warning。
所有进入模板的用户可控值须先经 truncate_untrusted 截断净化。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any, Protocol

logger = logging.getLogger(__name__)

NICKNAME_LIMIT = 200
GROUP_NAME_LIMIT = 200
COMMENT_LIMIT = 500

# 27 个模板 key 与 _conf_schema.json texts 组一一对应（有一致性测试守卫）。
# notice_admin_set_reply / notice_admin_unset_reply 内置默认为空：
# §9.3 "群内回应 reply 文案留空不发"，配置非空才启用群内回应。
DEFAULT_TEXTS: dict[str, str] = {
    # ---- ToS ----
    "tos_prompt": (
        "大家好，我是机器人管家。本群（{group_name}）启用消息功能前，"
        "需群主或群管理员发送「{agree_command}」同意服务条款；"
        "发送「{reject_command}」则我将退出本群。"
        "请在 {timeout_hours} 小时内处理，逾期我将自动退群。"
    ),
    "tos_agreed": "服务条款已由 {operator} 同意，机器人功能已在本群启用，感谢支持！",
    "tos_rejected_farewell": "已收到 {operator} 的拒绝，机器人将退出本群，后会有期。",
    "tos_reminder": (
        "提醒：本群服务条款尚未同意，剩余约 {remaining_hours} 小时。"
        "请群主或管理员发送「{agree_command}」，逾期机器人将自动退群。"
    ),
    "tos_timeout_leave": (
        "服务条款在 {timeout_hours} 小时内未获同意，机器人现在退出本群。"
        "如需继续使用，可重新邀请并同意条款。"
    ),
    "tos_waiting_hint": (
        "本群尚未同意服务条款，机器人功能暂不可用。"
        "请群主或管理员发送「{agree_command}」启用。"
    ),
    # ---- 审批 ----
    "approval_notice": (
        "【待审 #{request_id}】{kind_text}\n"
        "昵称：{nickname}（{user_id}）\n"
        "QQ 等级：{level_text}\n"
        "群：{group_name}（{group_id}）\n"
        "验证信息：{comment}\n"
        "回复「审批 同意/拒绝/拉黑 {request_id}」处理，{expire_hours} 小时后失效。"
    ),
    "approval_waiting": "当前共有 {count} 条待审申请，发送「待审」查看详情。",
    "approval_result": "【审批 #{request_id}】已{action_text}，操作人：{operator}。{reason}",
    "approval_auto_result": (
        "【自动处理 #{request_id}】{kind_text}{status_text}\n"
        "昵称：{nickname}（{user_id}）\n"
        "QQ 等级：{level_text}\n"
        "群：{group_name}（{group_id}）\n"
        "验证信息：{comment}\n"
        "原因：{reason}"
    ),
    # ---- 群事件通知 ----
    "notice_admin_set": "机器人在群 {group_name}（{group_id}）被设为管理员。",
    "notice_admin_set_reply": "",
    "notice_admin_unset": "机器人在群 {group_name}（{group_id}）被取消管理员。",
    "notice_admin_unset_reply": "",
    "notice_ban": "机器人在群 {group_name}（{group_id}）被 {operator_id} 禁言（{duration_text}）。",
    "notice_kick": "机器人被 {operator_id} 移出群 {group_name}（{group_id}）。",
    "notice_group_increase": (
        "机器人加入了新群 {group_name}（{group_id}），"
        "邀请/操作人：{operator_id}，服务条款流程已启动。"
    ),
    "notice_abuse": (
        "【风控】群 {group_name}（{group_id}）触发滥用规则「{rule}」（{detail}），"
        "已自动拉黑并退群。误判可用「解除拉黑」恢复。"
    ),
    # ---- 风控退群文案 ----
    "abuse_leave": "检测到针对机器人的滥用行为（{rule}），已将本群拉黑，再见。",
    "risk_leave_blacklist": "本群在黑名单中，机器人将退出。",
    "risk_leave_size": (
        "本群人数（{member_count}）不满足接入条件（允许范围 {min_size}~{max_size}），"
        "机器人将退出。"
    ),
    "risk_leave_capacity": "机器人管理的群数量已达上限（{capacity}），暂无法加入本群，将自动退出。",
    "risk_leave_mutual": "本群包含互斥名单成员，机器人将退出。",
    # ---- 自主决策（DESIGN §17） ----
    "autonomy_mute_inform": (
        "你已被暂时屏蔽（档位 {tier}），我不会再回应你的消息，"
        "预计 {until_text} 自动解除。如有异议请联系机器人管理员。"
    ),
    "autonomy_mute_notice": (
        "【自主屏蔽】用户 {user_id} 已被屏蔽（档位 {tier}，至 {until_text}）。\n"
        "理由：{reason}\n触发摘要：{trigger_summary}\n"
        "如需撤销请发送「解除屏蔽 {user_id}」。"
    ),
    "autonomy_leave_proposal_notice": (
        "【退群提议 #{request_id}】机器人请求退出群 {group_name}（{group_id}）。\n"
        "理由：{reason}\n触发摘要：{trigger_summary}\n"
        "回复「审批 同意/拒绝 {request_id}」处理。"
    ),
    "autonomy_mute_proposal_notice": (
        "【屏蔽提议 #{request_id}】自主屏蔽已触发频率熔断（{limit_text}），"
        "改为提交提议：拟屏蔽用户 {user_id}（档位 {tier}）。\n"
        "理由：{reason}\n触发摘要：{trigger_summary}\n"
        "回复「审批 同意/拒绝 {request_id}」处理。"
    ),
}


class _TextsSection(Protocol):
    def get(self, key: str) -> str: ...


class ConfigLike(Protocol):
    """render 只依赖 cfg.texts.get(key)，测试可传任意满足该形状的对象。"""

    texts: _TextsSection


def truncate_untrusted(s: str, limit: int) -> str:
    """用户可控文本入库/入模板前的净化：过滤控制字符（保留换行）+ 截断。"""
    cleaned = "".join(ch for ch in s if ch == "\n" or unicodedata.category(ch) != "Cc")
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 0)] + "…"


class _SafeFormatDict(dict):
    """format_map 用：缺失占位符原样保留 {key} 并记 warning（DESIGN §13）。"""

    def __missing__(self, key: str) -> str:
        logger.warning("文案模板缺少占位符参数：{%s}", key)
        return "{" + key + "}"


def render(cfg: ConfigLike, key: str, **params: Any) -> str:
    """渲染文案：配置覆盖（空白视为未覆盖）→ 内置默认 → 单遍 format_map。

    未知 key 抛 KeyError（属编码错误，fail-fast）；
    模板为空字符串（如 *_reply 默认）返回 ""，调用方按"空即不发"处理。
    """
    if key not in DEFAULT_TEXTS:
        raise KeyError(f"未知文案模板 key: {key}")
    override = cfg.texts.get(key)
    template = override if override.strip() else DEFAULT_TEXTS[key]
    if not template:
        return ""
    values = _SafeFormatDict({k: str(v) for k, v in params.items()})
    return template.format_map(values)


_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

# *_reply 模板内置默认为空，合法占位符无法从默认模板提取，在此显式补充
# （与 _conf_schema.json 中对应 description 声明的占位符保持一致）。
_REPLY_EXTRA_ALLOWED: dict[str, frozenset[str]] = {
    "notice_admin_set_reply": frozenset({"group_name"}),
    "notice_admin_unset_reply": frozenset({"group_name"}),
}


def validate_templates(cfg: ConfigLike) -> list[str]:
    """校验所有非空配置覆盖模板的占位符合法性（DESIGN §13 启动时校验）。

    合法集合 = 对应内置默认模板中正则提取的占位符 ∪ _REPLY_EXTRA_ALLOWED 补充。
    返回使用了非法占位符的 key 排序列表；纯函数无副作用，
    由后续计划的 initialize() 调用并对每个 key 记 logger.warning。
    """
    invalid: list[str] = []
    for key in sorted(DEFAULT_TEXTS):
        override = cfg.texts.get(key)
        if not override.strip():
            continue
        allowed = set(_PLACEHOLDER_RE.findall(DEFAULT_TEXTS[key]))
        allowed |= _REPLY_EXTRA_ALLOWED.get(key, frozenset())
        used = set(_PLACEHOLDER_RE.findall(override))
        if used - allowed:
            invalid.append(key)
    return invalid
