"""每日任务完成状态持久化（按游戏凌晨 04:00 刷新，支持中断重跑自动跳过已完成项）。"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 不计入「每日仅跑一次」的周期循环型/路由型任务（DailyClaim / SeedShop / CommissionDaily 按日记录一次）
NON_ONCE_PER_DAY_TASKS: frozenset[str] = frozenset(
    {"ReturnHomeMenu", "MillAuto", "CookAuto", "ClearAllCommissions"}
)


def game_day_key(now: dt.datetime | None = None, reset_hour: int = 4) -> str:
    """计算当前所属游戏日（默认凌晨 04:00 跨日）。"""
    current = now or dt.datetime.now()
    shifted = current - dt.timedelta(hours=reset_hour)
    return shifted.strftime("%Y-%m-%d")


class DailyStateStore:
    """将今日已完成的日常任务 ID 持久化到本地 JSON，跨日自动清空。"""

    def __init__(self, path: Path | None = None, reset_hour: int = 4):
        self.path = path or (Path.cwd() / "daily_state.json")
        self.reset_hour = reset_hour

    def _load_raw(self, now: dt.datetime | None = None) -> dict[str, Any]:
        today = game_day_key(now, self.reset_hour)
        if not self.path.exists():
            return {"day": today, "completed": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("day") != today:
                return {"day": today, "completed": {}}
            completed = data.get("completed")
            if not isinstance(completed, dict):
                completed = {}
            return {"day": today, "completed": completed}
        except Exception as exc:
            logger.warning("读取每日状态文件 %s 失败，已重置: %s", self.path, exc)
            return {"day": today, "completed": {}}

    def _save_raw(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def get_snapshot(self, now: dt.datetime | None = None) -> dict[str, Any]:
        return self._load_raw(now)

    def is_completed_today(self, task_id: str, now: dt.datetime | None = None) -> bool:
        if task_id in NON_ONCE_PER_DAY_TASKS:
            return False
        return task_id in self._load_raw(now)["completed"]

    def mark_completed(self, task_id: str, now: dt.datetime | None = None) -> None:
        if task_id in NON_ONCE_PER_DAY_TASKS:
            return
        data = self._load_raw(now)
        ts = (now or dt.datetime.now()).strftime("%H:%M:%S")
        data["completed"][task_id] = ts
        self._save_raw(data)

    def unmark_completed(self, task_id: str, now: dt.datetime | None = None) -> None:
        data = self._load_raw(now)
        if task_id in data["completed"]:
            data["completed"].pop(task_id, None)
            self._save_raw(data)

    def reset_today(self, now: dt.datetime | None = None) -> dict[str, Any]:
        data = {"day": game_day_key(now, self.reset_hour), "completed": {}}
        self._save_raw(data)
        return data
