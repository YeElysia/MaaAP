"""MaaFramework 离线端到端烟雾测试（MockController + 真实 Resource + Pipeline）。"""

from pathlib import Path

from maa_ap.app import MaaAPApp
from maa_ap.controllers import MockController, create_controller
from maa_ap.tasks.commission import is_difficulty_selected, objective_yellow_ratio, parse_stamina


def test_parse_stamina():
    assert parse_stamina(["180/240"]) == 180
    assert parse_stamina(["当前体力 95 / 240"]) == 95
    assert parse_stamina(["120"]) == 120
    assert parse_stamina(["无数字"]) is None


def test_create_controller_mock():
    ctrl = create_controller("mock")
    assert isinstance(ctrl, MockController)


def test_daily_routine_pipeline_smoke(tmp_path: Path):
    controller = MockController()
    app = MaaAPApp(controller=controller, log_dir=tmp_path / "debug")
    try:
        ok = app.run_task(
            "DailyRoutine",
            pipeline_override={
                "ReturnHomeMenu": {"custom_action_param": {"max_steps": 1, "dry_run": True}},
                "DailyClaim": {"custom_action_param": {"dry_run": True}},
                "HomeDaily": {"custom_action_param": {"dry_run": True}},
            },
        )
        assert ok is True
        assert ("connect",) in controller.events
        assert any(ev[0] == "screencap" for ev in controller.events)
    finally:
        app.close()


def test_commission_daily_dry_run_smoke(tmp_path: Path):
    controller = MockController()
    app = MaaAPApp(controller=controller, log_dir=tmp_path / "debug")
    try:
        ok = app.run_task(
            "CommissionDaily",
            pipeline_override={
                "CommissionDaily": {
                    "custom_action_param": {
                        "category": "daily_material",
                        "stage_name": "银光闪闪",
                        "dry_run": True,
                    }
                }
            },
        )
        assert ok is True
        assert any(ev[0] == "screencap" for ev in controller.events)
    finally:
        app.close()


def test_clear_all_commissions_dry_run_smoke(tmp_path: Path):
    import numpy as np

    blank = np.zeros((1440, 2560, 3), dtype=np.uint8)
    assert objective_yellow_ratio(blank) == 0.0
    assert is_difficulty_selected(blank, 0) is False

    controller = MockController(frame=blank)
    app = MaaAPApp(controller=controller, log_dir=tmp_path / "debug")
    try:
        ok = app.run_task(
            "ClearAllCommissions",
            pipeline_override={
                "ClearAllCommissions": {
                    "custom_action_param": {
                        "categories": ["daily_material"],
                        "max_clears": 1,
                        "dry_run": True,
                    }
                }
            },
        )
        assert ok is True
    finally:
        app.close()


def test_mill_auto_dry_run_smoke(tmp_path: Path):
    controller = MockController()
    app = MaaAPApp(controller=controller, log_dir=tmp_path / "debug")
    try:
        ok = app.run_task(
            "MillAuto",
            pipeline_override={
                "MillAuto": {
                    "custom_action_param": {
                        "dry_run": True,
                        "keep_awake": False,
                        "max_cycles": 1,
                    }
                }
            },
        )
        assert ok is True
        assert any(ev[0] == "screencap" for ev in controller.events)
    finally:
        app.close()
