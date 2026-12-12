"""无打扰静默模式下的任务入口界面与大世界/菜单红点检测器（纯 1ms 模板/HSV 匹配，CPU < 1%）。

支持：
1. 任务入口界面检测：家园中枢、磨坊、日常委托(F4)、标题登录页、日常/周常活跃(F5)、游记(F2)；
2. 游记(F2) 与 活跃(F5) 红点检测：同时支持大世界右上角快捷栏与 ESC 主菜单顶栏。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import cv2
import numpy as np

from maa_ap.vision.fast import load_ui_template, match_template
from maa_ap.vision.ocr import get_ocr_engine

# 每个任务在提示窗与 WebUI 中展示的“需要手动切到的界面名”
TASK_TRIGGER_UI_HINT: dict[str, str] = {
    "HomeDaily": "家园中枢",
    "CookAuto": "家园中枢",
    "MillAuto": "家园中枢 或 磨坊",
    "SeedShop": "每日自动一次",
    "CommissionDaily": "日常委托 (F4)",
    "ClearAllCommissions": "日常委托 (F4)",
    "DailyClaim": "每日自动一次",
    "ReturnHomeMenu": "标题登录页",
}


def is_in_home_hub_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断是否在家园中枢界面。"""
    return (
        match_template(
            img, "home_hub_building_label", (0.04, 0.62, 0.22, 0.74), threshold=0.78
        )
        is not None
        or match_template(
            img, "home_hub_order_label", (0.74, 0.89, 0.86, 0.96), threshold=0.78
        )
        is not None
    )


def is_mill_popup_open_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断磨坊原料星级选择弹窗是否处于打开状态。"""
    return (
        match_template(img, "mill/popup_use", (0.66, 0.64, 0.78, 0.75), threshold=0.78)
        is not None
    )


def is_in_mill_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断是否在磨坊界面（兼容 4 槽全满研磨中、星级选择弹窗、空闲与已完成状态）。"""
    return (
        match_template(
            img, "mill_header_label", (0.03, 0.13, 0.12, 0.21), threshold=0.76
        )
        is not None
        or is_mill_popup_open_fast(img)
        or match_template(
            img, "mill/idle_slot", (0.08, 0.48, 0.27, 0.90), threshold=0.80
        )
        is not None
        or match_template(
            img, "mill/done_slot", (0.08, 0.48, 0.27, 0.90), threshold=0.80
        )
        is not None
    )


def is_in_commission_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断是否在日常委托 (F4) 面板。"""
    return (
        match_template(
            img, "commission_daily_label", (0.55, 0.55, 0.95, 0.82), threshold=0.78
        )
        is not None
    )


def is_in_title_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断是否在标题登录页。"""
    return (
        match_template(
            img, "title_start_label", (0.35, 0.72, 0.65, 0.90), threshold=0.78
        )
        is not None
    )


def is_in_active_screen_fast(img: np.ndarray) -> bool:
    """1ms 模板匹配判断是否已打开「活跃 (F5)」界面（兼容日常活跃/周常活跃两个子页签）。"""
    return (
        match_template(
            img, "active_star_badge", (0.10, 0.84, 0.20, 0.97), threshold=0.78
        )
        is not None
        or match_template(
            img, "active_tabs_header", (0.35, 0.015, 0.50, 0.075), threshold=0.78
        )
        is not None
    )


def is_in_battle_pass_screen(img: np.ndarray) -> bool:
    """检测是否已打开「游记 (F2)」界面（仅在检测到 F2 红点且离开主界面时触发底部极窄条校验）。"""
    h, w = img.shape[:2]
    patch = img[int(0.92 * h) : int(0.995 * h), int(0.32 * w) : int(0.68 * w)]
    res, _ = get_ocr_engine()(patch)
    if not res:
        return False
    joined = "".join(str(t).replace(" ", "") for _, t, _ in res)
    return "奖励" in joined and "任务" in joined


def _has_red_diamond(
    img_2560_top_right: np.ndarray, x1: int, y1: int, x2: int, y2: int
) -> bool:
    """在 2560x1440 基准右上角裁剪块 (x_offset=1536, y_offset=0) 内检测橙红色菱形红点角标。"""
    ox = 1536
    patch = img_2560_top_right[max(0, y1) : y2, max(0, x1 - ox) : max(1, x2 - ox)]
    if patch.size == 0:
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    m1 = cv2.inRange(hsv, np.array([0, 95, 145]), np.array([14, 255, 255]))
    m2 = cv2.inRange(hsv, np.array([166, 95, 145]), np.array([180, 255, 255]))
    mask = cv2.bitwise_or(m1, m2)
    num, _labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    for i in range(1, num):
        _bx, _by, bw, bh, area = stats[i]
        if 5 <= bw <= 22 and 5 <= bh <= 22 and int(area) >= 22:
            if 0.60 <= (bw / max(1, bh)) <= 1.65:
                return True
    return False


def _match_in_top_right(
    top_right: np.ndarray, tpl_name: str, x1: int, y1: int, x2: int, y2: int
) -> float:
    tpl = load_ui_template(tpl_name)
    if tpl is None:
        return 0.0
    ox = 1536
    patch = top_right[max(0, y1) : y2, max(0, x1 - ox) : max(1, x2 - ox)]
    if patch.shape[0] < tpl.shape[0] or patch.shape[1] < tpl.shape[1]:
        return 0.0
    res = cv2.matchTemplate(patch, tpl, cv2.TM_CCOEFF_NORMED)
    return float(cv2.minMaxLoc(res)[1])


def detect_top_red_dots(img: np.ndarray) -> dict[str, object] | None:
    """1ms 检测大世界右上快捷栏或 ESC 主菜单顶栏中的「游记(F2)」与「活跃(F5)」红点。

    - 若当前处于大世界主界面或 ESC 主菜单：返回 {"screen": "world"|"menu", "battle_pass": bool, "active": bool}
    - 若当前处于其他二级界面/过场动画（顶栏不可见）：返回 None
    """
    if img is None or img.size == 0:
        return None
    h, w = img.shape[:2]
    # 仅截取右上角区域 (x: 0.60..1.00 -> 1536..2560, y: 0.00..0.14 -> 0..202) 缩放到 2560x1440 基准尺寸
    crop = img[0 : max(1, int(round(h * (202.0 / 1440.0)))), int(round(w * 0.60)) : w]
    top_right = (
        crop
        if (w == 2560 and h == 1440)
        else cv2.resize(crop, (1024, 202), interpolation=cv2.INTER_AREA)
    )

    # 1. 检测大世界主界面右上角快捷栏 (F2 / F5 按键帽锚点)
    sw2 = _match_in_top_right(top_right, "hud_world_f2", 1868, 93, 1927, 149)
    sw5 = _match_in_top_right(top_right, "hud_world_f5", 2156, 93, 2215, 149)
    if sw2 >= 0.76 and sw5 >= 0.76:
        return {
            "screen": "world",
            "battle_pass": _has_red_diamond(top_right, 1904, 35, 1931, 63),
            "active": _has_red_diamond(top_right, 2192, 35, 2219, 63),
        }

    # 2. 检测 ESC 主菜单顶栏 (游记 F2 / 活跃 F5 文字+按键帽锚点)
    sm2 = _match_in_top_right(top_right, "hud_menu_f2", 2013, 78, 2091, 172)
    sm5 = _match_in_top_right(top_right, "hud_menu_f5", 2183, 78, 2262, 172)
    if sm2 >= 0.76 and sm5 >= 0.76:
        return {
            "screen": "menu",
            "battle_pass": _has_red_diamond(top_right, 2058, 29, 2089, 60),
            "active": _has_red_diamond(top_right, 2228, 29, 2259, 60),
        }

    return None


def is_task_ui_ready(task_id: str, img: np.ndarray) -> bool:
    """只读检测当前截图是否已处于指定任务的入口界面（严禁 OCR，纯 1ms 模板匹配）。"""
    if task_id in ("HomeDaily", "CookAuto"):
        return is_in_home_hub_fast(img)
    if task_id == "MillAuto":
        return is_in_home_hub_fast(img) or is_in_mill_fast(img)
    if task_id in ("CommissionDaily", "ClearAllCommissions"):
        return is_in_commission_fast(img)
    if task_id == "ReturnHomeMenu":
        return is_in_title_fast(img)
    return False


def detect_triggered_ui(
    task_ids: Sequence[str],
    img: np.ndarray,
    red_dots: Mapping[str, bool] | None = None,
) -> tuple[str, list[str]] | None:
    """检测当前画面命中了哪个手动打开的窗口，返回 (窗口名, 可一次性接管的任务 ID 列表)。"""
    if is_in_home_hub_fast(img):
        matched = [
            tid for tid in task_ids if tid in ("HomeDaily", "MillAuto", "CookAuto")
        ]
        if matched:
            return "家园中枢", matched
    if is_in_mill_fast(img):
        matched = [tid for tid in task_ids if tid == "MillAuto"]
        if matched:
            return "磨坊", matched
    if is_in_commission_fast(img):
        matched = [
            tid for tid in task_ids if tid in ("CommissionDaily", "ClearAllCommissions")
        ]
        if matched:
            return "日常委托", matched
    if is_in_title_fast(img):
        matched = [tid for tid in task_ids if tid == "ReturnHomeMenu"]
        if matched:
            return "标题登录页", matched

    if red_dots:
        if red_dots.get("active") and is_in_active_screen_fast(img):
            return "活跃 (F5)", ["__RedDotActive__"]
        if red_dots.get("battle_pass") and detect_top_red_dots(img) is None:
            if is_in_battle_pass_screen(img):
                return "游记 (F2)", ["__RedDotBattlePass__"]

    return None
