"""磨坊自动收菜与生产 CustomAction（迁移自 azur-mill-auto，适配 MaaFramework 跨平台 Controller）。

核心特性：
- 通过 MaaFramework Controller 统一截屏与点击，支持 Linux Hyprland / Windows / ADB。
- 无轮询定时唤醒：RapidOCR 读取预计制作时间与队列倒计时，等待期间 0 截屏、0 OCR、0 鼠标操作。
- 原料不足自动在弹窗中扫描并切换 1~5 星品质；全部品质耗尽自动顺延至下一个配方。
- 可选 systemd-inhibit 防熄屏与 Hyprland DPMS 保活。
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from maa.context import Context
from maa.custom_action import CustomAction

from maa_ap.controllers.hyprland_uinput import get_hyprland_cursor_pos
from maa_ap.tasks.daily import _DailyHelper, ocr_find_text
from maa_ap.tasks.home import (
    NORM_BUILDING_GRID,
    NORM_HUB_BUILDING_MANAGE_BTN,
    open_home_hub,
)
from maa_ap.vision.fast import match_template
from maa_ap.vision.ocr import (
    fmt_duration,
    get_ocr_engine,
    ocr_roi_texts,
    parse_chinese_duration,
    parse_slot_progress,
)

logger = logging.getLogger(__name__)

# 2560x1440 基准坐标
RECIPES: tuple[tuple[str, tuple[int, int]], ...] = (
    ("新月薯泥", (890, 610)),
    ("狼椒粉", (1345, 610)),
    ("红茄酱", (890, 800)),
    ("玉米粉", (1345, 800)),
    ("派派粉", (890, 990)),
)

SLOT_ROIS: tuple[tuple[int, int, int, int], ...] = (
    (250, 720, 630, 860),
    (255, 855, 635, 995),
    (260, 990, 640, 1130),
    (265, 1125, 645, 1265),
)

SLOT_TEXT_ROIS: tuple[tuple[int, int, int, int], ...] = (
    (395, 740, 585, 845),
    (400, 875, 590, 980),
    (405, 1010, 595, 1115),
    (410, 1145, 600, 1250),
)

SLOT_COLLECT_PTS: tuple[tuple[int, int], ...] = (
    (583, 757),
    (588, 889),
    (593, 1021),
    (598, 1153),
)

BTN_QUALITY_SWITCH = (1770, 455)
BTN_MAX = (2215, 1105)
BTN_PRODUCE = (2100, 1205)

ROI_DURATION = (1735, 1170, 1960, 1212)
ROI_QTY = (1850, 1082, 2050, 1132)
ROI_STOCK = (1640, 515, 1850, 565)

POPUP_QUALITY_POS: dict[int, tuple[int, int]] = {
    1: (880, 580),
    2: (1076, 580),
    3: (1272, 580),
    4: (1468, 580),
    5: (1664, 580),
}
POPUP_BTN_USE = (1845, 1000)
POPUP_BTN_CLOSE = (2100, 385)
BLANK_DISMISS_PT = (1280, 1320)

ROI_MAX_BTN = (2150, 1050, 2280, 1160)
ROI_POPUP_USE = (1730, 940, 1960, 1060)

MATCH_THRESHOLD = 0.80


def _match_score(
    img: np.ndarray, roi: tuple[int, int, int, int], tpl: np.ndarray
) -> float:
    x1, y1, x2, y2 = roi
    patch = img[y1:y2, x1:x2]
    res = cv2.matchTemplate(patch, tpl, cv2.TM_CCOEFF_NORMED)
    return float(cv2.minMaxLoc(res)[1])


@dataclass
class MillConfig:
    collect_threshold: int = 3
    buffer_sec: float = 2.0
    qualities: tuple[int, ...] = (1, 2, 3, 4, 5)
    start_recipe: str = "新月薯泥"
    empty_sleep: float = 60.0
    stop_when_empty: bool = False
    keep_awake: bool = True
    open_from_hub: bool = True
    dry_run: bool = False
    max_cycles: int = 0  # 0 表示无限循环直到外部停止或耗尽退出
    single_pass: bool = (
        False  # 循环守护模式下单轮收菜补满后记录真实剩余秒数并立即退回静默
    )

    @classmethod
    def from_json(cls, raw: str) -> "MillConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        qualities = data.get("qualities", [1, 2, 3, 4, 5])
        if isinstance(qualities, str):
            qualities = [int(q.strip()) for q in qualities.split(",") if q.strip()]
        return cls(
            collect_threshold=int(data.get("collect_threshold", 3)),
            buffer_sec=float(data.get("buffer_sec", 2.0)),
            qualities=tuple(int(q) for q in qualities),
            start_recipe=str(data.get("start_recipe", "新月薯泥")),
            empty_sleep=float(data.get("empty_sleep", 60.0)),
            stop_when_empty=bool(data.get("stop_when_empty", False)),
            keep_awake=bool(data.get("keep_awake", True)),
            open_from_hub=bool(data.get("open_from_hub", True)),
            dry_run=bool(data.get("dry_run", False)),
            max_cycles=int(data.get("max_cycles", 0)),
            single_pass=bool(data.get("single_pass", False)),
        )


_LAST_MILL_ESTIMATE: dict[str, object] | None = None
_CACHED_MILL_TEMPLATES: dict[str, np.ndarray] | None = None


def get_last_mill_estimate() -> dict[str, object] | None:
    """获取最近一次磨坊运行或界面退出时测得的真实槽位剩余倒计时快照。"""
    return dict(_LAST_MILL_ESTIMATE) if _LAST_MILL_ESTIMATE is not None else None


def _get_mill_templates_default() -> dict[str, np.ndarray]:
    global _CACHED_MILL_TEMPLATES
    if _CACHED_MILL_TEMPLATES is None:
        tpl_dir = (
            Path(__file__).resolve().parent.parent.parent
            / "assets"
            / "resource"
            / "base"
            / "image"
            / "mill"
        )
        loaded: dict[str, np.ndarray] = {}
        for name in ("idle_slot", "done_slot", "max_btn", "popup_use"):
            im = cv2.imread(str(tpl_dir / f"{name}.png"))
            if im is None:
                raise RuntimeError(f"缺少磨坊模板: {tpl_dir / name}.png")
            loaded[name] = im
        _CACHED_MILL_TEMPLATES = loaded
    return _CACHED_MILL_TEMPLATES


def inspect_mill_countdown(
    img: np.ndarray,
    collect_threshold: int = 3,
    buffer_sec: float = 2.0,
) -> tuple[float | None, list[str], list[str]]:
    """只读解析一帧磨坊界面的 4 槽状态与距离达到收菜阈值的真实剩余秒数。

    若画面不在磨坊界面或 4 槽无正在研磨的条目，sleep_sec 返回 None。
    """
    global _LAST_MILL_ESTIMATE
    if img is None or img.size == 0:
        return None, [], []
    work = (
        img
        if img.shape[:2] == (1440, 2560)
        else cv2.resize(img, (2560, 1440), interpolation=cv2.INTER_AREA)
    )
    tpls = _get_mill_templates_default()

    is_mill = (
        match_template(
            work, "mill_header_label", (0.03, 0.13, 0.12, 0.21), threshold=0.76
        )
        is not None
        or _match_score(work, ROI_MAX_BTN, tpls["max_btn"]) >= MATCH_THRESHOLD
        or any(
            _match_score(work, roi, tpls["idle_slot"]) >= MATCH_THRESHOLD
            for roi in SLOT_ROIS
        )
        or any(
            _match_score(work, roi, tpls["done_slot"]) >= MATCH_THRESHOLD
            for roi in SLOT_ROIS
        )
    )
    if not is_mill:
        return None, [], []

    states: list[str] = []
    for roi in SLOT_ROIS:
        if _match_score(work, roi, tpls["done_slot"]) >= MATCH_THRESHOLD:
            states.append("done")
        elif _match_score(work, roi, tpls["idle_slot"]) >= MATCH_THRESHOLD:
            states.append("idle")
        else:
            states.append("active")

    sec_per_item = 1.0
    dur_val = None
    for t in ocr_roi_texts(work, ROI_DURATION):
        dur_val = parse_chinese_duration(t)
        if dur_val is not None:
            break
    qty_val = None
    for t in ocr_roi_texts(work, ROI_QTY):
        m = re.search(r"\d+", t)
        if m:
            qty_val = int(m.group(0))
            break
    if dur_val and qty_val and qty_val > 0:
        sec_per_item = dur_val / qty_val

    active_indices = [i for i, st in enumerate(states) if st == "active"]
    done_cnt = states.count("done")
    if not active_indices:
        logger.info("[磨坊动态计时] 当前 4 槽状态=%s（无研磨中槽位）", states)
        return None, states, []

    need_more_done = (
        max(1, collect_threshold - done_cnt) if done_cnt < collect_threshold else 1
    )
    target_active = active_indices[: min(need_more_done, len(active_indices))]
    total_sec = 0.0
    details: list[str] = []
    for idx in target_active:
        prog = None
        slot_dur = None
        for t in ocr_roi_texts(work, SLOT_TEXT_ROIS[idx]):
            if "/" in t:
                p = parse_slot_progress(t)
                if p:
                    prog = p
                continue
            d = parse_chinese_duration(t)
            if d is not None:
                slot_dur = d
        if slot_dur is not None:
            rem = float(slot_dur)
        elif prog is not None:
            rem = max(1.0, (prog[1] - prog[0]) * sec_per_item)
        else:
            rem = 60.0 * sec_per_item
        total_sec += rem
        details.append(f"槽{idx + 1}:{fmt_duration(rem)}")

    sleep_sec = max(5.0, total_sec + buffer_sec)
    _LAST_MILL_ESTIMATE = {
        "ts": time.time(),
        "sleep_sec": sleep_sec,
        "details": details,
        "states": states,
        "exhausted": False,
    }
    return sleep_sec, states, details


class MillAutoAction(CustomAction):
    """MaaFramework CustomAction：磨坊无轮询定时收菜与自动补单。"""

    def __init__(self, template_dir: Path):
        super().__init__()
        self.template_dir = template_dir
        self._templates: dict[str, np.ndarray] | None = None

    def _load_templates(self) -> dict[str, np.ndarray]:
        if self._templates is None:
            names = ("idle_slot", "done_slot", "max_btn", "popup_use")
            loaded: dict[str, np.ndarray] = {}
            for name in names:
                path = self.template_dir / f"{name}.png"
                img = cv2.imread(str(path))
                if img is None:
                    raise RuntimeError(f"缺少磨坊模板文件: {path}")
                loaded[name] = img
            self._templates = loaded
        return self._templates

    def run(
        self, context: Context, argv: CustomAction.RunArg
    ) -> CustomAction.RunResult:
        cfg = MillConfig.from_json(argv.custom_action_param)
        templates = self._load_templates()
        runner = _MillSession(context=context, cfg=cfg, templates=templates)
        ok = runner.run()
        return CustomAction.RunResult(success=ok)


class _MillSession:
    def __init__(
        self, context: Context, cfg: MillConfig, templates: dict[str, np.ndarray]
    ):
        self.context = context
        self.controller = context.tasker.controller
        self.cfg = cfg
        self.tpl_idle = templates["idle_slot"]
        self.tpl_done = templates["done_slot"]
        self.tpl_max = templates["max_btn"]
        self.tpl_popup_use = templates["popup_use"]

        names = [r[0] for r in RECIPES]
        if cfg.start_recipe not in names:
            raise ValueError(
                f"无效起始配方: {cfg.start_recipe}（可选: {', '.join(names)}）"
            )
        self.recipe_idx = names.index(cfg.start_recipe)
        self.current_selected_recipe: int | None = None
        self.quality_idx = 0
        self.sec_per_item = 1.0
        self.slot_exact_durations: list[int | None] = [None, None, None, None]
        self.inhibit_proc: subprocess.Popen | None = None
        self._paused_logged = False

    def _stopping(self) -> bool:
        return bool(self.context.tasker.stopping)

    def _grab(self) -> np.ndarray:
        job = self.controller.post_screencap().wait()
        img = job.get()
        if img is None:
            raise RuntimeError("Controller 截屏返回空图像")
        return img

    def _click(self, pt: tuple[int, int], delay_after: float = 0.22) -> None:
        if not self.cfg.dry_run:
            self.controller.post_click(pt[0], pt[1]).wait()
        if delay_after > 0:
            time.sleep(delay_after)

    def _start_keep_awake(self) -> None:
        if self.cfg.dry_run or not self.cfg.keep_awake:
            return
        try:
            self.inhibit_proc = subprocess.Popen(
                [
                    "systemd-inhibit",
                    "--what=idle:sleep",
                    "--who=maa-ap",
                    "--why=MaaAP 磨坊自动生产",
                    "--mode=block",
                    "sleep",
                    "infinity",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            logger.info("已开启 systemd-inhibit 防熄屏保护")
        except Exception as exc:
            logger.warning("systemd-inhibit 启动失败（已忽略）: %s", exc)

    def _stop_keep_awake(self) -> None:
        if self.inhibit_proc is not None:
            try:
                self.inhibit_proc.terminate()
                self.inhibit_proc.wait(timeout=2)
            except Exception:
                self.inhibit_proc.kill()
            finally:
                self.inhibit_proc = None

    def _interruptible_sleep(self, seconds: float) -> None:
        end = time.time() + max(0.0, seconds)
        last_ping = time.time()
        last_pos = get_hyprland_cursor_pos()
        while not self._stopping():
            now = time.time()
            rem = end - now
            if rem <= 0:
                break
            if (
                self.cfg.keep_awake
                and not self.cfg.dry_run
                and (now - last_ping) >= 240.0
            ):
                cur_pos = get_hyprland_cursor_pos()
                if cur_pos == last_pos and hasattr(self.controller, "ping_keep_awake"):
                    self.controller.ping_keep_awake()
                last_pos = cur_pos
                last_ping = now
            time.sleep(min(0.5, rem))

    def _try_open_mill_from_hub(self) -> bool:
        """通过「家园中枢 → 建筑管理 → 磨坊」远程打开磨坊界面（支持待收取横幅覆盖时的石磨图标匹配）。"""
        helper = _DailyHelper(self.context, dry_run=self.cfg.dry_run)
        if not open_home_hub(helper):
            return False
        helper.click_norm(NORM_HUB_BUILDING_MANAGE_BTN, helper.grab(), delay=0.6)
        img = helper.wait_stable(timeout_sec=1.5)

        for scroll_pass in range(2):
            # 优先 1ms 石磨本体图标匹配（即使底部「磨坊」文字被「待收取」横幅盖住也能精准命中）
            icon_hit = match_template(
                img, "building_mill_icon", NORM_BUILDING_GRID, threshold=0.72
            )
            if icon_hit:
                logger.info(
                    "[磨坊] 图标模板命中磨坊建筑 (score=%.2f) @ %s，点击进入",
                    icon_hit[0],
                    icon_hit[1],
                )
                helper.click(icon_hit[1][0], icon_hit[1][1], delay=1.0)
                return self._is_mill_screen(self._grab())

            ocr_hit = ocr_find_text(img, ("磨坊",), NORM_BUILDING_GRID, exclude=())
            if ocr_hit:
                logger.info(
                    "[磨坊] OCR 命中「磨坊」卡片 (%d, %d)，点击进入",
                    ocr_hit[1][0],
                    ocr_hit[1][1] - 40,
                )
                helper.click(ocr_hit[1][0], ocr_hit[1][1] - 40, delay=1.0)
                return self._is_mill_screen(self._grab())

            if scroll_pass == 0:
                h, w = img.shape[:2]
                helper.controller.post_swipe(
                    int(0.45 * w), int(0.70 * h), int(0.45 * w), int(0.30 * h), 350
                ).wait()
                time.sleep(0.5)
                img = helper.grab()

        logger.warning("[磨坊] 在建筑管理中未检测到磨坊图标或文字")
        helper.press_key("esc", delay=0.5)
        return False

    def _is_mill_screen(self, img: np.ndarray) -> bool:
        return _match_score(img, ROI_MAX_BTN, self.tpl_max) >= MATCH_THRESHOLD

    def _is_popup_open(self, img: np.ndarray) -> bool:
        return _match_score(img, ROI_POPUP_USE, self.tpl_popup_use) >= MATCH_THRESHOLD

    def _inspect_slots(self, img: np.ndarray) -> list[str]:
        states: list[str] = []
        for roi in SLOT_ROIS:
            if _match_score(img, roi, self.tpl_done) >= MATCH_THRESHOLD:
                states.append("done")
            elif _match_score(img, roi, self.tpl_idle) >= MATCH_THRESHOLD:
                states.append("idle")
            else:
                states.append("active")
        return states

    def _read_right_duration_and_qty(
        self, img: np.ndarray
    ) -> tuple[int | None, int | None]:
        dur = None
        for t in ocr_roi_texts(img, ROI_DURATION):
            dur = parse_chinese_duration(t)
            if dur is not None:
                break
        qty = None
        for t in ocr_roi_texts(img, ROI_QTY):
            m = re.search(r"\d+", t)
            if m:
                qty = int(m.group(0))
                break
        if dur and qty and qty > 0:
            self.sec_per_item = dur / qty
        return dur, qty

    def _read_right_stock(self, img: np.ndarray) -> tuple[int, int] | None:
        for t in ocr_roi_texts(img, ROI_STOCK):
            parsed = parse_slot_progress(t)
            if parsed:
                return parsed
        return None

    def _estimate_slot_remaining(
        self, img: np.ndarray, slot_idx: int, state: str
    ) -> float:
        if state in ("done", "idle"):
            return 0.0
        prog = None
        dur = None
        for t in ocr_roi_texts(img, SLOT_TEXT_ROIS[slot_idx]):
            if "/" in t:
                p = parse_slot_progress(t)
                if p:
                    prog = p
                continue
            d = parse_chinese_duration(t)
            if d is not None:
                dur = d
        if dur is not None:
            return float(dur)
        exact = self.slot_exact_durations[slot_idx]
        if exact is not None:
            return float(exact)
        if prog:
            return max(0, prog[1] - prog[0]) * self.sec_per_item
        return 100.0 * self.sec_per_item

    def _calc_wait_until_collect(
        self, img: np.ndarray, states: list[str]
    ) -> tuple[float, list[str]]:
        active_indices = [i for i, st in enumerate(states) if st == "active"]
        done_cnt = states.count("done")
        need_more_done = max(0, self.cfg.collect_threshold - done_cnt)
        target_active = active_indices[: min(need_more_done, len(active_indices))]
        total_sec = 0.0
        details: list[str] = []
        for idx in target_active:
            rem = self._estimate_slot_remaining(img, idx, states[idx])
            total_sec += rem
            details.append(f"槽{idx + 1}:{fmt_duration(rem)}")
        return total_sec, details

    def _collect_all_done(self) -> int:
        clicks = 0
        for _ in range(6):
            img = self._grab()
            if not self._is_mill_screen(img) and not self._is_popup_open(img):
                self._click(BLANK_DISMISS_PT, delay_after=0.35)
                img = self._grab()

            states = self._inspect_slots(img)
            done_indices = [i for i, st in enumerate(states) if st == "done"]
            if not done_indices:
                break

            target_idx = done_indices[0]
            done_before = len(done_indices)
            logger.info(
                "磨坊收菜: 点击槽位 %d（当前已完成 %d 格）", target_idx + 1, done_before
            )
            self._click(SLOT_COLLECT_PTS[target_idx], delay_after=0.45)
            clicks += 1

            img_after = self._grab()
            if not self._is_mill_screen(img_after) and not self._is_popup_open(
                img_after
            ):
                self._click(BLANK_DISMISS_PT, delay_after=0.30)
                img_after = self._grab()

            done_after = self._inspect_slots(img_after).count("done")
            collected = max(0, done_before - done_after)
            for _ in range(collected):
                self.slot_exact_durations.pop(0)
                self.slot_exact_durations.append(None)
        return clicks

    def _read_popup_stocks(self, img: np.ndarray) -> dict[int, int]:
        stocks: dict[int, int] = {}
        ocr = get_ocr_engine()
        for star, (cx, _) in POPUP_QUALITY_POS.items():
            roi = img[630:674, cx - 75 : cx + 75]
            res, _ = ocr(roi)
            if not res:
                continue
            best = max(res, key=lambda r: min(pt[1] for pt in r[0]))
            m = re.search(r"\d+", best[1])
            if m:
                stocks[star] = int(m.group(0))
        return stocks

    def _select_available_quality_in_popup(self, min_needed: int) -> int | None:
        self._click(BTN_QUALITY_SWITCH, delay_after=0.35)
        popup_img = None
        for _ in range(4):
            img = self._grab()
            if self._is_popup_open(img):
                popup_img = img
                break
            time.sleep(0.25)

        if popup_img is None:
            logger.warning("未检测到原料品质选择弹窗")
            return None

        stocks = self._read_popup_stocks(popup_img)
        chosen_star = next(
            (
                s
                for s in self.cfg.qualities
                if stocks.get(s) is not None and stocks[s] >= min_needed
            ),
            None,
        )
        if chosen_star is None:
            logger.info("当前配方所有允许品质余量不足，关闭弹窗")
            self._click(POPUP_BTN_CLOSE, delay_after=0.25)
            return None

        logger.info("切换原料品质 -> %d星（余量 %d）", chosen_star, stocks[chosen_star])
        self._click(POPUP_QUALITY_POS[chosen_star], delay_after=0.20)
        self._click(POPUP_BTN_USE, delay_after=0.35)
        img = self._grab()
        if self._is_popup_open(img):
            self._click(POPUP_BTN_CLOSE, delay_after=0.25)
        return chosen_star

    def _try_produce_once(
        self, idle_before: int
    ) -> tuple[str, int, int | None, int | None, tuple[int, int] | None]:
        self._click(BTN_MAX, delay_after=0.25)
        img_before = self._grab()
        stock = self._read_right_stock(img_before)
        dur, qty = self._read_right_duration_and_qty(img_before)
        if stock is not None and stock[0] < stock[1]:
            return "insufficient", idle_before, dur, qty, stock

        for attempt in range(2):
            self._click(BTN_PRODUCE, delay_after=0.35)
            idle_after = idle_before
            for _ in range(5):
                img_after = self._grab()
                idle_after = self._inspect_slots(img_after).count("idle")
                if idle_after < idle_before:
                    if dur is not None:
                        new_slot_idx = 4 - idle_after - 1
                        if 0 <= new_slot_idx < 4:
                            self.slot_exact_durations[new_slot_idx] = dur
                    return "ok", idle_after, dur, qty, stock
                time.sleep(0.40)
            if attempt == 0:
                logger.info("材料充足但未检测到入队，重试点击「开始生产」")
        return "retry_failed", idle_before, dur, qty, stock

    def _fill_one_slot(self, idle_before: int) -> bool:
        tried_recipes = 0
        total_recipes = len(RECIPES)
        while tried_recipes < total_recipes and not self._stopping():
            r_name, pos = RECIPES[self.recipe_idx]
            if self.current_selected_recipe != self.recipe_idx:
                logger.info("选中配方: %s", r_name)
                self._click(pos, delay_after=0.30)
                self.current_selected_recipe = self.recipe_idx

            status, idle_after, dur, qty, stock = self._try_produce_once(idle_before)
            if status == "ok":
                cur_star = self.cfg.qualities[
                    min(self.quality_idx, len(self.cfg.qualities) - 1)
                ]
                logger.info(
                    "[入队成功] %s(%d星) x%s | 预计 %s | 剩余空位: %d",
                    r_name,
                    cur_star,
                    qty or "?",
                    fmt_duration(dur) if dur else "未知",
                    idle_after,
                )
                return True

            if status == "insufficient":
                min_unit = max(1, (stock[1] // max(1, qty or 1))) if stock else 3
                chosen = self._select_available_quality_in_popup(min_unit)
                if chosen is not None:
                    self.quality_idx = self.cfg.qualities.index(chosen)
                    status2, idle_after2, dur2, qty2, _ = self._try_produce_once(
                        idle_before
                    )
                    if status2 == "ok":
                        logger.info(
                            "[入队成功] %s(%d星) x%s | 预计 %s | 剩余空位: %d",
                            r_name,
                            chosen,
                            qty2 or "?",
                            fmt_duration(dur2) if dur2 else "未知",
                            idle_after2,
                        )
                        return True
            else:
                logger.warning("%s 重试点击开始生产仍未入队，跳过本轮", r_name)
                return False

            logger.info("%s 全部品质已磨完，切换下一个配方", r_name)
            self.recipe_idx = (self.recipe_idx + 1) % total_recipes
            self.quality_idx = 0
            self.current_selected_recipe = None
            tried_recipes += 1
        return False

    def _fill_all_idle_slots(self) -> tuple[int, bool]:
        filled = 0
        while not self._stopping():
            img = self._grab()
            idle_cnt = self._inspect_slots(img).count("idle")
            if idle_cnt == 0:
                return filled, False
            if not self._fill_one_slot(idle_cnt):
                return filled, True
            filled += 1
            time.sleep(0.25)
        return filled, False

    def run(self) -> bool:
        logger.info(
            "启动磨坊任务 | 起始配方=%s | 品质=%s | 收菜阈值=%d | dry_run=%s",
            RECIPES[self.recipe_idx][0],
            self.cfg.qualities,
            self.cfg.collect_threshold,
            self.cfg.dry_run,
        )
        self._start_keep_awake()
        cycles = 0
        try:
            while not self._stopping():
                if self.cfg.max_cycles > 0 and cycles >= self.cfg.max_cycles:
                    break
                cycles += 1

                img = self._grab()
                if self._is_popup_open(img):
                    if self.cfg.dry_run:
                        logger.info("[dry-run] 检测到原料选择弹窗打开")
                        return True
                    logger.info("检测到残留弹窗，自动关闭")
                    self._click(POPUP_BTN_CLOSE, delay_after=0.30)
                    continue

                if not self._is_mill_screen(img):
                    if self.cfg.dry_run:
                        logger.info("[dry-run] 当前不在磨坊界面")
                        return True
                    if self.cfg.open_from_hub and self._try_open_mill_from_hub():
                        continue
                    if self.cfg.single_pass:
                        logger.warning(
                            "单轮接管模式下未能在当前界面打开磨坊，交回外层循环稍后重试"
                        )
                        return False
                    if not self._paused_logged:
                        logger.info("当前不在磨坊界面，每 5 秒检测一次...")
                        self._paused_logged = True
                    self._interruptible_sleep(5.0)
                    continue

                if self._paused_logged:
                    logger.info("检测到已回到磨坊界面，恢复运行")
                    self._paused_logged = False
                    self.current_selected_recipe = None

                states = self._inspect_slots(img)
                done_cnt = states.count("done")
                idle_cnt = states.count("idle")
                active_cnt = states.count("active")

                need_collect = (
                    (done_cnt > 0)
                    if self.cfg.single_pass
                    else (
                        (done_cnt >= self.cfg.collect_threshold)
                        or (done_cnt > 0 and active_cnt == 0)
                    )
                )
                need_fill = idle_cnt > 0

                if self.cfg.dry_run:
                    wait_sec, details = self._calc_wait_until_collect(img, states)
                    logger.info(
                        "[dry-run] 状态=%s | 需等待=%s (%s)",
                        states,
                        details,
                        fmt_duration(wait_sec),
                    )
                    return True

                exhausted = False
                if need_collect or need_fill:
                    if need_collect:
                        self._collect_all_done()
                    _, exhausted = self._fill_all_idle_slots()
                    if exhausted and not self.cfg.single_pass:
                        logger.info("所有配方及允许品质均已磨完")
                        if self.cfg.stop_when_empty:
                            return True
                        self._interruptible_sleep(self.cfg.empty_sleep)
                        continue
                    img = self._grab()
                    states = self._inspect_slots(img)

                wait_sec, details = self._calc_wait_until_collect(img, states)
                sleep_sec = max(5.0, wait_sec + self.cfg.buffer_sec)

                if self.cfg.single_pass:
                    global _LAST_MILL_ESTIMATE
                    has_active = "active" in states
                    _LAST_MILL_ESTIMATE = {
                        "ts": time.time(),
                        "sleep_sec": sleep_sec if has_active else None,
                        "details": details,
                        "states": states,
                        "exhausted": exhausted and not has_active,
                    }
                    logger.info(
                        "磨坊单轮收补完成 | 预计 %s 后可收 | 队列: [%s]，退回主界面并恢复静默",
                        fmt_duration(sleep_sec) if has_active else "原料已耗尽",
                        ", ".join(details),
                    )
                    _DailyHelper(
                        self.context, dry_run=self.cfg.dry_run
                    ).ensure_main_screen()
                    return True

                wake_time = time.strftime(
                    "%H:%M:%S", time.localtime(time.time() + sleep_sec)
                )
                logger.info(
                    "静默休眠 %s（唤醒时间 %s）| 队列: [%s]",
                    fmt_duration(sleep_sec),
                    wake_time,
                    ", ".join(details),
                )
                self._interruptible_sleep(sleep_sec)
            return True
        finally:
            self._stop_keep_awake()
