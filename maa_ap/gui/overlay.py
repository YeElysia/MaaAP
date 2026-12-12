"""游戏画面空白处轻量常驻悬浮提示条（MangoHud 风格单行 OSD，零游戏注入）。

跨平台分层策略（严格纯外部窗口/图层，不注入 Vulkan/OpenGL/DLL）：
1. Linux Wayland（首选，通用发行版自带）：系统 Python3 + GTK3 + libgtk-layer-shell.so.0
   挂载在 zwlr_layer_shell_v1 的 OVERLAY 层（全屏游戏之上），空输入区 100% 鼠标穿透、不抢焦点；
2. Linux Wayland（备选）：Quickshell 原生 WlrLayer.Overlay（默认开启 QT_QUICK_BACKEND=software 兼容 NVIDIA + Nix）；
3. Windows / 纯 X11：标准库 tkinter 单行 26px 状态条 + ctypes 原生穿透（Win32 WS_EX_TRANSPARENT / X11 XShape）；
4. 兜底：若 Wayland 环境未安装任何 Layer-Shell 组件，在关键状态变化时回退 notify-send 原地替换通知。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_HUD_QML_PATH = Path(__file__).resolve().parent / "hud.qml"


def _detect_game_window_info(
    window_keyword: str = "azurpromilia",
) -> tuple[int, int, int, int, str] | None:
    """在 Hyprland 下定位游戏窗口 (x, y, w, h, monitor_name)，失败则返回 None。"""
    try:
        from maa_ap.controllers.hyprland_uinput import _hyprland_env

        env = _hyprland_env()
        out = subprocess.check_output(
            ["hyprctl", "clients", "-j"], env=env, text=True, timeout=2.0
        )
        clients = json.loads(out)
        monitors = json.loads(
            subprocess.check_output(
                ["hyprctl", "monitors", "-j"], env=env, text=True, timeout=2.0
            )
        )
        mon_map = {
            int(m["id"]): str(m["name"]) for m in monitors if "id" in m and "name" in m
        }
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


def _compute_hud_pos(
    gx: int,
    gy: int,
    gw: int,
    gh: int,
    position: str,
    win_w: int = 380,
    win_h: int = 26,
) -> tuple[int, int]:
    if position == "top_right":
        return gx + max(16, gw - win_w - 16), gy + 72
    if position == "bottom_left":
        return gx + 16, gy + max(16, gh - win_h - 54)
    # 默认 top_center：单行 26px 紧贴顶部 (y=4..30)，避开左上 MangoHud/小地图、右上快捷键与 y>=42 的页签识别区
    return gx + max(16, (gw - win_w) // 2), gy + 4


def _is_hyprland_layer_mounted(
    env: dict[str, str], namespace: str = "maaap-hud"
) -> bool:
    """检查 Hyprland Wayland 图层树中是否已成功挂载指定 namespace 的 Layer-Shell 图层。"""
    if not shutil.which("hyprctl"):
        return True
    try:
        out = subprocess.check_output(
            ["hyprctl", "layers", "-j"], env=env, text=True, timeout=1.5
        )
        return (
            f'"namespace": "{namespace}"' in out or f'"namespace":"{namespace}"' in out
        )
    except Exception:
        return True


def _wait_hyprland_layer(
    proc: subprocess.Popen[str],
    env: dict[str, str],
    namespace: str = "maaap-hud",
    timeout_sec: float = 1.6,
) -> bool:
    """等待子进程在 Hyprland 上真实创建出 Overlay 图层；若进程提前退出或超时未建出图层则返回 False。"""
    if not shutil.which("hyprctl"):
        time.sleep(0.25)
        return proc.poll() is None
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        if _is_hyprland_layer_mounted(env, namespace=namespace):
            return True
        time.sleep(0.1)
    return False


@lru_cache(maxsize=1)
def _find_gtk_layer_python(wayland_display: str, xdg_runtime_dir: str) -> str | None:
    """探测具备 GTK3 + cairo + libgtk-layer-shell.so.0 的 Python3 解释器路径（结果进程内缓存）。"""
    if not wayland_display:
        return None
    probe_code = (
        "import ctypes, gi; "
        "gi.require_version('Gtk', '3.0'); gi.require_version('Gdk', '3.0'); "
        "import cairo; from gi.repository import Gtk, Gdk; "
        "lib = ctypes.CDLL('libgtk-layer-shell.so.0'); "
        "lib.gtk_layer_is_supported.restype = ctypes.c_bool; "
        "raise SystemExit(0 if lib.gtk_layer_is_supported() else 1)"
    )
    candidates: list[str] = []
    for cand in (sys.executable, "/usr/bin/python3", shutil.which("python3") or ""):
        if cand and os.path.exists(cand) and cand not in candidates:
            candidates.append(cand)

    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = wayland_display
    if xdg_runtime_dir:
        env["XDG_RUNTIME_DIR"] = xdg_runtime_dir
    env["GDK_BACKEND"] = "wayland"

    for py_bin in candidates:
        try:
            res = subprocess.run(
                [py_bin, "-c", probe_code],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
            if res.returncode == 0:
                return py_bin
        except Exception:
            continue
    return None


class GameOverlayHUD:
    """管理独立子进程中的游戏 OSD 悬浮提示条（主进程通过原子替换 JSON 文件无锁更新文本）。"""

    def __init__(
        self, window_keyword: str = "azurpromilia", position: str = "top_center"
    ):
        self.window_keyword = window_keyword
        self.position = position
        self.backend: str = "none"
        self._state_file = (
            Path(tempfile.gettempdir()) / f"maa_ap_hud_{os.getpid()}.json"
        )
        self._proc: subprocess.Popen[str] | None = None
        self._last_notify_key: tuple[str, str] | None = None

    def _build_runtime_env(self) -> dict[str, str]:
        if sys.platform.startswith("linux"):
            try:
                from maa_ap.controllers.hyprland_uinput import _hyprland_env

                env = _hyprland_env()
            except Exception:
                env = os.environ.copy()
            if not env.get("DISPLAY"):
                env["DISPLAY"] = ":0"
            return env
        return os.environ.copy()

    def start(
        self, title: str = "MaaAP", detail: str = "准备就绪", accent: str = "#38bdf8"
    ) -> bool:
        self.update(title=title, detail=detail, accent=accent, visible=True)
        if self._proc is not None and self._proc.poll() is None:
            return True

        env = self._build_runtime_env()
        info = (
            _detect_game_window_info(self.window_keyword)
            if sys.platform.startswith("linux")
            else None
        )
        rect_arg = f"{info[0]},{info[1]},{info[2]},{info[3]}" if info else ""
        mon_name = info[4] if info else ""
        mon_desc = f"{mon_name or 'auto'} ({rect_arg or 'fullscreen'})"

        # 1. Linux Wayland 首选：GTK3 + libgtk-layer-shell.so.0（系统自带、CPU Cairo 渲染、100% 穿透）
        wayland_display = env.get("WAYLAND_DISPLAY", "")
        if sys.platform.startswith("linux") and wayland_display:
            gtk_py = _find_gtk_layer_python(
                wayland_display, env.get("XDG_RUNTIME_DIR", "")
            )
            if gtk_py:
                gtk_env = env.copy()
                gtk_env["GDK_BACKEND"] = "wayland"
                try:
                    proc = subprocess.Popen(
                        [
                            gtk_py,
                            str(Path(__file__).resolve()),
                            "--gtk-layer",
                            str(self._state_file),
                            self.position,
                            rect_arg,
                        ],
                        env=gtk_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    if _wait_hyprland_layer(
                        proc, gtk_env, namespace="maaap-hud", timeout_sec=1.6
                    ):
                        self._proc = proc
                        self.backend = "gtk-layer-shell"
                        logger.info(
                            "游戏悬浮提示条已启动: backend=gtk-layer-shell | monitor=%s | pos=%s",
                            mon_desc,
                            self.position,
                        )
                        return True
                    err_msg = self._terminate_failed_proc(proc)
                    logger.warning(
                        "GTK Layer-Shell 图层未就绪，尝试备选后端: %s",
                        err_msg or "layer timeout",
                    )
                except Exception as exc:
                    logger.warning(
                        "启动 GTK Layer-Shell 悬浮条异常，尝试备选后端: %s", exc
                    )

            # 2. Linux Wayland 备选：Quickshell（强制默认 software 渲染规避 Nix + NVIDIA EGL 失败）
            qs_bin = shutil.which("quickshell") or (
                str(Path.home() / ".nix-profile" / "bin" / "quickshell")
                if (Path.home() / ".nix-profile" / "bin" / "quickshell").exists()
                else None
            )
            if qs_bin and _HUD_QML_PATH.exists():
                qs_env = env.copy()
                qs_env["MAAAP_HUD_STATE"] = str(self._state_file)
                qs_env["MAAAP_HUD_MONITOR"] = mon_name
                qs_env["MAAAP_HUD_POS"] = self.position
                if not os.environ.get("MAAAP_QS_HARDWARE_GL"):
                    qs_env.setdefault("QT_QUICK_BACKEND", "software")
                try:
                    proc = subprocess.Popen(
                        [qs_bin, "-p", str(_HUD_QML_PATH)],
                        env=qs_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    if _wait_hyprland_layer(
                        proc, qs_env, namespace="maaap-hud", timeout_sec=1.8
                    ):
                        self._proc = proc
                        self.backend = "quickshell"
                        logger.info(
                            "游戏悬浮提示条已启动: backend=quickshell(software) | monitor=%s | pos=%s",
                            mon_desc,
                            self.position,
                        )
                        return True
                    err_msg = self._terminate_failed_proc(proc)
                    logger.warning(
                        "Quickshell 图层未就绪，降级系统通知: %s",
                        err_msg or "layer timeout",
                    )
                except Exception as exc:
                    logger.warning("启动 Quickshell 悬浮条异常，降级系统通知: %s", exc)

            # Wayland 下绝不回退无穿透的 XWayland tkinter（会破坏独占全屏并拦截顶部鼠标点击）
            if shutil.which("notify-send"):
                self.backend = "notify-send"
                logger.info(
                    "未检测到可用 Wayland Layer-Shell 后端，悬浮提醒降级为 notify-send 状态通知"
                )
                self._emit_notification_if_needed(
                    title=title, detail=detail, accent=accent, visible=True
                )
                return True
            self.backend = "none"
            return False

        # 3. Windows / 纯 X11：tkinter 单行极简条 + 原生点击穿透
        try:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "maa_ap.gui.overlay",
                    "--tk",
                    str(self._state_file),
                    self.position,
                    rect_arg,
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.25)
            if proc.poll() is None:
                self._proc = proc
                self.backend = (
                    "win32-tkinter" if sys.platform == "win32" else "x11-tkinter"
                )
                logger.info(
                    "游戏悬浮提示条已启动: backend=%s | pos=%s",
                    self.backend,
                    self.position,
                )
                return True
            err_msg = self._terminate_failed_proc(proc)
            logger.warning("启动 tkinter 悬浮提示条失败: %s", err_msg)
        except Exception as exc:
            logger.warning("启动游戏悬浮提示窗失败（不影响主任务运行）: %s", exc)
        self._proc = None
        self.backend = "none"
        return False

    @staticmethod
    def _terminate_failed_proc(proc: subprocess.Popen[str]) -> str:
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            if proc.stderr is not None:
                raw = proc.stderr.read()
                lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
                return " | ".join(lines[-3:])[:240]
        except Exception:
            pass
        return ""

    def _emit_notification_if_needed(
        self, title: str, detail: str, accent: str, visible: bool
    ) -> None:
        if self.backend != "notify-send" or not visible:
            return
        # 仅在主状态切换时发通知，忽略后台每秒倒计时刷新，避免刷屏
        key = (title, accent)
        if key == self._last_notify_key:
            return
        self._last_notify_key = key
        try:
            subprocess.Popen(
                [
                    "notify-send",
                    "-a",
                    "MaaAP",
                    "-t",
                    "4000",
                    "-h",
                    "string:x-canonical-private-synchronous:maa-ap",
                    title,
                    detail,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass

    def update(
        self,
        title: str,
        detail: str = "",
        accent: str = "#38bdf8",
        visible: bool = True,
        lines: list[dict[str, str] | str] | None = None,
    ) -> None:
        norm_lines: list[dict[str, str]] = []
        for entry in (lines or [])[:4]:  # 首行标题 + 最多 4 行子条目 = 最多 5 行
            if isinstance(entry, dict):
                txt = str(entry.get("text", "")).strip()
                col = str(entry.get("color", "#cbd5e1")).strip() or "#cbd5e1"
            else:
                txt = str(entry).strip()
                col = "#cbd5e1"
            if txt:
                norm_lines.append({"text": txt[:68], "color": col})

        payload: dict[str, Any] = {
            "tag": "MaaAP",
            "title": title,
            "detail": detail,
            "accent": accent,
            "visible": visible,
            "lines": norm_lines,
            "ts": time.time(),
        }
        try:
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._state_file)
        except Exception:
            pass
        self._emit_notification_if_needed(
            title=title, detail=detail, accent=accent, visible=visible
        )

    def stop(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stderr is not None:
                    self._proc.stderr.close()
            except Exception:
                pass
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        self.backend = "none"
        self._last_notify_key = None
        try:
            if self._state_file.exists():
                self._state_file.unlink()
        except Exception:
            pass


def _run_gtk_layer_overlay_process(
    state_path: Path, position: str, rect_str: str
) -> None:
    """Wayland 原生 Layer-Shell 子进程入口（基于系统 GTK3 + libgtk-layer-shell.so.0）。"""
    import cairo  # type: ignore[import-not-found]
    import gi  # type: ignore[import-not-found]

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk  # type: ignore[import-not-found]

    ctypes.pythonapi.PyCapsule_GetPointer.restype = ctypes.c_void_p
    ctypes.pythonapi.PyCapsule_GetPointer.argtypes = [ctypes.py_object, ctypes.c_char_p]

    def _gobj_ptr(obj: Any) -> int:
        return int(ctypes.pythonapi.PyCapsule_GetPointer(obj.__gpointer__, None))

    lib = ctypes.CDLL("libgtk-layer-shell.so.0")
    lib.gtk_layer_is_supported.restype = ctypes.c_bool
    if not lib.gtk_layer_is_supported():
        raise RuntimeError("当前合成器不支持 zwlr_layer_shell_v1")

    lib.gtk_layer_init_for_window.argtypes = [ctypes.c_void_p]
    lib.gtk_layer_set_layer.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.gtk_layer_set_namespace.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    lib.gtk_layer_set_exclusive_zone.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.gtk_layer_set_keyboard_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.gtk_layer_set_monitor.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.gtk_layer_set_anchor.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_bool]
    lib.gtk_layer_set_margin.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]

    # GtkLayerShell 枚举常量（gtk-layer-shell.h ABI 稳定值）
    EDGE_LEFT, EDGE_RIGHT, EDGE_TOP, EDGE_BOTTOM = 0, 1, 2, 3
    LAYER_OVERLAY = 3
    KEYBOARD_NONE = 0

    win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    win.set_title("MaaAP HUD")
    win.set_decorated(False)
    win.set_resizable(False)
    win.set_accept_focus(False)
    win.set_focus_on_map(False)
    win.set_app_paintable(True)

    screen = win.get_screen()
    visual = screen.get_rgba_visual()
    if visual is not None and screen.is_composited():
        win.set_visual(visual)

    wp = _gobj_ptr(win)
    lib.gtk_layer_init_for_window(wp)
    lib.gtk_layer_set_layer(wp, LAYER_OVERLAY)
    lib.gtk_layer_set_namespace(wp, b"maaap-hud")
    # exclusive_zone = -1：忽略 waybar 等预留区，严格贴物理屏幕顶边 4px，绝不下移触碰游戏 UI 识别区
    lib.gtk_layer_set_exclusive_zone(wp, -1)
    lib.gtk_layer_set_keyboard_mode(wp, KEYBOARD_NONE)

    disp = Gdk.Display.get_default()
    if rect_str and disp is not None:
        try:
            gx, gy, gw, gh = (int(x) for x in rect_str.split(","))
            mon = disp.get_monitor_at_point(gx + gw // 2, gy + gh // 2)
            if mon is not None:
                lib.gtk_layer_set_monitor(wp, _gobj_ptr(mon))
        except Exception:
            pass

    if position == "bottom_left":
        lib.gtk_layer_set_anchor(wp, EDGE_BOTTOM, True)
        lib.gtk_layer_set_anchor(wp, EDGE_LEFT, True)
        lib.gtk_layer_set_margin(wp, EDGE_BOTTOM, 54)
        lib.gtk_layer_set_margin(wp, EDGE_LEFT, 16)
    elif position == "top_right":
        lib.gtk_layer_set_anchor(wp, EDGE_TOP, True)
        lib.gtk_layer_set_anchor(wp, EDGE_RIGHT, True)
        lib.gtk_layer_set_margin(wp, EDGE_TOP, 72)
        lib.gtk_layer_set_margin(wp, EDGE_RIGHT, 16)
    else:
        # top_center：仅锚定 TOP 时 wlr-layer-shell 原生在目标显示器顶部水平居中
        lib.gtk_layer_set_anchor(wp, EDGE_TOP, True)
        lib.gtk_layer_set_margin(wp, EDGE_TOP, 4)

    css = Gtk.CssProvider()
    css.load_from_data(
        b"""
        window {
            background-color: transparent;
        }
        .hud-pill {
            background-color: rgba(13, 18, 26, 0.82);
            border: 1px solid rgba(255, 255, 255, 0.12);
            border-radius: 5px;
            padding: 3px 10px;
        }
        .hud-tag {
            color: #4ade80;
            font-family: "JetBrains Mono", "Maple Mono NF", monospace;
            font-size: 12px;
            font-weight: 700;
        }
        .hud-sep {
            color: #64748b;
            font-family: "JetBrains Mono", monospace;
            font-size: 12px;
            margin-left: 6px;
            margin-right: 6px;
        }
        .hud-state {
            font-family: "Noto Sans CJK SC", "LXGW WenKai Mono Screen", sans-serif;
            font-size: 12px;
            font-weight: 700;
        }
        .hud-detail {
            color: #f1f5f9;
            font-family: "Noto Sans CJK SC", "LXGW WenKai Mono Screen", sans-serif;
            font-size: 12px;
        }
        .hud-subline {
            font-family: "Noto Sans CJK SC", "LXGW WenKai Mono Screen", "JetBrains Mono", sans-serif;
            font-size: 11px;
            margin-top: 1px;
        }
        """
    )
    Gtk.StyleContext.add_provider_for_screen(
        screen,
        css,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )

    pill = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
    pill.get_style_context().add_class("hud-pill")

    header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

    tag_lbl = Gtk.Label(label="MaaAP")
    tag_lbl.get_style_context().add_class("hud-tag")

    sep1_lbl = Gtk.Label(label="|")
    sep1_lbl.get_style_context().add_class("hud-sep")

    state_lbl = Gtk.Label()
    state_lbl.get_style_context().add_class("hud-state")
    state_lbl.set_markup('<span foreground="#38bdf8" weight="bold">运行中</span>')

    sep2_lbl = Gtk.Label(label="|")
    sep2_lbl.get_style_context().add_class("hud-sep")

    detail_lbl = Gtk.Label(label="正在初始化...")
    detail_lbl.get_style_context().add_class("hud-detail")

    for w in (tag_lbl, sep1_lbl, state_lbl, sep2_lbl, detail_lbl):
        header_row.pack_start(w, False, False, 0)
    pill.pack_start(header_row, False, False, 0)

    # 预创建最多 4 行子条目（加上首行标题共最多 5 行）
    sub_labels: list[Any] = []
    for _ in range(4):
        sl = Gtk.Label()
        sl.set_xalign(0.0)
        sl.get_style_context().add_class("hud-subline")
        sl.set_no_show_all(True)
        pill.pack_start(sl, False, False, 0)
        sub_labels.append(sl)

    win.add(pill)

    empty_region = cairo.Region()

    def _apply_click_through(*_args: Any) -> None:
        gdk_win = win.get_window()
        if gdk_win is not None:
            try:
                gdk_win.input_shape_combine_region(empty_region, 0, 0)
            except Exception:
                pass

    win.connect("realize", _apply_click_through)
    win.connect("map-event", _apply_click_through)
    win.connect("size-allocate", _apply_click_through)

    last_render_key: Any = None

    def _poll_state() -> bool:
        nonlocal last_render_key
        if not state_path.exists():
            Gtk.main_quit()
            return False
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            visible = bool(data.get("visible", True))
            tag = str(data.get("tag", "MaaAP"))[:16]
            title = str(data.get("title", "MaaAP"))[:36]
            detail = str(data.get("detail", ""))[:56]
            accent = str(data.get("accent", "#38bdf8"))
            if not accent.startswith("#") or len(accent) not in (4, 7):
                accent = "#38bdf8"
            raw_lines = data.get("lines") or []
            parsed_lines: list[tuple[str, str]] = []
            for entry in raw_lines[:4]:
                if isinstance(entry, dict):
                    t_str = str(entry.get("text", ""))[:68]
                    c_str = str(entry.get("color", "#cbd5e1"))
                else:
                    t_str = str(entry)[:68]
                    c_str = "#cbd5e1"
                if not c_str.startswith("#") or len(c_str) not in (4, 7):
                    c_str = "#cbd5e1"
                if t_str:
                    parsed_lines.append((t_str, c_str))

            cur_key = (tag, title, detail, accent, visible, tuple(parsed_lines))
            if cur_key != last_render_key:
                last_render_key = cur_key
                if not visible:
                    win.hide()
                else:
                    tag_lbl.set_text(tag)
                    esc_title = GLib.markup_escape_text(title)
                    state_lbl.set_markup(
                        f'<span foreground="{accent}" weight="bold">{esc_title}</span>'
                    )
                    if detail:
                        detail_lbl.set_text(detail)
                        sep2_lbl.show()
                        detail_lbl.show()
                    else:
                        sep2_lbl.hide()
                        detail_lbl.hide()
                    for idx, sl in enumerate(sub_labels):
                        if idx < len(parsed_lines):
                            lt, lc = parsed_lines[idx]
                            sl.set_markup(
                                f'<span foreground="{lc}">{GLib.markup_escape_text(lt)}</span>'
                            )
                            sl.show()
                        else:
                            sl.hide()
                    if not win.get_visible():
                        win.show_all()
                        if not detail:
                            sep2_lbl.hide()
                            detail_lbl.hide()
                    win.resize(1, 1)
                    _apply_click_through()
        except Exception:
            pass
        return True

    win.show_all()
    _poll_state()
    GLib.timeout_add(350, _poll_state)
    Gtk.main()


def _enable_native_click_through_tk(root: Any) -> None:
    """在 Windows 与纯 X11 下为 tkinter 无边框窗口启用鼠标点击穿透与防抢焦点。"""
    if sys.platform == "win32":
        try:
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_TOPMOST = 0x00000008
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_NOACTIVATE = 0x08000000
            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(
                hwnd,
                GWL_EXSTYLE,
                style
                | WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_NOACTIVATE,
            )
        except Exception:
            pass
    elif sys.platform.startswith("linux") and not os.environ.get("WAYLAND_DISPLAY"):
        try:
            x11 = ctypes.CDLL("libX11.so.6")
            xext = ctypes.CDLL("libXext.so.6")
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            dpy = x11.XOpenDisplay(None)
            if dpy:
                ShapeInput = 2
                ShapeSet = 0
                xext.XShapeCombineRectangles.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_ulong,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                ]
                xext.XShapeCombineRectangles(
                    dpy, int(root.winfo_id()), ShapeInput, 0, 0, None, 0, ShapeSet, 0
                )
                x11.XFlush(dpy)
                x11.XCloseDisplay(dpy)
        except Exception:
            pass


def _run_tk_overlay_process(state_path: Path, position: str, rect_str: str) -> None:
    """Windows / 纯 X11 子进程入口：单行 26px MangoHud 风格无边框半透明穿透小条。"""
    import tkinter as tk

    root = tk.Tk()
    root.title("MaaAP HUD")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    try:
        root.attributes("-alpha", 0.84)
    except Exception:
        pass
    bg = "#0d121a"
    root.configure(bg=bg)

    card = tk.Frame(
        root,
        bg=bg,
        padx=10,
        pady=3,
        highlightthickness=1,
        highlightbackground="#263040",
    )
    card.pack(fill="both", expand=True)

    row = tk.Frame(card, bg=bg)
    row.pack(fill="x", anchor="w")

    tag_lbl = tk.Label(
        row, text="MaaAP", fg="#4ade80", bg=bg, font=("Consolas", 9, "bold")
    )
    tag_lbl.pack(side="left")
    sep1_lbl = tk.Label(row, text=" | ", fg="#64748b", bg=bg, font=("Consolas", 9))
    sep1_lbl.pack(side="left")
    title_lbl = tk.Label(
        row, text="运行中", fg="#38bdf8", bg=bg, font=("Microsoft YaHei UI", 9, "bold")
    )
    title_lbl.pack(side="left")
    sep2_lbl = tk.Label(row, text=" | ", fg="#64748b", bg=bg, font=("Consolas", 9))
    sep2_lbl.pack(side="left")
    detail_lbl = tk.Label(
        row, text="正在初始化...", fg="#f1f5f9", bg=bg, font=("Microsoft YaHei UI", 9)
    )
    detail_lbl.pack(side="left")

    sub_tk_labels = [
        tk.Label(
            card,
            text="",
            fg="#cbd5e1",
            bg=bg,
            font=("Microsoft YaHei UI", 8),
            anchor="w",
        )
        for _ in range(4)
    ]

    if rect_str:
        gx, gy, gw, gh = (int(x) for x in rect_str.split(","))
    else:
        gx, gy = 0, 0
        gw, gh = root.winfo_screenwidth(), root.winfo_screenheight()

    def _relayout() -> None:
        root.update_idletasks()
        req_w = max(160, card.winfo_reqwidth())
        req_h = max(24, min(130, card.winfo_reqheight()))
        px, py = _compute_hud_pos(gx, gy, gw, gh, position, req_w, req_h)
        root.geometry(f"{req_w}x{req_h}+{px}+{py}")

    _relayout()
    root.update_idletasks()
    _enable_native_click_through_tk(root)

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
                tag_lbl.config(text=str(data.get("tag", "MaaAP"))[:16])
                title_lbl.config(
                    text=str(data.get("title", "MaaAP"))[:36],
                    fg=str(data.get("accent", "#38bdf8")),
                )
                detail = str(data.get("detail", ""))[:56]
                if detail:
                    sep2_lbl.config(text=" | ")
                    detail_lbl.config(text=detail)
                else:
                    sep2_lbl.config(text="")
                    detail_lbl.config(text="")
                raw_lines = (data.get("lines") or [])[:4]
                for idx, sl in enumerate(sub_tk_labels):
                    if idx < len(raw_lines):
                        ent = raw_lines[idx]
                        txt = (
                            str(ent.get("text", ""))
                            if isinstance(ent, dict)
                            else str(ent)
                        )
                        col = (
                            str(ent.get("color", "#cbd5e1"))
                            if isinstance(ent, dict)
                            else "#cbd5e1"
                        )
                        sl.config(text=txt[:68], fg=col)
                        sl.pack(fill="x", anchor="w")
                    else:
                        sl.pack_forget()
                _relayout()
        except Exception:
            pass
        root.after(400, _poll)

    root.after(100, _poll)
    root.mainloop()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--gtk-layer":
        _run_gtk_layer_overlay_process(
            Path(sys.argv[2]),
            sys.argv[3] if len(sys.argv) >= 4 else "top_center",
            sys.argv[4] if len(sys.argv) >= 5 else "",
        )
    elif len(sys.argv) >= 3 and sys.argv[1] == "--tk":
        _run_tk_overlay_process(
            Path(sys.argv[2]),
            sys.argv[3] if len(sys.argv) >= 4 else "top_center",
            sys.argv[4] if len(sys.argv) >= 5 else "",
        )
    elif len(sys.argv) >= 2:
        _run_tk_overlay_process(
            Path(sys.argv[1]),
            sys.argv[2] if len(sys.argv) >= 3 else "top_center",
            sys.argv[3] if len(sys.argv) >= 4 else "",
        )
