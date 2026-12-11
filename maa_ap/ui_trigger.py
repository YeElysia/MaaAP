"""无打扰模式下的任务入口界面检测器（严格 1ms 纯模板匹配，禁止 OCR，0 键鼠输入，CPU < 1%）。

当用户开启「仅在手动切到对应界面时触发（不抢操作）」后，
调度器在任务到期时不会强行按快捷键，而是以低频（2s）静默检测当前游戏画面，
一旦用户手动切入对应界面，立刻自动接管执行该任务。
"""

from __future__ import annotations

import numpy as np

from maa_ap.vision.fast import match_template

# 每个任务在提示窗与 WebUI 中展示的“需要手动切到的界面名”
TASK_TRIGGER_UI_HINT: dict[str, str] = {
    "HomeDaily": "家园中枢",
    "CookAuto": "家园中枢",
    "MillAuto": "家园中枢 或 磨坊",
    "SeedShop": "栗栗花小铺",
    "CommissionDaily": "日常委托 (F4)",
    "ClearAllCommissions": "日常委托 (F4)",
    "DailyClaim": "日常界面",
    "ReturnHomeMenu": "标题登录页",
}


def is_in_home_hub_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断是否在家园中枢界面。"""
    return (
        match_template(img, "home_hub_building_label", (0.04, 0.62, 0.22, 0.74), threshold=0.78) is not None
        or match_template(img, "home_hub_order_label", (0.74, 0.89, 0.86, 0.96), threshold=0.78) is not None
    )


def is_task_ui_ready(task_id: str, img: np.ndarray) -> bool:
    """只读检测当前截图是否已处于指定任务的入口界面（严禁 OCR，纯 1ms 模板匹配）。"""
    if task_id in ("HomeDaily", "CookAuto", "MillAuto"):
        return is_in_home_hub_fast(img)

    if task_id in ("CommissionDaily", "ClearAllCommissions"):
        return match_template(img, "commission_daily_label", (0.55, 0.55, 0.95, 0.82), threshold=0.78) is not None

    if task_id == "ReturnHomeMenu":
        return match_template(img, "title_start_label", (0.35, 0.72, 0.65, 0.90), threshold=0.78) is not None

    # 其余任务（DailyClaim / SeedShop）需从主界面或商城/小铺切入，
    # 不在静默轮询中做重型 OCR；若玩家切进家园中枢也不会误触发它们
    return False
