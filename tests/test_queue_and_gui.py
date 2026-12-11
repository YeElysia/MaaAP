"""任务队列顺序管理、配置持久化与本地 Web GUI API 单元测试。"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

from maa_ap.gui import create_gui_server
from maa_ap.queue import QueueRunner, load_queue_config, save_queue_config


def test_queue_config_order_persistence(tmp_path: Path):
    cfg_file = tmp_path / "user_config.json"
    cfg = load_queue_config(cfg_file)
    assert [t.id for t in cfg.tasks[:3]] == ["ReturnHomeMenu", "DailyClaim", "HomeDaily"]

    # 自定义调换顺序：把 HomeDaily 放到第一位
    cfg.tasks[0], cfg.tasks[2] = cfg.tasks[2], cfg.tasks[0]
    cfg.controller = "mock"
    cfg.dry_run = True
    save_queue_config(cfg, cfg_file)

    reloaded = load_queue_config(cfg_file)
    assert reloaded.tasks[0].id == "HomeDaily"
    assert reloaded.tasks[2].id == "ReturnHomeMenu"
    assert reloaded.controller == "mock"
    assert reloaded.dry_run is True


def test_queue_runner_executes_in_custom_order(tmp_path: Path):
    cfg_file = tmp_path / "user_config.json"
    runner = QueueRunner(config_path=cfg_file)
    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = True
    # 仅启用 HomeDaily -> DailyClaim，并自定义顺序为先 HomeDaily 后 DailyClaim
    ordered = []
    for tid in ("HomeDaily", "DailyClaim"):
        item = next(t for t in cfg.tasks if t.id == tid)
        item.enabled = True
        ordered.append(item)
    for t in cfg.tasks:
        if t.id not in ("HomeDaily", "DailyClaim"):
            t.enabled = False
            ordered.append(t)
    cfg.tasks = ordered
    runner.update_config(cfg.to_dict())

    assert runner.start(blocking=True) is True
    st = runner.get_status()
    assert st["running"] is False
    assert st["task_statuses"]["HomeDaily"] == "done"
    assert st["task_statuses"]["DailyClaim"] == "done"
    assert st["task_statuses"]["MillAuto"] == "disabled"

    # 验证日志中 HomeDaily 确实先于 DailyClaim 执行
    joined = "\n".join(st["logs"])
    assert joined.index("开始任务: 家园中枢全套日常") < joined.index("开始任务: 每日收菜")


def test_gui_http_api_roundtrip(tmp_path: Path):
    cfg_file = tmp_path / "user_config.json"
    runner = QueueRunner(config_path=cfg_file)
    server = create_gui_server(runner=runner, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
        assert "MaaAP — 家园与日常自动化调度台" in html

        data = json.loads(urllib.request.urlopen(f"{base}/api/config").read().decode("utf-8"))
        cfg = data["config"]
        cfg["controller"] = "mock"
        cfg["dry_run"] = True
        for t in cfg["tasks"]:
            t["enabled"] = t["id"] == "HomeDaily"

        req = urllib.request.Request(
            f"{base}/api/run",
            data=json.dumps(cfg).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        run_res = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
        assert run_res["ok"] is True

        deadline = time.time() + 20.0
        while time.time() < deadline:
            st = json.loads(urllib.request.urlopen(f"{base}/api/status").read().decode("utf-8"))
            if not st["running"] and st["finished_at"] is not None:
                assert st["task_statuses"]["HomeDaily"] == "done"
                break
            time.sleep(0.2)
        else:
            raise AssertionError("GUI 队列执行超时未完成")

        # 测试单任务即点即跑 API (/api/run-one)
        req_one = urllib.request.Request(
            f"{base}/api/run-one",
            data=json.dumps({"task_id": "SeedShop", "config": cfg}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        one_res = json.loads(urllib.request.urlopen(req_one).read().decode("utf-8"))
        assert one_res["ok"] is True and one_res["task_id"] == "SeedShop"
        deadline = time.time() + 20.0
        while time.time() < deadline:
            st = json.loads(urllib.request.urlopen(f"{base}/api/status").read().decode("utf-8"))
            if not st["running"] and st["task_statuses"].get("SeedShop") == "done":
                break
            time.sleep(0.2)
        else:
            raise AssertionError("GUI 单任务执行超时未完成")
    finally:
        server.shutdown()
        server.server_close()
