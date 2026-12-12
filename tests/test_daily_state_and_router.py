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
from maa_ap.tasks.home import (
    DEFAULT_SEED_PRIORITY,
    EXCLUDED_AUTO_SEEDS,
    HomeDailyConfig,
)
from maa_ap.tasks.seed_shop import ALL_SEEDS, DEFAULT_BUY_SEEDS, SeedShopConfig
from maa_ap.vision.fast import is_loading_screen, wait_ui_stable


def test_alas_compute_next_run_and_loop(tmp_path: Path) -> None:
    import time

    # daily 模式：03:00 -> 当日 04:05；18:00 -> 次日 04:05
    t_early = dt.datetime(2026, 12, 11, 3, 0, 0).timestamp()
    t_late = dt.datetime(2026, 12, 11, 18, 0, 0).timestamp()
    assert dt.datetime.fromtimestamp(
        compute_next_run("daily", now_ts=t_early)
    ) == dt.datetime(2026, 12, 11, 4, 5, 0)
    assert dt.datetime.fromtimestamp(
        compute_next_run("daily", now_ts=t_late)
    ) == dt.datetime(2026, 12, 12, 4, 5, 0)
    assert (
        abs(
            compute_next_run("interval", interval_minutes=30, now_ts=t_late)
            - (t_late + 1800)
        )
        < 1.0
    )
    assert compute_next_run("manual", now_ts=t_late) == 0.0

    # ALAS 自动循环端到端：执行到期 CookAuto -> 自动推算 next_run -> 进入 waiting 待机 -> 安全停止
    runner = QueueRunner(
        config_path=tmp_path / "cfg.json", daily_state_path=tmp_path / "daily.json"
    )
    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = True
    cfg.show_overlay = False
    cfg.wait_for_manual_ui = False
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

    runner = QueueRunner(
        config_path=tmp_path / "cfg_ni.json",
        daily_state_path=tmp_path / "daily_ni.json",
    )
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


def test_daily_once_then_silent_takeover_rule(tmp_path: Path) -> None:
    import time
    from maa_ap.ui_trigger import detect_triggered_ui
    from maa_ap.vision.fast import load_ui_template, norm_to_rect

    # 1. 验证启动后：DailyClaim 与 SeedShop 自动执行一次并推至次日，HomeDaily 与 MillAuto 进入静默待切窗
    runner = QueueRunner(
        config_path=tmp_path / "cfg_rule.json",
        daily_state_path=tmp_path / "daily_rule.json",
    )
    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = True
    cfg.show_overlay = False
    assert cfg.wait_for_manual_ui is True  # 默认开启静默待切窗
    for t in cfg.tasks:
        t.enabled = t.id in (
            "ReturnHomeMenu",
            "DailyClaim",
            "SeedShop",
            "HomeDaily",
            "MillAuto",
        )
        t.next_run = 0.0
    runner.update_config(cfg.to_dict())

    assert runner.start_loop(blocking=False) is True
    deadline = time.time() + 20.0
    reached_silent_wait = False
    while time.time() < deadline:
        st = runner.get_status()
        if st["loop_state"] == "ready_wait":
            wait_ids = [x["id"] for x in st["ready_wait_tasks"]]
            assert wait_ids == ["HomeDaily", "MillAuto"]
            assert st["task_statuses"]["DailyClaim"] == "done"
            assert st["task_statuses"]["SeedShop"] == "done"
            assert st["task_statuses"]["HomeDaily"] == "pending"
            assert st["task_statuses"]["MillAuto"] == "pending"
            assert st["task_next_runs"]["DailyClaim"] > time.time() + 3600
            assert st["task_next_runs"]["SeedShop"] > time.time() + 3600
            reached_silent_wait = True
            break
        time.sleep(0.15)
    runner.stop()
    assert reached_silent_wait is True
    while runner.get_status()["running"]:
        time.sleep(0.05)

    # 2. 验证同一天内若 daily_state 已完成 DailyClaim 与 SeedShop（即使 next_run 被手动改成 0），重启后直接跳过不重复跑
    runner2 = QueueRunner(
        config_path=tmp_path / "cfg_rule2.json",
        daily_state_path=tmp_path / "daily_rule2.json",
    )
    runner2._daily_state.mark_completed("DailyClaim")
    runner2._daily_state.mark_completed("SeedShop")
    cfg2 = runner2.get_config()
    cfg2.controller = "mock"
    cfg2.dry_run = False
    cfg2.show_overlay = False
    for t in cfg2.tasks:
        t.enabled = t.id in ("ReturnHomeMenu", "DailyClaim", "SeedShop", "HomeDaily")
        t.next_run = 0.0
    runner2.update_config(cfg2.to_dict())

    assert runner2.start_loop(blocking=False) is True
    deadline = time.time() + 10.0
    skipped_ok = False
    while time.time() < deadline:
        st2 = runner2.get_status()
        if st2["loop_state"] == "ready_wait":
            assert st2["task_statuses"]["DailyClaim"] == "skipped_today"
            assert st2["task_statuses"]["SeedShop"] == "skipped_today"
            assert [x["id"] for x in st2["ready_wait_tasks"]] == ["HomeDaily"]
            skipped_ok = True
            break
        time.sleep(0.1)
    runner2.stop()
    assert skipped_ok is True
    while runner2.get_status()["running"]:
        time.sleep(0.05)

    # 3. 验证窗口检测：打开家园中枢时合并接管 HomeDaily + MillAuto；直接打开磨坊时仅接管 MillAuto
    hub_img = np.zeros((1440, 2560, 3), dtype=np.uint8)
    hub_tpl = load_ui_template("home_hub_building_label")
    assert hub_tpl is not None
    x1, y1, _, _ = norm_to_rect(hub_img, (0.04, 0.62, 0.22, 0.74))
    hub_img[
        y1 + 10 : y1 + 10 + hub_tpl.shape[0], x1 + 10 : x1 + 10 + hub_tpl.shape[1]
    ] = hub_tpl
    assert detect_triggered_ui(
        ["HomeDaily", "MillAuto", "CommissionDaily"], hub_img
    ) == (
        "家园中枢",
        ["HomeDaily", "MillAuto"],
    )

    mill_img = np.zeros((1440, 2560, 3), dtype=np.uint8)
    mill_tpl = load_ui_template("mill/idle_slot")
    assert mill_tpl is not None
    mx1, my1, _, _ = norm_to_rect(mill_img, (0.08, 0.48, 0.27, 0.90))
    mill_img[
        my1 + 10 : my1 + 10 + mill_tpl.shape[0], mx1 + 10 : mx1 + 10 + mill_tpl.shape[1]
    ] = mill_tpl
    assert detect_triggered_ui(["HomeDaily", "MillAuto"], mill_img) == (
        "磨坊",
        ["MillAuto"],
    )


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
    cfg2 = HomeDailyConfig.from_json(
        '{"seed_priority": "金麦种子,红茄种子", "max_seed_slots": 99}'
    )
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


def test_overlay_hud_pos_and_state_lifecycle() -> None:
    from maa_ap.gui.overlay import GameOverlayHUD, _compute_hud_pos

    # 2560x1440 右屏 (2560, 0)：单行 26px 停靠顶部中央 y=4..30，绝不触碰 y>=42 的游戏顶部页签区
    px, py = _compute_hud_pos(2560, 0, 2560, 1440, "top_center", win_w=300, win_h=26)
    assert px == 2560 + (2560 - 300) // 2
    assert py == 4
    assert py + 26 < 42

    hud = GameOverlayHUD(window_keyword="azurpromilia", position="top_center")
    try:
        hud.update(
            title="待切屏 (1项)",
            detail="切至「家园中枢」自动运行",
            accent="#f59e0b",
            visible=True,
        )
        assert hud._state_file.exists()
        saved = json.loads(hud._state_file.read_text(encoding="utf-8"))
        assert saved["tag"] == "MaaAP"
        assert saved["title"] == "待切屏 (1项)"
        assert saved["accent"] == "#f59e0b"
        assert saved["visible"] is True
    finally:
        hud.stop()
    assert not hud._state_file.exists()


def test_notify_only_mode_and_live_hot_switch(tmp_path: Path) -> None:
    import time

    runner = QueueRunner(
        config_path=tmp_path / "cfg_notify.json",
        daily_state_path=tmp_path / "daily_notify.json",
    )
    cfg = runner.get_config()
    cfg.controller = "mock"
    cfg.dry_run = True
    cfg.show_overlay = False
    cfg.notify_only = True
    for t in cfg.tasks:
        t.enabled = t.id in ("DailyClaim", "HomeDaily")
        t.next_run = 0.0
    runner.update_config(cfg.to_dict())

    server = create_gui_server(runner=runner, port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert runner.start_loop(blocking=False) is True
        deadline = time.time() + 10.0
        in_notify_wait = False
        while time.time() < deadline:
            st = runner.get_status()
            if st["loop_state"] == "notify_wait":
                assert st["runtime_mode"] == "notify_only"
                assert [x["id"] for x in st["ready_wait_tasks"]] == [
                    "DailyClaim",
                    "HomeDaily",
                ]
                # 仅提示模式下绝不自动执行（包括每日一次项 DailyClaim）
                assert st["task_statuses"]["DailyClaim"] == "pending"
                assert st["task_statuses"]["HomeDaily"] == "pending"
                in_notify_wait = True
                break
            time.sleep(0.1)
        assert in_notify_wait is True

        # 通过 HTTP API 在运行中手动核销 HomeDaily (/api/task/mark-done)
        req_done = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/task/mark-done",
            data=json.dumps({"task_id": "HomeDaily"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_done, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        # 通过 HTTP API 在运行中实时热切回「切窗接管」模式 (/api/mode)，DailyClaim 应自动完成并进入待机
        req_mode = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/mode",
            data=json.dumps({"mode": "takeover"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_mode, timeout=5) as resp:
            assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        deadline = time.time() + 15.0
        entered_waiting = False
        while time.time() < deadline:
            st = runner.get_status()
            if st["loop_state"] == "waiting":
                assert st["runtime_mode"] == "takeover"
                assert st["task_statuses"]["DailyClaim"] == "done"
                assert st["task_statuses"]["HomeDaily"] == "done"
                entered_waiting = True
                break
            time.sleep(0.15)
        assert entered_waiting is True
    finally:
        runner.stop()
        while runner.get_status()["running"]:
            time.sleep(0.05)
        server.shutdown()
        server.server_close()


def test_five_line_hud_red_dots_and_mill_dynamic_timer(
    tmp_path: Path, monkeypatch
) -> None:
    import time
    from maa_ap.gui.overlay import GameOverlayHUD
    from maa_ap.ui_trigger import detect_top_red_dots
    from maa_ap.vision.fast import load_ui_template

    # 1. 验证悬浮窗最多 5 行上限（1 行标题 + 最多 4 行子条目）
    hud = GameOverlayHUD()
    try:
        hud.update(
            title="仅提示",
            detail="测试五行上限",
            lines=[f"条目 {i}" for i in range(8)],
        )
        saved = json.loads(hud._state_file.read_text(encoding="utf-8"))
        assert len(saved["lines"]) == 4
    finally:
        hud.stop()

    # 2. 验证大世界与 ESC 主菜单下「游记(F2)」和「活跃(F5)」红点检测
    wf2 = load_ui_template("hud_world_f2")
    wf5 = load_ui_template("hud_world_f5")
    mf2 = load_ui_template("hud_menu_f2")
    mf5 = load_ui_template("hud_menu_f5")
    assert all(tpl is not None for tpl in (wf2, wf5, mf2, mf5))

    world = np.full((1440, 2560, 3), (95, 70, 45), dtype=np.uint8)
    world[105 : 105 + wf2.shape[0], 1880 : 1880 + wf2.shape[1]] = wf2
    world[105 : 105 + wf5.shape[0], 2168 : 2168 + wf5.shape[1]] = wf5
    assert detect_top_red_dots(world) == {
        "screen": "world",
        "battle_pass": False,
        "active": False,
    }

    # 点亮游记(F2) 与 活跃(F5) 橙红菱形角标 (BGR: 95, 110, 240)
    world[44:54, 1913:1923] = (95, 110, 240)
    assert detect_top_red_dots(world) == {
        "screen": "world",
        "battle_pass": True,
        "active": False,
    }
    world[44:54, 2201:2211] = (95, 110, 240)
    assert detect_top_red_dots(world) == {
        "screen": "world",
        "battle_pass": True,
        "active": True,
    }

    menu = np.full((1440, 2560, 3), (25, 25, 25), dtype=np.uint8)
    menu[90 : 90 + mf2.shape[0], 2025 : 2025 + mf2.shape[1]] = mf2
    menu[90 : 90 + mf5.shape[0], 2195 : 2195 + mf5.shape[1]] = mf5
    menu[38:49, 2067:2078] = (95, 110, 240)
    menu[38:49, 2237:2248] = (95, 110, 240)
    assert detect_top_red_dots(menu) == {
        "screen": "menu",
        "battle_pass": True,
        "active": True,
    }

    # 3. 验证磨坊按槽位真实剩余秒数动态计时（不再写死 3600 秒）以及 5 行状态拼装
    runner = QueueRunner(
        config_path=tmp_path / "cfg_mill_dyn.json",
        daily_state_path=tmp_path / "daily_mill_dyn.json",
    )
    now = time.time()
    cfg = runner.get_config()
    for t in cfg.tasks:
        if t.id == "MillAuto":
            t.enabled = True
            t.interval_minutes = 60
        elif t.id == "HomeDaily":
            t.enabled = True
            t.next_run = now + 7200
    runner.update_config(cfg.to_dict())

    import maa_ap.queue as queue_mod

    monkeypatch.setattr(
        queue_mod,
        "inspect_mill_countdown",
        lambda _img, collect_threshold=3, buffer_sec=2.0: (
            165.0,
            ["active", "active", "idle", "idle"],
            ["槽1:1分20秒", "槽2:1分23秒"],
        ),
    )
    mill_item = next(t for t in runner.get_config().tasks if t.id == "MillAuto")
    with runner._lock:
        nxt_ts = runner._apply_mill_dynamic_next_run_locked(
            mill_item, np.zeros((10, 10, 3), dtype=np.uint8)
        )
    assert 155.0 <= (nxt_ts - time.time()) <= 175.0  # 精确 ~165 秒，而非 3600 秒

    runner._observe_red_dots(world)
    lines = runner._build_hud_lines(runner.get_config())
    assert 1 <= len(lines) <= 4
    assert "游记(F2)" in lines[0]["text"] and "活跃(F5)" in lines[0]["text"]

    # 4. 验证 4 槽全满研磨中（无 idle_slot / done_slot）时依靠左上角磨坊标题模板依然能稳定识别仍在磨坊界面
    from maa_ap.ui_trigger import is_in_mill_fast
    from maa_ap.vision.fast import norm_to_rect

    mill_hdr = load_ui_template("mill_header_label")
    assert mill_hdr is not None
    full_active_mill = np.zeros((1440, 2560, 3), dtype=np.uint8)
    hx1, hy1, _, _ = norm_to_rect(full_active_mill, (0.03, 0.13, 0.12, 0.21))
    full_active_mill[
        hy1 + 10 : hy1 + 10 + mill_hdr.shape[0], hx1 + 10 : hx1 + 10 + mill_hdr.shape[1]
    ] = mill_hdr
    assert is_in_mill_fast(full_active_mill) is True
