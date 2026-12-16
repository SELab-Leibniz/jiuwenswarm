# 进程式 CLI 运行 Long Horizon Coding

[English](../en/Process_CLI_Machine.md#long-horizon-coding)

以下命令任选一条。CLI 会新建 Team Code 会话，启动一次内置的 `long-horizon-coding`
工作流，按无人值守策略处理未决问题，并等待后台任务结束。工作流可以修改项目文件。

```sh
jiuwenswarm-process --run-json request.json --lh
jiuwenswarm-process --run-json request.json --swarm-skill long-horizon-coding
```

在 Beacon 上，保留 `JIUWENSWARM_AGENT_MODE=agent.code.normal`，只需填写
`JIUWENSWARM_EXTRA_ARGS=--lh`。留空时保持原有单 Agent 行为。
两个选项仅支持 `--run-json FILE|-`，不能混用。未知技能、任意脚本路径和工作流启动失败都会报错退出。

## 请求文件

在项目根目录执行时，`request.json` 可以写成下面这样。

```json
{
  "schema_version": "0.1",
  "type": "run",
  "input": "修复空列表输入时的错误，并补充回归测试。",
  "mode": "agent.code.normal",
  "workspace": {"cwd": ".", "project_dir": ".", "trusted_dirs": ["."]}
}
```

只支持新建的 `agent.code.normal` 请求。可指定 `model`。请省略 `session_id`、`agent`、
`skills`、`mcp`、`permissions`、`output_schema`、`max_budget_usd` 和 `host_tools`。
为兼容平台请求，CLI 接受 `max_turns`，该字段不限制整个团队的模型调用总数。

工作流默认预算为 600 分钟（10 小时）。若请求中已有 `timeout_seconds`，工作流还受本次请求的
剩余时间限制。Harbor 会独立执行题目超时限制，可能在最终结果写出前终止进程。

## 如何判断结果

即使 Leader 已经回复，也要继续读取 JSONL，直到收到终态 `result`。工作流返回报告后，`output_json` 的
`swarm_skill`、`task_id` 和 `run_id` 标识本次运行。查看 `lh_status`、`stop_reason`、
`stages`、`project_state` 和 `public_checks` 了解交付状态和检查结果。

`accepted` 和 `partial` 均可在清理成功后以退出码 0 结束。只有 `accepted` 表示已保存的候选
通过 LH 内部验收。评测得分以官方验证器对实际提交的判定为准。失败时退出码非零，
其中请求超时为 124，取消为 130。

原始记录保存在工作流的 `artifacts_dir` 中。设置了 `BEACON_BENCHMARK` 且
`/logs/agent` 目录存在时，CLI 还会将选定的记录导出到 `/logs/agent/long-horizon/<run_id>/`。
