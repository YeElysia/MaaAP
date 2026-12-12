"""MaaAP 本机 Web GUI HTTP 服务（基于标准库 ThreadingHTTPServer，严格绑定 127.0.0.1）。"""

from __future__ import annotations

import json
import logging
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from maa_ap import __version__
from maa_ap.queue import QueueRunner

logger = logging.getLogger(__name__)

_INDEX_HTML_PATH = Path(__file__).resolve().parent / "index.html"


def _make_handler(runner: QueueRunner):
    class MaaAPGuiHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            logger.debug("GUI HTTP: " + format, *args)

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 1_048_576))
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                html_bytes = _INDEX_HTML_PATH.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html_bytes)
                return

            if self.path == "/api/config":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "version": __version__,
                        "config": runner.get_config().to_dict(),
                    },
                )
                return

            if self.path == "/api/status":
                self._send_json(HTTPStatus.OK, runner.get_status())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            try:
                if self.path == "/api/config":
                    data = self._read_json()
                    saved = runner.update_config(data)
                    self._send_json(
                        HTTPStatus.OK, {"ok": True, "config": saved.to_dict()}
                    )
                    return

                if self.path == "/api/config/reset":
                    reset = runner.reset_config()
                    self._send_json(
                        HTTPStatus.OK, {"ok": True, "config": reset.to_dict()}
                    )
                    return

                if self.path == "/api/run":
                    data = self._read_json()
                    if data:
                        runner.update_config(data)
                    started = runner.start(blocking=False)
                    self._send_json(HTTPStatus.OK, {"ok": started})
                    return

                if self.path == "/api/run-one":
                    data = self._read_json()
                    task_id = str(data.get("task_id", "")).strip()
                    if not task_id:
                        raise ValueError("缺少 task_id 参数")
                    if isinstance(data.get("config"), dict):
                        runner.update_config(data["config"])
                    started = runner.start_single(task_id=task_id, blocking=False)
                    self._send_json(HTTPStatus.OK, {"ok": started, "task_id": task_id})
                    return

                if self.path == "/api/loop/start":
                    data = self._read_json()
                    if data:
                        runner.update_config(data)
                    started = runner.start_loop(blocking=False)
                    self._send_json(HTTPStatus.OK, {"ok": started})
                    return

                if self.path == "/api/mode":
                    data = self._read_json()
                    mode = str(data.get("mode", "")).strip()
                    if not mode:
                        raise ValueError("缺少 mode 参数")
                    cfg = runner.set_runtime_mode(mode)
                    self._send_json(
                        HTTPStatus.OK, {"ok": True, "config": cfg.to_dict()}
                    )
                    return

                if self.path == "/api/task/mark-done":
                    data = self._read_json()
                    task_id = str(data.get("task_id", "")).strip()
                    if not task_id:
                        raise ValueError("缺少 task_id 参数")
                    cfg = runner.mark_done_now(task_id)
                    self._send_json(
                        HTTPStatus.OK, {"ok": True, "config": cfg.to_dict()}
                    )
                    return

                if self.path == "/api/task/trigger-now":
                    data = self._read_json()
                    task_id = str(data.get("task_id", "")).strip()
                    if not task_id:
                        raise ValueError("缺少 task_id 参数")
                    cfg = runner.trigger_now(task_id)
                    self._send_json(
                        HTTPStatus.OK, {"ok": True, "config": cfg.to_dict()}
                    )
                    return

                if self.path == "/api/stop":
                    runner.stop()
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return

                if self.path == "/api/logs/clear":
                    runner.clear_logs()
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return

                if self.path == "/api/daily-state/reset":
                    state = runner.reset_daily_state()
                    self._send_json(HTTPStatus.OK, {"ok": True, "daily_state": state})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            except Exception as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}
                )

    return MaaAPGuiHandler


def create_gui_server(
    runner: QueueRunner,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """创建仅绑定本机回环地址的 GUI HTTP 服务器（port=0 时由系统分配空闲端口）。"""
    handler_cls = _make_handler(runner)
    return ThreadingHTTPServer((host, port), handler_cls)


def run_gui_server(
    runner: QueueRunner,
    port: int = 8765,
    open_browser: bool = True,
) -> None:
    server = create_gui_server(runner=runner, host="127.0.0.1", port=port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    logger.info("MaaAP 管理界面已启动: %s（按 Ctrl+C 退出）", url)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("正在关闭 MaaAP 管理界面...")
    finally:
        runner.stop()
        server.server_close()
