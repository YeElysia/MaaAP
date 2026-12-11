"""家园中枢日常收菜 CustomAction（全流程在家园中枢内完成，无需跑图）。

支持操作：
1. 进入「家园中枢」：优先尝试按 G（在家园内），若未进入则通过 ESC 菜单进入。
2. 建筑管理一键收取：点击「建筑管理」右侧小篮子气泡并关闭收获/升级弹窗。
3. 奇波牧场一键收取：点击「奇波牧场」上方小篮子气泡并关闭收获/升级弹窗。
4. 孵化柱领取：进入「建筑管理」→ 查找孵化柱 → 循环领取已完成奇波。
5. 奇波餐桌喂饭（可选）：直接在中枢读餐桌上方饱食度，缺口达标时进入餐桌投喂。

导航比例参考开源项目 longer-sausage/ok-ap (AGPL-3.0)，并经实机 2560x1440 家园中枢界面校准。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from maa.context import Context
from maa.custom_action import CustomAction

from maa_ap.tasks.daily import (
    NORM_BOTTOM_BLANK,
    NORM_MENU_HOME_BTN,
    _DailyHelper,
    norm_to_rect,
    ocr_find_text,
)
from maa_ap.vision.ocr import ocr_roi_texts, parse_slot_progress

logger = logging.getLogger(__name__)

# 家园中枢实机校准归一化坐标 (x1, y1, x2, y2)
NORM_HUB_TITLE = (0.02, 0.015, 0.16, 0.08)
NORM_HUB_BUILDING_MANAGE_BTN = (0.06, 0.64, 0.16, 0.71)
NORM_HUB_BUILDING_HARVEST_BUBBLE = (0.180, 0.645, 0.215, 0.710)
NORM_HUB_RANCH_HARVEST_BUBBLE = (0.848, 0.775, 0.888, 0.845)
NORM_HUB_RESTAURANT_BTN = (0.715, 0.855, 0.760, 0.945)
NORM_HUB_RESTAURANT_RATIO = (0.695, 0.820, 0.785, 0.855)

NORM_BUILDING_LIST = (0.0880, 0.1213, 0.7995, 0.8694)
NORM_HATCH_CLAIM_AREA = (0.18, 0.49, 0.25, 0.90)
NORM_RESTAURANT_FEED_BTN = (0.8375, 0.8667, 0.8630, 0.9157)


@dataclass
class HomeDailyConfig:
    claim_buildings: bool = True
    claim_ranch: bool = True
    claim_hatch: bool = True
    feed_restaurant: bool = False
    feed_deficit_threshold: int = 100
    max_hatch_claims: int = 4
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "HomeDailyConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        return cls(
            claim_buildings=bool(data.get("claim_buildings", True)),
            claim_ranch=bool(data.get("claim_ranch", True)),
            claim_hatch=bool(data.get("claim_hatch", True)),
            feed_restaurant=bool(data.get("feed_restaurant", False)),
            feed_deficit_threshold=int(data.get("feed_deficit_threshold", 100)),
            max_hatch_claims=int(data.get("max_hatch_claims", 4)),
            dry_run=bool(data.get("dry_run", False)),
        )


class HomeDailyAction(CustomAction):
    """全流程在「家园中枢」内完成家园日常收菜。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        cfg = HomeDailyConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        logger.info("开始家园中枢日常 | config=%s", cfg)

        if not self._enter_home_hub(helper) and not cfg.dry_run:
            logger.warning("[家园中枢] 未能进入家园中枢，跳过本次家园日常")
            return CustomAction.RunResult(success=True)

        if cfg.claim_buildings and not helper.stopping():
            self._harvest_bubble(helper, "建筑一键收取", NORM_HUB_BUILDING_HARVEST_BUBBLE)
        if cfg.claim_ranch and not helper.stopping():
            self._harvest_bubble(helper, "牧场一键收取", NORM_HUB_RANCH_HARVEST_BUBBLE)
        if cfg.claim_hatch and not helper.stopping():
            self._claim_hatch_station(helper, max_claims=cfg.max_hatch_claims)
        if cfg.feed_restaurant and not helper.stopping():
            self._feed_restaurant(helper, deficit_threshold=cfg.feed_deficit_threshold)

        helper.ensure_main_screen()
        logger.info("家园中枢日常流程结束")
        return CustomAction.RunResult(success=True)

    def _is_in_home_hub(self, img) -> bool:
        return ocr_find_text(img, ("家园中枢", "建筑管理", "奇波餐桌"), NORM_HUB_TITLE, exclude=()) is not None

    def _enter_home_hub(self, helper: _DailyHelper) -> bool:
        img = helper.grab()
        if self._is_in_home_hub(img):
            logger.info("[家园中枢] 当前已在家园中枢界面")
            return True

        # 优先尝试按 G（玩家在家园地图内时可直接呼出家园中枢）
        logger.info("[家园中枢] 尝试按 G 呼出家园中枢")
        helper.press_key("g", delay=0.9)
        if helper.dry_run:
            return True
        if self._is_in_home_hub(helper.grab()):
            return True

        # 否则通过 ESC 菜单进入家园中枢
        logger.info("[家园中枢] 通过 ESC 菜单进入家园中枢")
        helper.press_key("esc", delay=0.6)
        helper.click_norm(NORM_MENU_HOME_BTN, helper.grab(), delay=1.0)
        return self._is_in_home_hub(helper.grab())

    def _dismiss_hub_popups(self, helper: _DailyHelper) -> None:
        for _ in range(4):
            img = helper.grab()
            if self._is_in_home_hub(img):
                return
            if helper.dismiss_claim_popup(img):
                continue
            # 收获结算或升级弹窗：点击底部空白处关闭
            helper.click_norm(NORM_BOTTOM_BLANK, img, delay=0.5)

    def _harvest_bubble(
        self,
        helper: _DailyHelper,
        label: str,
        bubble_box: tuple[float, float, float, float],
    ) -> None:
        logger.info("[家园中枢:%s] 点击小篮子气泡", label)
        if helper.dry_run:
            return
        img = helper.grab()
        if not self._is_in_home_hub(img):
            self._dismiss_hub_popups(helper)
            img = helper.grab()
        helper.click_norm(bubble_box, img, delay=0.8)
        self._dismiss_hub_popups(helper)

    def _claim_hatch_station(self, helper: _DailyHelper, max_claims: int) -> None:
        logger.info("[家园中枢:孵化] 打开建筑管理查找孵化柱")
        if helper.dry_run:
            return
        img = helper.grab()
        helper.click_norm(NORM_HUB_BUILDING_MANAGE_BTN, img, delay=0.8)

        img = helper.grab()
        hatch = ocr_find_text(img, ("孵化", "奇波孵化"), NORM_BUILDING_LIST)
        if not hatch:
            logger.info("[家园中枢:孵化] 当前列表未检测到孵化柱，返回中枢")
            helper.press_key("esc", delay=0.5)
            return

        logger.info("[家园中枢:孵化] 打开 %s", hatch[0])
        helper.click(*hatch[1], delay=0.8)

        claimed = 0
        for _ in range(max_claims):
            if helper.stopping():
                break
            img = helper.grab()
            hit = ocr_find_text(img, ("领取", "收获", "完成"), NORM_HATCH_CLAIM_AREA)
            if not hit:
                break
            logger.info("[家园中枢:孵化] 第 %d 次领取: %s", claimed + 1, hit[0])
            helper.click(*hit[1], delay=0.9)
            helper.click_norm(NORM_BOTTOM_BLANK, helper.grab(), delay=0.6)
            claimed += 1

        logger.info("[家园中枢:孵化] 本次完成 %d 次领取", claimed)
        helper.press_key("esc", delay=0.5)
        helper.press_key("esc", delay=0.5)

    def _feed_restaurant(self, helper: _DailyHelper, deficit_threshold: int) -> None:
        logger.info("[家园中枢:餐桌] 检查中枢饱食度")
        if helper.dry_run:
            return
        img = helper.grab()
        ratio = None
        for t in ocr_roi_texts(img, norm_to_rect(img, NORM_HUB_RESTAURANT_RATIO)):
            ratio = parse_slot_progress(t)
            if ratio:
                break
        if ratio is not None:
            current, total = ratio
            logger.info("[家园中枢:餐桌] 当前饱食度 %d/%d（缺口 %d）", current, total, total - current)
            if total - current < deficit_threshold:
                logger.info("[家园中枢:餐桌] 饱食度充足，无需进入餐桌")
                return

        helper.click_norm(NORM_HUB_RESTAURANT_BTN, img, delay=0.8)
        for _ in range(5):
            if helper.stopping():
                break
            cur_img = helper.grab()
            helper.click_norm(NORM_RESTAURANT_FEED_BTN, cur_img, delay=0.45)
            time.sleep(0.2)
        helper.press_key("esc", delay=0.5)
