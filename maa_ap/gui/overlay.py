"""游戏画面空白处轻量悬浮提示窗（OSD Overlay）。

基于 Python 标准库 tkinter 实现无边框、半透明、置顶、不抢焦点的状态小条，
在自动磨坊、自动做料理或 ALAS 自动循环待机期间实时显示当前任务与进度。
运行在独立子进程中，避免阻塞或干扰主任务线程与游戏键鼠焦点。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_HUD_QML_PATH = Path(__file__).resolve().parent / "hud.qml"


def _detect_game_window_info(window_keyword: str = "azurpromilia") -> tuple[int, int, int, int, str] | None:
    """在 Hyprland 下定位游戏窗口 (x, y, w, h, monitor_name)，失败则返回 None。"""
    try:
        from maa_ap.controllers.hyprland_uinput import _hyprland_env

        env = _hyprland_env()
        out = subprocess.check_output(["hyprctl", "clients", "-j"], env=env, text=True, timeout=2.0)
        clients = json.loads(out)
        monitors = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], env=env, text=True, timeout=2.0))
        mon_map = {int(m["id"]): str(m["name"]) for m in monitors if "id" in m and "name" in m}
        kw = window_keyword.lower()
        for c in clients:
            hay = f"{c.get('class', '')} {c.get('initialClass', '')} {c.get('title', '')}".lower()
            if kw in hay:
                ax, ay = c.get("at", [0, 0])
                sw, sh = c.get("size", [1920, 1080])
                mon_id = c.get("monitor")
                mon_name = mon_map.get(int(mon_id), "") if mon_id is not None else ""
                return int(ax), int(ay), int(sw), int(sh), mon_name
    except Exception as exc:
        logger.debug("检测游戏窗口位置失败: %s", exc)
    return None


def _compute_hud_pos(gx: int, gy: int, gw: int, gh: int, position: str, win_w: int = 360, win_h: int = 58) -> tuple[int, int]:
    if position == "top_right":
        return gx + max(16, gw - win_w - 24), gy + 78
    if position == "bottom_left":
        return gx + 24, gy + max(24, gh - win_h - 68)
    # 默认 top_center：游戏顶部中央空白区，避开左上小地图和右上快捷键
    return gx + max(16, (gw - win_w) // 2), gy + 14


def _pin_hud_on_hyprland(hud_pid: int, ws_id: int | None, px: int, py: int) -> None:
    """在 Hyprland 下将悬浮窗静默移至游戏工作区、精确定位并置顶（不抢游戏焦点）。"""
    try:
        from maa_ap.controllers.hyprland_uinput import _hyprland_env

        env = _hyprland_env()
        # 等待 tkinter 窗口被 Hyprland 映射
        for _ in range(15):
            out = subprocess.check_output(["hyprctl", "clients", "-j"], env=env, text=True, timeout=1.5)
            clients = json.loads(out)
            if any(int(c.get("pid", -1)) == hud_pid for c in clients):
                break
            time.sleep(0.1)
        if ws_id is not None:
            subprocess.run(
                ["hyprctl", "dispatch", "movetoworkspacesilent", f"{ws_id},pid:{hud_pid}"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
        subprocess.run(
            ["hyprctl", "dispatch", "movewindowpixel", f"exact {px} {py},pid:{hud_pid}"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        subprocess.run(
            ["hyprctl", "dispatch", "pin", f"pid:{hud_pid}"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
    except Exception as exc:
        logger.debug("Hyprland 置顶悬浮窗失败: %s", exc)


class GameOverlayHUD:
    """管理独立子进程中的游戏 OSD 悬浮提示条（主进程通过 JSON 文件无锁更新文本）。"""

    def __init__(self, window_keyword: str = "azurpromilia", position: str = "top_center"):
        self.window_keyword = window_keyword
        self.position = position
        self._state_file = Path(tempfile.gettempdir()) / f"maa_ap_hud_{os.getpid()}.json"
        self._proc: subprocess.Popen[str] | None = None

    def start(self, title: str = "MaaAP", detail: str = "准备就绪", accent: str = "#38bdf8") -> bool:
        self.update(title=title, detail=detail, accent=accent, visible=True)
        if self._proc is not None and self._proc.poll() is None:
            return True

        from maa_ap.controllers.hyprland_uinput import _hyprland_env

        env = _hyprland_env()
        if not env.get("DISPLAY"):
            env["DISPLAY"] = ":0"
        info = _detect_game_window_info(self.window_keyword)
        mon_name = info[4] if info else ""

        # 优先使用 Quickshell 原生 Wayland Overlay 层（MangoHud 风格、全屏置顶、完全鼠标穿透）
        qs_bin = shutil.which("quickshell") or (
            str(Path.home() / ".nix-profile" / "bin" / "quickshell")
            if (Path.home() / ".nix-profile" / "bin" / "quickshell").exists()
            else None
        )
        if qs_bin and _HUD_QML_PATH.exists() and env.get("WAYLAND_DISPLAY"):
            qs_env = env.copy()
            qs_env["MAAAP_HUD_STATE"] = str(self._state_file)
            qs_env["MAAAP_HUD_MONITOR"] = mon_name
            qs_env["MAAAP_HUD_POS"] = self.position
            try:
                self._proc = subprocess.Popen(
                    [qs_bin, "-p", str(_HUD_QML_PATH)],
                    env=qs_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                return True
            except Exception as exc:
                logger.debug("启动 Quickshell Overlay 失败，回退 tkinter: %s", exc)

        rect_arg = f"{info[0]},{info[1]},{info[2]},{info[3]}" if info else ""
        try:
            self._proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "maa_ap.gui.overlay",
                    str(self._state_file),
                    self.position,
                    rect_arg,
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            return True
        except Exception as exc:
            logger.debug("启动游戏悬浮提示窗失败（不影响主任务运行）: %s", exc)
            self._proc = None
            return False

    def update(
        self,
        title: str,
        detail: str = "",
        accent: str = "#38bdf8",
        visible: bool = True,
    ) -> None:
        payload: dict[str, Any] = {
            "title": title,
            "detail": detail,
            "accent": accent,
            "visible": visible,
            "ts": time.time(),
        }
        try:
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._state_file)
        except Exception:
            pass

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        try:
            if self._state_file.exists():
                self._state_file.unlink()
        except Exception:
            pass


def _run_overlay_process(state_path: Path, position: str, rect_str: str) -> None:
    """独立子进程入口：渲染无边框半透明置顶小条并定时读取状态文件刷新。"""
    import tkinter as tk

    root = tk.Tk()
    root.title("MaaAP HUD")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.86)
    except Exception:
        pass
    root.configure(bg="#111827")

    win_w, win_h = 360, 58
    if rect_str:
        gx, gy, gw, gh = (int(x) for x in rect_str.split(","))
    else:
        gx, gy = 0, 0
        gw, gh = root.winfo_screenwidth(), root.winfo_screenheight()

    px, py = _compute_hud_pos(gx, gy, gw, gh, position, win_w, win_h)
    root.geometry(f"{win_w}x{win_h}+{px}+{py}")

    bar = tk.Frame(root, bg="#38bdf8", width=4)
    bar.pack(side="left", fill="y")

    content = tk.Frame(root, bg="#111827", padx=10, pady=6)
    content.pack(side="left", fill="both", expand=True)

    title_lbl = tk.Label(
        content,
        text="MaaAP 运行中",
        fg="#f8fafc",
        bg="#111827",
        font=("Noto Sans CJK SC", 10, "bold"),
        anchor="w",
    )
    title_lbl.pack(fill="x")

    detail_lbl = tk.Label(
        content,
        text="正在初始化...",
        fg="#94a3b8",
        bg="#111827",
        font=("Noto Sans CJK SC", 9),
        anchor="w",
    )
    detail_lbl.pack(fill="x")

    def _poll() -> None:
        if not state_path.exists():
            root.destroy()
            return
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if not data.get("visible", True):
                root.withdraw()
            else:
                root.deiconify()
                title_lbl.config(text=str(data.get("title", "MaaAP"))[:36])
                detail_lbl.config(text=str(data.get("detail", ""))[:44])
                bar.config(bg=str(data.get("accent", "#38bdf8")))
        except Exception:
            pass
        root.after(400, _poll)

    root.after(100, _poll)
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) >= 2:
        _run_overlay_process(
            Path(sys.argv[1]),
            sys.argv[2] if len(sys.argv) >= 3 else "top_center",
            sys.argv[3] if len(sys.argv) >= 4 else "",
        )
