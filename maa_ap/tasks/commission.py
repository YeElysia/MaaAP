"""每日委托与体力本 CustomAction（纯视觉 OCR + 比例坐标）。

界面导航、标签位置与关卡名称参考开源项目 longer-sausage/ok-ap (AGPL-3.0)。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass

import cv2
import numpy as np
from maa.context import Context
from maa.custom_action import CustomAction

from maa_ap.tasks.daily import _DailyHelper, norm_to_rect, ocr_find_text
from maa_ap.vision.ocr import ocr_roi_texts

logger = logging.getLogger(__name__)

# 委托类别与关卡全集（参考 longer-sausage/ok-ap, AGPL-3.0）
ALL_COMMISSION_STAGES: dict[str, tuple[str, ...]] = {
    "daily_material": ("银光闪闪", "结晶萃取", "千锤百炼"),
    "daily_boss": (
        "无惧之战砧",
        "温和的雷鸣",
        "林间幻梦",
        "凋零的挽歌",
        "深巢梦魇",
        "吞噬之渊",
        "焚灼之域",
    ),
    "daily_equipment": (
        "苍雷之卫",
        "烈炎之佑",
        "常青之庇",
        "湍流之守",
        "丘薮之陲",
        "长风之护",
        "厚岩之盾",
        "严寒之屏",
        "日月之捍",
        "急炽之御",
    ),
}

# 委托界面归一化坐标
NORM_COMMISSION_ENTRY = (0.6635, 0.6713, 0.7042, 0.7074)
NORM_TAB_BOXES: dict[str, tuple[float, float, float, float]] = {
    "daily_material": (0.3000, 0.9398, 0.3208, 0.9565),
    "daily_boss": (0.4932, 0.9361, 0.5146, 0.9602),
    "daily_equipment": (0.6885, 0.9389, 0.7089, 0.9593),
}
COMMISSION_COSTS: dict[str, int] = {
    "daily_material": 30,
    "daily_boss": 30,
    "daily_equipment": 40,
}

# 右侧难度条（I~VI）与三星目标金条区域（实机 2560x1440 校准）
DIFFICULTY_SLOT_XS: tuple[float, ...] = (0.753, 0.787, 0.822, 0.856, 0.891, 0.925)
DIFFICULTY_SLOT_Y = 0.361
NORM_OBJECTIVE_BARS_BOX = (0.725, 0.415, 0.955, 0.535)
CLEARED_YELLOW_THRESHOLD = 0.35

NORM_BOARD_POWER_BOX = (0.84, 0.02, 0.94, 0.06)
NORM_STAGE_LABEL_BOX = (0.06, 0.45, 0.65, 0.78)
NORM_SOLO_BTN_BOX = (0.80, 0.68, 0.97, 0.86)
NORM_START_BTN_BOX = (0.72, 0.84, 0.93, 0.91)
NORM_CHEST_CLAIM_BOX = (0.65, 0.65, 0.82, 0.74)
NORM_RETURN_BTN_BOX = (0.58, 0.84, 0.74, 0.91)
NORM_RETRY_BTN_BOX = (0.74, 0.84, 0.92, 0.91)


def objective_yellow_ratio(img: np.ndarray) -> float:
    """计算右侧 3 条挑战目标区域的金黄色像素占比（已满星约 0.45，未通关约 0.00）。"""
    x1, y1, x2, y2 = norm_to_rect(img, NORM_OBJECTIVE_BARS_BOX)
    patch = img[y1:y2, x1:x2]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([15, 55, 170]), np.array([38, 255, 255]))
    return float((mask > 0).mean())


def is_difficulty_selected(img: np.ndarray, slot_idx: int) -> bool:
    """判断右侧难度条第 slot_idx 格（0..5）是否被金色选中环高亮（实机未选中为 0.000，选中约 0.051）。"""
    sx = DIFFICULTY_SLOT_XS[slot_idx]
    box = (sx - 0.016, DIFFICULTY_SLOT_Y - 0.025, sx + 0.016, DIFFICULTY_SLOT_Y + 0.025)
    x1, y1, x2, y2 = norm_to_rect(img, box)
    patch = img[y1:y2, x1:x2]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([15, 45, 130]), np.array([42, 255, 255]))
    return float((mask > 0).mean()) >= 0.015


def parse_stamina(texts: list[str]) -> int | None:
    """从体力栏文本中解析当前体力（如 '180/240' -> 180，或 '180' -> 180）。"""
    for raw in texts:
        m = re.search(r"(\d+)\s*/\s*\d+", raw)
        if m:
            return int(m.group(1))
    for raw in texts:
        m = re.search(r"\d+", raw)
        if m:
            return int(m.group(0))
    return None


@dataclass
class CommissionConfig:
    category: str = "daily_material"  # daily_material | daily_boss | daily_equipment
    stage_name: str = "银光闪闪"
    max_runs: int = 1
    battle_timeout_sec: float = 180.0
    min_stamina: int = 0  # 0 表示按类别默认体力消耗判断
    auto_battle: str = "auto"  # auto(自动区分已通关F1/未通关轮换) | f1(强制F1) | rotation(强制三槽轮换)
    claim_chest: bool = True  # False 时非 F1 模式通关后不领宝箱直接退出（零体力测试用）
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "CommissionConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        category = str(data.get("category", "daily_material"))
        if category not in NORM_TAB_BOXES:
            raise ValueError(f"无效委托类别: {category}（可选: {', '.join(NORM_TAB_BOXES)}）")
        auto_battle = str(data.get("auto_battle", "auto"))
        if auto_battle not in ("auto", "f1", "rotation"):
            raise ValueError(f"无效战斗模式: {auto_battle}（可选: auto, f1, rotation）")
        return cls(
            category=category,
            stage_name=str(data.get("stage_name", "银光闪闪")),
            max_runs=max(1, int(data.get("max_runs", 1))),
            battle_timeout_sec=float(data.get("battle_timeout_sec", 180.0)),
            min_stamina=int(data.get("min_stamina", 0)),
            auto_battle=auto_battle,
            claim_chest=bool(data.get("claim_chest", True)),
            dry_run=bool(data.get("dry_run", False)),
        )


class CommissionDailyAction(CustomAction):
    """每日委托与体力本：F4 进入委托 → 检查体力 → 选中关卡单人挑战 → 结算领奖/退出。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        cfg = CommissionConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        cost = cfg.min_stamina or COMMISSION_COSTS[cfg.category]
        logger.info("开始每日委托 | category=%s | stage=%s | max_runs=%d | dry_run=%s",
                    cfg.category, cfg.stage_name, cfg.max_runs, cfg.dry_run)

        helper.press_key("f4", delay=2.2)
        img = helper.grab()
        # 在委托总览页先进入「日常委托」子页，再读取体力与关卡列表
        daily_entry = ocr_find_text(img, ("日常委托",), (0.55, 0.55, 0.95, 0.82), exclude=())
        if daily_entry:
            logger.info("[委托] 点击进入 %s", daily_entry[0])
            helper.click(*daily_entry[1], delay=1.0)
        else:
            helper.click_norm(NORM_COMMISSION_ENTRY, img, delay=1.0)

        img = helper.grab()
        stamina = parse_stamina(ocr_roi_texts(img, norm_to_rect(img, NORM_BOARD_POWER_BOX)))
        if stamina is not None:
            logger.info("[委托] 当前体力: %d（单次需求 %d | claim_chest=%s）", stamina, cost, cfg.claim_chest)
            if cfg.claim_chest and stamina < cost:
                logger.info("[委托] 体力不足，跳过本次委托")
                helper.ensure_main_screen()
                return CustomAction.RunResult(success=True)

        if cfg.dry_run:
            logger.info("[dry-run] 日常委托界面与体力识别完成，跳过进本")
            helper.ensure_main_screen()
            return CustomAction.RunResult(success=True)

        # 切换目标委托类别
        helper.click_norm(NORM_TAB_BOXES[cfg.category], img, delay=0.7)

        stage_hit = ocr_find_text(helper.grab(), (cfg.stage_name,), NORM_STAGE_LABEL_BOX, exclude=())
        if not stage_hit:
            logger.warning("[委托] 未在当前页找到关卡「%s」，返回主界面", cfg.stage_name)
            helper.ensure_main_screen()
            return CustomAction.RunResult(success=True)

        logger.info("[委托] 选中关卡: %s", stage_hit[0])
        helper.click(*stage_hit[1], delay=0.6)

        detail_img = helper.grab()
        stage_cleared = (
            ocr_find_text(detail_img, ("已通关", "已达成", "自动战斗"), (0.62, 0.15, 0.98, 0.85), exclude=())
            is not None
        )
        logger.info("[委托] 关卡状态判定: %s | 战斗模式=%s", "已通关" if stage_cleared else "未确认已通关", cfg.auto_battle)

        solo_hit = ocr_find_text(detail_img, ("单人挑战", "单人"), NORM_SOLO_BTN_BOX, exclude=())
        if not solo_hit:
            logger.warning("[委托] 未找到「单人挑战」按钮，返回主界面")
            helper.ensure_main_screen()
            return CustomAction.RunResult(success=True)
        helper.click(*solo_hit[1], delay=0.8)

        start_hit = ocr_find_text(helper.grab(), ("开始挑战", "出战", "开始"), NORM_START_BTN_BOX, exclude=())
        if start_hit:
            helper.click(*start_hit[1], delay=1.0)

        completed = 0
        while completed < cfg.max_runs and not helper.stopping():
            finished = self._wait_and_settle_battle(
                helper,
                timeout_sec=cfg.battle_timeout_sec,
                auto_battle=cfg.auto_battle,
                stage_cleared=stage_cleared,
                claim_chest=cfg.claim_chest,
            )
            if not finished:
                logger.warning("[委托] 战斗等待超时，尝试退出")
                break
            completed += 1
            logger.info("[委托] 已完成第 %d/%d 次", completed, cfg.max_runs)
            if completed < cfg.max_runs:
                retry = ocr_find_text(helper.grab(), ("再次挑战",), NORM_RETRY_BTN_BOX, exclude=())
                if retry:
                    helper.click(*retry[1], delay=1.0)
                    continue
            ret = ocr_find_text(helper.grab(), ("返回", "退出"), NORM_RETURN_BTN_BOX, exclude=())
            if ret:
                helper.click(*ret[1], delay=1.5)
            break

        helper.ensure_main_screen()
        logger.info("每日委托流程结束（共完成 %d 次）", completed)
        return CustomAction.RunResult(success=True)

    def _hold_key(self, helper: _DailyHelper, key_name: str, duration_sec: float) -> None:
        from maa_ap.controllers.hyprland_uinput import KEY_NAME_TO_EVDEV

        keycode = KEY_NAME_TO_EVDEV[key_name.lower()]
        helper.controller.post_key_down(keycode).wait()
        try:
            time.sleep(max(0.05, duration_sec))
        finally:
            helper.controller.post_key_up(keycode).wait()

    def _wait_and_settle_battle(
        self,
        helper: _DailyHelper,
        timeout_sec: float,
        auto_battle: str = "auto",
        stage_cleared: bool = False,
        claim_chest: bool = True,
    ) -> bool:
        """副本内全自动流程：
        - 进本后优先尝试按 F1 并检测底部「自动战斗中」：
          - 已通关副本：F1 自动跑图、战斗并自动开箱领奖，静默等待结算页（返回/再次挑战）即可；
          - 未通关副本：无 F1 自动战斗时自动降级为「前移按 F → 三槽轮换战斗 → 寻箱开箱结算」。
        - 当 claim_chest=False（非 F1 测试模式）时，通关后不领宝箱直接点左上角退出，不消耗体力。
        """
        deadline = time.time() + max(15.0, timeout_sec)
        slot_cycle = ("1", "2", "3")
        slot_idx = 0
        started_combat = False
        f1_checked = False
        using_f1_auto = auto_battle == "f1"

        # 等待加载进副本场景
        time.sleep(3.5)

        while time.time() < deadline and not helper.stopping():
            img = helper.grab()

            # 1. 检测结算开箱弹窗或结算页按钮
            claim = ocr_find_text(img, ("领取结算", "领取奖励"), NORM_CHEST_CLAIM_BOX)
            if claim:
                if not claim_chest and not using_f1_auto:
                    logger.info("[委托] claim_chest=False，不领宝箱直接退出以节省体力")
                    helper.press_key("esc", delay=0.5)
                    return True
                logger.info("[委托] 检测到结算奖励，点击 %s", claim[0])
                helper.click(*claim[1], delay=1.0)
                helper.dismiss_claim_popup(helper.grab())
                return True
            ret = ocr_find_text(img, ("返回", "再次挑战"), (0.55, 0.82, 0.94, 0.92), exclude=())
            if ret:
                return True

            # 2. 进本第一时间区分已通关（F1 自动战斗）与未通关（手动轮换）
            if not f1_checked and auto_battle in ("auto", "f1"):
                f1_checked = True
                logger.info("[委托] 尝试按 F1 检测已通关自动战斗...")
                helper.press_key("f1", delay=0.9)
                after_f1 = helper.grab()
                auto_banner = ocr_find_text(after_f1, ("自动战斗中", "自动战斗"), (0.38, 0.74, 0.62, 0.88), exclude=())
                if auto_battle == "f1" or auto_banner is not None:
                    using_f1_auto = True
                    logger.info(
                        "[委托] 已激活 F1 自动战斗 [%s]，静默等待自动通关与结算",
                        auto_banner[0] if auto_banner else "forced-f1",
                    )
                    continue
                using_f1_auto = False
                logger.info("[委托] 未检测到「自动战斗中」（判定为未通关副本），切换三槽轮换战斗")

            if using_f1_auto:
                time.sleep(2.5)
                continue

            # 3. 未通关副本：检测左上角目标或屏幕正前方距离标（防止亮色奇波翅膀遮挡白字导致漏识）
            if not started_combat:
                objective = ocr_find_text(img, ("前往调查", "开启挑战", "挑战目标"), (0.01, 0.06, 0.32, 0.22), exclude=())
                front_marker = ocr_find_text(img, ("m",), (0.42, 0.20, 0.58, 0.48), exclude=("ms", "UID"))
                if objective or front_marker:
                    hit_label = objective[0] if objective else front_marker[0]
                    logger.info("[委托] 检测到开战起点 [%s]，前移并按 F 触发挑战", hit_label)
                    self._hold_key(helper, "w", 2.3)
                    helper.press_key("f", delay=0.5)
                    helper.press_key("f", delay=0.6)
                    started_combat = True
                    continue

            # 4. 战斗完成：目标切换为「打开宝箱，领取任务奖励」
            chest_obj = ocr_find_text(img, ("打开宝箱", "领取任务奖励"), (0.01, 0.08, 0.32, 0.22), exclude=())
            if chest_obj:
                if not claim_chest:
                    logger.info("[委托] 通关完成且 claim_chest=False，按 ESC 退出不消耗体力")
                    helper.press_key("esc", delay=0.9)
                    confirm = ocr_find_text(helper.grab(), ("确定", "确认", "退出", "离开"), (0.45, 0.50, 0.78, 0.75), exclude=())
                    if confirm:
                        helper.click(*confirm[1], delay=2.0)
                    return True
                interact = ocr_find_text(img, ("领取", "开启", "宝箱"), (0.52, 0.42, 0.78, 0.65), exclude=("已领取",))
                if interact:
                    logger.info("[委托] 已到达宝箱旁 [%s]，按 F 开箱", interact[0])
                    helper.press_key("f", delay=1.0)
                    continue
                dist_hit = ocr_find_text(img, ("m",), (0.05, 0.12, 0.95, 0.92), exclude=("ms", "UID"))
                h, w = img.shape[:2]
                if dist_hit:
                    cx, cy = dist_hit[1]
                    logger.info("[委托] 追踪宝箱标志 [%s] @ (%d, %d)", dist_hit[0], cx, cy)
                    if cx > int(w * 0.56):
                        self._hold_key(helper, "d", 0.55)
                    elif cx < int(w * 0.44):
                        self._hold_key(helper, "a", 0.55)
                    if cy > int(h * 0.62):
                        self._hold_key(helper, "s", 1.2)
                    else:
                        self._hold_key(helper, "w", 1.2)
                else:
                    self._hold_key(helper, "w", 0.6)
                helper.press_key("f", delay=0.4)
                continue

            # 5. 场内通用交互提示
            interact = ocr_find_text(img, ("领取", "开启", "宝箱", "调查"), (0.52, 0.42, 0.78, 0.65), exclude=("已领取",))
            if interact:
                logger.info("[委托] 检测到场内交互 [%s]，按 F", interact[0])
                helper.press_key("f", delay=0.8)
                continue

            # 6. 未通关副本：通用速切连携循环（R爆发 -> E战技 -> Q奇波挂印 -> 普攻+重击削韧 -> Shift闪避 -> 切人）
            self._run_combat_cycle(helper)
            slot_idx = (slot_idx + 1) % len(slot_cycle)
            helper.press_key(slot_cycle[slot_idx], delay=0.35)

        return False

    def _run_combat_cycle(self, helper: _DailyHelper) -> None:
        """单角色站场标准循环（参考速切连携与破韧机制）：
        1. R(星决技/大招) -> E(战技) -> Q(奇波协同挂印)
        2. 普攻连段 + 长按重击削韧
        3. Shift 闪避保命/碰瓷子弹时间
        4. 再补 E/R 防止前摇吞键后交棒切人
        """
        helper.press_key("r", delay=0.22)
        helper.press_key("e", delay=0.22)
        helper.press_key("q", delay=0.22)
        for _ in range(4):
            helper.click(1280, 720, delay=0.20)
        # 长按左键打出重击削韧
        helper.controller.post_touch_down(1280, 720).wait()
        time.sleep(0.45)
        helper.controller.post_touch_up().wait()
        time.sleep(0.18)
        # 穿插闪避保命
        helper.press_key("shift", delay=0.20)
        for _ in range(3):
            helper.click(1280, 720, delay=0.20)
        helper.press_key("e", delay=0.18)
        helper.press_key("r", delay=0.18)


@dataclass
class ClearAllConfig:
    categories: tuple[str, ...] = ("daily_material", "daily_boss", "daily_equipment")
    max_clears: int = 50
    battle_timeout_sec: float = 180.0
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "ClearAllConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        cats = data.get("categories", ["daily_material", "daily_boss", "daily_equipment"])
        if isinstance(cats, str):
            cats = [c.strip() for c in cats.split(",") if c.strip()]
        valid = tuple(c for c in cats if c in ALL_COMMISSION_STAGES)
        return cls(
            categories=valid or ("daily_material", "daily_boss", "daily_equipment"),
            max_clears=max(1, int(data.get("max_clears", 50))),
            battle_timeout_sec=float(data.get("battle_timeout_sec", 180.0)),
            dry_run=bool(data.get("dry_run", False)),
        )


class ClearAllCommissionsAction(CustomAction):
    """程序化遍历全部日常委托（材料/首领/武备），通过右侧三星金条占比识别未满星难度并零体力全通关。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        cfg = ClearAllConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        battle_runner = CommissionDailyAction()
        logger.info("开始全委托开荒扫描 | categories=%s | max_clears=%d | dry_run=%s",
                    cfg.categories, cfg.max_clears, cfg.dry_run)

        cleared_total = 0
        for category in cfg.categories:
            if cleared_total >= cfg.max_clears or helper.stopping():
                break
            stages = ALL_COMMISSION_STAGES[category]
            logger.info("[全通关] 进入类别: %s（共 %d 个关卡）", category, len(stages))

            for stage_name in stages:
                if cleared_total >= cfg.max_clears or helper.stopping():
                    break
                if not self._ensure_daily_commission_tab(helper, category):
                    logger.warning("[全通关] 无法打开日常委托类别 %s，跳过", category)
                    break

                if not self._select_stage_with_scroll(helper, stage_name):
                    logger.warning("[全通关] 未找到关卡「%s」，跳过", stage_name)
                    continue

                # 逐个扫描该关卡 I~VI 难度
                for diff_idx in range(len(DIFFICULTY_SLOT_XS)):
                    if cleared_total >= cfg.max_clears or helper.stopping():
                        break
                    img = helper.grab()
                    h, w = img.shape[:2]
                    sx = int(DIFFICULTY_SLOT_XS[diff_idx] * w)
                    sy = int(DIFFICULTY_SLOT_Y * h)
                    helper.click(sx, sy, delay=0.55)
                    if cfg.dry_run:
                        break

                    after_img = helper.grab()
                    if not is_difficulty_selected(after_img, diff_idx):
                        logger.info("[全通关] %s 难度 %d 未解锁，结束该关卡扫描", stage_name, diff_idx + 1)
                        break

                    y_ratio = objective_yellow_ratio(after_img)
                    if y_ratio >= CLEARED_YELLOW_THRESHOLD:
                        logger.info("[全通关] %s 难度 %d 已满星（金条占比 %.2f），跳过", stage_name, diff_idx + 1, y_ratio)
                        continue

                    logger.info("[全通关] 发现未满星副本：%s 难度 %d（金条占比 %.2f），开始零体力开荒！",
                                stage_name, diff_idx + 1, y_ratio)

                    solo_hit = ocr_find_text(after_img, ("单人挑战", "单人"), NORM_SOLO_BTN_BOX, exclude=())
                    if not solo_hit:
                        logger.warning("[全通关] 未找到「单人挑战」按钮，跳过 %s 难度 %d", stage_name, diff_idx + 1)
                        continue
                    helper.click(*solo_hit[1], delay=0.9)

                    start_hit = ocr_find_text(helper.grab(), ("开始挑战", "出战", "开始"), NORM_START_BTN_BOX, exclude=())
                    if start_hit:
                        helper.click(*start_hit[1], delay=1.2)

                    ok = battle_runner._wait_and_settle_battle(
                        helper,
                        timeout_sec=cfg.battle_timeout_sec,
                        auto_battle="rotation",
                        stage_cleared=False,
                        claim_chest=False,
                    )
                    if ok:
                        cleared_total += 1
                        logger.info("[全通关] 成功通关 %s 难度 %d（累计通关 %d 个，0 体力消耗）",
                                    stage_name, diff_idx + 1, cleared_total)
                    else:
                        logger.warning("[全通关] %s 难度 %d 战斗超时，按 ESC 退出", stage_name, diff_idx + 1)
                        helper.press_key("esc", delay=0.9)
                        confirm = ocr_find_text(helper.grab(), ("确定", "确认", "退出", "离开"), (0.45, 0.50, 0.78, 0.75), exclude=())
                        if confirm:
                            helper.click(*confirm[1], delay=2.0)

                    # 退出副本加载回大世界后，重新进入日常委托与当前关卡以继续检测下一难度
                    time.sleep(4.5)
                    if not self._ensure_daily_commission_tab(helper, category):
                        break
                    if not self._select_stage_with_scroll(helper, stage_name):
                        break

        helper.ensure_main_screen()
        logger.info("全委托开荒扫描结束，本次共通关 %d 个未满星难度", cleared_total)
        return CustomAction.RunResult(success=True)

    def _ensure_daily_commission_tab(self, helper: _DailyHelper, category: str) -> bool:
        """确保处于日常委托界面并切到目标类别（基础材料/首领挑战/武备获取）。"""
        img = helper.grab()
        in_daily = ocr_find_text(img, ("基础材料", "首领挑战", "武备获取"), (0.20, 0.90, 0.80, 0.99), exclude=())
        if not in_daily:
            helper.ensure_main_screen()
            helper.press_key("f4", delay=2.2)
            if helper.dry_run:
                return True
            img = helper.grab()
            daily_entry = ocr_find_text(img, ("日常委托",), (0.55, 0.55, 0.95, 0.82), exclude=())
            if daily_entry:
                helper.click(*daily_entry[1], delay=1.2)
            else:
                helper.click_norm(NORM_COMMISSION_ENTRY, img, delay=1.2)
            img = helper.grab()

        helper.click_norm(NORM_TAB_BOXES[category], img, delay=0.8)
        return True

    def _select_stage_with_scroll(self, helper: _DailyHelper, stage_name: str) -> bool:
        """在左侧横向卡片列表中查找并选中目标关卡（支持先回左端再向右翻页）。"""
        if helper.dry_run:
            return True

        img = helper.grab()
        hit = ocr_find_text(img, (stage_name,), NORM_STAGE_LABEL_BOX, exclude=())
        if hit:
            helper.click(*hit[1], delay=0.7)
            return True

        h, w = img.shape[:2]
        cy = int(0.50 * h)
        # 先往左滑回起点，再逐步向右滑动查找
        for _ in range(2):
            helper.controller.post_swipe(int(0.18 * w), cy, int(0.56 * w), cy, 320).wait()
            time.sleep(0.45)

        for _ in range(6):
            img = helper.grab()
            hit = ocr_find_text(img, (stage_name,), NORM_STAGE_LABEL_BOX, exclude=())
            if hit:
                helper.click(*hit[1], delay=0.7)
                return True
            helper.controller.post_swipe(int(0.56 * w), cy, int(0.18 * w), cy, 350).wait()
            time.sleep(0.55)
        return False
