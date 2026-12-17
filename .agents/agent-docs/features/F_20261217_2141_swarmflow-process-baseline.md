---
id: F_20261217_2141_swarmflow-process-baseline
title: Process CLI 原生 SwarmFlow 单次执行入口
type: F
author: jaspergu
author_email: jaspergu62@gmail.com
modules: [process-cli]
files:
  - jiuwenswarm/channels/process_cli/main.py
  - jiuwenswarm/channels/process_cli/machine_entry.py
  - jiuwenswarm/channels/process_cli/machine.py
  - jiuwenswarm/channels/process_cli/swarmflow_runner.py
  - jiuwenswarm/common/utils.py
  - tests/unit_tests/process_cli/test_swarmflow_runner.py
  - docs/en/Process_CLI_Machine.md
  - docs/zh/Process_CLI_Model.md
designs: []
design_note: 本次为既有 Team Code 与单次请求的入口适配，沿用原生编排，无独立设计。
---

# Process CLI 原生 SwarmFlow 单次执行

## 需求与实现

以 develop 的 6e114075a 为基线。外部调用方沿用 [JSON 请求格式](../../../docs/en/Process_CLI_Machine.md)，
在命令末尾追加 `--swarmflow` 和可选的 `--timeout SECONDS`。协议 0.1 的根模式和普通单 Agent 行为保持不变。

新会话绑定代码项目，启用原生 SwarmFlow，由 Jiuwen Leader 自行设计和执行工作流。
仅补充工具选择、无人交互和交付路径。Worker 的相对路径可能落在成员私有目录，
因此入口明确项目绝对路径，要求把最终改动应用到该目录。角色、模型、推理参数和工具策略沿用上游。

## 回合与交付边界

- 同一回合可多次产生 `chat.final`。按 `workflow.updated` 的 ID 保存最新状态，在 Team 回合终态核对执行记录。
  保留失败后重新编排的记录。空工作流、只打开开关、等待人工和提前断流均不能单独构成完成证据。
- 复用单次入口的截止时间、取消、资源清理和唯一结果记录。用量读取本次会话的主、子成员累计值。
  单 Agent 的 `max_turns` 不表示全队共享调用上限。工作流完成只描述执行结果，补丁质量由独立评分器判断。
- 已部署的启动脚本在运行 CLI 前从 `common.utils` 导入配置路径。只保留两个兼容别名，仍由 `common.paths` 解析。
  在导入 Team 前将运行日志初始化到数据目录，避免把日志作为未跟踪文件一并采集。

## 验证范围

在 Python 3.13、仓库锁定依赖环境运行 `python -B -m pytest --no-cov -q tests/unit_tests/process_cli`。
另用本地 HTTP 模型替身、真实 Team 和原版启动脚本对临时 Git 项目进行端到端验证，
覆盖正常写入、没有启动工作流、工作流失败、需要人工和超时。线上模型能否选对工具、修改目标项目并通过评分，
须结合真实运行记录及评测结果另行判断。

本次回归 1,065 项通过、2 项跳过。模拟模型的五个场景均符合预期，Beacon 88e9db6 对正常场景
只采集到目标文件的 139 字节补丁，未混入运行日志。测试没有衡量真实模型的解题能力。
