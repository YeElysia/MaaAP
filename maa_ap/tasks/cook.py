"""家园中枢自动做料理 CustomAction（通过家园中枢 → 建筑管理远程打开料理铺/烹饪锅）。

策略参考坐看云起i 家园攻略：
- 日常口粮：1★ 小麦波波饼（喂奇波餐桌）
- 40 级金料理：金麦腿扒千层（汉堡）、暖洋洋炖菜（勾选「优先高品质食材」消耗 2~5★ 原料）
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from maa.context import Context
from maa.custom_action import CustomAction

from maa_ap.tasks.daily import NORM_BOTTOM_BLANK, _DailyHelper, ocr_find_text
from maa_ap.tasks.home import (
    NORM_BUILDING_GRID,
    NORM_HUB_BUILDING_MANAGE_BTN,
    open_home_hub,
)
from maa_ap.vision.fast import is_gold_button

logger = logging.getLogger(__name__)

# 16:9 归一化区域
NORM_COOK_RECIPE_LIST = (0.04, 0.16, 0.45, 0.88)
NORM_COOK_ACTION_AREA = (0.52, 0.72, 0.96, 0.96)
NORM_COOK_PRIORITY_AREA = (0.50, 0.56, 0.95, 0.78)
NORM_COOK_MAX_BTN = (0.78, 0.70, 0.95, 0.86)
NORM_COOK_START_BTN = (0.64, 0.82, 0.95, 0.95)


@dataclass
class CookAutoConfig:
    building_keywords: tuple[str, ...] = ("料理铺", "烹饪锅", "灶台")
    recipes: tuple[str, ...] = ("小麦波波饼", "金麦腿扒千层", "暖洋洋炖菜")
    prefer_high_quality: bool = True
    max_batches: int = 4
    claim_finished: bool = True
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "CookAutoConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        recipes = data.get("recipes", ["小麦波波饼", "金麦腿扒千层", "暖洋洋炖菜"])
        if isinstance(recipes, str):
            recipes = [s.strip() for s in recipes.split(",") if s.strip()]
        blds = data.get("building_keywords", ["料理铺", "烹饪锅", "灶台"])
        if isinstance(blds, str):
            blds = [s.strip() for s in blds.split(",") if s.strip()]
        return cls(
            building_keywords=tuple(str(b) for b in blds if b) or ("料理铺", "烹饪锅"),
            recipes=tuple(str(r) for r in recipes if r),
            prefer_high_quality=bool(data.get("prefer_high_quality", True)),
            max_batches=max(1, min(20, int(data.get("max_batches", 4)))),
            claim_finished=bool(data.get("claim_finished", True)),
            dry_run=bool(data.get("dry_run", False)),
        )


class CookAutoAction(CustomAction):
    """通过家园中枢远程打开料理铺/烹饪锅，收取已完成料理并按配方清单自动制作。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        cfg = CookAutoConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        logger.info(
            "开始自动做料理 | recipes=%s | prefer_high_quality=%s | max_batches=%d | dry_run=%s",
            cfg.recipes,
            cfg.prefer_high_quality,
            cfg.max_batches,
            cfg.dry_run,
        )
        if cfg.dry_run:
            logger.info("[dry-run] 将从家园中枢打开 %s，依次制作 %s", cfg.building_keywords, cfg.recipes)
            return CustomAction.RunResult(success=True)

        if not open_home_hub(helper):
            logger.warning("[自动做料理] 未能进入家园中枢，跳过本次任务")
            return CustomAction.RunResult(success=True)

        if not self._open_cook_building(helper, cfg.building_keywords):
            logger.warning("[自动做料理] 在建筑管理中未找到 %s，跳过本次任务", cfg.building_keywords)
            helper.ensure_main_screen()
            return CustomAction.RunResult(success=True)

        if cfg.claim_finished and not helper.stopping():
            self._claim_finished_dishes(helper)

        cooked = 0
        for recipe in cfg.recipes:
            if cooked >= cfg.max_batches or helper.stopping():
                break
            if self._cook_single_recipe(helper, recipe, prefer_high_quality=cfg.prefer_high_quality):
                cooked += 1

        logger.info("[自动做料理] 本轮共下达 %d 批制作任务，返回主界面", cooked)
        helper.ensure_main_screen()
        return CustomAction.RunResult(success=True)

    def _open_cook_building(self, helper: _DailyHelper, keywords: tuple[str, ...]) -> bool:
        helper.click_norm(NORM_HUB_BUILDING_MANAGE_BTN, helper.grab(), delay=0.5)
        img = helper.wait_stable(timeout_sec=1.5)
        for scroll_pass in range(2):
            hit = ocr_find_text(img, keywords, NORM_BUILDING_GRID, exclude=())
            if hit:
                logger.info("[自动做料理] 在建筑管理中找到 [%s]，点击进入", hit[0])
                helper.click(hit[1][0], hit[1][1] - 35, delay=0.7)
                helper.wait_stable(timeout_sec=1.6)
                return True
            if scroll_pass == 0:
                h, w = img.shape[:2]
                helper.controller.post_swipe(int(0.45 * w), int(0.70 * h), int(0.45 * w), int(0.30 * h), 350).wait()
                time.sleep(0.5)
                img = helper.grab()
        helper.press_key("esc", delay=0.5)
        return False

    def _claim_finished_dishes(self, helper: _DailyHelper) -> None:
        img = helper.grab()
        claim = ocr_find_text(img, ("全部领取", "一键领取", "领取", "收取"), (0.04, 0.65, 0.96, 0.96), exclude=("已领取",))
        if claim:
            logger.info("[自动做料理] 收取已完成料理: %s", claim[0])
            helper.click(*claim[1], delay=0.7)
            helper.click_norm(NORM_BOTTOM_BLANK, helper.grab(), delay=0.45)

    def _cook_single_recipe(
        self,
        helper: _DailyHelper,
        recipe: str,
        prefer_high_quality: bool,
    ) -> bool:
        img = helper.grab()
        short = recipe.replace("小麦", "")
        hit = ocr_find_text(img, (recipe, short), NORM_COOK_RECIPE_LIST, exclude=())
        if not hit:
            logger.info("[自动做料理] 当前页未找到配方 [%s]", recipe)
            return False

        logger.info("[自动做料理] 选中配方 [%s]", hit[0])
        helper.click(*hit[1], delay=0.45)
        cur = helper.grab()

        if prefer_high_quality:
            hi = ocr_find_text(cur, ("优先高品质", "高品质"), NORM_COOK_PRIORITY_AREA, exclude=())
            if hi:
                helper.click(*hi[1], delay=0.25)
                cur = helper.grab()

        max_btn = ocr_find_text(cur, ("MAX", "最大"), NORM_COOK_MAX_BTN, exclude=())
        if max_btn:
            helper.click(*max_btn[1], delay=0.25)
            cur = helper.grab()

        start_btn = ocr_find_text(cur, ("开始制作", "制作", "烹饪", "放入制作"), NORM_COOK_START_BTN, exclude=("制作中",))
        if start_btn or is_gold_button(cur, NORM_COOK_START_BTN, min_ratio=0.30):
            logger.info("[自动做料理] 下单制作 [%s]", recipe)
            if start_btn:
                helper.click(*start_btn[1], delay=0.6)
            else:
                helper.click_norm(NORM_COOK_START_BTN, cur, delay=0.6)
            helper.dismiss_claim_popup(helper.grab())
            return True

        logger.info("[自动做料理] 配方 [%s] 材料不足或队列已满，跳过", recipe)
        return False
