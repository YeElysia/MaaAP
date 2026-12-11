"""跨平台控制器工厂：统一支持 Linux Hyprland、Windows Win32、Android ADB 与 Mock。"""

from __future__ import annotations

import logging
import sys

from maa.controller import AdbController, Controller, Win32Controller
from maa.toolkit import Toolkit

from maa_ap.controllers.hyprland_uinput import HyprlandUInputController
from maa_ap.controllers.mock_controller import MockController

logger = logging.getLogger(__name__)


def create_controller(
    kind: str,
    window_keyword: str = "azurpromilia",
    adb_address: str | None = None,
    dry_run: bool = False,
    restore_cursor: bool = False,
) -> Controller:
    """根据平台与参数创建对应的 MaaFramework Controller。"""
    if kind == "auto":
        if sys.platform.startswith("win"):
            kind = "win32"
        else:
            kind = "hyprland"

    if kind == "hyprland":
        return HyprlandUInputController(
            window_keyword=window_keyword,
            dry_run=dry_run,
            restore_cursor=restore_cursor,
        )

    if kind == "win32":
        if not sys.platform.startswith("win"):
            raise RuntimeError("Win32Controller 仅支持在 Windows 系统上运行")
        windows = Toolkit.find_desktop_windows()
        kw = window_keyword.lower()
        matched = next(
            (w for w in windows if kw in (w.window_name or "").lower() or kw in (w.class_name or "").lower()),
            None,
        )
        if matched is None:
            raise RuntimeError(f"未找到包含 '{window_keyword}' 的 Windows 游戏窗口，请先启动游戏。")
        logger.info("已匹配 Windows 窗口: hwnd=%s title=%s", matched.hwnd, matched.window_name)
        return Win32Controller(hWnd=matched.hwnd)

    if kind == "adb":
        devices = Toolkit.find_adb_devices()
        if not devices:
            raise RuntimeError("未发现可用的 ADB 设备，请确认模拟器或手机已开启 USB 调试。")
        target = devices[0]
        if adb_address:
            found = next((d for d in devices if d.address == adb_address), None)
            if found is None:
                raise RuntimeError(f"未找到指定 ADB 设备: {adb_address}")
            target = found
        logger.info("已匹配 ADB 设备: %s (%s)", target.name, target.address)
        return AdbController(adb_path=target.adb_path, address=target.address)

    if kind == "mock":
        return MockController()

    raise ValueError(f"不支持的控制器类型: {kind}")
