"""轻量页面拓扑图与 BFS 最短路径路由（参考 longer-sausage/ok-ap 的 Page 拓扑设计, AGPL-3.0）。

通过声明游戏内各页面节点（Page）及其跳转边（快捷键或点击动作），
任意任务可调用 `navigate_to(helper, "home_hub")` 自动识别当前页面并按最短路径跳转。
"""

from __future__ import annotations

import collections
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from maa_ap.vision.fast import match_template, wait_ui_stable

logger = logging.getLogger(__name__)

PageDetector = Callable[[np.ndarray], bool]
PageTransition = Callable[[Any], None]


@dataclass
class PageNode:
    name: str
    detector: PageDetector
    edges: dict[str, PageTransition] = field(default_factory=dict)


class PageGraph:
    """静态页面拓扑图，支持当前页识别与 BFS 最短路径规划。"""

    def __init__(self) -> None:
        self.nodes: dict[str, PageNode] = {}

    def add_page(self, name: str, detector: PageDetector) -> PageNode:
        node = PageNode(name=name, detector=detector)
        self.nodes[name] = node
        return node

    def link(
        self,
        src: str,
        dst: str,
        action: PageTransition,
        back_action: PageTransition | None = None,
    ) -> None:
        if src not in self.nodes or dst not in self.nodes:
            raise KeyError(f"页面未注册: {src} -> {dst}")
        self.nodes[src].edges[dst] = action
        if back_action is not None:
            self.nodes[dst].edges[src] = back_action

    def detect_current(self, img: np.ndarray) -> str | None:
        """按注册顺序检测当前画面所属页面，未命中任何已知页面时返回 None。"""
        for name, node in self.nodes.items():
            if node.detector(img):
                return name
        return None

    def shortest_path(self, src: str, dst: str) -> list[str] | None:
        """BFS 计算从 src 到 dst 的最短页面节点路径（包含起点与终点）。"""
        if src not in self.nodes or dst not in self.nodes:
            return None
        if src == dst:
            return [src]
        queue: collections.deque[list[str]] = collections.deque([[src]])
        visited: set[str] = {src}
        while queue:
            path = queue.popleft()
            cur = path[-1]
            for nxt in self.nodes[cur].edges:
                if nxt in visited:
                    continue
                new_path = [*path, nxt]
                if nxt == dst:
                    return new_path
                visited.add(nxt)
                queue.append(new_path)
        return None

    def navigate_to(
        self,
        helper: Any,
        target: str,
        max_steps: int = 6,
    ) -> bool:
        """从任意当前界面自动路由到目标页面；未知页面时先按 ESC 尝试归位。"""
        if target not in self.nodes:
            raise KeyError(f"未知目标页面: {target}")

        for step in range(max_steps):
            if helper.stopping():
                return False
            img = wait_ui_stable(helper.grab, timeout_sec=1.5, stopping_fn=helper.stopping)
            current = self.detect_current(img)
            if current == target:
                logger.info("[路由] 已到达目标页面: %s (step=%d)", target, step)
                return True

            if current is None:
                logger.info("[路由] 当前页面未识别，按 ESC 尝试返回上一级 (step=%d)", step + 1)
                helper.press_key("esc", delay=0.5)
                if helper.dry_run:
                    return True
                continue

            path = self.shortest_path(current, target)
            if not path or len(path) < 2:
                logger.warning("[路由] 无可用路径: %s -> %s", current, target)
                return False

            nxt = path[1]
            logger.info("[路由] %s -> %s（目标: %s）", current, nxt, target)
            action = self.nodes[current].edges[nxt]
            action(helper)
            if helper.dry_run:
                return True

        return self.detect_current(helper.grab()) == target


def build_default_page_graph() -> PageGraph:
    """构建《蓝色星原：旅谣》核心页面路由图（优先 1ms 模板匹配判定）。"""
    graph = PageGraph()

    graph.add_page(
        "home_hub",
        lambda img: (
            match_template(img, "home_hub_building_label", (0.04, 0.62, 0.22, 0.74), threshold=0.78) is not None
            or match_template(img, "home_hub_order_label", (0.74, 0.89, 0.86, 0.96), threshold=0.78) is not None
        ),
    )
    graph.add_page(
        "commission_board",
        lambda img: match_template(img, "commission_daily_label", (0.55, 0.55, 0.95, 0.82), threshold=0.78) is not None,
    )
    graph.add_page(
        "title",
        lambda img: match_template(img, "title_start_label", (0.35, 0.72, 0.65, 0.90), threshold=0.78) is not None,
    )
    # 主界面作为兜底节点（放在子页面之后注册）
    graph.add_page("main", lambda _img: True)

    graph.link("title", "main", lambda h: h.click(1280, 1180, delay=1.5))
    graph.link("main", "home_hub", lambda h: (h.click(1280, 720, delay=0.2), h.press_key("g", delay=0.9)), back_action=lambda h: h.press_key("esc", delay=0.6))
    graph.link("main", "commission_board", lambda h: h.press_key("f4", delay=1.6), back_action=lambda h: h.press_key("esc", delay=0.6))

    return graph
