"""高速非 OCR 视觉原语层：局部模板匹配（1~5ms）、HSV 颜色/金底按钮检测（<1ms）、红点检测与帧稳定哈希。

设计原则（参考 MAA / ok-ap 分层识别体系）：
1. 静态页面与按钮判定一律优先使用 TemplateMatch / HSV ColorMatch；
2. 仅在读取动态数字（倒计时、体力、饱腹值）或动态关卡名时才调用 OCR。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np


def norm_to_rect(
    img: np.ndarray,
    norm_box: tuple[float, float, float, float],
) -> tuple[int, int, int, int]:
    h, w = img.shape[:2]
    x1 = max(0, min(w - 1, int(round(norm_box[0] * w))))
    y1 = max(0, min(h - 1, int(round(norm_box[1] * h))))
    x2 = max(x1 + 1, min(w, int(round(norm_box[2] * w))))
    y2 = max(y1 + 1, min(h, int(round(norm_box[3] * h))))
    return x1, y1, x2, y2


def ui_template_dir() -> Path:
    return Path(__file__).resolve().parent.parent.parent / "assets" / "resource" / "base" / "image" / "ui"


@lru_cache(maxsize=64)
def load_ui_template(name: str) -> np.ndarray | None:
    """按文件名（可省略 .png）懒加载并缓存 UI 局部模板。"""
    filename = name if name.endswith(".png") else f"{name}.png"
    path = ui_template_dir() / filename
    if not path.exists():
        return None
    return cv2.imread(str(path), cv2.IMREAD_COLOR)


def match_template(
    img: np.ndarray,
    template_name: str,
    norm_box: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
    threshold: float = 0.80,
) -> tuple[float, tuple[int, int]] | None:
    """在归一化 ROI 内执行快速模板匹配，命中时返回 (score, (center_x, center_y))。"""
    tpl = load_ui_template(template_name)
    if tpl is None:
        return None
    x1, y1, x2, y2 = norm_to_rect(img, norm_box)
    patch = img[y1:y2, x1:x2]
    th, tw = tpl.shape[:2]
    if patch.shape[0] < th or patch.shape[1] < tw:
        return None
    res = cv2.matchTemplate(patch, tpl, cv2.TM_CCOEFF_NORMED)
    _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(res)
    if float(max_val) < threshold:
        return None
    cx = int(x1 + max_loc[0] + tw / 2)
    cy = int(y1 + max_loc[1] + th / 2)
    return float(max_val), (cx, cy)


def hsv_ratio(
    img: np.ndarray,
    norm_box: tuple[float, float, float, float],
    lower: tuple[int, int, int],
    upper: tuple[int, int, int],
) -> float:
    """计算指定归一化区域内满足 HSV 范围的像素占比（耗时 < 1ms）。"""
    x1, y1, x2, y2 = norm_to_rect(img, norm_box)
    patch = img[y1:y2, x1:x2]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array(lower), np.array(upper))
    return float((mask > 0).mean())


def is_gold_button(
    img: np.ndarray,
    norm_box: tuple[float, float, float, float],
    min_ratio: float = 0.45,
) -> bool:
    """判定区域是否为金底按钮（如商城「免费领取」、订单「提交订单」），物理免疫黑底付费与灰底禁用按钮。"""
    return hsv_ratio(img, norm_box, (15, 60, 185), (38, 255, 255)) >= min_ratio


def find_red_badges(
    img: np.ndarray,
    norm_box: tuple[float, float, float, float],
) -> list[tuple[int, int]]:
    """在指定归一化区域内通过 HSV 检测红色感叹号角标中心坐标（按 x 从左到右排序）。"""
    x1, y1, x2, y2 = norm_to_rect(img, norm_box)
    patch = img[y1:y2, x1:x2]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    m1 = cv2.inRange(hsv, np.array([0, 120, 120]), np.array([10, 255, 255]))
    m2 = cv2.inRange(hsv, np.array([170, 120, 120]), np.array([180, 255, 255]))
    mask = cv2.bitwise_or(m1, m2)
    num, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    h, w = img.shape[:2]
    min_dim = max(6, int(round(min(w, h) * 0.006)))
    max_dim = max(24, int(round(min(w, h) * 0.032)))
    hits: list[tuple[int, int]] = []
    for i in range(1, num):
        _bx, _by, bw, bh, area = stats[i]
        if min_dim <= bw <= max_dim and min_dim <= bh <= max_dim and area >= min_dim * min_dim * 0.4:
            if 0.55 <= (bw / max(1, bh)) <= 1.75:
                hits.append((int(x1 + centroids[i][0]), int(y1 + centroids[i][1])))
    hits.sort(key=lambda pt: pt[0])
    return hits


def perceptual_hash(img: np.ndarray, norm_box: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)) -> int:
    """计算区域 64-bit 差值感知哈希（dHash），用于毫秒级判断画面是否静止或滚动到底。"""
    x1, y1, x2, y2 = norm_to_rect(img, norm_box)
    gray = cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    small = cv2.resize(gray, (9, 8), interpolation=cv2.INTER_AREA)
    diff = small[:, 1:] > small[:, :-1]
    value = 0
    for bit in diff.flatten():
        value = (value << 1) | int(bit)
    return value


def hamming_distance(h1: int, h2: int) -> int:
    return (h1 ^ h2).bit_count()
