"""MaaAP 核心运行时组装：加载 MaaFramework Resource、注册自定义动作、绑定 Controller 与 Tasker。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from maa.controller import Controller
from maa.define import LoggingLevelEnum
from maa.resource import Resource
from maa.tasker import Tasker

from maa_ap.tasks import (
    ClearAllCommissionsAction,
    CommissionDailyAction,
    CookAutoAction,
    DailyClaimAction,
    HomeDailyAction,
    LogMarkerAction,
    MillAutoAction,
    ReturnHomeAction,
    SeedShopAction,
)

logger = logging.getLogger(__name__)


def default_resource_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "resource" / "base"


class MaaAPApp:
    """封装 MaaFramework 生命周期，便于 CLI、GUI 或测试复用。"""

    def __init__(
        self,
        controller: Controller,
        resource_dir: Path | None = None,
        log_dir: Path | None = None,
        debug: bool = False,
    ):
        self.controller = controller
        self.resource_dir = (resource_dir or default_resource_dir()).resolve()
        self.log_dir = (log_dir or (Path.cwd() / "debug")).resolve()
        self.debug = debug

        self.resource = Resource()
        self.tasker = Tasker()
        self._initialized = False

    def init(self) -> None:
        if self._initialized:
            return

        self.log_dir.mkdir(parents=True, exist_ok=True)
        Tasker.set_log_dir(self.log_dir)
        Tasker.set_save_draw(self.debug)
        Tasker.set_save_on_error(True)
        Tasker.set_stdout_level(LoggingLevelEnum.Info if self.debug else LoggingLevelEnum.Warn)

        # 使用控制器原始分辨率（2560x1440 基准坐标系），避免 MaaFramework 默认缩放到 720p 导致坐标偏移
        self.controller.set_screenshot_use_raw_size(True)

        logger.info("正在连接控制器...")
        conn_job = self.controller.post_connection().wait()
        if not conn_job.succeeded:
            raise RuntimeError("控制器连接失败，请确认游戏窗口已启动或设备已就绪。")

        logger.info("正在加载资源包: %s", self.resource_dir)
        res_job = self.resource.post_bundle(self.resource_dir).wait()
        if not res_job.succeeded:
            raise RuntimeError(f"加载 MaaFramework 资源包失败: {self.resource_dir}")

        self._register_custom_components()

        if not self.tasker.bind(self.resource, self.controller):
            raise RuntimeError("Tasker 绑定 Resource 与 Controller 失败")
        if not self.tasker.inited:
            raise RuntimeError("Tasker 初始化未就绪")

        self._initialized = True
        logger.info("MaaAP 运行时初始化完成")

    def _register_custom_components(self) -> None:
        mill_tpl_dir = self.resource_dir / "image" / "mill"
        self.resource.register_custom_action("MillAuto", MillAutoAction(mill_tpl_dir))
        self.resource.register_custom_action("LogMarker", LogMarkerAction())
        self.resource.register_custom_action("ReturnHome", ReturnHomeAction())
        self.resource.register_custom_action("DailyClaim", DailyClaimAction())
        self.resource.register_custom_action("HomeDaily", HomeDailyAction())
        self.resource.register_custom_action("CommissionDaily", CommissionDailyAction())
        self.resource.register_custom_action("ClearAllCommissions", ClearAllCommissionsAction())
        self.resource.register_custom_action("SeedShop", SeedShopAction())
        self.resource.register_custom_action("CookAuto", CookAutoAction())

    def run_task(self, entry: str, pipeline_override: dict[str, Any] | None = None) -> bool:
        if not self._initialized:
            self.init()
        logger.info("开始执行任务: %s", entry)
        job = self.tasker.post_task(entry, pipeline_override or {}).wait()
        detail = job.get()
        logger.info("任务 %s 结束 | succeeded=%s | detail=%s", entry, job.succeeded, detail is not None)
        return bool(job.succeeded)

    def stop(self) -> None:
        try:
            self.tasker.post_stop().wait()
        except Exception:
            pass

    def close(self) -> None:
        self.stop()
        if hasattr(self.controller, "close"):
            self.controller.close()
