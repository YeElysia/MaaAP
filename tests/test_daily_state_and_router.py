"""测试每日完成状态持久化、加载/稳帧检测、PageGraph BFS 路由与 SeedShop 冒烟。"""

from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.request
from pathlib import Path

import numpy as np

from maa_ap.app import MaaAPApp
from maa_ap.controllers.mock_controller import MockController
from maa_ap.daily_state import DailyStateStore, game_day_key
from maa_ap.gui.server import create_gui_server
from maa_ap.navigator import PageGraph
from maa_ap.queue import QueueRunner, compute_next_run
from maa_ap.tasks.home import DEFAULT_SEED_PRIORITY, EXCLUDED_AUTO_SEEDS, HomeDailyConfig
from maa_ap.tasks.seed_shop import ALL_SEEDS, DEFAULT_BUY_SEEDS, SeedShopConfig
from maa_ap.vision.fast import is_loading_screen, wait_ui_stable


def test_alas_compute_next_run_and_loop(tmp_path: Path) -> None:
    import time

    # daily 模式：03:00 -> 当日 04:05；18:00 -> 次日 04:05
    t_early = dt.datetime(2026, 12, 11, 3, 0, 0).timestamp()
    t_late = dt.datetime(2026, 12, 11, 18, 0, 0).timestamp()
    assert dt.datetime.fromtimestamp(compute_next_run("daily", now_ts=t_early)) == dt.datetime(2026, 12, 11, 4, 5, 0)
    assert dt.datetime.fromtimestamp(compute_next_run("daily", now_ts=t_late)) == dt.datetime(2026, 12, 12, 4, 5, 0)
    assert abs(compute_next_run("interval", interval_minutes=30, now_ts=t_late) - (t_late + 1800)) < 1.0
    assert compute_next_run("manual", now_ts=t_late) == 0.0

    # ALAS 自动循环端到端：执行到期 CookAuto -> 自动推算 next_run -> 进入 waiting 待机 -> 安全停止
    runner = QueueRunner(config_path=tmp_path / "cfg.json", daily_state_path=tmp_path / "daily.json")
    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = True
    cfg.show_overlay = False
    for t in cfg.tasks:
        t.enabled = t.id == "CookAuto"
        t.schedule_mode = "interval"
        t.interval_minutes = 60
        t.next_run = 0.0
    runner.update_config(cfg.to_dict())

    assert runner.start_loop(blocking=False) is True
    deadline = time.time() + 15.0
    entered_waiting = False
    while time.time() < deadline:
        st = runner.get_status()
        if st["loop_state"] == "waiting" and st["next_wake_task_id"] == "CookAuto":
            entered_waiting = True
            assert st["task_next_runs"]["CookAuto"] > time.time() + 1800
            break
        time.sleep(0.15)
    runner.stop()
    assert entered_waiting is True

    # 等待循环线程彻底停止
    end_deadline = time.time() + 5.0
    while time.time() < end_deadline and runner.get_status()["running"]:
        time.sleep(0.1)
    assert runner.get_status()["running"] is False


def test_non_intrusive_wait_for_manual_ui(tmp_path: Path) -> None:
    import time

    runner = QueueRunner(config_path=tmp_path / "cfg_ni.json", daily_state_path=tmp_path / "daily_ni.json")
    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = True
    cfg.show_overlay = False
    cfg.wait_for_manual_ui = True
    for t in cfg.tasks:
        t.enabled = t.id == "HomeDaily"
        t.schedule_mode = "interval"
        t.interval_minutes = 60
        t.next_run = 0.0
    runner.update_config(cfg.to_dict())

    # MockController 截屏为黑屏，未处于家园中枢界面，因此应一直停留在 ready_wait 绝不抢跑
    assert runner.start_loop(blocking=False) is True
    deadline = time.time() + 10.0
    saw_ready_wait = False
    while time.time() < deadline:
        st = runner.get_status()
        if st["loop_state"] == "ready_wait" and st["ready_wait_tasks"]:
            assert st["ready_wait_tasks"][0]["id"] == "HomeDaily"
            assert st["ready_wait_tasks"][0]["ui_hint"] == "家园中枢"
            assert st["task_statuses"]["HomeDaily"] == "pending"
            saw_ready_wait = True
            break
        time.sleep(0.15)
    runner.stop()
    assert saw_ready_wait is True

    end_deadline = time.time() + 5.0
    while time.time() < end_deadline and runner.get_status()["running"]:
        time.sleep(0.1)
    assert runner.get_status()["running"] is False


def test_seed_strategy_defaults_follow_guide() -> None:
    # 栗栗花小铺默认买光除月麻外的全部 11 种
    assert "月麻种子" not in DEFAULT_BUY_SEEDS
    assert len(DEFAULT_BUY_SEEDS) == len(ALL_SEEDS) - 1 == 11
    assert SeedShopConfig.from_json("").seeds == DEFAULT_BUY_SEEDS

    # 家园种子仓库默认按金料理优先级（红茄→派派→新月薯→金麦→狼椒→玉米→包菜），且排除无用/无经验种子
    cfg = HomeDailyConfig.from_json("")
    assert cfg.seed_priority == DEFAULT_SEED_PRIORITY
    assert cfg.max_seed_slots == 8
    assert cfg.fallback_seed_auto_add is False
    assert set(cfg.seed_priority).isdisjoint(set(EXCLUDED_AUTO_SEEDS))

    # 边界夹紧测试（1..12）与字符串逗号解析
    cfg2 = HomeDailyConfig.from_json('{"seed_priority": "金麦种子,红茄种子", "max_seed_slots": 99}')
    assert cfg2.seed_priority == ("金麦种子", "红茄种子")
    assert cfg2.max_seed_slots == 12


def test_game_day_key_04am_boundary() -> None:
    before_reset = dt.datetime(2026, 12, 11, 3, 59, 59)
    after_reset = dt.datetime(2026, 12, 11, 4, 0, 1)
    assert game_day_key(before_reset, reset_hour=4) == "2026-12-10"
    assert game_day_key(after_reset, reset_hour=4) == "2026-12-11"


def test_daily_state_store_mark_rollover_and_reset(tmp_path: Path) -> None:
    store = DailyStateStore(tmp_path / "daily_state.json", reset_hour=4)
    t_before = dt.datetime(2026, 12, 11, 3, 50, 0)
    t_after = dt.datetime(2026, 12, 11, 4, 5, 0)

    store.mark_completed("DailyClaim", now=t_before)
    store.mark_completed("MillAuto", now=t_before)  # 非每日一次性任务，不应被记录

    assert store.is_completed_today("DailyClaim", now=t_before) is True
    assert store.is_completed_today("MillAuto", now=t_before) is False

    # 跨过凌晨 04:00 后自动视为新的一天
    assert store.is_completed_today("DailyClaim", now=t_after) is False

    # 手动重置
    store.mark_completed("HomeDaily", now=t_after)
    assert store.is_completed_today("HomeDaily", now=t_after) is True
    store.reset_today(now=t_after)
    assert store.is_completed_today("HomeDaily", now=t_after) is False


def test_loading_screen_and_wait_ui_stable() -> None:
    black = np.zeros((180, 320, 3), dtype=np.uint8)
    white = np.full((180, 320, 3), 252, dtype=np.uint8)
    rich = np.zeros((180, 320, 3), dtype=np.uint8)
    rich[:, :160] = (40, 120, 200)
    rich[:, 160:] = (200, 80, 40)

    assert is_loading_screen(black) is True
    assert is_loading_screen(white) is True
    assert is_loading_screen(rich) is False

    # 前两帧在加载/变化，随后连续两帧稳定
    frames = [black, white, rich, rich, rich]
    idx = {"i": 0}

    def grab() -> np.ndarray:
        i = min(idx["i"], len(frames) - 1)
        idx["i"] += 1
        return frames[i]

    stable = wait_ui_stable(grab, timeout_sec=2.0, interval_sec=0.01)
    assert np.array_equal(stable, rich)


def test_page_graph_bfs_and_navigate() -> None:
    graph = PageGraph()
    state = {"page": "title"}

    graph.add_page("title", lambda _img: state["page"] == "title")
    graph.add_page("main", lambda _img: state["page"] == "main")
    graph.add_page("home_hub", lambda _img: state["page"] == "home_hub")
    graph.add_page("shop", lambda _img: state["page"] == "shop")

    graph.link("title", "main", lambda _h: state.__setitem__("page", "main"))
    graph.link(
        "main",
        "home_hub",
        lambda _h: state.__setitem__("page", "home_hub"),
        back_action=lambda _h: state.__setitem__("page", "main"),
    )
    graph.link(
        "main",
        "shop",
        lambda _h: state.__setitem__("page", "shop"),
        back_action=lambda _h: state.__setitem__("page", "main"),
    )

    assert graph.shortest_path("title", "home_hub") == ["title", "main", "home_hub"]
    assert graph.shortest_path("shop", "home_hub") == ["shop", "main", "home_hub"]

    class _FakeHelper:
        dry_run = False

        def stopping(self) -> bool:
            return False

        def grab(self) -> np.ndarray:
            frame = np.zeros((180, 320, 3), dtype=np.uint8)
            frame[:, :160] = 60
            frame[:, 160:] = 180
            return frame

        def press_key(self, _k: str, delay: float = 0.0) -> None:
            state["page"] = "main"

    assert graph.navigate_to(_FakeHelper(), "home_hub", max_steps=5) is True
    assert state["page"] == "home_hub"


def test_seed_shop_dry_run_smoke(tmp_path: Path) -> None:
    ctrl = MockController(width=2560, height=1440)
    app = MaaAPApp(controller=ctrl, log_dir=tmp_path / "debug")
    try:
        ok = app.run_task(
            "SeedShop",
            pipeline_override={
                "SeedShop": {
                    "custom_action_param": {
                        "seeds": ["新月薯种子", "红茄种子"],
                        "dry_run": True,
                    }
                }
            },
        )
        assert ok is True
    finally:
        app.close()


def test_queue_runner_skips_completed_today_and_gui_reset(tmp_path: Path) -> None:
    cfg_path = tmp_path / "user_config.json"
    state_path = tmp_path / "daily_state.json"
    runner = QueueRunner(config_path=cfg_path, daily_state_path=state_path)

    # 预先把 DailyClaim 标记为今日已完成
    runner._daily_state.mark_completed("DailyClaim")

    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = False
    cfg.skip_completed_today = True
    for t in cfg.tasks:
        t.enabled = t.id == "DailyClaim"
    runner.update_config(cfg.to_dict())

    runner.start(blocking=True)
    status = runner.get_status()
    assert status["task_statuses"]["DailyClaim"] == "skipped_today"
    assert "DailyClaim" in status["daily_state"]["completed"]

    # 通过 GUI HTTP API 重置今日记录
    server = create_gui_server(runner=runner, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/daily-state/reset",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert payload["daily_state"]["completed"] == {}
    finally:
        server.shutdown()
        server.server_close()
