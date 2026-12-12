"""中文时长、进度解析与高速视觉原语单元测试。"""

import numpy as np

from maa_ap.tasks.daily import (
    NORM_SHOP_DAILY_BTN,
    NORM_SHOP_DAILY_CARD,
    NORM_SHOP_DAILY_CONFIRM,
)
from maa_ap.vision.fast import (
    find_gold_button,
    hamming_distance,
    is_gold_button,
    load_ui_template,
    norm_to_rect,
    perceptual_hash,
)
from maa_ap.vision.ocr import fmt_duration, parse_chinese_duration, parse_slot_progress


def test_fast_vision_primitives():
    # 金色按钮 (BGR: 60, 210, 245) vs 黑色付费按钮 (BGR: 30, 30, 30)
    gold_img = np.full((100, 200, 3), (60, 210, 245), dtype=np.uint8)
    dark_img = np.full((100, 200, 3), (30, 30, 30), dtype=np.uint8)
    assert is_gold_button(gold_img, (0.0, 0.0, 1.0, 1.0)) is True
    assert is_gold_button(dark_img, (0.0, 0.0, 1.0, 1.0)) is False

    h1 = perceptual_hash(gold_img)
    h2 = perceptual_hash(gold_img.copy())
    assert hamming_distance(h1, h2) == 0

    assert load_ui_template("home_hub_building_label") is not None
    assert load_ui_template("order_submit_btn") is not None


def test_find_gold_button_in_oversized_shop_roi():
    # 模拟 1280x720 商城画面：浅灰白背景卡片上仅真实胶囊区为金底（带中间深色文字笔画）
    canvas = np.full((720, 1280, 3), (235, 232, 240), dtype=np.uint8)
    bx1, by1, bx2, by2 = norm_to_rect(canvas, NORM_SHOP_DAILY_BTN)
    canvas[by1:by2, bx1:bx2] = (95, 218, 240)
    # 中间模拟“免费领取”黑字挖空约 24% 面积
    canvas[by1 + 7 : by2 - 7, bx1 + 32 : bx2 - 32] = (35, 35, 35)

    # 旧整框占比会被卡片白底稀释至 < 0.30，而 find_gold_button 能精准定位真实按钮中心
    hit = find_gold_button(canvas, NORM_SHOP_DAILY_CARD, min_fill_ratio=0.45)
    assert hit is not None
    fill, (cx, cy) = hit
    assert fill >= 0.65
    assert abs(cx - (bx1 + bx2) // 2) <= 2
    assert abs(cy - (by1 + by2) // 2) <= 2

    # 模拟大范围详情弹窗 ROI (0.48..0.80, 0.58..0.76) 内偏右下方的金底确认按钮
    popup = np.full((720, 1280, 3), (225, 225, 230), dtype=np.uint8)
    popup[470:500, 760:900] = (95, 218, 240)
    popup[478:492, 795:865] = (35, 35, 35)
    popup_hit = find_gold_button(popup, NORM_SHOP_DAILY_CONFIRM, min_fill_ratio=0.42)
    assert popup_hit is not None
    assert abs(popup_hit[1][0] - 830) <= 2
    assert abs(popup_hit[1][1] - 485) <= 2

    # 黑灰底付费按钮与细小金色装饰图标均不误触发
    paid = np.full((720, 1280, 3), (235, 232, 240), dtype=np.uint8)
    paid[by1:by2, bx1:bx2] = (75, 95, 115)
    paid[250:262, 660:672] = (95, 218, 240)
    assert find_gold_button(paid, NORM_SHOP_DAILY_CARD, min_fill_ratio=0.45) is None


def test_parse_chinese_duration():
    assert parse_chinese_duration("39秒") == 39
    assert parse_chinese_duration("1分钟40秒") == 100
    assert parse_chinese_duration("001分10秒") == 70
    assert parse_chinese_duration("1小时02分03秒") == 3723
    assert parse_chinese_duration("2小时15分") == 8100
    assert parse_chinese_duration("无效文本") is None


def test_parse_slot_progress():
    assert parse_slot_progress("16/55") == (16, 55)
    assert parse_slot_progress("5798 / 300") == (5798, 300)
    assert parse_slot_progress("无斜杠") is None


def test_fmt_duration():
    assert fmt_duration(45) == "45秒"
    assert fmt_duration(125) == "2分05秒"
    assert fmt_duration(3661) == "1小时01分01秒"
