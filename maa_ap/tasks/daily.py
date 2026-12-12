"""核心日常收菜与全局路由 CustomAction（纯视觉 OCR + 比例坐标）。

导航拓扑与界面区域比例参考开源项目 longer-sausage/ok-ap (AGPL-3.0)：
- 快捷键：ESC(菜单/返回)、F2(大月卡)、F4(委托)、F5(日常/周常活跃)、F6(商城)
- 邮件入口、活跃标签页、大月卡领奖区与空白关闭区的归一化坐标比例
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

import numpy as np
from maa.context import Context
from maa.custom_action import CustomAction

from maa_ap.controllers.hyprland_uinput import KEY_NAME_TO_EVDEV
from maa_ap.vision.fast import (
    find_gold_button,
    find_red_badges,
    hsv_ratio,
    match_template,
    norm_to_rect,
    wait_ui_stable,
)
from maa_ap.vision.ocr import get_ocr_engine

logger = logging.getLogger(__name__)

# 归一化坐标区域 (x1, y1, x2, y2)，运行期按截图宽高自动换算（适配 16:9 任意分辨率）
NORM_MENU_MAIL_BTN = (0.1401, 0.0972, 0.1563, 0.1194)
NORM_MENU_HOME_BTN = (0.2932, 0.8861, 0.3099, 0.9204)
NORM_MAIL_DELETE_READ_BTN = (0.2401, 0.7546, 0.2484, 0.7750)
NORM_SHOP_BOTTOM_BAR = (0.05, 0.91, 0.95, 0.99)
NORM_SHOP_ZHENXUAN_BTN = (0.32, 0.935, 0.39, 0.975)
NORM_SHOP_TAB_BAR = (0.32, 0.10, 0.99, 0.17)
NORM_SHOP_DAILY_CARD = (0.48, 0.31, 0.64, 0.41)
NORM_SHOP_DAILY_BTN = (0.5109, 0.3389, 0.6152, 0.3778)
NORM_SHOP_DAILY_CONFIRM = (0.48, 0.58, 0.80, 0.76)
NORM_ACTIVE_DAILY_TAB = (0.4104, 0.0296, 0.4500, 0.0537)
NORM_ACTIVE_WEEKLY_TAB = (0.5500, 0.0315, 0.5891, 0.0537)
NORM_ACTIVE_CLAIM_COL = (0.84, 0.14, 0.96, 0.86)
NORM_ACTIVE_CHEST_RED_DOT_BAR = (0.40, 0.865, 0.90, 0.935)
NORM_BP_TASK_TAB = (0.58, 0.94, 0.66, 0.99)
NORM_BP_REWARD_TAB = (0.34, 0.94, 0.45, 0.99)
NORM_BP_CLAIM_AREA = (0.82, 0.74, 0.99, 0.85)
NORM_BOTTOM_BLANK = (0.4786, 0.8722, 0.5245, 0.9120)
NORM_FULL_SCREEN = (0.0, 0.0, 1.0, 1.0)


def rect_center(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


def ocr_find_text(
    img: np.ndarray,
    keywords: tuple[str, ...],
    norm_box: tuple[float, float, float, float] = NORM_FULL_SCREEN,
    exclude: tuple[str, ...] = ("已领取", "已领", "已购买", "已售罄", "级可领取"),
) -> tuple[str, tuple[int, int]] | None:
    """在归一化区域内执行 OCR，返回首个命中关键词且未命中排除词的 (文本, 全图中心坐标)。"""
    x1, y1, x2, y2 = norm_to_rect(img, norm_box)
    patch = img[y1:y2, x1:x2]
    res, _ = get_ocr_engine()(patch)
    if not res:
        return None
    for box, text, _score in res:
        cleaned = str(text).replace(" ", "")
        if exclude and any(ex in cleaned for ex in exclude):
            continue
        if any(kw in cleaned for kw in keywords):
            xs = [pt[0] for pt in box]
            ys = [pt[1] for pt in box]
            cx = int(x1 + (min(xs) + max(xs)) / 2)
            cy = int(y1 + (min(ys) + max(ys)) / 2)
            return cleaned, (cx, cy)
    return None


@dataclass
class DailyClaimConfig:
    claim_mail: bool = True
    delete_read_mail: bool = True
    claim_shop: bool = True
    claim_active: bool = True
    claim_battle_pass: bool = True
    dry_run: bool = False

    @classmethod
    def from_json(cls, raw: str) -> "DailyClaimConfig":
        if not raw:
            return cls()
        data = json.loads(raw)
        return cls(
            claim_mail=bool(data.get("claim_mail", True)),
            delete_read_mail=bool(data.get("delete_read_mail", True)),
            claim_shop=bool(data.get("claim_shop", True)),
            claim_active=bool(data.get("claim_active", True)),
            claim_battle_pass=bool(data.get("claim_battle_pass", True)),
            dry_run=bool(data.get("dry_run", False)),
        )


class _DailyHelper:
    def __init__(self, context: Context, dry_run: bool = False):
        self.context = context
        self.controller = context.tasker.controller
        self.dry_run = dry_run

    def stopping(self) -> bool:
        return bool(self.context.tasker.stopping)

    def grab(self) -> np.ndarray:
        img = self.controller.post_screencap().wait().get()
        if img is None:
            raise RuntimeError("Controller 截屏返回空图像")
        return img

    def wait_stable(
        self,
        norm_box: tuple[float, float, float, float] = (0.05, 0.05, 0.95, 0.95),
        timeout_sec: float = 2.0,
    ) -> np.ndarray:
        """等待界面过渡/加载动画稳定后返回最新截图（dry_run 下直接抓一帧）。"""
        if self.dry_run:
            return self.grab()
        return wait_ui_stable(
            self.grab,
            norm_box=norm_box,
            timeout_sec=timeout_sec,
            stopping_fn=self.stopping,
        )

    def click(self, x: int, y: int, delay: float = 0.35) -> None:
        if self.dry_run:
            logger.info("[dry-run] click (%d, %d)", x, y)
            return
        self.controller.post_click(int(x), int(y)).wait()
        if delay > 0:
            time.sleep(delay)

    def click_norm(
        self,
        norm_box: tuple[float, float, float, float],
        img: np.ndarray,
        delay: float = 0.35,
    ) -> None:
        cx, cy = rect_center(norm_to_rect(img, norm_box))
        self.click(cx, cy, delay=delay)

    def press_key(self, key_name: str, delay: float = 0.55) -> None:
        keycode = KEY_NAME_TO_EVDEV[key_name.lower()]
        if self.dry_run:
            logger.info("[dry-run] press_key %s (evdev=%d)", key_name, keycode)
            return
        self.controller.post_click_key(keycode).wait()
        if delay > 0:
            time.sleep(delay)

    def dismiss_claim_popup(self, img: np.ndarray) -> bool:
        hit = ocr_find_text(
            img,
            ("点击空白", "获得物品", "恭喜获得", "点击继续"),
            (0.25, 0.72, 0.75, 0.96),
        )
        if hit:
            logger.info("关闭领奖/提示弹窗: %s", hit[0])
            self.click_norm(NORM_BOTTOM_BLANK, img, delay=0.4)
            return True
        return False

    def ensure_main_screen(self, max_steps: int = 4) -> None:
        """关闭弹窗并按 ESC 回到大世界/主界面，避免上一子任务残留界面导致快捷键失效。"""
        for step in range(max_steps):
            if self.stopping():
                break
            img = self.grab()
            if self.dismiss_claim_popup(img):
                continue
            in_sub_ui = ocr_find_text(
                img,
                (
                    "全部领取",
                    "邮件",
                    "商城",
                    "活跃",
                    "委托",
                    "通行证",
                    "纪行",
                    "设置",
                    "背包",
                    "日常活跃",
                    "周常活跃",
                    "家园中枢",
                    "建筑管理",
                ),
                # y1=0.023 避开顶部 4..28px 的 MaaAP 单行悬浮条与左上 MangoHud，同时显式排除 MaaAP 标识
                (0.0, 0.023, 1.0, 0.25),
                exclude=("MaaAP",),
            )
            if not in_sub_ui:
                return
            logger.info(
                "回到主界面: 检测到 [%s]，按 ESC (step=%d)", in_sub_ui[0], step + 1
            )
            self.press_key("esc", delay=0.55)
            if self.dry_run:
                break


class ReturnHomeAction(CustomAction):
    """尝试关闭弹窗并按 ESC 回到大世界/主界面。"""

    def run(
        self, context: Context, argv: CustomAction.RunArg
    ) -> CustomAction.RunResult:
        params = (
            json.loads(argv.custom_action_param) if argv.custom_action_param else {}
        )
        dry_run = bool(params.get("dry_run", False))
        max_steps = int(params.get("max_steps", 4))
        helper = _DailyHelper(context, dry_run=dry_run)

        for step in range(max_steps):
            if helper.stopping():
                break
            img = helper.grab()
            # 优先使用 1ms 模板匹配识别标题页「开始旅程」，免去 OCR
            start_tpl = match_template(
                img, "title_start_label", (0.35, 0.72, 0.65, 0.90), threshold=0.78
            )
            if start_tpl:
                logger.info(
                    "模板匹配到标题页「开始旅程」(score=%.2f)，点击进入游戏",
                    start_tpl[0],
                )
                helper.click(*start_tpl[1], delay=1.0)
                if dry_run:
                    break
                continue
            if helper.dismiss_claim_popup(img):
                continue
            # 检查是否已在菜单或二级界面（含“返回”“关闭”“商城”“邮件”“活跃”等）
            in_sub_ui = ocr_find_text(
                img,
                (
                    "全部领取",
                    "邮件",
                    "商城",
                    "活跃",
                    "委托",
                    "通行证",
                    "纪行",
                    "设置",
                    "背包",
                ),
                (0.0, 0.023, 1.0, 0.25),
                exclude=("已领取", "已领", "已购买", "已售罄", "级可领取", "MaaAP"),
            )
            if not in_sub_ui:
                logger.info("未检测到二级菜单，视为已在主界面 (step=%d)", step)
                return CustomAction.RunResult(success=True)
            logger.info(
                "检测到二级界面 [%s]，按 ESC 返回 (step=%d)", in_sub_ui[0], step + 1
            )
            helper.press_key("esc", delay=0.5)
            if dry_run:
                break
        return CustomAction.RunResult(success=True)


class DailyClaimAction(CustomAction):
    """每日一键收菜：邮件 → 商城每日免费礼盒 → 日常/周常活跃 → 大月卡任务与奖励。"""

    def run(
        self, context: Context, argv: CustomAction.RunArg
    ) -> CustomAction.RunResult:
        cfg = DailyClaimConfig.from_json(argv.custom_action_param)
        helper = _DailyHelper(context, dry_run=cfg.dry_run)
        logger.info("开始每日收菜 | config=%s", cfg)

        if cfg.claim_mail and not helper.stopping():
            self._claim_mail(helper, delete_read=cfg.delete_read_mail)
            helper.ensure_main_screen()
        if cfg.claim_shop and not helper.stopping():
            self._claim_shop(helper)
            helper.ensure_main_screen()
        if cfg.claim_active and not helper.stopping():
            self._claim_active(helper)
            helper.ensure_main_screen()
        if cfg.claim_battle_pass and not helper.stopping():
            self._claim_battle_pass(helper)
            helper.ensure_main_screen()

        logger.info("每日收菜流程结束")
        return CustomAction.RunResult(success=True)

    def _claim_mail(self, helper: _DailyHelper, delete_read: bool) -> None:
        logger.info("[日常:邮件] 打开菜单进入邮件")
        helper.press_key("esc", delay=0.6)
        img = helper.grab()
        helper.click_norm(NORM_MENU_MAIL_BTN, img, delay=0.8)
        if helper.dry_run:
            return

        for _ in range(3):
            img = helper.grab()
            if helper.dismiss_claim_popup(img):
                continue
            hit = ocr_find_text(img, ("全部领取", "一键领取"), (0.15, 0.70, 0.55, 0.90))
            if hit:
                logger.info("[日常:邮件] 点击 %s", hit[0])
                helper.click(*hit[1], delay=0.8)
                helper.dismiss_claim_popup(helper.grab())
                break
            time.sleep(0.3)

        if delete_read:
            img = helper.grab()
            helper.click_norm(NORM_MAIL_DELETE_READ_BTN, img, delay=0.5)
            confirm = ocr_find_text(
                helper.grab(), ("确定", "确认"), (0.45, 0.52, 0.72, 0.72)
            )
            if confirm:
                helper.click(*confirm[1], delay=0.5)

        helper.press_key("esc", delay=0.5)
        helper.press_key("esc", delay=0.5)

    def _claim_shop(self, helper: _DailyHelper) -> None:
        logger.info("[日常:商城] 按 F6 打开商城检查每日免费礼盒")
        helper.press_key("f6", delay=1.3)
        if helper.dry_run:
            return

        # 1. 先点击下方「甄选星品」（未选中时为暗灰字且贴 NEW 角标，OCR 未命中时回退固定比例坐标）
        img = helper.grab()
        bottom_tab = ocr_find_text(
            img, ("甄选星品", "甄选"), NORM_SHOP_BOTTOM_BAR, exclude=()
        )
        if bottom_tab:
            logger.info("[日常:商城] 切换下方页签 -> %s", bottom_tab[0])
            helper.click(*bottom_tab[1], delay=0.7)
        else:
            logger.info("[日常:商城] 点击下方固定坐标进入「甄选星品」")
            helper.click_norm(NORM_SHOP_ZHENXUAN_BTN, img, delay=0.7)

        # 2. 再点击上方「限时珍藏」（支持右侧边缘截断为「限时珍」及向左轻滑查找）
        img = helper.grab()
        top_tab = ocr_find_text(
            img, ("限时珍藏", "限时珍", "珍藏"), NORM_SHOP_TAB_BAR, exclude=()
        )
        if not top_tab:
            h, w = img.shape[:2]
            cy = int(0.135 * h)
            helper.controller.post_swipe(
                int(0.85 * w), cy, int(0.45 * w), cy, 300
            ).wait()
            time.sleep(0.5)
            img = helper.grab()
            top_tab = ocr_find_text(
                img, ("限时珍藏", "限时珍", "珍藏"), NORM_SHOP_TAB_BAR, exclude=()
            )
        if top_tab:
            logger.info("[日常:商城] 切换上方页签 -> %s", top_tab[0])
            helper.click(*top_tab[1], delay=0.55)
            img = helper.wait_stable(NORM_SHOP_DAILY_CARD, timeout_sec=1.5)

        # 3. 通过连通域定位首格金底胶囊按钮（免疫搜索框背景稀释与黑灰底付费/已领按钮），未命中时用 OCR 兜底
        card_gold = find_gold_button(img, NORM_SHOP_DAILY_CARD, min_fill_ratio=0.45)
        card_pos: tuple[int, int] | None = None
        if card_gold is not None:
            fill, card_pos = card_gold
            logger.info(
                "[日常:商城] 命中首格金底「免费领取」按钮 @ (%d, %d) (fill=%.2f)，点击进入详情",
                card_pos[0],
                card_pos[1],
                fill,
            )
        else:
            free_ocr = ocr_find_text(
                img,
                ("免费领取",),
                NORM_SHOP_DAILY_CARD,
                exclude=("已领取", "已领", "已购买", "已售罄", "¥", "￥"),
            )
            if free_ocr is not None:
                card_pos = free_ocr[1]
                logger.info(
                    "[日常:商城] OCR 命中首格「%s」@ (%d, %d)，点击进入详情",
                    free_ocr[0],
                    card_pos[0],
                    card_pos[1],
                )

        if card_pos is not None:
            helper.click(*card_pos, delay=0.6)
            popup_img = helper.wait_stable(NORM_SHOP_DAILY_CONFIRM, timeout_sec=1.5)
            popup_gold = find_gold_button(
                popup_img, NORM_SHOP_DAILY_CONFIRM, min_fill_ratio=0.42
            )
            if popup_gold is not None:
                p_fill, p_pos = popup_gold
                logger.info(
                    "[日常:商城] 命中详情弹窗金底「免费领取」按钮 @ (%d, %d) (fill=%.2f)，点击领取",
                    p_pos[0],
                    p_pos[1],
                    p_fill,
                )
                helper.click(*p_pos, delay=0.8)
            else:
                confirm_ocr = ocr_find_text(
                    popup_img,
                    ("免费领取", "免费"),
                    NORM_SHOP_DAILY_CONFIRM,
                    exclude=("已领取", "已领", "已购买", "已售罄", "¥", "￥"),
                )
                if confirm_ocr is not None:
                    logger.info(
                        "[日常:商城] OCR 命中详情弹窗「%s」@ (%d, %d)，点击领取",
                        confirm_ocr[0],
                        confirm_ocr[1][0],
                        confirm_ocr[1][1],
                    )
                    helper.click(*confirm_ocr[1], delay=0.8)
                else:
                    logger.warning(
                        "[日常:商城] 已打开礼盒详情弹窗，但未定位到确认领取按钮"
                    )
            helper.dismiss_claim_popup(helper.grab())
        else:
            btn_gold_ratio = hsv_ratio(
                img, NORM_SHOP_DAILY_BTN, (15, 60, 185), (38, 255, 255)
            )
            logger.info(
                "[日常:商城] 首格未检测到金底「免费领取」按钮 (btn_gold_ratio=%.2f)，今日礼盒已领取",
                btn_gold_ratio,
            )

        helper.press_key("esc", delay=0.6)

    def _claim_active(self, helper: _DailyHelper) -> None:
        from maa_ap.ui_trigger import is_in_active_screen_fast

        if not helper.dry_run and is_in_active_screen_fast(helper.grab()):
            logger.info("[日常:活跃] 当前已在活跃界面，直接开始领取")
        else:
            logger.info("[日常:活跃] 按 F5 打开日常/周常活跃界面")
            helper.press_key("f5", delay=0.9)
        if helper.dry_run:
            return

        for label, tab_box in (
            ("日常活跃", NORM_ACTIVE_DAILY_TAB),
            ("周常活跃", NORM_ACTIVE_WEEKLY_TAB),
        ):
            img = helper.grab()
            helper.click_norm(tab_box, img, delay=0.5)
            for _ in range(6):
                img = helper.grab()
                if helper.dismiss_claim_popup(img):
                    continue
                claim_btn = ocr_find_text(
                    img, ("领取", "一键领取"), NORM_ACTIVE_CLAIM_COL
                )
                if claim_btn:
                    logger.info("[日常:%s] 点击 %s", label, claim_btn[0])
                    helper.click(*claim_btn[1], delay=0.45)
                    continue
                break
            # 点击下方带红点感叹号的活跃度礼盒（20/40/60/80/100）
            for _ in range(6):
                if helper.stopping():
                    break
                cur = helper.grab()
                if helper.dismiss_claim_popup(cur):
                    continue
                badges = find_red_badges(cur, NORM_ACTIVE_CHEST_RED_DOT_BAR)
                if not badges:
                    break
                bx, by = badges[0]
                h, w = cur.shape[:2]
                chest_x = max(0, bx - int(round(0.015 * w)))
                chest_y = min(h - 1, by + int(round(0.016 * h)))
                logger.info(
                    "[日常:%s] 点击下方活跃度礼盒 @ (%d, %d)", label, chest_x, chest_y
                )
                helper.click(chest_x, chest_y, delay=0.6)
                helper.dismiss_claim_popup(helper.grab())

        helper.press_key("esc", delay=0.6)

    def _claim_battle_pass(self, helper: _DailyHelper) -> None:
        from maa_ap.ui_trigger import is_in_battle_pass_screen

        if not helper.dry_run and is_in_battle_pass_screen(helper.grab()):
            logger.info("[日常:游记] 当前已在游记界面，直接开始领取")
        else:
            logger.info("[日常:游记] 按 F2 打开游记/通行证界面")
            helper.press_key("f2", delay=0.9)
        if helper.dry_run:
            return

        for label, tab_box in (
            ("任务", NORM_BP_TASK_TAB),
            ("奖励", NORM_BP_REWARD_TAB),
        ):
            img = helper.grab()
            helper.click_norm(tab_box, img, delay=0.5)
            for _ in range(3):
                img = helper.grab()
                if helper.dismiss_claim_popup(img):
                    continue
                hit = ocr_find_text(
                    img, ("一键领取", "全部领取", "领取"), NORM_BP_CLAIM_AREA
                )
                if hit:
                    logger.info("[日常:大月卡-%s] 点击 %s", label, hit[0])
                    helper.click(*hit[1], delay=0.5)
                    helper.dismiss_claim_popup(helper.grab())
                    continue
                break

        helper.press_key("esc", delay=0.6)
