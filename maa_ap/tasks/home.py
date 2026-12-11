"""家园中枢日常收菜 CustomAction（全流程在家园中枢内完成，无需跑图）。

支持操作：
1. 进入「家园中枢」：优先尝试按 G（在家园内），若未进入则通过 ESC 菜单进入。
2. 建筑管理一键收取：点击「建筑管理」右侧小篮子气泡并关闭收获/升级弹窗。
3. 奇波牧场一键收取：点击「奇波牧场」上方小篮子气泡并关闭收获/升级弹窗。
4. 订单看板自动提交：进入「订单看板」扫描并点击所有「提交订单」按钮（含下滑第二行）。
5. 耕作小屋收取：进入「耕作小屋」检查收获箱，非空时点击收取。
6. 孵化柱领取 + 自动放蛋：进入「建筑管理」逐个打开「待收取」孵化柱，点击「完成孵化」并自动放新蛋「开始孵化」。
7. 奇波餐桌喂饭（可选）：直接在中枢读餐桌上方饱食度，缺口达标时进入餐桌投喂。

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
from maa_ap.vision.fast import match_template
from maa_ap.vision.ocr import ocr_roi_texts, parse_slot_progress

logger = logging.getLogger(__name__)

# 家园中枢实机校准归一化坐标 (x1, y1, x2, y2)
NORM_HUB_TITLE = (0.02, 0.015, 0.16, 0.08)
NORM_HUB_BUILDING_MANAGE_BTN = (0.06, 0.64, 0.16, 0.71)
NORM_HUB_BUILDING_HARVEST_BUBBLE = (0.180, 0.645, 0.215, 0.710)
NORM_HUB_RANCH_HARVEST_BUBBLE = (0.848, 0.775, 0.888, 0.845)
NORM_HUB_FARM_BTN = (0.650, 0.855, 0.695, 0.945)
NORM_HUB_RESTAURANT_BTN = (0.715, 0.855, 0.760, 0.945)
NORM_HUB_RESTAURANT_RATIO = (0.695, 0.820, 0.785, 0.855)
NORM_HUB_ORDER_BTN = (0.780, 0.855, 0.825, 0.945)

# 订单看板区域
NORM_ORDER_CARDS_AREA = (0.30, 0.14, 0.98, 0.90)
NORM_ORDER_SCROLL_CENTER = (0.64, 0.52)

# 耕作小屋 & 种子仓库区域（经 2560x1440 实机校准）
NORM_FARM_EMPTY_HINT = (0.35, 0.88, 0.65, 0.94)
NORM_FARM_CHEST_BTN = (0.695, 0.855, 0.755, 0.955)
NORM_FARM_SEED_MANAGE_BTN = (0.795, 0.845, 0.855, 0.955)
NORM_SEED_WAREHOUSE_GRID = (0.24, 0.35, 0.76, 0.65)
NORM_SEED_BAG_BAR = (0.14, 0.82, 0.84, 0.95)
NORM_SEED_AUTO_ADD_BTN = (0.850, 0.845, 0.918, 0.948)

# 种子仓库 2×6 槽位归一化中心（用于通过 seed_slot_empty 模板精准统计已占格数）
NORM_SEED_WAREHOUSE_COLS: tuple[float, ...] = (0.297, 0.378, 0.459, 0.541, 0.622, 0.703)
NORM_SEED_WAREHOUSE_ROWS: tuple[float, ...] = (0.417, 0.566)

# 7 种主力作物对应的纯图标模板名（种子仓库底部栏无文字，必须走 1ms 图标模板匹配）
SEED_NAME_TO_TEMPLATE: dict[str, str] = {
    "红茄种子": "seed_tomato",
    "派派种子": "seed_paipai",
    "新月薯种子": "seed_potato",
    "金麦种子": "seed_wheat",
    "狼椒种子": "seed_pepper",
    "丰盈玉米种子": "seed_corn",
    "糖心包菜种子": "seed_cabbage",
}

# 坐看云起i 家园攻略推荐种植优先级（以 40 级金料理「汉堡/炖菜」为核心，前期可把金麦移至首位）
# 不自动放：红萝/西瓜/南瓜（不如 2★ 包菜）、月麻（无经验不买不种）、云棉（缺卡时单独放）
DEFAULT_SEED_PRIORITY: tuple[str, ...] = (
    "红茄种子",
    "派派种子",
    "新月薯种子",
    "金麦种子",
    "狼椒种子",
    "丰盈玉米种子",
    "糖心包菜种子",
)
EXCLUDED_AUTO_SEEDS: tuple[str, ...] = (
    "月麻种子",
    "云棉种子",
    "脆心红萝种子",
    "水灵瓜种子",
    "金沙南瓜种子",
)

# 建筑管理 & 孵化柱区域
NORM_BUILDING_GRID = (0.05, 0.14, 0.82, 0.88)
NORM_HATCH_TITLE = (0.04, 0.13, 0.15, 0.20)
NORM_HATCH_ACTION_BTN = (0.64, 0.79, 0.88, 0.89)
NORM_HATCH_EGG_GRID_SLOTS: tuple[tuple[float, float], ...] = (
    (0.305, 0.240),
    (0.372, 0.240),
    (0.438, 0.240),
    (0.504, 0.240),
    (0.570, 0.240),
    (0.305, 0.385),
    (0.372, 0.385),
    (0.438, 0.385),
)
NORM_RESTAURANT_FOOD_BAR = (0.16, 0.81, 0.81, 0.95)
NORM_RESTAURANT_AUTO_ADD_BTN = (0.815, 0.840, 0.885, 0.945)


@dataclass
class HomeDailyConfig:
    claim_buildings: bool = True
    claim_ranch: bool = True
    submit_orders: bool = True
    claim_farm: bool = True
    refill_seeds: bool = True
    seed_priority: tuple[str, ...] = DEFAULT_SEED_PRIORITY
    max_seed_slots: int = 8
    fallback_seed_auto_add: bool = False
    claim_hatch: bool = True
    auto_place_eggs: bool = True
    feed_restaurant: bool = True
    feed_deficit_threshold: int = 100
    max_hatch_claims: int = 4
    max_hatch_stations: int = 3
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "HomeDailyConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        raw_priority = data.get("seed_priority", list(DEFAULT_SEED_PRIORITY))
        if isinstance(raw_priority, str):
            raw_priority = [s.strip() for s in raw_priority.split(",") if s.strip()]
        return cls(
            claim_buildings=bool(data.get("claim_buildings", True)),
            claim_ranch=bool(data.get("claim_ranch", True)),
            submit_orders=bool(data.get("submit_orders", True)),
            claim_farm=bool(data.get("claim_farm", True)),
            refill_seeds=bool(data.get("refill_seeds", True)),
            seed_priority=tuple(str(s) for s in raw_priority if s),
            max_seed_slots=max(1, min(12, int(data.get("max_seed_slots", 8)))),
            fallback_seed_auto_add=bool(data.get("fallback_seed_auto_add", False)),
            claim_hatch=bool(data.get("claim_hatch", True)),
            auto_place_eggs=bool(data.get("auto_place_eggs", True)),
            feed_restaurant=bool(data.get("feed_restaurant", True)),
            feed_deficit_threshold=int(data.get("feed_deficit_threshold", 100)),
            max_hatch_claims=int(data.get("max_hatch_claims", 4)),
            max_hatch_stations=int(data.get("max_hatch_stations", 3)),
            dry_run=bool(data.get("dry_run", False)),
        )


def _is_in_home_hub(img) -> bool:
    """优先使用 1ms 模板匹配识别家园中枢（建筑管理/订单看板），彻底免去高频 OCR。"""
    return (
        match_template(img, "home_hub_building_label", (0.04, 0.62, 0.22, 0.74), threshold=0.78) is not None
        or match_template(img, "home_hub_order_label", (0.74, 0.89, 0.86, 0.96), threshold=0.78) is not None
    )


def open_home_hub(helper: _DailyHelper) -> bool:
    """确保进入「家园中枢」界面，供 HomeDaily 与 MillAuto 复用。"""
    img = helper.grab()
    if _is_in_home_hub(img):
        logger.info("[家园中枢] 当前已在家园中枢界面")
        return True

    # 若当前已在 ESC 菜单，直接点击底部「家园中枢」
    menu_hub = ocr_find_text(img, ("家园中枢",), (0.24, 0.85, 0.36, 0.97), exclude=())
    if menu_hub:
        logger.info("[家园中枢] 在菜单中直接点击家园中枢")
        helper.click(*menu_hub[1], delay=0.4)
        return True if helper.dry_run else _is_in_home_hub(helper.wait_stable(timeout_sec=1.6))

    # 先轻点窗口中心激活焦点（避免 Hyprland 下按键发到其他窗口），再按 G
    logger.info("[家园中枢] 激活游戏焦点并尝试按 G 呼出家园中枢")
    helper.click(1280, 720, delay=0.2)
    helper.press_key("g", delay=0.45)
    if helper.dry_run:
        return True
    if _is_in_home_hub(helper.wait_stable(timeout_sec=1.6)):
        return True

    logger.info("[家园中枢] 通过 ESC 菜单进入家园中枢")
    for _ in range(2):
        helper.press_key("esc", delay=0.45)
        esc_img = helper.wait_stable(timeout_sec=1.2)
        if ocr_find_text(esc_img, ("家园中枢",), (0.24, 0.85, 0.36, 0.97), exclude=()):
            helper.click_norm(NORM_MENU_HOME_BTN, esc_img, delay=0.5)
            return _is_in_home_hub(helper.wait_stable(timeout_sec=1.6))
    return _is_in_home_hub(helper.grab())


class HomeDailyAction(CustomAction):
    """全流程在「家园中枢」内完成家园日常收菜。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> CustomAction.RunResult:
        cfg = HomeDailyConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        logger.info("开始家园中枢日常 | config=%s", cfg)

        if not open_home_hub(helper) and not cfg.dry_run:
            logger.warning("[家园中枢] 未能进入家园中枢，跳过本次家园日常")
            return CustomAction.RunResult(success=True)

        if cfg.claim_buildings and not helper.stopping():
            self._harvest_bubble(helper, "建筑一键收取", NORM_HUB_BUILDING_HARVEST_BUBBLE)
        if cfg.claim_ranch and not helper.stopping():
            self._harvest_bubble(helper, "牧场一键收取", NORM_HUB_RANCH_HARVEST_BUBBLE)
        if cfg.submit_orders and not helper.stopping():
            self._submit_orders(helper)
        if cfg.claim_farm and not helper.stopping():
            self._claim_farm(
                helper,
                refill_seeds=cfg.refill_seeds,
                seed_priority=cfg.seed_priority,
                max_seed_slots=cfg.max_seed_slots,
                fallback_seed_auto_add=cfg.fallback_seed_auto_add,
            )
        if cfg.claim_hatch and not helper.stopping():
            self._process_hatch_stations(
                helper,
                max_stations=cfg.max_hatch_stations,
                max_claims=cfg.max_hatch_claims,
                auto_place_eggs=cfg.auto_place_eggs,
            )
        if cfg.feed_restaurant and not helper.stopping():
            self._feed_restaurant(helper, deficit_threshold=cfg.feed_deficit_threshold)

        helper.ensure_main_screen()
        logger.info("家园中枢日常流程结束")
        return CustomAction.RunResult(success=True)

    def _is_in_home_hub(self, img) -> bool:
        return _is_in_home_hub(img)

    def _dismiss_hub_popups(self, helper: _DailyHelper) -> None:
        for _ in range(4):
            img = helper.grab()
            if self._is_in_home_hub(img):
                return
            if helper.dismiss_claim_popup(img):
                continue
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

    def _submit_orders(self, helper: _DailyHelper) -> None:
        logger.info("[家园中枢:订单看板] 打开订单看板检查可提交订单")
        if helper.dry_run:
            return
        helper.click_norm(NORM_HUB_ORDER_BTN, helper.grab(), delay=0.9)

        submitted = 0
        for pass_idx in range(2):
            for _ in range(6):
                if helper.stopping():
                    break
                img = helper.grab()
                if helper.dismiss_claim_popup(img):
                    continue
                # 优先 2ms 模板匹配「提交订单」金底按钮，免去大区域 OCR
                tpl_hit = match_template(img, "order_submit_btn", NORM_ORDER_CARDS_AREA, threshold=0.80)
                if not tpl_hit:
                    break
                logger.info("[家园中枢:订单看板] 模板命中提交订单 (score=%.2f，第 %d 单)", tpl_hit[0], submitted + 1)
                helper.click(*tpl_hit[1], delay=0.7)
                helper.dismiss_claim_popup(helper.grab())
                submitted += 1

            if pass_idx == 0:
                img = helper.grab()
                h, w = img.shape[:2]
                cx, cy = int(NORM_ORDER_SCROLL_CENTER[0] * w), int(NORM_ORDER_SCROLL_CENTER[1] * h)
                helper.controller.post_swipe(cx, cy + 160, cx, cy - 220, 350).wait()
                time.sleep(0.5)

        logger.info("[家园中枢:订单看板] 共提交 %d 笔订单，返回中枢", submitted)
        helper.press_key("esc", delay=0.6)

    def _claim_farm(
        self,
        helper: _DailyHelper,
        refill_seeds: bool = True,
        seed_priority: tuple[str, ...] = DEFAULT_SEED_PRIORITY,
        max_seed_slots: int = 8,
        fallback_seed_auto_add: bool = False,
    ) -> None:
        logger.info("[家园中枢:耕作小屋] 检查收获箱与种子仓库")
        if helper.dry_run:
            return
        helper.click_norm(NORM_HUB_FARM_BTN, helper.grab(), delay=0.5)
        img = helper.wait_stable(timeout_sec=1.5)
        empty = ocr_find_text(img, ("空空如也", "暂时还没有产物"), NORM_FARM_EMPTY_HINT, exclude=())
        if empty:
            logger.info("[家园中枢:耕作小屋] 收获箱为空")
        else:
            logger.info("[家园中枢:耕作小屋] 检测到产出，点击收获箱收取")
            helper.click_norm(NORM_FARM_CHEST_BTN, img, delay=0.7)
            helper.dismiss_claim_popup(helper.grab())

        if refill_seeds and not helper.stopping():
            self._refill_seed_warehouse(
                helper,
                seed_priority=seed_priority,
                max_seed_slots=max_seed_slots,
                fallback_auto_add=fallback_seed_auto_add,
            )

        helper.press_key("esc", delay=0.6)

    def _count_used_seed_slots(self, seed_img) -> int:
        """通过统计 2×6 槽位内「待添加」空槽模板数量，精准计算当前已占格数 (0..12)。"""
        empty_cnt = 0
        for ry in NORM_SEED_WAREHOUSE_ROWS:
            for cx in NORM_SEED_WAREHOUSE_COLS:
                box = (cx - 0.024, ry + 0.028, cx + 0.024, ry + 0.070)
                if match_template(seed_img, "seed_slot_empty", box, threshold=0.75) is not None:
                    empty_cnt += 1
        return 12 - empty_cnt

    def _refill_seed_warehouse(
        self,
        helper: _DailyHelper,
        seed_priority: tuple[str, ...],
        max_seed_slots: int,
        fallback_auto_add: bool,
    ) -> None:
        """按自定义优先级通过图标模板往种子仓库投放种子，并限制总格数不超过 max_seed_slots（默认 8 格防不种田 Bug）。"""
        helper.click_norm(NORM_FARM_SEED_MANAGE_BTN, helper.grab(), delay=0.5)
        seed_img = helper.wait_stable(timeout_sec=1.5)

        if not seed_priority:
            if fallback_auto_add:
                self._click_seed_auto_add(helper, seed_img)
            helper.press_key("esc", delay=0.6)
            return

        used_slots = self._count_used_seed_slots(seed_img)
        quota = max(0, max_seed_slots - used_slots)
        logger.info("[家园中枢:种子仓库] 当前占用 %d/12 格，安全上限 %d 格，可补 %d 格", used_slots, max_seed_slots, quota)
        if quota <= 0:
            logger.info("[家园中枢:种子仓库] 已达安全格数上限(%d 格，防 12 格塞满不种田 Bug)，跳过添种", max_seed_slots)
            helper.press_key("esc", delay=0.6)
            return

        added = 0
        for scroll_pass in range(2):
            if added >= quota or helper.stopping():
                break
            for seed_name in seed_priority:
                if added >= quota or helper.stopping():
                    break
                tpl_name = SEED_NAME_TO_TEMPLATE.get(seed_name)
                if not tpl_name:
                    continue
                cur = helper.grab()
                hit = match_template(cur, tpl_name, NORM_SEED_BAG_BAR, threshold=0.62)
                if not hit:
                    continue
                logger.info("[家园中枢:种子仓库] 图标命中 [%s] (score=%.2f)，点击放入 (%d/%d)", seed_name, hit[0], added + 1, quota)
                helper.click(*hit[1], delay=0.45)
                added += 1

            if added < quota and scroll_pass == 0 and not helper.stopping():
                cur = helper.grab()
                h, w = cur.shape[:2]
                y = int(0.885 * h)
                helper.controller.post_swipe(int(0.75 * w), y, int(0.25 * w), y, 350).wait()
                time.sleep(0.45)

        if added == 0 and fallback_auto_add and not helper.stopping():
            logger.info("[家园中枢:种子仓库] 优先级列表未命中可放种子，按配置回退到一键添加")
            self._click_seed_auto_add(helper, helper.grab())
        else:
            logger.info("[家园中枢:种子仓库] 本次按优先级投放完成，共放入 %d 格（上限 %d 格）", added, max_seed_slots)

        helper.press_key("esc", delay=0.6)

    def _click_seed_auto_add(self, helper: _DailyHelper, seed_img) -> None:
        add_tpl = match_template(seed_img, "seed_auto_add_btn", NORM_SEED_AUTO_ADD_BTN, threshold=0.78)
        if add_tpl:
            logger.info("[家园中枢:种子仓库] 模板命中一键添加按钮 (score=%.2f)，点击添种", add_tpl[0])
            helper.click(*add_tpl[1], delay=0.6)
        else:
            logger.info("[家园中枢:种子仓库] 点击默认一键添加按钮")
            helper.click_norm(NORM_SEED_AUTO_ADD_BTN, seed_img, delay=0.6)

    def _process_hatch_stations(
        self,
        helper: _DailyHelper,
        max_stations: int,
        max_claims: int,
        auto_place_eggs: bool,
    ) -> None:
        logger.info("[家园中枢:孵化] 打开建筑管理查找待收取孵化柱")
        if helper.dry_run:
            return
        helper.click_norm(NORM_HUB_BUILDING_MANAGE_BTN, helper.grab(), delay=0.9)

        processed = 0
        while processed < max_stations and not helper.stopping():
            img = helper.grab()
            # 优先 2ms 模板匹配「待收取」角标，免去整页 OCR
            ready_tpl = match_template(img, "hatch_ready_tag", NORM_BUILDING_GRID, threshold=0.80)
            if not ready_tpl:
                break

            logger.info("[家园中枢:孵化] 模板命中第 %d 个待收取建筑 (score=%.2f) @ %s",
                        processed + 1, ready_tpl[0], ready_tpl[1])
            helper.click(ready_tpl[1][0], ready_tpl[1][1] - 80, delay=0.9)

            detail_img = helper.grab()
            if match_template(detail_img, "hatch_finish_btn", NORM_HATCH_ACTION_BTN, threshold=0.78) is None:
                logger.info("[家园中枢:孵化] 当前建筑无「完成孵化」按钮，返回建筑管理")
                helper.press_key("esc", delay=0.6)
                break

            claimed = 0
            for _ in range(max_claims):
                if helper.stopping():
                    break
                cur = helper.grab()
                finish_tpl = match_template(cur, "hatch_finish_btn", NORM_HATCH_ACTION_BTN, threshold=0.78)
                if not finish_tpl:
                    break
                logger.info("[家园中枢:孵化] 模板命中完成孵化（第 %d 颗）", claimed + 1)
                helper.click(*finish_tpl[1], delay=1.1)
                # 关闭孵化结果动画/界面（通过模板/中枢外检测快速退出）
                for _ in range(3):
                    after = helper.grab()
                    if match_template(after, "hatch_finish_btn", NORM_HATCH_ACTION_BTN, threshold=0.75) is not None:
                        break
                    helper.click_norm(NORM_BOTTOM_BLANK, after, delay=0.6)
                claimed += 1

            placed = 0
            if auto_place_eggs and claimed > 0:
                cur = helper.grab()
                h, w = cur.shape[:2]
                for nx, ny in NORM_HATCH_EGG_GRID_SLOTS:
                    if placed >= max_claims or helper.stopping():
                        break
                    helper.click(int(nx * w), int(ny * h), delay=0.35)
                    start_btn = ocr_find_text(helper.grab(), ("开始孵化",), NORM_HATCH_ACTION_BTN, exclude=())
                    if start_btn:
                        logger.info("[家园中枢:孵化] 放入新蛋并点击开始孵化（第 %d 颗）", placed + 1)
                        helper.click(*start_btn[1], delay=0.5)
                        self._handle_hatch_confirm_popup(helper)
                        placed += 1

            logger.info("[家园中枢:孵化] 本柱完成: 领取 %d 颗, 新放 %d 颗", claimed, placed)
            helper.press_key("esc", delay=1.2)
            processed += 1

        logger.info("[家园中枢:孵化] 共处理 %d 个孵化柱，返回中枢", processed)
        helper.press_key("esc", delay=0.6)

    def _handle_hatch_confirm_popup(self, helper: _DailyHelper) -> None:
        """处理首次放蛋弹出的「消耗星结卡确认孵化」提示框，自动勾选本次登录不再提示并确认。"""
        popup = helper.grab()
        prompt = ocr_find_text(popup, ("是否确认孵化", "本次孵化将消耗", "星结卡"), (0.22, 0.34, 0.78, 0.56), exclude=())
        if not prompt:
            return
        logger.info("[家园中枢:孵化] 检测到消耗星结卡确认弹窗 [%s]", prompt[0])
        no_remind = ocr_find_text(popup, ("本次登录不再提示", "不再提示"), (0.36, 0.44, 0.62, 0.54), exclude=())
        if no_remind:
            # 勾选圆圈在文字左侧，向左微偏点击更稳
            helper.click(no_remind[1][0] - 85, no_remind[1][1], delay=0.25)
        confirm = ocr_find_text(popup, ("确认", "确定"), (0.56, 0.58, 0.86, 0.72), exclude=())
        if confirm:
            logger.info("[家园中枢:孵化] 点击确认孵化")
            helper.click(*confirm[1], delay=0.5)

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

        helper.click_norm(NORM_HUB_RESTAURANT_BTN, img, delay=0.5)
        rest_img = helper.wait_stable(timeout_sec=1.5)

        # 严禁点击游戏自带「一键添加」，仅在底部食物栏滑动查找「小麦波波饼」图标模板投放
        added = 0
        for swipe_idx in range(6):
            if helper.stopping():
                break
            cur = rest_img if swipe_idx == 0 else helper.grab()
            hit = match_template(cur, "food_bobobing", NORM_RESTAURANT_FOOD_BAR, threshold=0.72)
            if hit:
                logger.info("[家园中枢:餐桌] 命中「小麦波波饼」图标 (score=%.2f)，点击放入餐桌", hit[0])
                helper.click(*hit[1], delay=0.45)
                added += 1
                # 若还有额外同款波波饼（如不同星级），再检查一次当前页
                again = match_template(helper.grab(), "food_bobobing", NORM_RESTAURANT_FOOD_BAR, threshold=0.72)
                if again:
                    helper.click(*again[1], delay=0.45)
                    added += 1
                break
            if swipe_idx < 5:
                h, w = cur.shape[:2]
                y = int(0.885 * h)
                helper.controller.post_swipe(int(0.75 * w), y, int(0.25 * w), y, 320).wait()
                time.sleep(0.4)

        if added == 0:
            logger.info("[家园中枢:餐桌] 底部栏未找到多余「小麦波波饼」，禁止投放其他食物，直接退出")
        else:
            logger.info("[家园中枢:餐桌] 已仅投放「小麦波波饼」(%d 次)", added)
        helper.press_key("esc", delay=0.6)
