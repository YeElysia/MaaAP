"""MaaAP 任务队列管理、顺序持久化与后台串行执行引擎。"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from maa_ap.app import MaaAPApp
from maa_ap.controllers import create_controller
from maa_ap.daily_state import DailyStateStore
from maa_ap.tasks.home import DEFAULT_SEED_PRIORITY
from maa_ap.tasks.seed_shop import DEFAULT_BUY_SEEDS

logger = logging.getLogger(__name__)


@dataclass
class TaskQueueItem:
    id: str
    name: str
    description: str
    enabled: bool = True
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class QueueConfig:
    controller: str = "auto"
    window_keyword: str = "azurpromilia"
    adb_address: str = ""
    dry_run: bool = False
    debug: bool = False
    skip_completed_today: bool = True
    tasks: list[TaskQueueItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "controller": self.controller,
            "window_keyword": self.window_keyword,
            "adb_address": self.adb_address,
            "dry_run": self.dry_run,
            "debug": self.debug,
            "skip_completed_today": self.skip_completed_today,
            "tasks": [asdict(t) for t in self.tasks],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QueueConfig":
        defaults = {t.id: t for t in default_queue_tasks()}
        tasks: list[TaskQueueItem] = []
        seen: set[str] = set()
        for raw in data.get("tasks", []):
            tid = str(raw.get("id", ""))
            if not tid or tid in seen:
                continue
            base = defaults.get(tid)
            merged_params = copy.deepcopy(base.params) if base else {}
            if isinstance(raw.get("params"), dict):
                merged_params.update(raw["params"])
            tasks.append(
                TaskQueueItem(
                    id=tid,
                    name=str(raw.get("name", base.name if base else tid)),
                    description=str(raw.get("description", base.description if base else "")),
                    enabled=bool(raw.get("enabled", base.enabled if base else False)),
                    params=merged_params,
                )
            )
            seen.add(tid)

        # 补齐版本更新后新增的默认任务（追加在末尾，默认关闭）
        for tid, base in defaults.items():
            if tid not in seen:
                tasks.append(copy.deepcopy(base))

        return cls(
            controller=str(data.get("controller", "auto")),
            window_keyword=str(data.get("window_keyword", "azurpromilia")),
            adb_address=str(data.get("adb_address", "")),
            dry_run=bool(data.get("dry_run", False)),
            debug=bool(data.get("debug", False)),
            skip_completed_today=bool(data.get("skip_completed_today", True)),
            tasks=tasks,
        )


def default_queue_tasks() -> list[TaskQueueItem]:
    """默认推荐的任务执行顺序与参数模板。"""
    return [
        TaskQueueItem(
            id="ReturnHomeMenu",
            name="回主界面 / 进游戏",
            description="自动点击标题页「开始旅程」、关闭弹窗并按 ESC 回到主界面",
            enabled=True,
            params={"max_steps": 4},
        ),
        TaskQueueItem(
            id="DailyClaim",
            name="每日收菜（邮件/商城/活跃/大月卡）",
            description="依次领取邮件、商城免费礼盒、日常/周常活跃与大月卡奖励",
            enabled=True,
            params={
                "claim_mail": True,
                "delete_read_mail": True,
                "claim_shop": True,
                "claim_active": True,
                "claim_battle_pass": True,
            },
        ),
        TaskQueueItem(
            id="HomeDaily",
            name="家园中枢全套日常",
            description="建筑/牧场一键收取、订单提交、耕作添种、孵化领蛋+放新蛋、餐桌喂饭",
            enabled=True,
            params={
                "claim_buildings": True,
                "claim_ranch": True,
                "submit_orders": True,
                "claim_farm": True,
                "refill_seeds": True,
                "seed_priority": list(DEFAULT_SEED_PRIORITY),
                "max_seed_slots": 8,
                "fallback_seed_auto_add": False,
                "claim_hatch": True,
                "auto_place_eggs": True,
                "feed_restaurant": True,
                "feed_deficit_threshold": 100,
                "max_hatch_claims": 4,
                "max_hatch_stations": 3,
            },
        ),
        TaskQueueItem(
            id="SeedShop",
            name="进家园购买每日限购种子",
            description="唯一需要进家园的任务：按 H 复位出生点 → 走至栗栗花小铺买光除月麻外的全部种子",
            enabled=False,
            params={
                "seeds": list(DEFAULT_BUY_SEEDS),
                "reset_spawn": True,
            },
        ),
        TaskQueueItem(
            id="CommissionDaily",
            name="每日委托体力本",
            description="F4 进入日常委托：已通关用 F1 自动战斗，未通关自动三槽轮换",
            enabled=False,
            params={
                "category": "daily_material",
                "stage_name": "银光闪闪",
                "max_runs": 1,
                "auto_battle": "auto",
                "claim_chest": True,
            },
        ),
        TaskQueueItem(
            id="ClearAllCommissions",
            name="全委托零体力开荒",
            description="遍历基础材料/首领/武备未满星难度，速切连携通关后 ESC 退出（0 体力）",
            enabled=False,
            params={
                "categories": ["daily_material", "daily_boss", "daily_equipment"],
                "max_clears": 50,
            },
        ),
        TaskQueueItem(
            id="MillAuto",
            name="磨坊自动收菜与生产",
            description="支持从家园中枢远程打开磨坊，无轮询定时休眠收菜补单",
            enabled=False,
            params={
                "collect_threshold": 3,
                "buffer_sec": 2.0,
                "qualities": [1, 2, 3, 4, 5],
                "start_recipe": "新月薯泥",
                "stop_when_empty": True,
                "keep_awake": True,
                "open_from_hub": True,
            },
        ),
    ]


def default_config_path() -> Path:
    return Path.cwd() / "user_config.json"


def load_queue_config(path: Path | None = None) -> QueueConfig:
    target = path or default_config_path()
    if not target.exists():
        return QueueConfig(tasks=default_queue_tasks())
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return QueueConfig.from_dict(data)
    except Exception as exc:
        logger.warning("读取配置文件 %s 失败，使用默认配置: %s", target, exc)
        return QueueConfig(tasks=default_queue_tasks())


def save_queue_config(config: QueueConfig, path: Path | None = None) -> Path:
    target = path or default_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(config.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target


class _MemoryLogHandler(logging.Handler):
    def __init__(self, buffer: deque[str], buf_lock: threading.Lock):
        super().__init__()
        self._buffer = buffer
        self._buf_lock = buf_lock
        self.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(name)s: %(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        line = self.format(record)
        with self._buf_lock:
            self._buffer.append(line)


class QueueRunner:
    """管理队列的顺序执行、单次生命周期、实时状态与日志缓存。"""

    def __init__(
        self,
        config_path: Path | None = None,
        resource_dir: Path | None = None,
        daily_state_path: Path | None = None,
    ):
        self.config_path = config_path or default_config_path()
        self.resource_dir = resource_dir
        self._daily_state = DailyStateStore(
            daily_state_path or (self.config_path.parent / "daily_state.json")
        )
        self._lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._config = load_queue_config(self.config_path)
        self._logs: deque[str] = deque(maxlen=500)
        self._log_handler = _MemoryLogHandler(self._logs, self._log_lock)

        self._running = False
        self._stop_requested = False
        self._current_task_id: str | None = None
        self._task_statuses: dict[str, str] = {}
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._thread: threading.Thread | None = None
        self._app: MaaAPApp | None = None

    def get_config(self) -> QueueConfig:
        with self._lock:
            return copy.deepcopy(self._config)

    def update_config(self, data: dict[str, Any]) -> QueueConfig:
        new_cfg = QueueConfig.from_dict(data)
        with self._lock:
            if self._running:
                raise RuntimeError("任务队列正在运行中，请先停止后再修改配置")
            self._config = new_cfg
            save_queue_config(self._config, self.config_path)
            return copy.deepcopy(self._config)

    def reset_config(self) -> QueueConfig:
        with self._lock:
            if self._running:
                raise RuntimeError("任务队列正在运行中，请先停止后再重置配置")
            self._config = QueueConfig(tasks=default_queue_tasks())
            save_queue_config(self._config, self.config_path)
            return copy.deepcopy(self._config)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            status = {
                "running": self._running,
                "stop_requested": self._stop_requested,
                "current_task_id": self._current_task_id,
                "task_statuses": dict(self._task_statuses),
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "daily_state": self._daily_state.get_snapshot(),
            }
        with self._log_lock:
            status["logs"] = list(self._logs)
        return status

    def reset_daily_state(self) -> dict[str, Any]:
        with self._lock:
            return self._daily_state.reset_today()

    def clear_logs(self) -> None:
        with self._log_lock:
            self._logs.clear()

    def start(self, blocking: bool = False) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._stop_requested = False
            self._current_task_id = None
            self._started_at = time.time()
            self._finished_at = None
            self._task_statuses = {
                t.id: ("pending" if t.enabled else "disabled") for t in self._config.tasks
            }
            cfg_snapshot = copy.deepcopy(self._config)

        if blocking:
            self._run_worker(cfg_snapshot)
            return True

        self._thread = threading.Thread(target=self._run_worker, args=(cfg_snapshot,), daemon=True)
        self._thread.start()
        return True

    def start_single(self, task_id: str, blocking: bool = False) -> bool:
        """仅执行指定单个任务（强制忽略今日已完成跳过，便于单独补跑或调试）。"""
        with self._lock:
            if self._running:
                return False
            target = next((t for t in self._config.tasks if t.id == task_id), None)
            if target is None:
                raise ValueError(f"未知任务 ID: {task_id}")
            self._running = True
            self._stop_requested = False
            self._current_task_id = None
            self._started_at = time.time()
            self._finished_at = None
            self._task_statuses = {
                t.id: ("pending" if t.id == task_id else "disabled") for t in self._config.tasks
            }
            cfg_snapshot = copy.deepcopy(self._config)
            cfg_snapshot.skip_completed_today = False
            for t in cfg_snapshot.tasks:
                t.enabled = t.id == task_id

        if blocking:
            self._run_worker(cfg_snapshot)
            return True

        self._thread = threading.Thread(target=self._run_worker, args=(cfg_snapshot,), daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            app = self._app
        if app is not None:
            app.stop()

    def _run_worker(self, cfg: QueueConfig) -> None:
        root_logger = logging.getLogger()
        prev_level = root_logger.level
        if prev_level == logging.NOTSET or prev_level > logging.INFO:
            root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self._log_handler)
        app: MaaAPApp | None = None
        try:
            enabled_tasks = [t for t in cfg.tasks if t.enabled]
            if not enabled_tasks:
                logger.info("队列中没有已启用的任务，直接结束")
                return

            logger.info(
                "开始按顺序执行 %d 个任务: %s | controller=%s | dry_run=%s",
                len(enabled_tasks),
                [t.name for t in enabled_tasks],
                cfg.controller,
                cfg.dry_run,
            )

            controller = create_controller(
                kind=cfg.controller,
                window_keyword=cfg.window_keyword,
                adb_address=cfg.adb_address or None,
                dry_run=cfg.dry_run,
            )
            app = MaaAPApp(
                controller=controller,
                resource_dir=self.resource_dir,
                debug=cfg.debug,
            )
            with self._lock:
                self._app = app
            app.init()

            for item in enabled_tasks:
                with self._lock:
                    if self._stop_requested:
                        self._task_statuses[item.id] = "stopped"
                        continue
                    if (
                        cfg.skip_completed_today
                        and not cfg.dry_run
                        and self._daily_state.is_completed_today(item.id)
                    ):
                        self._task_statuses[item.id] = "skipped_today"
                        logger.info("=== [队列] 今日已完成，跳过: %s (%s) ===", item.name, item.id)
                        continue
                    self._current_task_id = item.id
                    self._task_statuses[item.id] = "running"

                params = copy.deepcopy(item.params)
                params["dry_run"] = cfg.dry_run
                # 单任务执行时阻断 Pipeline 中的 next 跳转，完全由队列管理器控制顺序
                override: dict[str, Any] = {
                    item.id: {
                        "custom_action_param": params,
                        "next": [],
                    }
                }
                logger.info("=== [队列] 开始任务: %s (%s) ===", item.name, item.id)
                try:
                    ok = app.run_task(item.id, pipeline_override=override)
                    status = "done" if ok else "failed"
                except Exception as exc:
                    logger.exception("任务 %s 执行异常: %s", item.id, exc)
                    status = "failed"

                with self._lock:
                    if self._stop_requested and status != "done":
                        status = "stopped"
                    self._task_statuses[item.id] = status
                    if status == "done" and not cfg.dry_run:
                        self._daily_state.mark_completed(item.id)
                logger.info("=== [队列] 任务结束: %s -> %s ===", item.name, status)
        except Exception as exc:
            logger.exception("任务队列初始化或运行失败: %s", exc)
        finally:
            if app is not None:
                app.close()
            with self._lock:
                self._app = None
                self._running = False
                self._current_task_id = None
                self._finished_at = time.time()
            root_logger.removeHandler(self._log_handler)
            root_logger.setLevel(prev_level)
