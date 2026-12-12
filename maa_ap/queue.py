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
from maa_ap.tasks.mill import get_last_mill_estimate, inspect_mill_countdown
from maa_ap.tasks.seed_shop import DEFAULT_BUY_SEEDS
from maa_ap.ui_trigger import (
    TASK_TRIGGER_UI_HINT,
    detect_top_red_dots,
    detect_triggered_ui,
    is_in_mill_fast,
    is_mill_popup_open_fast,
)
from maa_ap.vision.ocr import fmt_duration

logger = logging.getLogger(__name__)

# 启动循环时每日仅自动触发一次的必做任务（领取邮件 + 商城免费礼包、进家园购买种子）
DAILY_AUTO_ONCE_TASKS: frozenset[str] = frozenset({"DailyClaim", "SeedShop"})


def _fmt_hms(total_sec: int) -> str:
    mins, secs = divmod(max(0, int(total_sec)), 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"


def compute_next_run(
    mode: str, interval_minutes: int = 120, now_ts: float | None = None
) -> float:
    """ALAS 风格调度时间计算：daily 推至下一游戏日 04:05，interval 推至 N 分钟后，manual 返回 0。"""
    now = dt.datetime.fromtimestamp(now_ts) if now_ts is not None else dt.datetime.now()
    if mode == "daily":
        today_reset = now.replace(hour=4, minute=5, second=0, microsecond=0)
        target = (
            today_reset if now < today_reset else today_reset + dt.timedelta(days=1)
        )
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
    wait_for_manual_ui: bool = True
    notify_only: bool = False
    show_overlay: bool = True
    overlay_position: str = "top_center"
    tasks: list[TaskQueueItem] = field(default_factory=list)

    @property
    def runtime_mode(self) -> str:
        if self.notify_only:
            return "notify_only"
        return "takeover" if self.wait_for_manual_ui else "auto"

    def to_dict(self) -> dict[str, Any]:
        return {
            "controller": self.controller,
            "window_keyword": self.window_keyword,
            "adb_address": self.adb_address,
            "dry_run": self.dry_run,
            "debug": self.debug,
            "skip_completed_today": self.skip_completed_today,
            "wait_for_manual_ui": self.wait_for_manual_ui,
            "notify_only": self.notify_only,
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
                    description=str(
                        raw.get("description", base.description if base else "")
                    ),
                    enabled=bool(raw.get("enabled", base.enabled if base else False)),
                    group=str(raw.get("group", base.group if base else "日常")),
                    schedule_mode=str(
                        raw.get(
                            "schedule_mode", base.schedule_mode if base else "daily"
                        )
                    ),
                    interval_minutes=max(
                        1,
                        int(
                            raw.get(
                                "interval_minutes",
                                base.interval_minutes if base else 120,
                            )
                        ),
                    ),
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
            wait_for_manual_ui=bool(data.get("wait_for_manual_ui", True)),
            notify_only=bool(data.get("notify_only", False)),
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
            enabled=True,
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
        self.setFormatter(
            logging.Formatter(
                "[%(asctime)s] %(levelname)s %(name)s: %(message)s", "%H:%M:%S"
            )
        )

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
        self._red_dots: dict[str, bool] = {"battle_pass": False, "active": False}
        self._red_dot_cooldown: dict[str, float] = {"battle_pass": 0.0, "active": 0.0}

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
                "runtime_mode": self._config.runtime_mode,
                "notify_only": self._config.notify_only,
                "red_dots": dict(self._red_dots),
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

    def set_runtime_mode(self, mode: str) -> QueueConfig:
        """切换循环守护模式（支持运行中实时热切换：takeover | notify_only | auto）。"""
        normalized = mode.strip().lower()
        if normalized not in ("takeover", "notify_only", "auto"):
            raise ValueError(f"未知运行模式: {mode}")
        with self._lock:
            if normalized == "notify_only":
                self._config.notify_only = True
                self._config.wait_for_manual_ui = True
            elif normalized == "takeover":
                self._config.notify_only = False
                self._config.wait_for_manual_ui = True
            else:
                self._config.notify_only = False
                self._config.wait_for_manual_ui = False
            save_queue_config(self._config, self.config_path)
            cfg_copy = copy.deepcopy(self._config)
        label_map = {
            "takeover": "切窗自动接管（每日一次自动项 + 其余切窗接管）",
            "notify_only": "仅提示模式（全程 0 键鼠输入，仅悬浮窗计时与提醒）",
            "auto": "全自动循环（到期立即自动执行）",
        }
        logger.info("[模式切换] 当前守护模式已切换为: %s", label_map[normalized])
        self._wake_event.set()
        return cfg_copy

    def mark_done_now(self, task_id: str) -> QueueConfig:
        """手动确认某项任务本轮已完成，推进至下一周期并在悬浮窗反馈（适用于仅提示模式）。"""
        with self._lock:
            target = next((t for t in self._config.tasks if t.id == task_id), None)
            if target is None:
                raise ValueError(f"未知任务 ID: {task_id}")
            if not self._config.dry_run:
                self._daily_state.mark_completed(task_id)
            target.next_run = compute_next_run(
                target.schedule_mode, target.interval_minutes
            )
            self._task_statuses[task_id] = "done"
            save_queue_config(self._config, self.config_path)
            cfg_copy = copy.deepcopy(self._config)
            hud = self._overlay
        logger.info("[手动确认完成] 已将「%s」记为本轮完成并进入下一周期", target.name)
        if hud is not None:
            hud.update(
                title="任务完成 ✓",
                detail=f"{target.name} · 已确认完成，进入下一轮计时",
                accent="#4ade80",
            )
        self._wake_event.set()
        return cfg_copy

    def trigger_now(self, task_id: str) -> QueueConfig:
        """将指定任务的下次运行时间重置为立即就绪（同时清除今日已跳过标记），并在待机时立刻唤醒。"""
        with self._lock:
            target = next((t for t in self._config.tasks if t.id == task_id), None)
            if target is None:
                raise ValueError(f"未知任务 ID: {task_id}")
            target.next_run = 0.0
            self._daily_state.unmark_completed(task_id)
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
                t.id: ("pending" if t.enabled else "disabled")
                for t in self._config.tasks
            }
            cfg_snapshot = copy.deepcopy(self._config)

        if blocking:
            self._run_worker(cfg_snapshot)
            return True

        self._thread = threading.Thread(
            target=self._run_worker, args=(cfg_snapshot,), daemon=True
        )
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
                t.id: ("pending" if t.id == task_id else "disabled")
                for t in self._config.tasks
            }
            cfg_snapshot = copy.deepcopy(self._config)
            cfg_snapshot.skip_completed_today = False
            for t in cfg_snapshot.tasks:
                t.enabled = t.id == task_id

        if blocking:
            self._run_worker(cfg_snapshot)
            return True

        self._thread = threading.Thread(
            target=self._run_worker, args=(cfg_snapshot,), daemon=True
        )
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
                t.id: ("pending" if t.enabled else "disabled")
                for t in self._config.tasks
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

    def _start_overlay_if_needed(
        self, cfg: QueueConfig, title: str, detail: str
    ) -> GameOverlayHUD | None:
        if not cfg.show_overlay or cfg.controller == "mock":
            return None
        hud = GameOverlayHUD(
            window_keyword=cfg.window_keyword, position=cfg.overlay_position
        )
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

    def _sync_completed_daily_schedule(self, now_ts: float) -> QueueConfig:
        """同步今日已完成的每日任务（DailyClaim/SeedShop 等）至下一游戏日 04:05，保证一天只触发一次。"""
        with self._lock:
            cfg = self._config
            changed = False
            if not cfg.dry_run and cfg.skip_completed_today:
                next_daily_ts = compute_next_run("daily", now_ts=now_ts)
                for t in cfg.tasks:
                    if (
                        t.id in DAILY_AUTO_ONCE_TASKS or t.schedule_mode == "daily"
                    ) and self._daily_state.is_completed_today(t.id):
                        self._task_statuses[t.id] = "skipped_today"
                        if t.next_run <= now_ts:
                            t.next_run = next_daily_ts
                            changed = True
                # 若今日一次项均已完成，路由辅助任务 ReturnHomeMenu 也同步推至明日，不在大世界误按 ESC
                auto_once_items = [
                    t for t in cfg.tasks if t.enabled and t.id in DAILY_AUTO_ONCE_TASKS
                ]
                if auto_once_items and all(
                    t.next_run > now_ts for t in auto_once_items
                ):
                    for t in cfg.tasks:
                        if t.id == "ReturnHomeMenu" and t.next_run <= now_ts:
                            t.next_run = next_daily_ts
                            self._task_statuses[t.id] = "skipped_today"
                            changed = True
            if changed:
                save_queue_config(cfg, self.config_path)
            return copy.deepcopy(cfg)

    def _hold_hud_banner(self, cfg: QueueConfig, seconds: float = 4.0) -> None:
        """在悬浮窗保持显示完成/状态提示若干秒（测试 mock 模式下快速跳过）。"""
        hold = 0.05 if cfg.controller == "mock" else seconds
        self._wake_event.clear()
        self._wake_event.wait(timeout=hold)

    def _observe_red_dots(self, img: Any) -> tuple[dict[str, bool], bool]:
        """更新大世界/主菜单右上角「游记(F2)」与「活跃(F5)」红点状态，返回 (当前红点表, 是否有变化)。"""
        info = detect_top_red_dots(img)
        if info is None:
            with self._lock:
                return dict(self._red_dots), False

        now = time.time()
        changed = False
        with self._lock:
            for key, label in (("battle_pass", "游记(F2)"), ("active", "活跃(F5)")):
                raw = bool(info.get(key))
                prev = self._red_dots.get(key, False)
                if not raw:
                    self._red_dot_cooldown[key] = 0.0
                    if prev:
                        self._red_dots[key] = False
                        changed = True
                        logger.info("[红点监控] 「%s」红点已消除", label)
                else:
                    if now >= self._red_dot_cooldown.get(key, 0.0):
                        if not prev:
                            self._red_dots[key] = True
                            changed = True
                            logger.info(
                                "[红点监控] 检测到「%s」存在可领红点（界面=%s）",
                                label,
                                info.get("screen", "world"),
                            )
                    elif prev:
                        self._red_dots[key] = False
                        changed = True
            snap = dict(self._red_dots)
        return snap, changed

    @staticmethod
    def _make_red_dot_task(v_id: str) -> TaskQueueItem:
        if v_id == "__RedDotActive__":
            return TaskQueueItem(
                id="DailyClaim",
                name="活跃红点奖励 (F5)",
                description="自动领取日常/周常活跃任务与下方红点礼盒",
                schedule_mode="manual",
                params={
                    "claim_mail": False,
                    "delete_read_mail": False,
                    "claim_shop": False,
                    "claim_active": True,
                    "claim_battle_pass": False,
                },
            )
        return TaskQueueItem(
            id="DailyClaim",
            name="游记红点奖励 (F2)",
            description="自动领取游记任务与等级奖励",
            schedule_mode="manual",
            params={
                "claim_mail": False,
                "delete_read_mail": False,
                "claim_shop": False,
                "claim_active": False,
                "claim_battle_pass": True,
            },
        )

    def _build_hud_lines(
        self, cfg: QueueConfig, now_ts: float | None = None
    ) -> list[dict[str, str]]:
        """构建悬浮窗的最多 4 行子条目（加上首行标题严格最多 5 行）：红点提醒 > 已到期项 > 倒计时项。"""
        now = now_ts if now_ts is not None else time.time()
        with self._lock:
            live_cfg = copy.deepcopy(self._config)
            red = dict(self._red_dots)

        lines: list[dict[str, str]] = []
        dot_labels: list[str] = []
        if red.get("battle_pass"):
            dot_labels.append("游记(F2)")
        if red.get("active"):
            dot_labels.append("活跃(F5)")
        if dot_labels:
            suffix = (
                "（仅提示）"
                if live_cfg.notify_only
                else ("（按 F2/F5 自动接管）" if live_cfg.wait_for_manual_ui else "")
            )
            lines.append(
                {
                    "text": f"◆ 红点可领: {'、'.join(dot_labels)}{suffix}",
                    "color": "#fb7185",
                }
            )

        schedulable = [
            t
            for t in live_cfg.tasks
            if t.enabled and t.schedule_mode != "manual" and t.id != "ReturnHomeMenu"
        ]
        due = [t for t in schedulable if t.next_run <= now]
        upcoming_interval = sorted(
            [
                t
                for t in schedulable
                if t.next_run > now and t.schedule_mode == "interval"
            ],
            key=lambda x: x.next_run,
        )
        done_daily = [
            t for t in schedulable if t.next_run > now and t.schedule_mode == "daily"
        ]

        for t in due:
            if len(lines) >= 4:
                break
            hint = TASK_TRIGGER_UI_HINT.get(t.id, "对应界面")
            action_tip = (
                "手动处理"
                if live_cfg.notify_only
                else (f"打开{hint}接管" if hint != "每日自动一次" else "待自动执行")
            )
            lines.append(
                {
                    "text": f"● {t.name} · 已到点（{action_tip}）",
                    "color": "#c084fc" if live_cfg.notify_only else "#fbbf24",
                }
            )

        for t in upcoming_interval:
            if len(lines) >= 4:
                break
            rem = max(0, int(t.next_run - now))
            lines.append(
                {
                    "text": f"○ {t.name} · 还剩 {_fmt_hms(rem)}",
                    "color": "#cbd5e1",
                }
            )

        if done_daily and len(lines) < 4:
            lines.append(
                {
                    "text": f"✓ 今日日常({len(done_daily)}项) · 已完成（04:05 刷新）",
                    "color": "#86efac",
                }
            )
        return lines[:4]

    def _run_loop_worker(self) -> None:
        """循环守护线程：每日一次自动执行邮件/免费礼包/买种子，其余任务全程静默等待切窗接管。"""
        root_logger = logging.getLogger()
        prev_level = root_logger.level
        if prev_level == logging.NOTSET or prev_level > logging.INFO:
            root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self._log_handler)
        hud: GameOverlayHUD | None = None
        try:
            cfg = self.get_config()
            hud = self._start_overlay_if_needed(
                cfg, "循环守护已启动", "正在检查今日必做与队列任务..."
            )
            logger.info(
                "=== [循环守护] 已启动：每日一次领邮件/免费礼包/买种子，其余任务静默待切窗接管 ==="
            )

            while True:
                with self._lock:
                    if self._stop_requested:
                        break
                now_ts = time.time()
                cfg = self._sync_completed_daily_schedule(now_ts)

                all_schedulable = [
                    t
                    for t in cfg.tasks
                    if t.enabled
                    and t.schedule_mode != "manual"
                    and t.id != "ReturnHomeMenu"
                ]
                if not all_schedulable:
                    logger.info("[循环守护] 没有已启用且可循环的任务，自动退出循环")
                    break

                with self._lock:
                    has_red_dot = any(self._red_dots.values())

                # 仅提示模式：全程 100% 零键鼠操作（连每日一次项也不抢操作），仅通过悬浮窗最多 5 行计时与提醒
                if cfg.notify_only:
                    due_all = [t for t in all_schedulable if t.next_run <= now_ts]
                    if due_all or has_red_dot:
                        self._wait_notify_only(cfg, due_all, hud)
                        continue
                else:
                    # 第一阶段：一天只自动触发一次「领取邮件 + 免费礼包 (DailyClaim)」与「购买种子 (SeedShop)」
                    daily_auto_due = [
                        t
                        for t in cfg.tasks
                        if t.enabled
                        and t.id in DAILY_AUTO_ONCE_TASKS
                        and t.next_run <= now_ts
                    ]
                    if daily_auto_due:
                        batch: list[TaskQueueItem] = []
                        ret_task = next(
                            (
                                t
                                for t in cfg.tasks
                                if t.id == "ReturnHomeMenu" and t.enabled
                            ),
                            None,
                        )
                        if ret_task is not None:
                            batch.append(ret_task)
                        batch.extend(daily_auto_due)

                        with self._lock:
                            self._loop_state = "running"
                            self._ready_wait_tasks = []
                            self._next_wake_task_id = None
                            self._next_wake_task_name = None
                            self._next_wake_at = None

                        names_str = " / ".join(t.name for t in daily_auto_due)
                        logger.info(
                            "[每日一次自动触发] 开始执行今日必做项: %s", names_str
                        )
                        if hud is not None:
                            hud.update(
                                title="每日必做执行中",
                                detail=f"今日一次自动执行: {names_str}",
                                accent="#38bdf8",
                                lines=[],
                            )
                        results = self._execute_batch(
                            cfg,
                            batch,
                            update_schedule=True,
                            hud=hud,
                            active_title="每日必做",
                        )
                        done_names = [
                            t.name
                            for t in daily_auto_due
                            if results.get(t.id) == "done"
                        ]
                        if hud is not None:
                            if done_names:
                                hud.update(
                                    title="任务完成 ✓",
                                    detail=f"{'、'.join(done_names)} · 已转入静默循环",
                                    accent="#4ade80",
                                    lines=self._build_hud_lines(cfg),
                                )
                            else:
                                hud.update(
                                    title="每日项未完成",
                                    detail="10 分钟后重试 · 已转入静默循环",
                                    accent="#f87171",
                                    lines=self._build_hud_lines(cfg),
                                )
                        with self._lock:
                            self._loop_state = "completed"
                            self._current_task_id = None
                        self._hold_hud_banner(cfg, seconds=4.0)
                        continue

                    # 第二阶段：其余循环任务与游记(F2)/活跃(F5)红点保持静默，手动打开对应窗口后提示接管
                    silent_schedulable = [
                        t
                        for t in cfg.tasks
                        if t.enabled
                        and t.schedule_mode != "manual"
                        and t.id not in DAILY_AUTO_ONCE_TASKS
                        and t.id != "ReturnHomeMenu"
                    ]
                    silent_due = [t for t in silent_schedulable if t.next_run <= now_ts]
                    if silent_due or has_red_dot:
                        if cfg.wait_for_manual_ui:
                            triggered = self._wait_until_user_opens_ui(
                                cfg, silent_due, hud
                            )
                            if triggered is None:
                                continue
                            ui_name, matched_tasks, red_dot_keys = triggered
                            with self._lock:
                                self._loop_state = "running"
                                self._ready_wait_tasks = []
                                self._next_wake_task_id = None
                                self._next_wake_task_name = None
                                self._next_wake_at = None

                            results = self._execute_batch(
                                cfg,
                                matched_tasks,
                                update_schedule=(not red_dot_keys),
                                hud=hud,
                                active_title=f"已接管 · {ui_name}",
                                skip_daily_mark=bool(red_dot_keys),
                            )
                            if red_dot_keys:
                                with self._lock:
                                    for rk in red_dot_keys:
                                        self._red_dots[rk] = False
                                        self._red_dot_cooldown[rk] = time.time() + 600.0
                            done_names = [
                                t.name
                                for t in matched_tasks
                                if results.get(t.id) == "done"
                            ]
                            with self._lock:
                                self._loop_state = "completed"
                                self._current_task_id = None
                            if hud is not None:
                                if done_names:
                                    hud.update(
                                        title="任务完成 ✓",
                                        detail=f"{'、'.join(done_names)} · 已重新进入静默",
                                        accent="#4ade80",
                                        lines=self._build_hud_lines(cfg),
                                    )
                                else:
                                    hud.update(
                                        title="执行未完成",
                                        detail=f"{matched_tasks[0].name}（10分钟后重试）· 已重新静默",
                                        accent="#f87171",
                                        lines=self._build_hud_lines(cfg),
                                    )
                            logger.info(
                                "[循环守护] 窗口「%s」接管动作结束 (%s)，已重新进入静默状态",
                                ui_name,
                                "、".join(done_names) if done_names else "未完成已退避",
                            )
                            self._hold_hud_banner(cfg, seconds=4.0)
                            continue

                        # 全自动模式：自动领取红点与到期循环任务
                        auto_batch = list(silent_due)
                        red_keys_run: list[str] = []
                        with self._lock:
                            if self._red_dots.get("active"):
                                auto_batch.append(
                                    self._make_red_dot_task("__RedDotActive__")
                                )
                                red_keys_run.append("active")
                            if self._red_dots.get("battle_pass"):
                                auto_batch.append(
                                    self._make_red_dot_task("__RedDotBattlePass__")
                                )
                                red_keys_run.append("battle_pass")
                        with self._lock:
                            self._loop_state = "running"
                            self._ready_wait_tasks = []
                            self._next_wake_task_id = None
                            self._next_wake_task_name = None
                            self._next_wake_at = None

                        if silent_due:
                            self._execute_batch(
                                cfg, silent_due, update_schedule=True, hud=hud
                            )
                        for rk, v_id in zip(
                            red_keys_run,
                            [
                                "__RedDotActive__"
                                if k == "active"
                                else "__RedDotBattlePass__"
                                for k in red_keys_run
                            ],
                        ):
                            self._execute_batch(
                                cfg,
                                [self._make_red_dot_task(v_id)],
                                update_schedule=False,
                                hud=hud,
                                skip_daily_mark=True,
                            )
                            with self._lock:
                                self._red_dots[rk] = False
                                self._red_dot_cooldown[rk] = time.time() + 600.0
                        if hud is not None:
                            hud.update(
                                title="任务完成 ✓",
                                detail="、".join(t.name for t in auto_batch),
                                accent="#4ade80",
                                lines=self._build_hud_lines(cfg),
                            )
                        self._hold_hud_banner(cfg, seconds=3.0)
                        continue

                # 无到期任务：进入低占用静默待机（每秒刷新 5 行倒计时，每 4s 做一次 <1ms 游记/活跃红点扫描）
                nxt = min(all_schedulable, key=lambda t: t.next_run)
                with self._lock:
                    self._loop_state = "waiting"
                    self._current_task_id = None
                    self._ready_wait_tasks = []
                    self._next_wake_task_id = nxt.id
                    self._next_wake_task_name = nxt.name
                    self._next_wake_at = nxt.next_run

                wait_sec = max(0.0, nxt.next_run - time.time())
                logger.info(
                    "[循环守护] 静默待机中，下一个到期项「%s」还剩 %.0f 秒",
                    nxt.name,
                    wait_sec,
                )
                probe_ctrl = None
                if cfg.controller != "mock":
                    try:
                        probe_ctrl = create_controller(
                            kind=cfg.controller,
                            window_keyword=cfg.window_keyword,
                            adb_address=cfg.adb_address or None,
                            dry_run=True,
                        )
                        if probe_ctrl.post_connection().wait().succeeded:
                            probe_ctrl.set_screenshot_use_raw_size(True)
                        else:
                            probe_ctrl = None
                    except Exception:
                        probe_ctrl = None

                last_red_probe = 0.0
                self._wake_event.clear()
                try:
                    while not self._stop_requested:
                        now_loop = time.time()
                        rem = nxt.next_run - now_loop
                        if rem <= 0:
                            break
                        if (
                            probe_ctrl is not None
                            and (now_loop - last_red_probe) >= 4.0
                        ):
                            last_red_probe = now_loop
                            frame = probe_ctrl.post_screencap().wait().get()
                            if frame is not None:
                                snap, _ = self._observe_red_dots(frame)
                                if any(snap.values()):
                                    break
                                # 待机倒计时期间玩家主动打开磨坊时，自动跟踪并在退出磨坊时校准真实剩余秒数
                                if any(
                                    t.id == "MillAuto" and t.enabled for t in cfg.tasks
                                ) and is_in_mill_fast(frame):
                                    self._resync_mill_on_manual_visit(
                                        probe_ctrl, frame, cfg, hud
                                    )
                                    break
                        if hud is not None:
                            rem_str = _fmt_hms(int(rem))
                            hud.update(
                                title="仅提示 · 待机"
                                if cfg.notify_only
                                else "切窗接管 · 待机",
                                detail=f"最近: {nxt.name} ({rem_str})",
                                accent="#94a3b8",
                                lines=self._build_hud_lines(cfg, now_ts=now_loop),
                            )
                        if self._wake_event.wait(timeout=min(1.0, rem)):
                            break
                finally:
                    if probe_ctrl is not None and hasattr(probe_ctrl, "close"):
                        probe_ctrl.close()
        except Exception as exc:
            logger.exception("[循环守护] 自动循环异常: %s", exc)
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

    def _resync_mill_on_manual_visit(
        self,
        ctrl: Any,
        first_frame: Any,
        cfg: QueueConfig,
        hud: GameOverlayHUD | None,
    ) -> None:
        """待机期间玩家主动进入磨坊时静默跟踪，退出磨坊瞬间按真实槽位剩余时长校准倒计时。"""
        last_mill_frame = (
            first_frame if not is_mill_popup_open_fast(first_frame) else None
        )
        logger.info(
            "[磨坊动态计时] 待机期间检测到手动打开「磨坊」，退出时将自动同步真实槽位倒计时"
        )
        if hud is not None:
            hud.update(
                title="磨坊计时校准中",
                detail="已检测到打开磨坊（不抢键鼠，退出后同步真实槽位剩余时间）",
                accent="#38bdf8",
                lines=self._build_hud_lines(cfg),
            )
        while not self._stop_requested:
            if self._wake_event.wait(timeout=1.0):
                return
            cur_img = ctrl.post_screencap().wait().get()
            if cur_img is None:
                continue
            if is_in_mill_fast(cur_img):
                if not is_mill_popup_open_fast(cur_img):
                    last_mill_frame = cur_img
            else:
                break
        if self._stop_requested or last_mill_frame is None:
            return
        with self._lock:
            mill_item = next(
                (t for t in self._config.tasks if t.id == "MillAuto" and t.enabled),
                None,
            )
            if mill_item is None:
                return
            mill_item.next_run = self._apply_mill_dynamic_next_run_locked(
                mill_item, last_mill_frame
            )
            save_queue_config(self._config, self.config_path)
        if hud is not None:
            hud.update(
                title="磨坊计时已同步 ✓",
                detail="已按槽位真实剩余时长更新下次提醒",
                accent="#4ade80",
                lines=self._build_hud_lines(cfg),
            )
        self._hold_hud_banner(cfg, seconds=2.5)

    def _apply_mill_dynamic_next_run_locked(
        self, mill_item: TaskQueueItem, last_mill_frame: Any
    ) -> float:
        """根据退出磨坊前最后一帧槽位剩余时长计算精确下次提醒时间；无研磨槽时回退配置间隔。"""
        collect_th = int(mill_item.params.get("collect_threshold", 3))
        buf_sec = float(mill_item.params.get("buffer_sec", 2.0))
        if last_mill_frame is not None:
            try:
                sleep_sec, _states, details = inspect_mill_countdown(
                    last_mill_frame,
                    collect_threshold=collect_th,
                    buffer_sec=buf_sec,
                )
                if sleep_sec is not None and sleep_sec > 0:
                    logger.info(
                        "[磨坊动态计时] 按槽位真实剩余时间设定下次提醒: %s | 队列: [%s]",
                        fmt_duration(sleep_sec),
                        ", ".join(details),
                    )
                    return time.time() + float(sleep_sec)
            except Exception as exc:
                logger.warning("解析磨坊槽位剩余时间失败，回退配置间隔: %s", exc)
        return compute_next_run(mill_item.schedule_mode, mill_item.interval_minutes)

    def _wait_notify_only(
        self,
        cfg: QueueConfig,
        due_tasks: list[TaskQueueItem],
        hud: GameOverlayHUD | None,
    ) -> None:
        """仅提示模式：全程 0 键鼠输入，最多 5 行展示到期与红点提醒；手动进出对应窗口后自动按真实进度重置计时。"""
        hints = [
            {
                "id": t.id,
                "name": t.name,
                "ui_hint": TASK_TRIGGER_UI_HINT.get(t.id, "手动处理"),
            }
            for t in due_tasks
        ]
        with self._lock:
            red_snap = dict(self._red_dots)
            if red_snap.get("battle_pass"):
                hints.insert(
                    0, {"id": "RedDotBP", "name": "游记红点(F2)", "ui_hint": "F2 游记"}
                )
            if red_snap.get("active"):
                hints.insert(
                    0,
                    {
                        "id": "RedDotActive",
                        "name": "活跃红点(F5)",
                        "ui_hint": "F5 活跃",
                    },
                )
            self._loop_state = "notify_wait"
            self._ready_wait_tasks = hints
            self._current_task_id = None

        preview = "、".join(x["name"] for x in hints[:2])
        if len(hints) > 2:
            preview += f" 等{len(hints)}项"
        logger.info(
            "[仅提示模式] %d 项待办提醒中，全程不接管键鼠: %s",
            len(hints),
            preview,
        )

        def _refresh_notify_hud() -> None:
            if hud is None:
                return
            with self._lock:
                cnt = len(due_tasks) + sum(1 for v in self._red_dots.values() if v)
            hud.update(
                title=f"仅提示 ({cnt}项待办)",
                detail="全程不碰键鼠 · 手动打开界面处理后自动重置计时",
                accent="#a78bfa",
                lines=self._build_hud_lines(cfg),
            )

        _refresh_notify_hud()

        ctrl = create_controller(
            kind=cfg.controller,
            window_keyword=cfg.window_keyword,
            adb_address=cfg.adb_address or None,
            dry_run=True,
        )
        due_ids = [t.id for t in due_tasks]
        id_to_item = {t.id: t for t in due_tasks}
        try:
            conn = ctrl.post_connection().wait()
            if not conn.succeeded:
                self._wake_event.clear()
                self._wake_event.wait(timeout=2.0)
                return
            ctrl.set_screenshot_use_raw_size(True)
            self._wake_event.clear()
            while not self._stop_requested:
                with self._lock:
                    if not self._config.notify_only:
                        return
                img = ctrl.post_screencap().wait().get()
                if img is not None:
                    red_now, red_changed = self._observe_red_dots(img)
                    if red_changed:
                        if not due_tasks and not any(red_now.values()):
                            if hud is not None:
                                hud.update(
                                    title="红点已清空 ✓",
                                    detail="游记/活跃红点已处理，恢复静默待机",
                                    accent="#4ade80",
                                    lines=self._build_hud_lines(cfg),
                                )
                            self._hold_hud_banner(cfg, seconds=3.0)
                            return
                        _refresh_notify_hud()

                    hit = detect_triggered_ui(due_ids, img)
                    if hit is not None:
                        ui_name, matched_ids = hit
                        matched_items = [id_to_item[tid] for tid in matched_ids]
                        done_names = "、".join(t.name for t in matched_items)
                        last_mill_frame = (
                            img
                            if (
                                is_in_mill_fast(img)
                                and not is_mill_popup_open_fast(img)
                            )
                            else None
                        )
                        logger.info(
                            "[仅提示模式] 检测到玩家已手动打开「%s」，等待手动处理并关闭界面后自动重新计时",
                            ui_name,
                        )
                        if hud is not None:
                            hud.update(
                                title=f"仅提示 · {ui_name}",
                                detail=f"手动处理中（不抢键鼠，退出后自动重置 {done_names} 计时）",
                                accent="#38bdf8",
                                lines=self._build_hud_lines(cfg),
                            )
                        off_ui_streak = 0
                        while not self._stop_requested:
                            if self._wake_event.wait(timeout=1.0):
                                return
                            with self._lock:
                                if not self._config.notify_only:
                                    return
                            cur_img = ctrl.post_screencap().wait().get()
                            if cur_img is not None:
                                if is_in_mill_fast(cur_img):
                                    off_ui_streak = 0
                                    if not is_mill_popup_open_fast(cur_img):
                                        last_mill_frame = cur_img
                                    continue
                                if (
                                    detect_triggered_ui(matched_ids, cur_img)
                                    is not None
                                ):
                                    off_ui_streak = 0
                                    continue
                                # 若从家园中枢点进建筑管理/耕作小屋等子页，等待真正回到大世界/ESC菜单或连续脱离界面
                                if ui_name == "家园中枢":
                                    if detect_top_red_dots(cur_img) is not None:
                                        break
                                    off_ui_streak += 1
                                    if off_ui_streak >= 4:
                                        break
                                else:
                                    break
                        if self._stop_requested:
                            return
                        # 若从家园中枢点进了磨坊再退出，顺手用磨坊真实槽位帧同步更新磨坊倒计时
                        if (
                            last_mill_frame is not None
                            and "MillAuto" not in matched_ids
                        ):
                            mill_cfg_item = next(
                                (
                                    t
                                    for t in cfg.tasks
                                    if t.id == "MillAuto" and t.enabled
                                ),
                                None,
                            )
                            if mill_cfg_item is not None:
                                matched_items.append(mill_cfg_item)
                                done_names = "、".join(t.name for t in matched_items)

                        with self._lock:
                            if not self._config.notify_only:
                                return
                            for item in matched_items:
                                if not cfg.dry_run:
                                    self._daily_state.mark_completed(item.id)
                                if item.id == "MillAuto":
                                    nxt_ts = self._apply_mill_dynamic_next_run_locked(
                                        item, last_mill_frame
                                    )
                                else:
                                    nxt_ts = compute_next_run(
                                        item.schedule_mode, item.interval_minutes
                                    )
                                self._task_statuses[item.id] = "done"
                                for stored in self._config.tasks:
                                    if stored.id == item.id:
                                        stored.next_run = nxt_ts
                                        break
                            save_queue_config(self._config, self.config_path)
                            self._loop_state = "completed"
                        logger.info(
                            "[仅提示模式] 已检测到退出「%s」，%s 计时已重置",
                            ui_name,
                            done_names,
                        )
                        if hud is not None:
                            hud.update(
                                title="任务完成 ✓",
                                detail=f"{done_names} · 已手动处理，重新进入静默计时",
                                accent="#4ade80",
                                lines=self._build_hud_lines(cfg),
                            )
                        self._hold_hud_banner(cfg, seconds=4.0)
                        return
                else:
                    _refresh_notify_hud()
                if self._wake_event.wait(timeout=2.0):
                    return
                _refresh_notify_hud()
        finally:
            if hasattr(ctrl, "close"):
                ctrl.close()

    def _wait_until_user_opens_ui(
        self,
        cfg: QueueConfig,
        due_tasks: list[TaskQueueItem],
        hud: GameOverlayHUD | None,
    ) -> tuple[str, list[TaskQueueItem], list[str]] | None:
        """静默监听：后台每 2s 只读截屏匹配模板与游记/活跃红点，玩家手动打开对应窗口后提示接管。"""
        hints = [
            {
                "id": t.id,
                "name": t.name,
                "ui_hint": TASK_TRIGGER_UI_HINT.get(t.id, "对应界面"),
            }
            for t in due_tasks
        ]
        with self._lock:
            red_snap = dict(self._red_dots)
            if red_snap.get("battle_pass"):
                hints.insert(
                    0,
                    {"id": "RedDotBP", "name": "游记红点奖励", "ui_hint": "游记 (F2)"},
                )
            if red_snap.get("active"):
                hints.insert(
                    0,
                    {
                        "id": "RedDotActive",
                        "name": "活跃红点奖励",
                        "ui_hint": "活跃 (F5)",
                    },
                )
            self._loop_state = "ready_wait"
            self._ready_wait_tasks = hints
            self._current_task_id = None

        first = hints[0] if hints else {"name": "红点巡检", "ui_hint": "对应界面"}
        logger.info(
            "[静默待命] %d 项待接管项已就绪，保持静默不抢键鼠；手动打开「%s」自动接管（%s）",
            len(hints),
            first["ui_hint"],
            first["name"],
        )

        def _refresh_wait_hud() -> None:
            if hud is None:
                return
            with self._lock:
                cnt = len(due_tasks) + sum(1 for v in self._red_dots.values() if v)
            hud.update(
                title=f"静默待命 ({cnt}项)",
                detail=f"打开「{first['ui_hint']}」自动接管: {first['name']}",
                accent="#f59e0b",
                lines=self._build_hud_lines(cfg),
            )

        _refresh_wait_hud()

        ctrl = create_controller(
            kind=cfg.controller,
            window_keyword=cfg.window_keyword,
            adb_address=cfg.adb_address or None,
            dry_run=True,  # 只读截屏监听，绝不发送任何键鼠输入
        )
        due_ids = [t.id for t in due_tasks]
        id_to_item = {t.id: t for t in due_tasks}
        try:
            conn = ctrl.post_connection().wait()
            if not conn.succeeded:
                time.sleep(1.5)
                return None
            ctrl.set_screenshot_use_raw_size(True)
            self._wake_event.clear()
            while not self._stop_requested:
                with self._lock:
                    if self._config.notify_only or not self._config.wait_for_manual_ui:
                        return None
                    # 若在等待切窗期间有其它定时任务也到期了，退回外层重新汇总 due_tasks
                    now_chk = time.time()
                    newly_due = any(
                        t.enabled
                        and t.schedule_mode != "manual"
                        and t.id not in DAILY_AUTO_ONCE_TASKS
                        and t.id != "ReturnHomeMenu"
                        and t.id not in id_to_item
                        and t.next_run <= now_chk
                        for t in self._config.tasks
                    )
                    if newly_due:
                        return None
                img = ctrl.post_screencap().wait().get()
                if img is not None:
                    red_now, red_changed = self._observe_red_dots(img)
                    if red_changed:
                        if not due_tasks and not any(red_now.values()):
                            return None
                        _refresh_wait_hud()

                    hit = detect_triggered_ui(due_ids, img, red_dots=red_now)
                    if hit is not None:
                        ui_name, matched_ids = hit
                        red_keys: list[str] = []
                        matched_items: list[TaskQueueItem] = []
                        for tid in matched_ids:
                            if tid == "__RedDotActive__":
                                matched_items.append(self._make_red_dot_task(tid))
                                red_keys.append("active")
                            elif tid == "__RedDotBattlePass__":
                                matched_items.append(self._make_red_dot_task(tid))
                                red_keys.append("battle_pass")
                            else:
                                matched_items.append(id_to_item[tid])
                        names_str = "、".join(t.name for t in matched_items)
                        logger.info(
                            "[静默接管] 检测到手动打开「%s」窗口，悬浮窗提示接管并开始执行: %s",
                            ui_name,
                            names_str,
                        )
                        if hud is not None:
                            hud.update(
                                title=f"已接管 · {ui_name}",
                                detail=f"正在执行: {matched_items[0].name}",
                                accent="#38bdf8",
                                lines=[],
                            )
                        return ui_name, matched_items, red_keys
                if self._wake_event.wait(timeout=2.0):
                    return None
                _refresh_wait_hud()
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
        active_title: str = "执行中",
        skip_daily_mark: bool = False,
    ) -> dict[str, str]:
        app: MaaAPApp | None = None
        results: dict[str, str] = {}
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
                        results[item.id] = "stopped"
                        continue
                    if (
                        not update_schedule
                        and not skip_daily_mark
                        and cfg.skip_completed_today
                        and not cfg.dry_run
                        and self._daily_state.is_completed_today(item.id)
                    ):
                        self._task_statuses[item.id] = "skipped_today"
                        results[item.id] = "skipped_today"
                        logger.info(
                            "=== [队列] 今日已完成，跳过: %s (%s) ===",
                            item.name,
                            item.id,
                        )
                        continue
                    if not skip_daily_mark:
                        self._current_task_id = item.id
                        self._task_statuses[item.id] = "running"

                # 自动化点击期间自动收起为单行 24px 顶条，彻底避开 y>=33px 的所有游戏页签与 OCR 区域
                if hud is not None:
                    hud.update(
                        title=active_title,
                        detail=item.name,
                        accent="#38bdf8",
                        lines=[],
                    )

                params = copy.deepcopy(item.params)
                params["dry_run"] = cfg.dry_run
                # 循环守护下磨坊采用单轮收补模式：收完补满后直接记录真实槽位倒计时并交回静默循环
                if item.id == "MillAuto" and update_schedule:
                    params["single_pass"] = True
                override: dict[str, Any] = {
                    item.id: {
                        "custom_action_param": params,
                        "next": [],
                    }
                }
                started_task_ts = time.time()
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
                    if not skip_daily_mark:
                        self._task_statuses[item.id] = status
                    results[item.id] = status
                    if status == "done" and not cfg.dry_run and not skip_daily_mark:
                        self._daily_state.mark_completed(item.id)
                    if not skip_daily_mark and (
                        status == "done"
                        or (update_schedule and status in ("done", "failed"))
                    ):
                        if status == "done" and item.id == "MillAuto":
                            est = get_last_mill_estimate()
                            if (
                                est is not None
                                and float(est.get("ts", 0.0) or 0.0) >= started_task_ts
                                and isinstance(est.get("sleep_sec"), (int, float))
                                and float(est["sleep_sec"]) > 0
                            ):
                                nxt_ts = time.time() + float(est["sleep_sec"])
                            else:
                                nxt_ts = compute_next_run(
                                    item.schedule_mode, item.interval_minutes
                                )
                        elif status == "done":
                            nxt_ts = compute_next_run(
                                item.schedule_mode, item.interval_minutes
                            )
                        else:
                            nxt_ts = time.time() + 600.0
                        for stored in self._config.tasks:
                            if stored.id == item.id:
                                stored.next_run = nxt_ts
                                break
                        save_queue_config(self._config, self.config_path)

                if hud is not None and status == "done":
                    hud.update(
                        title="任务完成 ✓",
                        detail=item.name,
                        accent="#4ade80",
                        lines=[],
                    )
                logger.info("=== [队列] 任务结束: %s -> %s ===", item.name, status)
        finally:
            if app is not None:
                app.close()
            with self._lock:
                self._app = None
        return results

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

            hud = self._start_overlay_if_needed(
                cfg, "队列启动", f"共 {len(enabled_tasks)} 个任务"
            )
            logger.info(
                "开始按顺序执行 %d 个任务: %s | controller=%s | dry_run=%s",
                len(enabled_tasks),
                [t.name for t in enabled_tasks],
                cfg.controller,
                cfg.dry_run,
            )
            results = self._execute_batch(
                cfg, enabled_tasks, update_schedule=False, hud=hud
            )
            done_names = [t.name for t in enabled_tasks if results.get(t.id) == "done"]
            if hud is not None and not self._stop_requested:
                if done_names:
                    hud.update(
                        title="任务完成 ✓",
                        detail="、".join(done_names),
                        accent="#4ade80",
                    )
                else:
                    hud.update(
                        title="队列已结束",
                        detail="无新执行任务（今日已完成或执行失败）",
                        accent="#94a3b8",
                    )
                self._hold_hud_banner(cfg, seconds=3.5)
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
