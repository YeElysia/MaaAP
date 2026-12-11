"""视觉与 OCR 辅助工具（懒加载 RapidOCR + 中文时长/进度解析）。"""

from __future__ import annotations

import re
from functools import lru_cache

import numpy as np


@lru_cache(maxsize=1)
def get_ocr_engine():
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR()


def ocr_roi_texts(img: np.ndarray, roi: tuple[int, int, int, int]) -> list[str]:
    """对图像指定 ROI=(x1, y1, x2, y2) 执行 OCR 并返回文本列表。"""
    x1, y1, x2, y2 = roi
    patch = img[y1:y2, x1:x2]
    res, _ = get_ocr_engine()(patch)
    return [item[1] for item in (res or [])]


def fmt_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}小时{m:02d}分{sec:02d}秒"
    if m > 0:
        return f"{m}分{sec:02d}秒"
    return f"{sec}秒"


def parse_chinese_duration(text: str) -> int | None:
    """解析 '1分钟40秒' / '01分10秒' / '001分10秒' / '39秒' / '1小时02分03秒' 为秒数。"""
    s = text.replace(" ", "")
    m_hms = re.search(r"(\d+)\s*小时\s*(\d+)\s*分(?:钟)?\s*(\d+)\s*秒", s)
    if m_hms:
        return int(m_hms.group(1)) * 3600 + int(m_hms.group(2)) * 60 + int(m_hms.group(3))
    m_hm = re.search(r"(\d+)\s*小时\s*(\d+)\s*分", s)
    if m_hm:
        return int(m_hm.group(1)) * 3600 + int(m_hm.group(2)) * 60
    m_ms = re.search(r"(\d+)\s*分(?:钟)?\s*(\d+)\s*秒", s)
    if m_ms:
        mins = int(m_ms.group(1))
        secs = int(m_ms.group(2))
        if mins < 600 and secs < 60:
            return mins * 60 + secs
    m_m = re.search(r"(\d+)\s*分(?:钟)?", s)
    if m_m:
        return int(m_m.group(1)) * 60
    m_s = re.search(r"(\d+)\s*秒", s)
    if m_s:
        return int(m_s.group(1))
    return None


def parse_slot_progress(text: str) -> tuple[int, int] | None:
    """解析 '16/55' 或 '5798/300' -> (left, right)。"""
    m = re.search(r"(\d+)\s*/\s*(\d+)", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None
