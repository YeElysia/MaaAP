"""视觉辅助模块：优先高速模板/HSV 特征匹配，按需使用懒加载 OCR。"""

from .fast import (
    find_gold_button,
    find_red_badges,
    hamming_distance,
    hsv_ratio,
    is_gold_button,
    is_loading_screen,
    load_ui_template,
    match_template,
    norm_to_rect,
    perceptual_hash,
    wait_ui_stable,
)
from .ocr import (
    fmt_duration,
    get_ocr_engine,
    ocr_roi_texts,
    parse_chinese_duration,
    parse_slot_progress,
)

__all__ = [
    "find_gold_button",
    "find_red_badges",
    "fmt_duration",
    "get_ocr_engine",
    "hamming_distance",
    "hsv_ratio",
    "is_gold_button",
    "is_loading_screen",
    "load_ui_template",
    "match_template",
    "norm_to_rect",
    "ocr_roi_texts",
    "parse_chinese_duration",
    "parse_slot_progress",
    "perceptual_hash",
    "wait_ui_stable",
]
