"""中文时长与进度解析单元测试。"""

from maa_ap.vision.ocr import fmt_duration, parse_chinese_duration, parse_slot_progress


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
