"""Linux Hyprland (hyprctl + grim) + uinput 虚拟键鼠 MaaFramework 自定义控制器。

设计原则：
- 纯外部视觉与内核级 uinput 输入，不注入游戏进程、不读取内存、不 Hook 任何游戏函数。
- 统一将游戏窗口画面缩放到基准分辨率（默认 2560x1440），点击坐标自动反向映射回真实桌面坐标。
- 同时支持鼠标绝对定位点击/拖拽与常用 Linux evdev 按键输入，方便后续扩展大世界/日常交互。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import struct
import subprocess
import time
from dataclasses import dataclass

import cv2
import numpy as np
from maa.controller import CustomController

logger = logging.getLogger(__name__)

# Linux uinput / evdev 常量
EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
EV_ABS = 0x03
SYN_REPORT = 0x00
ABS_X = 0x00
ABS_Y = 0x01
REL_WHEEL = 0x08
REL_HWHEEL = 0x06
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

# 常用游戏交互按键（Linux evdev KEY_* 编码）
KEY_NAME_TO_EVDEV: dict[str, int] = {
    "esc": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6,
    "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "backspace": 14,
    "tab": 15,
    "q": 16, "w": 17, "e": 18, "r": 19,
    "enter": 28,
    "a": 30, "s": 31, "d": 32, "f": 33, "g": 34, "h": 35,
    "shift": 42,
    "m": 50,
    "space": 57,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
}
COMMON_KEYCODES: tuple[int, ...] = tuple(KEY_NAME_TO_EVDEV.values())


@dataclass(frozen=True)
class WindowGeometry:
    x: int
    y: int
    width: int
    height: int
    desktop_width: int
    desktop_height: int


def _hyprland_env() -> dict[str, str]:
    """构建包含 HYPRLAND_INSTANCE_SIGNATURE / WAYLAND_DISPLAY 的子进程环境变量。

    便于从 SSH、cron 或无图形环境变量的终端直接调用 hyprctl 与 grim。
    """
    env = os.environ.copy()
    runtime_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    env["XDG_RUNTIME_DIR"] = runtime_dir

    if not env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_dir = os.path.join(runtime_dir, "hypr")
        if os.path.isdir(hypr_dir):
            candidates = sorted(
                (
                    os.path.join(hypr_dir, d)
                    for d in os.listdir(hypr_dir)
                    if os.path.isdir(os.path.join(hypr_dir, d))
                ),
                key=os.path.getmtime,
                reverse=True,
            )
            if candidates:
                env["HYPRLAND_INSTANCE_SIGNATURE"] = os.path.basename(candidates[0])

    if not env.get("WAYLAND_DISPLAY"):
        for name in ("wayland-1", "wayland-0"):
            if os.path.exists(os.path.join(runtime_dir, name)):
                env["WAYLAND_DISPLAY"] = name
                break

    return env


def query_hyprland_geometry(window_keyword: str = "azurpromilia") -> WindowGeometry:
    """通过 hyprctl 查询游戏窗口位置尺寸与总桌面逻辑分辨率。"""
    env = _hyprland_env()
    monitors = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], env=env))
    desktop_w = max(m["x"] + int(m["width"] / m.get("scale", 1)) for m in monitors)
    desktop_h = max(m["y"] + int(m["height"] / m.get("scale", 1)) for m in monitors)

    clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], env=env))
    keyword = window_keyword.lower()
    for client in clients:
        cls = (client.get("class") or "").lower()
        title = (client.get("title") or "").lower()
        if keyword in cls or keyword in title:
            gx, gy = client["at"]
            gw, gh = client["size"]
            return WindowGeometry(
                x=int(gx),
                y=int(gy),
                width=int(gw),
                height=int(gh),
                desktop_width=int(desktop_w),
                desktop_height=int(desktop_h),
            )

    raise RuntimeError(f"未找到包含 '{window_keyword}' 的 Hyprland 游戏窗口，请先启动游戏。")


def get_hyprland_cursor_pos() -> tuple[int, int] | None:
    """读取当前 Hyprland 光标逻辑坐标，用于操作后恢复光标或空闲检测。"""
    try:
        raw = subprocess.check_output(["hyprctl", "cursorpos"], env=_hyprland_env()).decode().strip()
        x_str, y_str = raw.split(",")
        return int(x_str.strip()), int(y_str.strip())
    except Exception:
        return None


class UInputVirtualDevice:
    """基于 /dev/uinput 的虚拟绝对定位鼠标 + 键盘设备。"""

    def __init__(self, desktop_width: int, desktop_height: int, name: bytes = b"maa-ap-virtual-input"):
        self.fd: int | None = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_SYN)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_ABS)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_REL)

        for btn in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, btn)
        for key in COMMON_KEYCODES:
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, key)

        fcntl.ioctl(self.fd, UI_SET_ABSBIT, ABS_X)
        fcntl.ioctl(self.fd, UI_SET_ABSBIT, ABS_Y)
        fcntl.ioctl(self.fd, UI_SET_RELBIT, REL_WHEEL)
        fcntl.ioctl(self.fd, UI_SET_RELBIT, REL_HWHEEL)

        absmax = [0] * 64
        absmin = [0] * 64
        absfuzz = [0] * 64
        absflat = [0] * 64
        absmax[ABS_X] = max(1, desktop_width - 1)
        absmax[ABS_Y] = max(1, desktop_height - 1)

        user_dev = struct.pack(
            "80sHHHHI" + "64i" * 4,
            name[:79],
            0x03,  # BUS_USB
            0x1234,
            0x567A,
            1,
            0,
            *(absmax + absmin + absfuzz + absflat),
        )
        os.write(self.fd, user_dev)
        fcntl.ioctl(self.fd, UI_DEV_CREATE)
        time.sleep(0.35)

    def _emit(self, etype: int, code: int, value: int) -> None:
        if self.fd is None:
            raise RuntimeError("uinput 设备已关闭")
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        os.write(self.fd, struct.pack("llHHi", sec, usec, etype, code, int(value)))

    def move(self, x: int, y: int) -> None:
        self._emit(EV_ABS, ABS_X, x)
        self._emit(EV_ABS, ABS_Y, y)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def button_down(self, btn: int = BTN_LEFT) -> None:
        self._emit(EV_KEY, btn, 1)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def button_up(self, btn: int = BTN_LEFT) -> None:
        self._emit(EV_KEY, btn, 0)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def click(self, x: int, y: int, delay_after: float = 0.12) -> None:
        self.move(x, y)
        time.sleep(0.06)
        self.button_down(BTN_LEFT)
        time.sleep(0.05)
        self.button_up(BTN_LEFT)
        if delay_after > 0:
            time.sleep(delay_after)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        steps = max(5, duration_ms // 15)
        self.move(x1, y1)
        time.sleep(0.04)
        self.button_down(BTN_LEFT)
        for i in range(1, steps + 1):
            ratio = i / steps
            cx = int(x1 + (x2 - x1) * ratio)
            cy = int(y1 + (y2 - y1) * ratio)
            self.move(cx, cy)
            time.sleep(max(0.005, (duration_ms / 1000.0) / steps))
        self.button_up(BTN_LEFT)

    def scroll(self, dx: int, dy: int) -> None:
        if dy:
            self._emit(EV_REL, REL_WHEEL, 1 if dy > 0 else -1)
        if dx:
            self._emit(EV_REL, REL_HWHEEL, 1 if dx > 0 else -1)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def key_down(self, keycode: int) -> None:
        self._emit(EV_KEY, keycode, 1)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def key_up(self, keycode: int) -> None:
        self._emit(EV_KEY, keycode, 0)
        self._emit(EV_SYN, SYN_REPORT, 0)

    def click_key(self, keycode: int, hold_sec: float = 0.05) -> None:
        self.key_down(keycode)
        time.sleep(hold_sec)
        self.key_up(keycode)

    def close(self) -> None:
        if self.fd is not None:
            try:
                fcntl.ioctl(self.fd, UI_DEV_DESTROY)
            except OSError:
                pass
            finally:
                os.close(self.fd)
                self.fd = None


class HyprlandUInputController(CustomController):
    """MaaFramework CustomController 的 Linux Hyprland + grim + uinput 实现。"""

    def __init__(
        self,
        window_keyword: str = "azurpromilia",
        base_width: int = 2560,
        base_height: int = 1440,
        dry_run: bool = False,
        restore_cursor: bool = False,
    ):
        super().__init__()
        self.window_keyword = window_keyword
        self.base_width = base_width
        self.base_height = base_height
        self.dry_run = dry_run
        self.restore_cursor = restore_cursor

        self.geometry: WindowGeometry | None = None
        self.device: UInputVirtualDevice | None = None

    def connect(self) -> bool:
        try:
            self.geometry = query_hyprland_geometry(self.window_keyword)
            logger.info(
                "已连接 Hyprland 游戏窗口: (%d, %d) %dx%d | 桌面: %dx%d | 基准: %dx%d | dry_run=%s",
                self.geometry.x,
                self.geometry.y,
                self.geometry.width,
                self.geometry.height,
                self.geometry.desktop_width,
                self.geometry.desktop_height,
                self.base_width,
                self.base_height,
                self.dry_run,
            )
            if not self.dry_run and self.device is None:
                self.device = UInputVirtualDevice(
                    self.geometry.desktop_width,
                    self.geometry.desktop_height,
                )
            return True
        except Exception as exc:
            logger.error("连接 Hyprland 控制器失败: %s", exc)
            return False

    def request_uuid(self) -> str:
        return f"hyprland-uinput-{self.window_keyword}"

    def _to_desktop(self, x: int, y: int) -> tuple[int, int]:
        if self.geometry is None:
            raise RuntimeError("控制器尚未连接")
        sx = int(self.geometry.x + x * (self.geometry.width / self.base_width))
        sy = int(self.geometry.y + y * (self.geometry.height / self.base_height))
        return sx, sy

    def screencap(self) -> np.ndarray:
        if self.geometry is None:
            raise RuntimeError("控制器尚未连接")
        geom = f"{self.geometry.x},{self.geometry.y} {self.geometry.width}x{self.geometry.height}"
        try:
            raw = subprocess.check_output(["grim", "-g", geom, "-"], env=_hyprland_env(), timeout=5.0)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("grim 截屏超时（可能处于锁屏或显示器休眠状态）") from exc
        arr = np.frombuffer(raw, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError("grim 截屏解码失败")
        if img.shape[1] != self.base_width or img.shape[0] != self.base_height:
            img = cv2.resize(img, (self.base_width, self.base_height), interpolation=cv2.INTER_AREA)
        return img

    def click(self, x: int, y: int) -> bool:
        sx, sy = self._to_desktop(x, y)
        if self.dry_run or self.device is None:
            logger.debug("[dry-run] click base=(%d,%d) desktop=(%d,%d)", x, y, sx, sy)
            return True
        orig = get_hyprland_cursor_pos() if self.restore_cursor else None
        self.device.click(sx, sy)
        if orig is not None:
            self.device.move(*orig)
        return True

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration: int) -> bool:
        sx1, sy1 = self._to_desktop(x1, y1)
        sx2, sy2 = self._to_desktop(x2, y2)
        if self.dry_run or self.device is None:
            logger.debug("[dry-run] swipe (%d,%d)->(%d,%d) %dms", sx1, sy1, sx2, sy2, duration)
            return True
        self.device.swipe(sx1, sy1, sx2, sy2, duration_ms=max(50, duration))
        return True

    def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
        sx, sy = self._to_desktop(x, y)
        if self.dry_run or self.device is None:
            return True
        self.device.move(sx, sy)
        self.device.button_down(BTN_LEFT)
        return True

    def touch_move(self, contact: int, x: int, y: int, pressure: int) -> bool:
        sx, sy = self._to_desktop(x, y)
        if self.dry_run or self.device is None:
            return True
        self.device.move(sx, sy)
        return True

    def touch_up(self, contact: int) -> bool:
        if self.dry_run or self.device is None:
            return True
        self.device.button_up(BTN_LEFT)
        return True

    def scroll(self, dx: int, dy: int) -> bool:
        if self.dry_run or self.device is None:
            return True
        self.device.scroll(dx, dy)
        return True

    def click_key(self, keycode: int) -> bool:
        if self.dry_run or self.device is None:
            return True
        self.device.click_key(keycode)
        return True

    def key_down(self, keycode: int) -> bool:
        if self.dry_run or self.device is None:
            return True
        self.device.key_down(keycode)
        return True

    def key_up(self, keycode: int) -> bool:
        if self.dry_run or self.device is None:
            return True
        self.device.key_up(keycode)
        return True

    def ping_keep_awake(self) -> None:
        """重置 Hyprland DPMS 与空闲计时器（仅用于长休眠保活）。"""
        if self.dry_run:
            return
        subprocess.run(
            ["hyprctl", "dispatch", 'hl.dsp.dpms({ action = "on" })'],
            env=_hyprland_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if self.device is not None:
            pos = get_hyprland_cursor_pos()
            if pos is not None:
                self.device.move(max(0, pos[0] - 1), pos[1])
                time.sleep(0.02)
                self.device.move(pos[0], pos[1])

    def close(self) -> None:
        if self.device is not None:
            self.device.close()
            self.device = None
