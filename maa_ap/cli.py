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
from maa_ap.controllers import create_controller
from maa_ap.gui import run_gui_server
from maa_ap.queue import QueueRunner
from maa_ap.tasks.home import DEFAULT_SEED_PRIORITY
from maa_ap.tasks.seed_shop import DEFAULT_BUY_SEEDS


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maa-ap",
        description="MaaAP — 基于 MaaFramework 的《蓝色星原：旅谣》跨平台纯视觉自动化助手",
    )
    parser.add_argument("--version", action="version", version=f"MaaAP {__version__}")
    parser.add_argument(
        "--task",
        default="MillAuto",
        help="要执行的 Pipeline 入口节点名（默认 MillAuto，可选 DailyRoutine / HomeDaily / SeedShop / CookAuto / CommissionDaily / ClearAllCommissions / ReturnHomeMenu）",
    )
    parser.add_argument(
        "--controller",
        choices=("auto", "hyprland", "win32", "adb", "mock"),
        default="auto",
        help="控制器后端（默认 auto：Linux 用 hyprland，Windows 用 win32；可选 adb / mock）",
    )
    parser.add_argument("--window-keyword", default="azurpromilia", help="游戏窗口标题/类名匹配关键字")
    parser.add_argument("--adb-address", default=None, help="ADB 设备地址（仅 --controller adb 时生效）")
    parser.add_argument("--resource-dir", type=Path, default=None, help="自定义 MaaFramework 资源目录")
    parser.add_argument("--dry-run", action="store_true", help="仅识别并打印计划，不发送真实键鼠输入")
    parser.add_argument("--restore-cursor", action="store_true", help="每次点击后将光标移回原位（Hyprland）")
    parser.add_argument("--debug", action="store_true", help="开启 MaaFramework 调试日志与识别绘图保存")

    gui = parser.add_argument_group("图形界面与任务队列管理")
    gui.add_argument("--gui", action="store_true", help="启动本机 Web 图形界面（拖拽调整任务顺序、配置参数与实时日志）")
    gui.add_argument("--port", type=int, default=8765, help="GUI 本机监听端口（默认 8765，仅绑定 127.0.0.1）")
    gui.add_argument("--no-browser", action="store_true", help="启动 GUI 时不自动打开浏览器")
    gui.add_argument("--run-queue", action="store_true", help="按配置文件中的任务顺序无头执行所有已启用任务")
    gui.add_argument("--config", type=Path, default=None, help="自定义任务队列配置文件路径（默认 ./user_config.json）")

    mill = parser.add_argument_group("磨坊任务参数（--task MillAuto 时生效）")
    mill.add_argument("--collect-threshold", type=int, default=3, help="完成多少格后触发收菜+补单（默认 3）")
    mill.add_argument("--buffer", type=float, default=2.0, help="休眠额外缓冲秒数（默认 2.0）")
    mill.add_argument("--qualities", type=str, default="1,2,3,4,5", help="允许使用的品质星级顺序")
    mill.add_argument("--start-recipe", type=str, default="新月薯泥", help="起始配方名称")
    mill.add_argument("--stop-when-empty", action="store_true", help="全部材料耗尽后直接退出")
    mill.add_argument("--no-keep-awake", action="store_true", help="关闭防熄屏保护")

    home = parser.add_argument_group("家园任务参数（--task HomeDaily / DailyRoutine / SeedShop 时生效）")
    home.add_argument("--no-feed-restaurant", action="store_true", help="家园日常中跳过餐桌自动一键添加")
    home.add_argument("--no-refill-seeds", action="store_true", help="家园日常中跳过种子仓库自动添种")
    home.add_argument(
        "--seed-priority",
        type=str,
        default=",".join(DEFAULT_SEED_PRIORITY),
        help="种子仓库按优先级投放顺序（逗号分隔，默认按金料理优先级：红茄→派派→新月薯→金麦→狼椒→玉米→包菜）",
    )
    home.add_argument(
        "--max-seed-slots",
        type=int,
        default=8,
        help="种子仓库最多占用的安全格数上限（默认 8，避免 12 格塞满触发离线不种田 Bug）",
    )
    home.add_argument(
        "--seeds",
        type=str,
        default=",".join(DEFAULT_BUY_SEEDS),
        help="进家园购买的每日限购种子清单（逗号分隔，默认除月麻外全部 11 种买光，仅 --task SeedShop 时生效）",
    )

    comm = parser.add_argument_group("委托任务参数（--task CommissionDaily 时生效）")
    comm.add_argument(
        "--commission-category",
        choices=("daily_material", "daily_boss", "daily_equipment"),
        default="daily_material",
        help="委托类别（默认 daily_material）",
    )
    comm.add_argument("--stage-name", default="银光闪闪", help="目标委托关卡名称（默认 银光闪闪）")
    comm.add_argument("--max-runs", type=int, default=1, help="最多挑战次数（默认 1）")
    comm.add_argument(
        "--auto-battle",
        choices=("auto", "f1", "rotation"),
        default="auto",
        help="战斗模式：auto(已通关用F1自动战斗，未通关降级三槽轮换) / f1 / rotation",
    )
    comm.add_argument("--no-claim-chest", action="store_true", help="非 F1 模式通关后不领宝箱直接退出（不消耗体力）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.debug)

    if args.gui:
        runner = QueueRunner(config_path=args.config, resource_dir=args.resource_dir)
        run_gui_server(runner=runner, port=args.port, open_browser=not args.no_browser)
        return 0

    if args.run_queue:
        runner = QueueRunner(config_path=args.config, resource_dir=args.resource_dir)
        cfg = runner.get_config()
        if args.controller != "auto":
            cfg.controller = args.controller
        if args.dry_run:
            cfg.dry_run = True
        if args.debug:
            cfg.debug = True
        runner.update_config(cfg.to_dict())

        def _stop_queue(_sig, _frame):
            logging.getLogger(__name__).info("收到中断信号，正在安全停止队列...")
            runner.stop()

        signal.signal(signal.SIGINT, _stop_queue)
        signal.signal(signal.SIGTERM, _stop_queue)
        runner.start(blocking=True)
        statuses = runner.get_status()["task_statuses"]
        return 0 if all(st in ("done", "disabled", "skipped_today") for st in statuses.values()) else 1

    controller = create_controller(
        kind=args.controller,
        window_keyword=args.window_keyword,
        adb_address=args.adb_address,
        dry_run=args.dry_run,
        restore_cursor=args.restore_cursor,
    )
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
    elif args.task in ("DailyRoutine", "DailyClaim", "ReturnHomeMenu", "HomeDaily"):
        override["ReturnHomeMenu"] = {"custom_action_param": {"max_steps": 4, "dry_run": args.dry_run}}
        override["DailyClaim"] = {"custom_action_param": {"dry_run": args.dry_run}}
        override["HomeDaily"] = {
            "custom_action_param": {
                "feed_restaurant": not args.no_feed_restaurant,
                "refill_seeds": not args.no_refill_seeds,
                "seed_priority": [s.strip() for s in args.seed_priority.split(",") if s.strip()],
                "max_seed_slots": args.max_seed_slots,
                "dry_run": args.dry_run,
            }
        }
    elif args.task == "SeedShop":
        override["SeedShop"] = {
            "custom_action_param": {
                "seeds": [s.strip() for s in args.seeds.split(",") if s.strip()],
                "dry_run": args.dry_run,
            }
        }
    elif args.task == "CookAuto":
        override["CookAuto"] = {
            "custom_action_param": {
                "dry_run": args.dry_run,
            }
        }
    elif args.task == "CommissionDaily":
        override["CommissionDaily"] = {
            "custom_action_param": {
                "category": args.commission_category,
                "stage_name": args.stage_name,
                "max_runs": args.max_runs,
                "auto_battle": args.auto_battle,
                "claim_chest": not args.no_claim_chest,
                "dry_run": args.dry_run,
            }
        }
    elif args.task == "ClearAllCommissions":
        override["ClearAllCommissions"] = {
            "custom_action_param": {
                "max_clears": args.max_runs if args.max_runs > 1 else 50,
                "dry_run": args.dry_run,
            }
        }

    try:
        ok = app.run_task(args.task, pipeline_override=override)
        return 0 if ok else 1
    finally:
        app.close()


if __name__ == "__main__":
    sys.exit(main())
