# 贡献指南

欢迎为 **MaaAP** 提交日常任务 Pipeline、模板图或控制器适配 PR！

## 合规底线（必须遵守）

1. **禁止侵入式代码**：不接受任何 DLL 注入、内存读写、函数 Hook、反调试或反作弊绕过相关 PR。
2. **禁止破坏游戏公平性功能**：仅限常规减负与日常/家园自动化，不接受修改数值、透视、飞天、联机倍攻或解锁付费外观等功能。
3. **禁止提交解包资源**：模板图仅限用于视觉匹配的极小局部 UI 切片（如按钮/状态图标），严禁提交完整角色立绘、图标包或解包数据表。

## 开发与测试

```bash
# 安装可编辑模式与测试依赖
uv pip install --python .venv/bin/python -e ".[dev]"

# 运行全部测试
.venv/bin/pytest -v
```

## 如何新增一个日常任务

1. 在 `assets/resource/base/image/<task_name>/` 放入 2560×1440 基准分辨率下裁剪的最小局部模板。
2. 在 `assets/resource/base/pipeline/` 中新增或更新 JSON 节点，并在 `daily.json` 中挂载。
3. 若涉及复杂计算/倒计时休眠，在 `maa_ap/tasks/` 中继承 `CustomAction` 或 `CustomRecognition`，并在 `maa_ap/app.py` 的 `_register_custom_components()` 中注册。
4. 补充对应单元测试，确保 `pytest` 与 `--controller mock` 离线验证通过后再提交 PR。
