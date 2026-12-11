"""通用 MaaFramework 自定义动作（日志标记、待完善占位节点等）。"""

from __future__ import annotations

import json
import logging

from maa.context import Context
from maa.custom_action import CustomAction

logger = logging.getLogger(__name__)


class LogMarkerAction(CustomAction):
    """在 Pipeline 执行到某一阶段时输出清晰日志，便于观测任务状态切换。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        try:
            payload = json.loads(argv.custom_action_param) if argv.custom_action_param else {}
        except json.JSONDecodeError:
            payload = {"message": argv.custom_action_param}
        message = payload.get("message", f"节点 {argv.node_name} 执行完成")
        logger.info("[Pipeline:%s] %s", argv.node_name, message)
        return CustomAction.RunResult(success=True)
