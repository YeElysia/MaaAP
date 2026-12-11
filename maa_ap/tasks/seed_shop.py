"""进家园自动购买每日限购种子 CustomAction（唯一需要进入家园场景的任务）。

流程参考开源项目 longer-sausage/ok-ap 的 SeedShopTask (AGPL-3.0)：
1. 按 H 呼出进/出家园确认弹窗：若当前已在家园内则先退出再重新进入，确保精确复位至家园出生点；
2. 从出生点同时按住 W + D 走向栗栗花小铺，检测到「栗栗花」/「小铺」/「购买」交互后按 F 打开商店；
3. 开启批量购买模式，按配置的种子清单逐个选中、点满最大数量，最后点击统一购买并关闭弹窗。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from maa.context import Context
from maa.custom_action import CustomAction

from maa_ap.controllers.hyprland_uinput import KEY_NAME_TO_EVDEV
from maa_ap.tasks.daily import NORM_BOTTOM_BLANK, _DailyHelper, ocr_find_text
from maa_ap.vision.fast import is_gold_button, is_loading_screen, wait_ui_stable

logger = logging.getLogger(__name__)

ALL_SEEDS: tuple[str, ...] = (
    "金麦种子",
    "新月薯种子",
    "丰盈玉米种子",
    "脆心红萝种子",
    "红茄种子",
    "糖心包菜种子",
    "狼椒种子",
    "水灵瓜种子",
    "金沙南瓜种子",
    "派派种子",
    "月麻种子",
    "云棉种子",
)

# 坐看云起i 家园攻略推荐：每日除「月麻种子」外全部买光（红萝/西瓜/南瓜虽不种但也存仓）
DEFAULT_BUY_SEEDS: tuple[str, ...] = tuple(s for s in ALL_SEEDS if s != "月麻种子")

# 16:9 归一化区域（参考 ok-ap seed_shop_task.py）
NORM_HOME_PROMPT_BOX = (0.27, 0.40, 0.73, 0.58)
NORM_HOME_CONFIRM_BOX = (0.55, 0.56, 0.72, 0.68)
NORM_SHOP_BATCH_TOGGLE = (0.31, 0.90, 0.38, 0.96)
NORM_SHOP_BUY_BTN = (0.78, 0.88, 0.94, 0.96)
NORM_SHOP_MAX_BTN = (0.86, 0.76, 0.94, 0.84)
NORM_SHOP_GRID_BOX = (0.04, 0.22, 0.50, 0.88)
NORM_SHOP_SCROLL_CENTER = (0.27, 0.55)


@dataclass
class SeedShopConfig:
    seeds: tuple[str, ...] = DEFAULT_BUY_SEEDS
    reset_spawn: bool = True
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "SeedShopConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        seeds = data.get("seeds", list(DEFAULT_BUY_SEEDS))
        if isinstance(seeds, str):
            seeds = [s.strip() for s in seeds.split(",") if s.strip()]
        return cls(
            seeds=tuple(str(s) for s in seeds if s),
            reset_spawn=bool(data.get("reset_spawn", True)),
            dry_run=bool(data.get("dry_run", False)),
        )


class SeedShopAction(CustomAction):
    """进家园前往栗栗花小铺自动购买每日限购种子。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        cfg = SeedShopConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        if not cfg.seeds:
            logger.info("[买种子] 未配置任何目标种子，跳过")
            return CustomAction.RunResult(success=True)

        logger.info("开始进家园自动买种子 | seeds=%s | dry_run=%s", cfg.seeds, cfg.dry_run)
        if cfg.dry_run:
            logger.info("[dry-run] 将按 H 复位家园出生点 → W+D 走至栗栗花小铺 → 批量购买 %s", cfg.seeds)
            return CustomAction.RunResult(success=True)

        if cfg.reset_spawn and not self._enter_home_spawn(helper):
            logger.warning("[买种子] 无法确认进入家园出生点，中止购买")
            return CustomAction.RunResult(success=True)

        if not self._walk_and_open_shop(helper):
            logger.warning("[买种子] 未能打开栗栗花小铺，中止购买")
            return CustomAction.RunResult(success=True)

        self._batch_purchase(helper, cfg.seeds)
        helper.ensure_main_screen()
        logger.info("自动买种子流程结束")
        return CustomAction.RunResult(success=True)

    def _toggle_home_via_h(self, helper: _DailyHelper) -> str | None:
        """按 H 触发进/出家园弹窗并确认，返回 'enter' | 'leave' | None。"""
        helper.click(1280, 720, delay=0.2)
        helper.press_key("h", delay=0.8)
        img = wait_ui_stable(helper.grab, timeout_sec=2.0, stopping_fn=helper.stopping)
        entering = ocr_find_text(img, ("进入家园", "前往家园"), NORM_HOME_PROMPT_BOX, exclude=())
        leaving = ocr_find_text(img, ("离开家园", "退出家园"), NORM_HOME_PROMPT_BOX, exclude=())
        if not entering and not leaving:
            return None

        confirm = ocr_find_text(img, ("确认", "确定"), NORM_HOME_CONFIRM_BOX, exclude=())
        if confirm:
            helper.click(*confirm[1], delay=0.5)
        else:
            helper.click_norm(NORM_HOME_CONFIRM_BOX, img, delay=0.5)

        # 等待加载页出现并结束
        deadline = time.time() + 25.0
        saw_loading = False
        while time.time() < deadline and not helper.stopping():
            frame = helper.grab()
            if is_loading_screen(frame):
                saw_loading = True
                time.sleep(0.3)
                continue
            if saw_loading:
                time.sleep(1.0)
                break
            time.sleep(0.25)

        return "enter" if entering else "leave"

    def _enter_home_spawn(self, helper: _DailyHelper) -> bool:
        first = self._toggle_home_via_h(helper)
        if first == "enter":
            logger.info("[买种子] 已从大世界进入家园出生点")
            return True
        if first == "leave":
            logger.info("[买种子] 原先已在家园内，已退出并将重新进入以复位出生点")
            return self._toggle_home_via_h(helper) == "enter"
        return False

    def _walk_and_open_shop(self, helper: _DailyHelper) -> bool:
        """从家园出生点沿右前方（W+D）步行至栗栗花小铺并按 F 打开。"""
        w_code = KEY_NAME_TO_EVDEV["w"]
        d_code = KEY_NAME_TO_EVDEV["d"]
        helper.controller.post_key_down(w_code).wait()
        helper.controller.post_key_down(d_code).wait()
        try:
            deadline = time.time() + 2.0
            while time.time() < deadline and not helper.stopping():
                img = helper.grab()
                interact = ocr_find_text(img, ("栗栗花", "小铺", "商店", "种子"), (0.50, 0.38, 0.78, 0.66), exclude=())
                if interact:
                    logger.info("[买种子] 到达小铺前: %s", interact[0])
                    break
                time.sleep(0.12)
        finally:
            helper.controller.post_key_up(w_code).wait()
            helper.controller.post_key_up(d_code).wait()

        time.sleep(0.35)
        for _ in range(3):
            helper.press_key("f", delay=0.9)
            img = wait_ui_stable(helper.grab, timeout_sec=2.0, stopping_fn=helper.stopping)
            if ocr_find_text(img, ("批量购买", "栗栗花", "每日限购", "购买"), (0.02, 0.02, 0.98, 0.98), exclude=()):
                logger.info("[买种子] 已打开栗栗花小铺")
                return True
        return False

    def _batch_purchase(self, helper: _DailyHelper, seeds: tuple[str, ...]) -> None:
        img = helper.grab()
        batch_btn = ocr_find_text(img, ("批量购买", "批量"), (0.25, 0.86, 0.45, 0.98), exclude=())
        if batch_btn:
            logger.info("[买种子] 开启批量购买模式")
            helper.click(*batch_btn[1], delay=0.5)

        selected_cnt = 0
        pending = list(seeds)
        for scroll_pass in range(2):
            if not pending or helper.stopping():
                break
            still_missing: list[str] = []
            for seed_name in pending:
                if helper.stopping():
                    break
                cur = helper.grab()
                hit = ocr_find_text(cur, (seed_name, seed_name.replace("种子", "")), NORM_SHOP_GRID_BOX, exclude=("售罄",))
                if not hit:
                    still_missing.append(seed_name)
                    continue
                logger.info("[买种子] 选中 %s", hit[0])
                helper.click(*hit[1], delay=0.4)
                max_hit = ocr_find_text(helper.grab(), ("MAX", "最大"), NORM_SHOP_MAX_BTN, exclude=())
                if max_hit:
                    helper.click(*max_hit[1], delay=0.35)
                selected_cnt += 1

            pending = still_missing
            if pending and scroll_pass == 0 and not helper.stopping():
                cur = helper.grab()
                h, w = cur.shape[:2]
                cx, cy = int(NORM_SHOP_SCROLL_CENTER[0] * w), int(NORM_SHOP_SCROLL_CENTER[1] * h)
                helper.controller.post_swipe(cx, cy + 160, cx, cy - 220, 350).wait()
                time.sleep(0.5)

        if pending:
            logger.info("[买种子] 以下种子未在货架找到或已售罄: %s", pending)

        if selected_cnt > 0:
            cur = helper.grab()
            buy_hit = ocr_find_text(cur, ("购买", "确认购买"), NORM_SHOP_BUY_BTN, exclude=())
            if buy_hit or is_gold_button(cur, NORM_SHOP_BUY_BTN, min_ratio=0.35):
                logger.info("[买种子] 统一结算购买 %d 种种子", selected_cnt)
                if buy_hit:
                    helper.click(*buy_hit[1], delay=0.8)
                else:
                    helper.click_norm(NORM_SHOP_BUY_BTN, cur, delay=0.8)
                helper.click_norm(NORM_BOTTOM_BLANK, helper.grab(), delay=0.5)

        helper.press_key("esc", delay=0.6)
