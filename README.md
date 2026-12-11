# MaaAP

基于 [**MaaFramework**](https://github.com/MaaXYZ/MaaFramework) 的《蓝色星原：旅谣》（Azur Promilia）跨平台**纯视觉自动化助手**。

> [!IMPORTANT]
> **合规与安全声明**
> - 本项目**完全免费且以 AGPL-3.0-only 开源**，严禁任何形式的倒卖、闭源打包或商业代练。
> - 本项目为**纯外部计算机视觉 + 模拟输入**工具：**不注入游戏进程、不读写游戏内存、不修改客户端文件、不 Hook 任何游戏或图形函数、不绕过任何反作弊机制**。
> - 本项目不内置任何解包游戏数据表或游戏版权原图，仅使用极少量自采 UI 局部特征模板。
> - 使用任何第三方自动化工具仍可能违反游戏用户协议，请自行评估并承担风险。

## ✨ 特性

- **MaaFramework 驱动**：声明式 JSON Pipeline 状态机 + 自定义 Python Action/Recognition 混编，方便社区协作扩展日常任务。
- **Linux 原生支持**：内置 `HyprlandUInputController`（`hyprctl` + `grim` 截屏 + `/dev/uinput` 虚拟键鼠），同时架构上预留 Windows / ADB 控制器扩展能力，所有 Pipeline 资产跨平台复用。
- **无轮询定时磨坊（已可用）**：`MillAuto` 通过 RapidOCR 读取预计制作时间与队列倒计时，等待期间 **0 截屏、0 OCR、0 鼠标操作**，到点批量收菜补单，材料不足自动切换 1~5 星品质并顺延配方。
- **日常一条龙骨架（持续完善中）**：已搭建 `DailyRoutine`（邮件、商城、家园、日常委托、活跃领奖）与 `ReturnHomeMenu` Pipeline 骨架，欢迎 PR 补充模板与节点。

## 🚀 快速开始（Linux / Hyprland）

### 1. 环境准备

- Python 3.11+（推荐配合 `uv`）
- Hyprland 桌面环境、`grim`、以及当前用户对 `/dev/uinput` 的读写权限

```bash
git clone <your-repo-url> MaaAP
cd MaaAP
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

### 2. 运行任务

```bash
# 查看帮助
.venv/bin/maa-ap --help

# 试运行磨坊任务（只识别不点击）
.venv/bin/maa-ap --task MillAuto --dry-run

# 正式运行磨坊自动生产
.venv/bin/maa-ap --task MillAuto --start-recipe 新月薯泥 --qualities 1,2,3,4,5

# 离线烟雾测试（无需启动游戏）
.venv/bin/maa-ap --controller mock --task DailyRoutine
```

## 🗂️ 项目结构

```text
MaaAP/
├── assets/resource/base/
│   ├── image/                  # 局部 UI 识别模板（严禁提交完整版权美术资源）
│   └── pipeline/               # MaaFramework 声明式任务流（mill.json / daily.json / startup.json）
├── maa_ap/
│   ├── app.py                  # MaaFramework Resource / Controller / Tasker 组装
│   ├── cli.py                  # CLI 入口
│   ├── controllers/            # 控制器后端（Hyprland + uinput / Mock）
│   ├── vision/                 # OCR 与文本解析工具
│   └── tasks/                  # 自定义 Action / Recognition（磨坊、通用日志等）
└── tests/                      # 单元测试与 MaaFramework 离线烟雾测试
```

## 🗺️ 路线图

- [x] Linux Hyprland + `uinput` 自定义控制器（支持自动发现 `HYPRLAND_INSTANCE_SIGNATURE` 与 `WAYLAND_DISPLAY`）
- [x] `MillAuto` 磨坊无轮询定时收菜与自动补单
- [x] `DailyRoutine` 核心日常收菜（回主界面 → 邮件一键领取/删已读 → 商城免费礼盒 → 日常/周常活跃 → 大月卡任务与奖励）
- [ ] 家园扩展模块（餐桌、孵化桩、牧场、农田自动浇水补种）
- [ ] 每日委托与体力本自动战斗
- [ ] Windows (`Win32Controller`) 与安卓 (`AdbController`) 入口适配

## 🙏 鸣谢与参考说明

- [**MaaFramework**](https://github.com/MaaXYZ/MaaFramework)（LGPL-3.0）：核心跨平台视觉自动化框架与 Pipeline 引擎。
- [**ok-ap**](https://github.com/longer-sausage/ok-ap)（AGPL-3.0）：`maa_ap/tasks/daily.py` 中的日常收菜流程顺序（邮件 → 商城免费礼盒 → 日常/周常活跃 → 大月卡）、快捷键映射（`ESC`/`F2`/`F4`/`F5`/`F6`）与界面归一化坐标区域参考自该开源项目，详见 [`NOTICE`](NOTICE)。
- [**RapidOCR**](https://github.com/RapidAI/RapidOCR)（Apache-2.0）与 [**OpenCV**](https://github.com/opencv/opencv)（Apache-2.0）：本地 OCR 与图像处理支持。

## 📄 开源协议

本项目基于 [GNU Affero General Public License v3.0 (AGPL-3.0-only)](LICENSE) 开源，完整第三方许可声明见 [`NOTICE`](NOTICE)。
