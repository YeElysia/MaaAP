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

# 16:9 归一化区域（经 2560x1440 实机校准）
NORM_HOME_PROMPT_BOX = (0.27, 0.40, 0.73, 0.58)
NORM_HOME_CONFIRM_BOX = (0.55, 0.56, 0.72, 0.68)
NORM_HOME_HEADER_BOX = (0.14, 0.005, 0.35, 0.08)
NORM_NPC_INTERACT_BOX = (0.55, 0.47, 0.78, 0.58)
NORM_SHOP_TITLE_BOX = (0.14, 0.12, 0.32, 0.20)
NORM_SHOP_BATCH_ON_BTN = (0.326, 0.915, 0.368, 0.942)
NORM_SHOP_MAX_BTN = (0.888, 0.835, 0.912, 0.863)
NORM_SHOP_BUY_BTN = (0.798, 0.908, 0.933, 0.955)

# 栗栗花小铺 3×4 固定种子网格中心坐标 (cx, cy)，以及卡片内蓝色「本日限购」横条区域偏移
SEED_SHOP_GRID_CENTERS: dict[str, tuple[float, float]] = {
    "金麦种子": (0.093, 0.338),
    "新月薯种子": (0.186, 0.338),
    "丰盈玉米种子": (0.279, 0.338),
    "脆心红萝种子": (0.372, 0.338),
    "红茄种子": (0.093, 0.553),
    "糖心包菜种子": (0.186, 0.553),
    "狼椒种子": (0.279, 0.553),
    "水灵瓜种子": (0.372, 0.553),
    "金沙南瓜种子": (0.093, 0.768),
    "派派种子": (0.186, 0.768),
    "月麻种子": (0.279, 0.768),
    "云棉种子": (0.372, 0.768),
}


@dataclass
class SeedShopConfig:
    seeds: tuple[str, ...] = DEFAULT_BUY_SEEDS
    reset_spawn: bool = True
    leave_home_after: bool = True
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
            leave_home_after=bool(data.get("leave_home_after", True)),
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

        # 若当前已在栗栗花小铺界面，直接批量购买
        if not self._is_in_seed_shop(helper.grab()):
            if cfg.reset_spawn and not self._enter_home_spawn(helper):
                logger.warning("[买种子] 无法确认进入家园出生点，中止购买")
                return CustomAction.RunResult(success=True)

            if not self._walk_and_open_shop(helper):
                logger.warning("[买种子] 未能打开栗栗花小铺，中止购买")
                return CustomAction.RunResult(success=True)

        self._batch_purchase(helper, cfg.seeds)
        helper.ensure_main_screen()
        if cfg.leave_home_after and not helper.stopping():
            logger.info("[买种子] 购买完成，按 H 离开家园返回大世界（避免留在园内触发离线 Bug）")
            self._toggle_home_via_h(helper)
        logger.info("自动买种子流程结束")
        return CustomAction.RunResult(success=True)

    @staticmethod
    def _is_in_seed_shop(img) -> bool:
        return ocr_find_text(img, ("栗栗花小铺", "栗栗花"), NORM_SHOP_TITLE_BOX, exclude=()) is not None

    @staticmethod
    def _is_in_homestead(img) -> bool:
        return ocr_find_text(img, ("星临者的家园", "家园"), NORM_HOME_HEADER_BOX, exclude=()) is not None

    def _toggle_home_via_h(self, helper: _DailyHelper) -> str | None:
        """按 H 触发进/出家园弹窗并确认，返回 'enter' | 'leave' | None。"""
        helper.ensure_main_screen()
        helper.click(1280, 720, delay=0.2)
        helper.press_key("h", delay=0.7)
        img = wait_ui_stable(helper.grab, timeout_sec=1.8, stopping_fn=helper.stopping)
        entering = ocr_find_text(img, ("进入家园", "前往家园"), NORM_HOME_PROMPT_BOX, exclude=())
        leaving = ocr_find_text(img, ("离开家园", "退出家园"), NORM_HOME_PROMPT_BOX, exclude=())
        if not entering and not leaving:
            return None

        confirm = ocr_find_text(img, ("确认", "确定"), NORM_HOME_CONFIRM_BOX, exclude=())
        if confirm:
            helper.click(*confirm[1], delay=0.6)
        else:
            helper.click_norm(NORM_HOME_CONFIRM_BOX, img, delay=0.6)

        # 等待场景切换完成（进入家园看顶部「星临者的家园」，离开家园看脱离家园且非加载页）
        deadline = time.time() + 20.0
        time.sleep(2.0)
        while time.time() < deadline and not helper.stopping():
            frame = helper.grab()
            if is_loading_screen(frame):
                time.sleep(0.35)
                continue
            in_home = self._is_in_homestead(frame)
            if entering and in_home:
                time.sleep(0.8)
                break
            if leaving and not in_home and ocr_find_text(frame, ("离开家园", "退出家园"), NORM_HOME_PROMPT_BOX, exclude=()) is None:
                # 离开家园过场画面也不含「星临者的家园」，多等 2.5s 并等待大世界画面稳定
                time.sleep(2.5)
                wait_ui_stable(helper.grab, timeout_sec=3.0, stopping_fn=helper.stopping)
                break
            time.sleep(0.4)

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
        """从家园出生点沿右前方精准按住 W+D 0.80s 步行至栗栗花小铺并按 F 打开。"""
        w_code = KEY_NAME_TO_EVDEV["w"]
        d_code = KEY_NAME_TO_EVDEV["d"]
        a_code = KEY_NAME_TO_EVDEV["a"]

        helper.controller.post_key_down(w_code).wait()
        helper.controller.post_key_down(d_code).wait()
        try:
            time.sleep(0.80)
        finally:
            helper.controller.post_key_up(w_code).wait()
            helper.controller.post_key_up(d_code).wait()

        time.sleep(0.35)
        for attempt in range(3):
            if helper.stopping():
                return False
            img = helper.grab()
            interact = ocr_find_text(img, ("栗栗花小铺", "栗栗花"), NORM_NPC_INTERACT_BOX, exclude=())
            if interact:
                logger.info("[买种子] 检测到交互提示: %s，按 F 打开小铺", interact[0])
                helper.press_key("f", delay=0.9)
                shop_img = wait_ui_stable(helper.grab, timeout_sec=1.6, stopping_fn=helper.stopping)
                if self._is_in_seed_shop(shop_img):
                    logger.info("[买种子] 已打开栗栗花小铺")
                    return True
            if attempt == 0:
                # 若略微走偏，往左轻移 0.25s 贴近栗栗花
                helper.controller.post_key_down(a_code).wait()
                try:
                    time.sleep(0.25)
                finally:
                    helper.controller.post_key_up(a_code).wait()
                time.sleep(0.35)
            else:
                helper.press_key("f", delay=0.9)
                if self._is_in_seed_shop(helper.grab()):
                    logger.info("[买种子] 已打开栗栗花小铺")
                    return True
        return False

    def _batch_purchase(self, helper: _DailyHelper, seeds: tuple[str, ...]) -> None:
        from maa_ap.vision.fast import hsv_ratio

        img = helper.grab()
        h, w = img.shape[:2]
        # 确保底部「批量购买：开启」处于选中状态
        helper.click_norm(NORM_SHOP_BATCH_ON_BTN, img, delay=0.35)

        selected_cnt = 0
        for seed_name in seeds:
            if helper.stopping():
                break
            pos = SEED_SHOP_GRID_CENTERS.get(seed_name)
            if not pos:
                logger.info("[买种子] 未知种子坐标，跳过: %s", seed_name)
                continue
            cur = helper.grab()
            # 卡片内蓝色「本日限购」横条位于中心偏下 (y+0.025 ~ y+0.055)，有蓝色即有库存未售罄
            tag_box = (pos[0] - 0.032, pos[1] + 0.025, pos[0] + 0.032, pos[1] + 0.055)
            blue_ratio = hsv_ratio(cur, tag_box, lower=(90, 120, 120), upper=(120, 255, 255))
            if blue_ratio < 0.12:
                logger.info("[买种子] %s 今日已售罄 (blue=%.2f)，跳过", seed_name, blue_ratio)
                continue

            cx, cy = int(pos[0] * w), int(pos[1] * h)
            logger.info("[买种子] 选中 %s @ (%d, %d) 并点 MAX", seed_name, cx, cy)
            helper.click(cx, cy, delay=0.30)
            helper.click_norm(NORM_SHOP_MAX_BTN, cur, delay=0.25)
            selected_cnt += 1

        if selected_cnt > 0:
            cur = helper.grab()
            if is_gold_button(cur, NORM_SHOP_BUY_BTN, min_ratio=0.35):
                logger.info("[买种子] 点击「全部购买」结算 %d 种种子", selected_cnt)
                helper.click_norm(NORM_SHOP_BUY_BTN, cur, delay=0.9)
                helper.click_norm(NORM_BOTTOM_BLANK, helper.grab(), delay=0.5)
        else:
            logger.info("[买种子] 今日目标种子已全部售罄，无需购买")

        helper.press_key("esc", delay=0.6)
