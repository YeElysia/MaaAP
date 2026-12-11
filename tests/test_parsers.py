"""中文时长、进度解析与高速视觉原语单元测试。"""

import numpy as np

from maa_ap.vision.fast import hamming_distance, is_gold_button, load_ui_template, perceptual_hash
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
