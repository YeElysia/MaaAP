"""无打扰模式下的任务入口界面检测器（纯截屏 1ms 模板匹配，0 键鼠输入）。

当用户开启「仅在手动切到对应界面时触发（不抢操作）」后，
调度器在任务到期时不会强行按快捷键，而是静默检测当前游戏画面，
一旦用户手动切入对应界面，立刻自动接管执行该任务。
"""

from __future__ import annotations

import numpy as np

from maa_ap.tasks.daily import ocr_find_text
from maa_ap.vision.fast import match_template

# 每个任务在提示窗与 WebUI 中展示的“需要手动切到的界面名”
TASK_TRIGGER_UI_HINT: dict[str, str] = {
    "HomeDaily": "家园中枢",
    "CookAuto": "家园中枢",
    "MillAuto": "家园中枢 或 磨坊",
    "SeedShop": "栗栗花小铺（或家园内）",
    "CommissionDaily": "日常委托 (F4)",
    "ClearAllCommissions": "日常委托 (F4)",
    "DailyClaim": "主菜单 (ESC)",
    "ReturnHomeMenu": "标题登录页",
}


def is_task_ui_ready(task_id: str, img: np.ndarray) -> bool:
    """只读检测当前截图是否已处于指定任务的入口界面（不发送任何键鼠操作）。"""
    in_hub = (
        match_template(img, "home_hub_building_label", (0.04, 0.62, 0.22, 0.74), threshold=0.78) is not None
        or match_template(img, "home_hub_order_label", (0.74, 0.89, 0.86, 0.96), threshold=0.78) is not None
    )
    if task_id in ("HomeDaily", "CookAuto"):
        return in_hub

    if task_id == "MillAuto":
        if in_hub:
            return True
        return ocr_find_text(img, ("磨坊", "开始制作", "制作队列"), (0.02, 0.01, 0.40, 0.14), exclude=()) is not None

    if task_id == "SeedShop":
        if ocr_find_text(img, ("栗栗花小铺", "栗栗花"), (0.14, 0.12, 0.32, 0.20), exclude=()) is not None:
            return True
        return ocr_find_text(img, ("星临者的家园",), (0.14, 0.005, 0.35, 0.08), exclude=()) is not None

    if task_id in ("CommissionDaily", "ClearAllCommissions"):
        return match_template(img, "commission_daily_label", (0.55, 0.55, 0.95, 0.82), threshold=0.78) is not None

    if task_id == "DailyClaim":
        # 检测到 ESC 主菜单底部「家园中枢」入口
        return ocr_find_text(img, ("家园中枢",), (0.24, 0.85, 0.36, 0.97), exclude=()) is not None

    if task_id == "ReturnHomeMenu":
        return match_template(img, "title_start_label", (0.35, 0.72, 0.65, 0.90), threshold=0.78) is not None

    return False
