"""离线单元测试 / CI 烟雾测试用 MockController。"""

from __future__ import annotations

import numpy as np
from maa.controller import CustomController


class MockController(CustomController):
    """返回指定分辨率纯色帧并记录所有操作的虚拟控制器。"""

    def __init__(self, width: int = 2560, height: int = 1440, frame: np.ndarray | None = None):
        super().__init__()
        self.width = width
        self.height = height
        self._frame = frame if frame is not None else np.zeros((height, width, 3), dtype=np.uint8)
        self.events: list[tuple] = []

    def connect(self) -> bool:
        self.events.append(("connect",))
        return True

    def request_uuid(self) -> str:
        return "mock-controller-maa-ap"

    def screencap(self) -> np.ndarray:
        self.events.append(("screencap",))
        return self._frame.copy()

    def click(self, x: int, y: int) -> bool:
        self.events.append(("click", x, y))
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        self.events.append(("swipe", x1, y1, x2, y2, duration))
        return True

    def click_key(self, keycode: int) -> bool:
        self.events.append(("click_key", keycode))
        return True

    def key_down(self, keycode: int) -> bool:
        self.events.append(("key_down", keycode))
        return True

    def key_up(self, keycode: int) -> bool:
        self.events.append(("key_up", keycode))
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        self.events.append(("touch_down", contact, x, y, pressure))
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        self.events.append(("touch_move", contact, x, y, pressure))
        return True

    def touch_up(self, contact: int) -> bool:
        self.events.append(("touch_up", contact))
        return True

    def scroll(self, dx: int, dy: int) -> bool:
        self.events.append(("scroll", dx, dy))
        return True
