"""MaaAP 任务队列管理、顺序持久化与后台串行执行引擎。"""

from __future__ import annotations

import copy
import datetime as dt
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
from maa_ap.gui.overlay import GameOverlayHUD
from maa_ap.tasks.home import DEFAULT_SEED_PRIORITY
from maa_ap.tasks.seed_shop import DEFAULT_BUY_SEEDS
from maa_ap.ui_trigger import TASK_TRIGGER_UI_HINT, is_task_ui_ready

logger = logging.getLogger(__name__)


def compute_next_run(mode: str, interval_minutes: int = 120, now_ts: float | None = None) -> float:
    """ALAS 风格调度时间计算：daily 推至下一游戏日 04:05，interval 推至 N 分钟后，manual 返回 0。"""
    now = dt.datetime.fromtimestamp(now_ts) if now_ts is not None else dt.datetime.now()
    if mode == "daily":
        today_reset = now.replace(hour=4, minute=5, second=0, microsecond=0)
        target = today_reset if now < today_reset else today_reset + dt.timedelta(days=1)
        return target.timestamp()
    if mode == "interval":
        return now.timestamp() + max(1, int(interval_minutes)) * 60
    return 0.0


@dataclass
class TaskQueueItem:
    id: str
    name: str
    description: str
    enabled: bool = True
    group: str = "日常"
    schedule_mode: str = "daily"  # daily | interval | manual
    interval_minutes: int = 120
    next_run: float = 0.0
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class QueueConfig:
    controller: str = "auto"
    window_keyword: str = "azurpromilia"
    adb_address: str = ""
    dry_run: bool = False
    debug: bool = False
    skip_completed_today: bool = True
    wait_for_manual_ui: bool = False
    show_overlay: bool = True
    overlay_position: str = "top_center"
    tasks: list[TaskQueueItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "controller": self.controller,
            "window_keyword": self.window_keyword,
            "adb_address": self.adb_address,
            "dry_run": self.dry_run,
            "debug": self.debug,
            "skip_completed_today": self.skip_completed_today,
            "wait_for_manual_ui": self.wait_for_manual_ui,
            "show_overlay": self.show_overlay,
            "overlay_position": self.overlay_position,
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
                    group=str(raw.get("group", base.group if base else "日常")),
                    schedule_mode=str(raw.get("schedule_mode", base.schedule_mode if base else "daily")),
                    interval_minutes=max(1, int(raw.get("interval_minutes", base.interval_minutes if base else 120))),
                    next_run=float(raw.get("next_run", base.next_run if base else 0.0)),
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
            wait_for_manual_ui=bool(data.get("wait_for_manual_ui", False)),
            show_overlay=bool(data.get("show_overlay", True)),
            overlay_position=str(data.get("overlay_position", "top_center")),
            tasks=tasks,
        )


def default_queue_tasks() -> list[TaskQueueItem]:
    """默认推荐的任务执行顺序、分组标签与 ALAS 调度策略。"""
    return [
        TaskQueueItem(
            id="ReturnHomeMenu",
            name="回主界面 / 进游戏",
            description="自动点击标题页「开始旅程」、关闭弹窗并按 ESC 回到主界面",
            enabled=True,
            group="日常",
            schedule_mode="daily",
            params={"max_steps": 4},
        ),
        TaskQueueItem(
            id="DailyClaim",
            name="每日收菜（邮件/商城/活跃/大月卡）",
            description="依次领取邮件、商城免费礼盒、日常/周常活跃与大月卡奖励",
            enabled=True,
            group="日常",
            schedule_mode="daily",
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
            name="家园中枢基础收菜",
            description="建筑/牧场一键收取、订单提交、耕作限 8 格放种、孵化领蛋+放新蛋、餐桌仅喂小麦波波饼",
            enabled=True,
            group="家园",
            schedule_mode="interval",
            interval_minutes=120,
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
            group="家园",
            schedule_mode="daily",
            params={
                "seeds": list(DEFAULT_BUY_SEEDS),
                "reset_spawn": True,
                "leave_home_after": True,
            },
        ),
        TaskQueueItem(
            id="MillAuto",
            name="挂机磨坊（收菜与补单）",
            description="从家园中枢远程打开磨坊，无轮询定时休眠收菜补单，支持自动切换 1~5★ 品质与配方",
            enabled=False,
            group="家园",
            schedule_mode="interval",
            interval_minutes=60,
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
        TaskQueueItem(
            id="CookAuto",
            name="自动做料理（料理铺/烹饪锅）",
            description="从家园中枢打开料理铺/烹饪锅，收取成品并按配方清单制作波波饼/金汉堡/金炖菜",
            enabled=False,
            group="家园",
            schedule_mode="interval",
            interval_minutes=180,
            params={
                "recipes": ["小麦波波饼", "金麦腿扒千层", "暖洋洋炖菜"],
                "prefer_high_quality": True,
                "max_batches": 4,
                "claim_finished": True,
            },
        ),
        TaskQueueItem(
            id="CommissionDaily",
            name="每日委托体力本",
            description="F4 进入日常委托：已通关用 F1 自动战斗，未通关自动三槽轮换",
            enabled=False,
            group="委托",
            schedule_mode="daily",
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
            group="委托",
            schedule_mode="manual",
            params={
                "categories": ["daily_material", "daily_boss", "daily_equipment"],
                "max_clears": 50,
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
        self._loop_mode = False
        self._loop_state = "idle"  # idle | running | waiting | ready_wait
        self._ready_wait_tasks: list[dict[str, str]] = []
        self._next_wake_task_id: str | None = None
        self._next_wake_task_name: str | None = None
        self._next_wake_at: float | None = None
        self._wake_event = threading.Event()
        self._stop_requested = False
        self._current_task_id: str | None = None
        self._task_statuses: dict[str, str] = {}
        self._started_at: float | None = None
        self._finished_at: float | None = None
        self._thread: threading.Thread | None = None
        self._app: MaaAPApp | None = None
        self._overlay: GameOverlayHUD | None = None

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
                "loop_mode": self._loop_mode,
                "loop_state": self._loop_state,
                "ready_wait_tasks": list(self._ready_wait_tasks),
                "next_wake_task_id": self._next_wake_task_id,
                "next_wake_task_name": self._next_wake_task_name,
                "next_wake_at": self._next_wake_at,
                "stop_requested": self._stop_requested,
                "current_task_id": self._current_task_id,
                "task_statuses": dict(self._task_statuses),
                "task_next_runs": {t.id: t.next_run for t in self._config.tasks},
                "started_at": self._started_at,
                "finished_at": self._finished_at,
                "daily_state": self._daily_state.get_snapshot(),
            }
        with self._log_lock:
            status["logs"] = list(self._logs)
        return status

    def trigger_now(self, task_id: str) -> QueueConfig:
        """将指定任务的下次运行时间重置为立即就绪，并在自动循环待机时立刻唤醒。"""
        with self._lock:
            target = next((t for t in self._config.tasks if t.id == task_id), None)
            if target is None:
                raise ValueError(f"未知任务 ID: {task_id}")
            target.next_run = 0.0
            save_queue_config(self._config, self.config_path)
            cfg_copy = copy.deepcopy(self._config)
        self._wake_event.set()
        return cfg_copy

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

    def start_loop(self, blocking: bool = False) -> bool:
        """启动 ALAS 风格自动队列循环：按 next_run 自动执行到期任务并低占用待机倒计时。"""
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._loop_mode = True
            self._loop_state = "running"
            self._next_wake_task_id = None
            self._next_wake_task_name = None
            self._next_wake_at = None
            self._stop_requested = False
            self._wake_event.clear()
            self._current_task_id = None
            self._started_at = time.time()
            self._finished_at = None
            self._task_statuses = {
                t.id: ("pending" if t.enabled else "disabled") for t in self._config.tasks
            }

        if blocking:
            self._run_loop_worker()
            return True

        self._thread = threading.Thread(target=self._run_loop_worker, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            app = self._app
        self._wake_event.set()
        if app is not None:
            app.stop()

    def _start_overlay_if_needed(self, cfg: QueueConfig, title: str, detail: str) -> GameOverlayHUD | None:
        if not cfg.show_overlay or cfg.controller == "mock":
            return None
        hud = GameOverlayHUD(window_keyword=cfg.window_keyword, position=cfg.overlay_position)
        hud.start(title=title, detail=detail)
        with self._lock:
            self._overlay = hud
        return hud

    def _stop_overlay(self) -> None:
        with self._lock:
            hud = self._overlay
            self._overlay = None
        if hud is not None:
            hud.stop()

    def _run_loop_worker(self) -> None:
        """ALAS 风格无限循环调度线程。"""
        root_logger = logging.getLogger()
        prev_level = root_logger.level
        if prev_level == logging.NOTSET or prev_level > logging.INFO:
            root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self._log_handler)
        hud: GameOverlayHUD | None = None
        try:
            cfg = self.get_config()
            hud = self._start_overlay_if_needed(cfg, "MaaAP 自动循环", "正在检查到期任务...")
            logger.info("=== [ALAS 调度器] 已开启自动队列循环 ===")

            while True:
                with self._lock:
                    if self._stop_requested:
                        break
                    cfg = copy.deepcopy(self._config)

                now_ts = time.time()
                schedulable = [t for t in cfg.tasks if t.enabled and t.schedule_mode != "manual"]
                if not schedulable:
                    logger.info("[ALAS 调度器] 没有已启用且可循环的任务，自动退出循环")
                    break

                due_tasks = [t for t in schedulable if t.next_run <= now_ts]
                if due_tasks:
                    if cfg.wait_for_manual_ui:
                        matched = self._wait_until_user_opens_ui(cfg, due_tasks, hud)
                        if matched is None:
                            continue
                        with self._lock:
                            self._loop_state = "running"
                            self._ready_wait_tasks = []
                            self._next_wake_task_id = None
                            self._next_wake_task_name = None
                            self._next_wake_at = None
                        self._execute_batch(cfg, [matched], update_schedule=True, hud=hud)
                        # 执行完单项后短暂冷却（3s）并强制回到静默状态，避免同一界面残留连环抢触发
                        self._wake_event.clear()
                        self._wake_event.wait(timeout=3.0)
                        continue

                    with self._lock:
                        self._loop_state = "running"
                        self._ready_wait_tasks = []
                        self._next_wake_task_id = None
                        self._next_wake_task_name = None
                        self._next_wake_at = None

                    self._execute_batch(cfg, due_tasks, update_schedule=True, hud=hud)
                    continue

                # 无到期任务：计算最近一次唤醒时间并进入低占用待机
                nxt = min(schedulable, key=lambda t: t.next_run)
                with self._lock:
                    self._loop_state = "waiting"
                    self._current_task_id = None
                    self._next_wake_task_id = nxt.id
                    self._next_wake_task_name = nxt.name
                    self._next_wake_at = nxt.next_run

                wait_sec = max(0.0, nxt.next_run - time.time())
                logger.info(
                    "[ALAS 调度器] 进入待机，下一个任务「%s」将在 %.0f 秒后自动执行",
                    nxt.name,
                    wait_sec,
                )
                self._wake_event.clear()
                while not self._stop_requested:
                    rem = nxt.next_run - time.time()
                    if rem <= 0:
                        break
                    if hud is not None:
                        mins, secs = divmod(int(rem), 60)
                        hrs, mins = divmod(mins, 60)
                        rem_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"
                        hud.update(
                            title="MaaAP 待机中",
                            detail=f"下一个: {nxt.name} ({rem_str})",
                            accent="#64748b",
                        )
                    if self._wake_event.wait(timeout=min(1.0, rem)):
                        break
        except Exception as exc:
            logger.exception("[ALAS 调度器] 自动循环异常: %s", exc)
        finally:
            self._stop_overlay()
            with self._lock:
                self._app = None
                self._running = False
                self._loop_mode = False
                self._loop_state = "idle"
                self._ready_wait_tasks = []
                self._next_wake_task_id = None
                self._next_wake_task_name = None
                self._next_wake_at = None
                self._current_task_id = None
                self._finished_at = time.time()
            root_logger.removeHandler(self._log_handler)
            root_logger.setLevel(prev_level)

    def _wait_until_user_opens_ui(
        self,
        cfg: QueueConfig,
        due_tasks: list[TaskQueueItem],
        hud: GameOverlayHUD | None,
    ) -> TaskQueueItem | None:
        """无打扰模式：静默截屏监听，直到玩家手动切到任一到期任务的对应界面才触发执行。"""
        hints = [
            {
                "id": t.id,
                "name": t.name,
                "ui_hint": TASK_TRIGGER_UI_HINT.get(t.id, "对应界面"),
            }
            for t in due_tasks
        ]
        with self._lock:
            self._loop_state = "ready_wait"
            self._ready_wait_tasks = hints
            self._current_task_id = None

        first = hints[0]
        logger.info(
            "[无打扰模式] %d 项任务已到期，等待手动切至对应界面（如「%s」-> %s），不抢键鼠",
            len(due_tasks),
            first["ui_hint"],
            first["name"],
        )
        if hud is not None:
            hud.update(
                title=f"MaaAP · {len(due_tasks)} 项待执行（等你切屏）",
                detail=f"切至「{first['ui_hint']}」自动运行: {first['name']}",
                accent="#f59e0b",
            )

        ctrl = create_controller(
            kind=cfg.controller,
            window_keyword=cfg.window_keyword,
            adb_address=cfg.adb_address or None,
            dry_run=True,  # 只读截屏监听，绝不发送任何键鼠输入
        )
        try:
            conn = ctrl.post_connection().wait()
            if not conn.succeeded:
                time.sleep(1.5)
                return None
            ctrl.set_screenshot_use_raw_size(True)
            self._wake_event.clear()
            while not self._stop_requested:
                img = ctrl.post_screencap().wait().get()
                if img is not None:
                    for item in due_tasks:
                        if is_task_ui_ready(item.id, img):
                            logger.info(
                                "[无打扰模式] 检测到已切入「%s」界面，立即自动接管执行: %s",
                                TASK_TRIGGER_UI_HINT.get(item.id, item.id),
                                item.name,
                            )
                            return item
                if self._wake_event.wait(timeout=2.0):
                    return None
        finally:
            if hasattr(ctrl, "close"):
                ctrl.close()
        return None

    def _execute_batch(
        self,
        cfg: QueueConfig,
        tasks_to_run: list[TaskQueueItem],
        update_schedule: bool,
        hud: GameOverlayHUD | None,
    ) -> None:
        app: MaaAPApp | None = None
        try:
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

            for item in tasks_to_run:
                with self._lock:
                    if self._stop_requested:
                        self._task_statuses[item.id] = "stopped"
                        continue
                    if (
                        not update_schedule
                        and cfg.skip_completed_today
                        and not cfg.dry_run
                        and self._daily_state.is_completed_today(item.id)
                    ):
                        self._task_statuses[item.id] = "skipped_today"
                        logger.info("=== [队列] 今日已完成，跳过: %s (%s) ===", item.name, item.id)
                        continue
                    self._current_task_id = item.id
                    self._task_statuses[item.id] = "running"

                if hud is not None:
                    hud.update(
                        title=f"MaaAP · {item.name}",
                        detail=f"分组: {item.group} | 正在执行...",
                        accent="#38bdf8",
                    )

                params = copy.deepcopy(item.params)
                params["dry_run"] = cfg.dry_run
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
                    if update_schedule and status in ("done", "failed"):
                        # 成功按调度周期推算下次时间；失败则退避 10 分钟，防止 next_run=0 无限死循环重试
                        nxt_ts = (
                            compute_next_run(item.schedule_mode, item.interval_minutes)
                            if status == "done"
                            else time.time() + 600.0
                        )
                        for stored in self._config.tasks:
                            if stored.id == item.id:
                                stored.next_run = nxt_ts
                                break
                        save_queue_config(self._config, self.config_path)
                logger.info("=== [队列] 任务结束: %s -> %s ===", item.name, status)
        finally:
            if app is not None:
                app.close()
            with self._lock:
                self._app = None

    def _run_worker(self, cfg: QueueConfig) -> None:
        root_logger = logging.getLogger()
        prev_level = root_logger.level
        if prev_level == logging.NOTSET or prev_level > logging.INFO:
            root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self._log_handler)
        hud: GameOverlayHUD | None = None
        try:
            enabled_tasks = [t for t in cfg.tasks if t.enabled]
            if not enabled_tasks:
                logger.info("队列中没有已启用的任务，直接结束")
                return

            hud = self._start_overlay_if_needed(cfg, "MaaAP 执行中", f"共 {len(enabled_tasks)} 个任务")
            logger.info(
                "开始按顺序执行 %d 个任务: %s | controller=%s | dry_run=%s",
                len(enabled_tasks),
                [t.name for t in enabled_tasks],
                cfg.controller,
                cfg.dry_run,
            )
            self._execute_batch(cfg, enabled_tasks, update_schedule=False, hud=hud)
        except Exception as exc:
            logger.exception("任务队列初始化或运行失败: %s", exc)
        finally:
            self._stop_overlay()
            with self._lock:
                self._app = None
                self._running = False
                self._loop_mode = False
                self._loop_state = "idle"
                self._current_task_id = None
                self._finished_at = time.time()
            root_logger.removeHandler(self._log_handler)
            root_logger.setLevel(prev_level)
