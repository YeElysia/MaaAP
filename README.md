<div align="center">

# MaaAP

**基于 MaaFramework 的《蓝色星原：旅谣》跨平台纯视觉自动化助手**

<p align="center">
  <a href="#-功能列表">功能列表</a> ·
  <a href="#-快速上手">快速上手</a> ·
  <a href="#-架构与目录">架构与目录</a> ·
  <a href="#-路线图">路线图</a> ·
  <a href="CONTRIBUTING.md">贡献指南</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Platform-Linux%20Hyprland%20%7C%20Cross--Platform-0078D6?logo=linux" alt="Platform" />
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/Engine-MaaFramework%206.0-success" alt="MaaFramework" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-AGPL--3.0--only-blue" alt="License" /></a>
</p>

</div>

---

## ⚠️ 免责声明与合规底线

> [!IMPORTANT]
> **纯外部视觉方案，零侵入保证**
> - 本项目完全免费且以 [**AGPL-3.0-only**](LICENSE) 开源，严禁任何形式的倒卖、闭源打包或商业代练。
> - 本项目通过「截屏 → 图像识别 / OCR → 模拟键鼠输入」与游戏交互，**不注入游戏进程、不读写游戏内存、不修改游戏文件、不 Hook 任何图形或游戏函数、不绕过任何反作弊机制**。
> - 本项目不内置解包游戏数据表或版权原图，仅包含少量用于识别的自采局部 UI 切片。

> [!WARNING]
> 使用任何第三方自动化工具均可能违反游戏用户协议，请充分了解并自愿承担使用风险。本项目仅供个人学习与技术交流使用。

---

## ✨ 核心特性

- **MaaFramework 引擎驱动**：采用声明式 JSON Pipeline 状态机与 Python `CustomAction` 混编，界面微调无需重写大量流程代码，天然支持跨平台控制器复用。
- **Linux Hyprland 原生支持**：内置 `HyprlandUInputController`（自动发现 `HYPRLAND_INSTANCE_SIGNATURE` 与 `WAYLAND_DISPLAY`，使用 `grim` 截屏 + `/dev/uinput` 虚拟键鼠，自带截屏超时保护与防熄屏保活）。
- **无轮询定时磨坊**：通过 `RapidOCR` 读取预计制作时间与队列倒计时，等待期间 **0 截屏、0 OCR、0 鼠标操作**，到点批量收菜补单；原料不足自动扫描并切换 1～5 星品质，全部磨完自动顺延下一配方。
- **轻量非 OCR 视觉层与动态稳帧**：高频页面检测与按钮状态优先走 ~1ms 模板匹配 / HSV 金色按钮 / 红点连通域与 `wait_ui_stable` 帧稳检测；仅在需要读文本时按需触发 OCR；同时开启 `Tasker.set_save_on_error(True)` 失败自动保存现场截图。
- **每日完成状态持久化与 BFS 页面路由**：内置 `daily_state.json`（按游戏凌晨 04:00 刷新），队列中断重跑自动跳过今日已完成日常；提供轻量 `PageGraph` BFS 页面路由（`maa_ap/navigator.py`）。

---

## 📋 功能列表

| 任务入口 (`--task`) | 状态 | 说明 |
| --- | :---: | --- |
| **`MillAuto`** | ✅ 实机跑通 | 磨坊无轮询定时收菜与自动补单，支持从「家园中枢 → 建筑管理」远程打开，自动切换 1～5 星品质与配方 |
| **`DailyRoutine`** | ✅ 实机跑通 | 日常收菜一条龙：回主界面 → 邮件一键领取/删已读 → 商城免费礼盒 → 日常/周常活跃 → 大月卡 → 家园中枢全套 |
| **`ReturnHomeMenu`** | ✅ 实机跑通 | 自动点击标题页「开始旅程」、关闭领奖弹窗并按 `ESC` 回到主界面 |
| **`HomeDaily`** | ✅ 实机跑通 | 全流程在「家园中枢」内完成：建筑/牧场一键收取、订单看板自动提交、耕作小屋收取与**按优先级限 8 格放种**（避开红萝/西瓜/南瓜/月麻/云棉与 12 格卡死 Bug）、孵化柱领取+自动放蛋、**奇波餐桌仅投喂小麦波波饼**（禁用一键添加） |
| **`SeedShop`** | ✅ 实机跑通 | 唯一需要进家园的任务：按 `H` 复位家园出生点 → `W+D` 步行至栗栗花小铺 → 3×4 固定网格批量买光除月麻外的全部 11 种每日限购种子（自动跳过已售罄）→ 买完自动按 `H` 离开家园回大世界 |
| **`CommissionDaily`** | ✅ 实机跑通 | `F4` 每日委托与体力本：检查体力 → 自动选关单人挑战 → 已通关用 `F1` 自动战斗、未通关自动降级三槽轮换 → 寻箱开箱结算 |
| **`ClearAllCommissions`** | ✅ 实机跑通 | 程序化遍历全部日常委托（基础材料/首领挑战/武备获取）的 I~VI 难度，通过右侧三星金条占比识别未满星副本，速切连携零体力自动全通关 |

---

## 🚀 快速上手

### 1. 环境要求（Linux / Hyprland）

- Python 3.11+（推荐 [`uv`](https://docs.astral.sh/uv/)）
- Hyprland 桌面环境与 `grim`
- 当前用户具备 `/dev/uinput` 读写权限

### 2. 安装

```bash
git clone https://github.com/YeElysia/MaaAP.git
cd MaaAP
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

### 3. 运行示例

```bash
# 启动本机图形管理界面（拖拽调整任务顺序、勾选开关、编辑参数与实时日志）
.venv/bin/maa-ap --gui

# 按 GUI 中保存的任务顺序（user_config.json）无头一键执行队列
.venv/bin/maa-ap --run-queue

# 查看全部命令行参数
.venv/bin/maa-ap --help

# 执行日常收菜一条龙（含邮件/商城/活跃/大月卡 + 家园中枢）
.venv/bin/maa-ap --task DailyRoutine --dry-run
.venv/bin/maa-ap --task DailyRoutine

# 单独执行家园中枢收菜（默认开启餐桌喂饭与补种，可加 --no-feed-restaurant 关闭）
.venv/bin/maa-ap --task HomeDaily

# 进家园购买每日限购种子（默认新月薯/红茄/派派种子，可自定义 --seeds）
.venv/bin/maa-ap --task SeedShop --seeds 新月薯种子,红茄种子,派派种子 --dry-run

# 执行每日委托体力本（默认刷「银光闪闪」1 次，已通关自动用 F1）
.venv/bin/maa-ap --task CommissionDaily --stage-name 银光闪闪 --max-runs 1

# 程序化遍历全部未满星日常委托并零体力开荒全通关
.venv/bin/maa-ap --task ClearAllCommissions

# 执行磨坊自动收菜与生产
.venv/bin/maa-ap --task MillAuto --start-recipe 新月薯泥 --qualities 1,2,3,4,5

# 指定跨平台控制器（默认 auto：Linux 用 hyprland，Windows 用 win32；也支持 adb / mock）
.venv/bin/maa-ap --controller auto --task DailyRoutine --dry-run
```

> [!TIP]
> 若系统环境注入了 ROS 等外部 `PYTHONPATH` 导致 `pytest` 自动加载无关插件，运行测试时请清空 `PYTHONPATH`：
> ```bash
> PYTHONPATH="" .venv/bin/pytest -v
> ```

---

## 🗂️ 架构与目录

```text
MaaAP/
├── assets/resource/base/
│   ├── image/                  # 局部 UI 识别模板（严禁提交完整版权美术资源）
│   └── pipeline/               # MaaFramework 声明式任务流（mill.json / daily.json / startup.json）
├── maa_ap/
│   ├── app.py                  # MaaFramework Resource / Controller / Tasker 组装
│   ├── cli.py                  # 命令行入口（maa-ap）
│   ├── controllers/            # 控制器后端（Hyprland + uinput / Mock）
│   ├── vision/                 # RapidOCR 懒加载与中文时长/进度解析
│   └── tasks/                  # 自定义 Action（磨坊、日常收菜、全局回主界面）
├── tests/                      # 单元测试与 MaaFramework 离线端到端测试
├── NOTICE                      # 第三方开源组件与参考项目许可声明
└── CONTRIBUTING.md             # 贡献规范与合规底线
```

---

## 🗺️ 路线图

- [x] Linux Hyprland + `/dev/uinput` 自定义控制器（支持自动发现图形环境变量与截屏超时保护）
- [x] `MillAuto` 磨坊无轮询定时收菜与自动补单
- [x] `DailyRoutine` 日常收菜一条龙与 `ReturnHomeMenu` 全局路由（已实机验证）
- [x] `HomeDaily` 家园中枢日常收菜（建筑/牧场一键收取、孵化柱领取、餐桌饱食度检测喂饭）
- [x] `CommissionDaily` 每日委托与体力本自动化
- [x] 跨平台控制器入口适配（`auto` / `hyprland` / `win32` / `adb` / `mock`）
- [x] 本机 Web 图形管理界面（`--gui`）与可视化任务顺序编排、配置持久化（`user_config.json`）、每日完成跳过（`daily_state.json`，04:00 刷新）与无头队列执行（`--run-queue`）
- [x] 家园进图买种子模块（`SeedShop`）与轻量 `PageGraph` BFS 页面路由（已实机跑通）

---

## 🙏 鸣谢与参考

- [**MaaFramework**](https://github.com/MaaXYZ/MaaFramework)（LGPL-3.0）— 核心跨平台视觉自动化框架与 Pipeline 引擎。
- [**ok-ap**](https://github.com/longer-sausage/ok-ap)（AGPL-3.0）— `maa_ap/tasks/daily.py`、`maa_ap/tasks/seed_shop.py` 与 `maa_ap/navigator.py` 中的日常收菜流程顺序、进家园买种子流程、快捷键映射（`ESC`/`F2`/`F4`/`F5`/`F6`/`H`）、界面归一化坐标区域与页面拓扑路由思路参考自该开源项目，详见 [`NOTICE`](NOTICE)。
- [**RapidOCR**](https://github.com/RapidAI/RapidOCR)（Apache-2.0）与 [**OpenCV**](https://github.com/opencv/opencv)（Apache-2.0）— 本地 ONNX OCR 与图像处理支持。

---

## 📄 开源协议

本项目基于 [**GNU Affero General Public License v3.0（AGPL-3.0-only）**](LICENSE) 分发，第三方许可声明见 [`NOTICE`](NOTICE)。
