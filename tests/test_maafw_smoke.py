"""MaaFramework 离线端到端烟雾测试（MockController + 真实 Resource + Pipeline）。"""

from pathlib import Path

from maa_ap.app import MaaAPApp
from maa_ap.controllers import MockController


def test_daily_routine_pipeline_smoke(tmp_path: Path):
    controller = MockController()
    app = MaaAPApp(controller=controller, log_dir=tmp_path / "debug")
    try:
        assert app.run_task("DailyRoutine") is True
        assert ("connect",) in controller.events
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
