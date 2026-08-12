"""astrbot_plugin_steward —— QQ 管家插件入口。

main.py 只做装饰器注册与转发，不写业务逻辑（DESIGN §4）。
Plan 1 阶段仅提供 Star 骨架；事件 handler 与业务装配在后续计划接入。
"""

from __future__ import annotations

from astrbot.api import AstrBotConfig
from astrbot.api.star import Context, Star


class Steward(Star):
    """QQ 管家：审批 / 关系管理 / 群事件通知 / ToS / 风控。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config

    async def initialize(self) -> None:
        """插件激活时调用。后续计划在此装配 Store / StewardConfig / 后台任务。"""

    async def terminate(self) -> None:
        """插件禁用/重载时调用。后续计划在此 cancel 后台任务并关闭 DB 连接。"""
