"""MaaAP 命令行入口。"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from pathlib import Path
from typing import Any

from maa_ap import __version__
from maa_ap.app import MaaAPApp
from maa_ap.controllers import HyprlandUInputController, MockController


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _build_controller(args: argparse.Namespace):
    if args.controller == "hyprland":
        return HyprlandUInputController(
            window_keyword=args.window_keyword,
            dry_run=args.dry_run,
            restore_cursor=args.restore_cursor,
        )
    if args.controller == "mock":
        return MockController()
    raise ValueError(f"暂不支持的控制器类型: {args.controller}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maa-ap",
        description="MaaAP — 基于 MaaFramework 的《蓝色星原：旅谣》跨平台纯视觉自动化助手",
    )
    parser.add_argument("--version", action="version", version=f"MaaAP {__version__}")
    parser.add_argument(
        "--task",
        default="MillAuto",
        help="要执行的 Pipeline 入口节点名（默认 MillAuto，可选 DailyRoutine / ReturnHomeMenu）",
    )
    parser.add_argument(
        "--controller",
        choices=("hyprland", "mock"),
        default="hyprland",
        help="控制器后端（默认 hyprland；mock 仅用于离线测试）",
    )
    parser.add_argument("--window-keyword", default="azurpromilia", help="Hyprland 游戏窗口匹配关键字")
    parser.add_argument("--resource-dir", type=Path, default=None, help="自定义 MaaFramework 资源目录")
    parser.add_argument("--dry-run", action="store_true", help="仅识别并打印计划，不发送真实键鼠输入")
    parser.add_argument("--restore-cursor", action="store_true", help="每次点击后将光标移回原位")
    parser.add_argument("--debug", action="store_true", help="开启 MaaFramework 调试日志与识别绘图保存")

    # 磨坊任务便捷覆写参数
    mill = parser.add_argument_group("磨坊任务参数（--task MillAuto 时生效）")
    mill.add_argument("--collect-threshold", type=int, default=3, help="完成多少格后触发收菜+补单（默认 3）")
    mill.add_argument("--buffer", type=float, default=2.0, help="休眠额外缓冲秒数（默认 2.0）")
    mill.add_argument("--qualities", type=str, default="1,2,3,4,5", help="允许使用的品质星级顺序")
    mill.add_argument("--start-recipe", type=str, default="新月薯泥", help="起始配方名称")
    mill.add_argument("--stop-when-empty", action="store_true", help="全部材料耗尽后直接退出")
    mill.add_argument("--no-keep-awake", action="store_true", help="关闭防熄屏保护")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.debug)

    controller = _build_controller(args)
    app = MaaAPApp(
        controller=controller,
        resource_dir=args.resource_dir,
        debug=args.debug,
    )

    def _handle_signal(_sig, _frame):
        logging.getLogger(__name__).info("收到中断信号，正在安全停止...")
        app.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    override: dict[str, Any] = {}
    if args.task == "MillAuto":
        override["MillAuto"] = {
            "custom_action_param": {
                "collect_threshold": args.collect_threshold,
                "buffer_sec": args.buffer,
                "qualities": [int(q.strip()) for q in args.qualities.split(",") if q.strip()],
                "start_recipe": args.start_recipe,
                "stop_when_empty": args.stop_when_empty,
                "keep_awake": not args.no_keep_awake,
                "dry_run": args.dry_run,
            }
        }
    elif args.task in ("DailyRoutine", "DailyClaim", "ReturnHomeMenu"):
        override["ReturnHomeMenu"] = {"custom_action_param": {"max_steps": 4, "dry_run": args.dry_run}}
        override["DailyClaim"] = {"custom_action_param": {"dry_run": args.dry_run}}

    try:
        ok = app.run_task(args.task, pipeline_override=override)
        return 0 if ok else 1
    finally:
        app.close()


if __name__ == "__main__":
    sys.exit(main())
