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

可在技能选择器后指定本次编码强度和总时限。例如，外层限时三小时且需要留四分钟给平台收尾时，可使用
`JIUWENSWARM_EXTRA_ARGS=--lh --coding-reasoning-level max --timeout 10560`。
推理强度仅覆盖本次编码 Worker，模型和网关需支持所选档位。使用该参数时请将
`long_horizon.coding_max_tokens` 留空。`--timeout` 以秒为单位，必须为有限正数。
如果请求中还有 `timeout_seconds`，两者取较小值。两项都省略时沿用已有配置。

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
导出的工作流报告名为 `lh-result.json`，避免与 Harbor 试次结果重名。内部 `records/result.json` 保持不变。

### 验证环境与编码预算

运行环境需要 Git。源项目可以没有 Git 历史。每次运行从初始快照创建独立的单根 S0 仓库，
在候选提交的 detached worktree 中执行检查。检查可使用冻结提交 ID 和候选历史，
无法据此推断原仓库的分支或 reflog。缺少候选提交身份的旧版中断运行不能续跑。

以下选项写在 `config.yaml` 的 `long_horizon` 下。CLI 请求格式不变。

| 配置项 | 默认值 | 作用 |
| --- | --- | --- |
| `retry_unchanged_draft` | `false` | P0 正常结束且项目无变化时，允许在原截止时间内再复查一次。 |
| `coding_round_timeout_seconds` | `null` | 编码 Worker 的每个外层 round 默认服从本次调用的剩余时间。可用正数设置更短上限。 |
| `recover_failed_p1` | `false` | 实验选项。P1 失败后，在 Worker 已停止、候选已保存且工作区可信时允许继续诊断和返工。 |
| `coding_max_tokens` | `null` | 可单独设置编码模型的输出上限，例如 `98304`。 |
| `coding_reasoning_level` | `null` | 可单独设置编码模型的推理强度，例如 `low`。两个模型选项互斥。 |
| `process_evidence_enabled` | `false` | 将可识别的过程要求交给宿主取证。代码要求仍需公开检查，缺少强制过程证据会阻止验收。 |
| `partial_review_feedback` | `true` | 严格公开复审不完整时，允许原生 Worker 根据已复审的检查补写已完成的 P0。只交付草稿，不能由此进入 P1 或通过验收。 |
| `protect_acceptance_reserve` | `false` | 从常规工作窗口中预留完整验收时间。 |

P0 和 P1 共用工作流的软截止。单次角色调用最长 6 小时，阶段剩余时间更短时按剩余时间执行。
默认只向 P1 提供已复审的检查命令。编码 Worker 一旦开始执行，失败后由 LH 保存现场，
引擎不会直接重试。若失败请求明确返回 `length` 或 `max_tokens`、Worker 已停止且现场可信，
下一次获准执行的编码 Worker 会收到分步执行提示，先核实现场，每次完成一项小改动并验证。
原预算内还剩至少 60 秒且 P0 未改动时，可补跑一次。P1 截断后可进入验证和返工，
缺失有效交接的候选不能通过验收。`records/coding-calls/` 中的 `recovery_from` 指向触发恢复的调用。

其他 P1 失败默认恢复已封存的 P0 并以 `partial` 结束。若无法确认 Worker 已停止或项目与候选不符，
宿主保留现场，查看 `stop_reason` 和 `project_state` 后再使用项目。主动暂停后续跑沿用阶段恢复规则。

公开复审与规划共享初始截止。只有符合延期条件且新增了已复审的标准，才会继续给本批任务时间。
同一次运行暂停后，宿主校验每项检查的输入和收据，只重新生成缺失或校验不通过的部分。
独立验收始终重新执行全部活跃检查。

`records/coding-calls/` 按调用记录构建尝试、实际单轮上限和模型用量。启用过程取证时，
查看终态 `output_json.cli_timing` 和 `process_evidence`。只有宿主提供覆盖整个任务的可信隔离记录才能确认离线工作。

若进入补写分支，`output_json.partial_review_feedback` 给出轮数、选中的草稿、停止原因和恢复冲突。
复测与选稿证据在 `records/partial-review-feedback.json`。即使子集全部通过，公开复审仍为不完整。
如有恢复冲突，先核对当前项目与所选草稿的差异。
