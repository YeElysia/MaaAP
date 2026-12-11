"""MaaAP 本机 Web GUI 模块（仅监听 127.0.0.1）。"""

from .server import create_gui_server, run_gui_server

__all__ = ["create_gui_server", "run_gui_server"]
