---
id: F_20261216_0213_long-horizon-swarm-skill
title: Long Horizon Coding 内置 SwarmFlow 技能接入
type: F
author: jaspergu
author_email: jaspergu62@gmail.com
modules: [team-agent, builtin-skills, process-cli]
files:
  - jiuwenswarm/channels/process_cli
  - jiuwenswarm/common/utils.py
  - jiuwenswarm/agents/swarm/assembly.py
  - jiuwenswarm/agents/swarm/providers/headless_skill.py
  - tests/unit_tests/process_cli
  - tests/agents/swarm/test_headless_skill_launch.py
  - docs/en/Process_CLI_Machine.md
  - docs/zh/Process_CLI_Machine.md
  - jiuwenswarm/long_horizon
  - jiuwenswarm/agents/swarm/providers/long_horizon_rails.py
  - jiuwenswarm/agents/swarm/registry.py
  - jiuwenswarm/agents/swarm/config_specs.py
  - jiuwenswarm/agents/harness/team/team_manager.py
  - jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin/references/capabilities/long-horizon-coding
  - jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin/SKILL.md
  - jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin/references/catalog.md
  - jiuwenswarm/resources/agent/workspace/skills/workswarm-builtin/legacy_versions.json
  - jiuwenswarm/resources/config.yaml
  - pyproject.toml
  - uv.lock
  - tests/unit_tests/long_horizon
designs: []
design_note: 方案稿 long-horizon-swarmflow-native-design.md（v3）在仓外与独立评审 Agent 迭代至无阻塞点，未登记为仓内 D 资产；本记录引用其结论并归档实际实现。
---

# Long Horizon Coding 内置 SwarmFlow 技能接入实施与决策归档

## 关联依据

- 设计：仓外方案稿 `long-horizon-swarmflow-native-design.md` v3（2026-12-15，独立评审结论"无阻塞点"）。用户确认的方向：评测入口改为指定启动某个 swarm skill，不严格复现 LH，优先集成；Worker 一步到位走 SwarmFlow 原生 `agent()` / `agent_session()`；上游 agent-core 有修改渠道。
- 参考实现：LH research 分支 c7a6938（`lh/`、`pact_core/`）。整文件移植的模块在文件头注明来源与改动。
- spec：未新增，原因见"已知遗留"。
- 日期：2026-12-16。
- 实际实施范围包括内置能力 `long-horizon-coding`、宿主与流程、阶段约束、Team 会话控制器、阶段边界续跑和 Process CLI 评测入口。轮次级续跑、线上评测和真实模型全流程验收仍未覆盖。

## 决策归属与关系

本次为新决定，不替代已有记录。复用 [F_20261030_2018_teammate-swarmflow-adaptation](F_20261030_2018_teammate-swarmflow-adaptation.md) 已接入的 SwarmFlow 工具与引擎，不改变其结论；Team 会话的 `BackgroundTaskController` 换成子类，其余 SwarmFlow 运行的暂停、恢复、停止行为不变。

## 上下文与跨边界影响

交互会话和 CLI 共用以下调用链。CLI 的启动方式见下文。

1. 交互会话由 Leader 读取内置技能 `SKILL.md`，CLI 由指定会话的启动 rail 调度。两者均经 Leader 的 `swarmflow` 工具执行发布版 `workflow.py`，参数包括 `task` 和可选的 `time_budget_minutes`、`notes`。
2. SwarmFlow 在运行任务内同步调用 `controller.register(handle)`。`LongHorizonAwareController` 仅当脚本摘要与发布版一致（或开发开关 `trust_unpublished_scripts`）时，按 `run_id` 绑定 `LHRunContext`：项目目录、团队工作区、配置、截止时间、运行语言、宿主锁。普通 SwarmFlow 运行不绑定。
3. 脚本 `run(args)` 只编排 `jiuwenswarm.long_horizon.flow.lh` 的阶段；`lh.start` 在未绑定时报错，未发布的副本无法触达宿主层。
4. 每个阶段通过 SwarmFlow facade（`agent()` / `agent_session()` / `human()` / `phase()`）创建原生 Worker；`TeamWorkerBackend` 从 teammate 规格派生 Worker，保留原有 rails。
5. 阶段约束：`stage_scope()` 写入 ContextVar；Code 能力 rails 首位的 `swarm.long_horizon_stage_scope` provider 在派生的 build context 上把 `project_dir` / `trusted_dirs` 改到阶段根，并挂 `StageScopeRail`（工具保留表、路径约束、在权限审批之前拒绝、记录 `chat.tool_call` / `chat.tool_result` 证据）。无活动阶段时 provider 返回 `None`，其他运行不挂该 rail。
6. 结果：脚本返回 `jiuwenswarm/long-horizon-result/v1` 字典给 Leader；详细记录、S0、候选快照和 scratch 副本放在 `<team_ws_root>/long-horizon/<run_id>/`。

## 实际实现与开发决策

### 入口与信任

- 内置能力 `long-horizon-coding`（`kind: swarm-skill`）登记到 workswarm-builtin 目录；Leader 只负责启动和转述结果。
- 宿主只信任发布版脚本（摘要校验）。why：脚本可被复制修改，宿主层能改写项目和执行命令，不能对任意脚本开放。
- 中断后再次进入（SwarmFlow resume / relaunch，同一 run id）按阶段边界续跑，见下文"阶段边界续跑"；保存的状态无法加载时返回 `resume_unsupported`，保留已做修改、不回滚。

### 宿主层（`long_horizon/host/`）

- `RunWorkspace`：冻结 S0（遵循 `.gitignore`，新增依赖 `pathspec`）并提供只读视图；每个编码阶段结束保存候选快照；检查、Manager、Reviewer 在候选的一次性 scratch 副本上运行；只有当项目仍等于最新候选时才允许恢复。依赖目录（如 `node_modules`、`.venv`）在 scratch 中以符号链接指向真实项目。
- `SwarmflowWorker`：替代 LH `JiuwenWorker.run`，每次调用打开 `ScopedSession`，附加 LH 输出 schema 提示，映射 LH 续会话错误码，写 `metadata.json` / `terminal-result.json` 回执；关闭时等待后台 close。
- 阶段策略：`full`（编码阶段，live 项目）、`read_only`（调查）、`review`（scratch 上可执行）、`none`（纯合成；三个合成阶段 clarification-selector / pact-goal-contract / pact-initial-plan 不给工具）。
- 检查由宿主执行（Leader 的 shell 或沙箱；沙箱不可用时不回退到宿主），按验证运行时版本、候选提交、树和检查定义摘要缓存；异常后不重跑。

### 流程（`long_horizon/flow/`）

P0 → Understand → Plan → Public checks 后分两条路径。满足准入时执行 Implement（P1）→ Review → Deliver。严格复审不完整时，只能利用已复审的检查改进 P0，随后以 `partial` 结束。

- P0 在项目上生成首稿。单次角色调用上限为 6 小时，受软截止 S 约束。正常完成的首稿默认不重复生成。显式设置 `retry_unchanged_draft: true` 后，正常结束、仍等于 S0、没有外部修改且还剩至少 60 秒的首稿可复查一次。明确截断且无改动的首稿也可用同一补跑机会，见下文。两次调用共享同一个 S。
- Understand / Plan：LH clarification 包在 S0 视图上澄清；记忆召回与代码定位受剩余时间约束，召回失败降级为空，定位失败时若语义图可用则降级为确定性图结果；Goal Contract / Initial Plan 不合法时回退为无损的"原始任务"契约。
- Public checks 在 S0 上并发生成并独立复审，每项标准一条任务，最多 4 条同时运行。初始截止与 Understand / Plan 共享，默认从 Understand 开始计 20%T，且不超过 S。到期前 15 秒核对进展。严格复审时，若 P0 已完成、已封存且相对 S0 有改动，只有新增复审通过的标准才能为在途任务续一个时间片。延期最远到 `min(start + T/2, S)`，不会倒扣原有规划时间。默认仍要求完整覆盖。
- P1 基于已保存的 P0 接收简报和已复审的命令。宿主在 P1 之后才执行首批验证。除下述输出截断外，P1 失败或超时默认停止，可信时恢复 P0，保留失败快照。显式启用 `recover_failed_p1` 时可从其他可信失败现场继续诊断和返工。正常评审循环由 Planner 制定返工计划、Worker 实现、Manager 给出建议、Reviewer 独立评审，支持 admit / suspend 检查决策。
- 验收：重跑全部活跃检查且通过、有 handoff、verdict 为 complete、没有未决的实质性问题。只认回复结尾的决定：以 JSON 对象结束（可在最后的代码块中），可再跟一行 `PACT_COMPLETE` / `PACT_FAILED`；正文中更早的 JSON 不算，标记与紧邻 JSON 冲突或缺少最终决定时，同一会话做一次格式修复，修复回复单独落盘。
- 未决问题：Reviewer 判 complete 但仍有问题时立即处理；循环结束仍未验收、且仍有验收时间时再处理一次并重试验收（LH 最终验收），没有验收时间则问题保持未决。先经 `human()` 问用户（等待不超过配置值，也不超过验收预留之外剩余时间的一半），无答复走 LH 无人值守策略（该只读调用同样不占用验收预留）（只读分类：实现缺口回到 Worker，其余记为标注"非用户决定"的保守假设）。
- 治理：沿用 LH 常量。时间准入（Worker：S − now > W + A；验收：≥ A），诊断 / 验收熔断 64 / 32，同输入 2 次，连续 3 轮无进展停止（诊断只暂停），失败检查数下降视为进展并重开熔断。
- 提前覆盖审计（剩余 > 0.40T 且 ≥ 2700 s）：只认结构化 clean 报告；缺口修复须通过检查和全新验收才替换已验收候选，否则恢复已验收候选。修复前发现项目被外部修改则停止审计（`audit_external_change`），不把用户修改并入修复、也不回滚。审计中的普通错误或预算耗尽记 `audit_error`：错误发生在修复 Worker 内时保存现场后恢复已验收候选；发生在评审或检查时（这些阶段不改项目），项目若已不等于最新候选即视为外部修改，不保存为本次运行的候选、也不回滚；现场无法保存时不恢复、不报 accepted。暂停、停止、取消照常传播，不回滚；审计不可用记 `audit_inconclusive`。
- 交付：结果含 `status`（accepted / partial / blocked / stopped / resume_unsupported）、`summary`、`changed_files`、`public_checks`、`acceptance`、`audit`、`open_questions`、`assumptions`、`project_state`、`artifacts_dir`。交付时核对 live 项目是否仍等于最新候选（否则 `changed_outside_run`，摘要说明已验收的是保存的候选而不是当前项目）；项目里留有未验收的审计修复却无法恢复时不报 accepted（partial + `audit_restore_conflict`）。

### 配置与语言

- `long_horizon` 配置段包括 `enabled`、`trust_unpublished_scripts`、`default_time_budget_minutes`（默认 600 分钟）、`human_question_timeout_seconds`（默认 600 秒）、`require_complete_public_review`（默认 true）、`memgraph`（`command` + `receipt`，默认关闭）。
- 运行语言优先取运行时语言 provider，否则取 Leader build context 的语言；续跑沿用首次运行的语言。流程层的模型可见提示词与结果摘要均提供 cn / en；移植的 clarification 包提示词遵照 LH 原版保持英文（2026-12-16 用户确认按原版即可，不再列为遗留）。

### 阶段边界续跑（2026-12-16 追加）

- 依据：SwarmFlow 的 resume 用同一 run id 和输入重新执行脚本，`agent()` 只有结构位置与签名（提示词、label、phase、model）都一致时才复用 journal 记录，未命中则直接重跑、不报错。LH 在宿主侧的工作（冻结 S0、保存候选、执行检查、回滚）不在 journal 中，直接重放会把已修改的项目重新冻结成 S0，所以续跑由 LH 自己的检查点负责。
- 状态：每个阶段开始与结束、每次评审后，`records/state.json`（`jiuwenswarm/long-horizon-state/v1`，原子替换）保存续跑所需的全部状态：契约、计划、简报、检查、验证（输出尾部截到 3000 字符，与提示词用量一致）、评审、假设、用户决定、时间统计、熔断、进展守卫、S0 与候选的快照身份（manifest 摘要 + 树摘要）、各阶段结果，以及进行中的回滚目标。
- 续跑：`lh.start` 在 resume 时加载状态并校验（schema、run id、任务一致；每个快照的 manifest 摘要与树摘要一致；S0 只读视图内容与冻结时一致），任何一项不符即 `resume_unsupported` 且不动项目。已完成阶段直接返回保存的结果；Understand 与 Plan 是同一个恢复单元（Plan 未完成时，已完成的 Understand 也一并重跑），Public checks 被打断时只重新生成缺失或收据校验不通过的项目，原先已获得的延期随规划截止平移，旧收据不再贡献新进展；编码阶段被打断时把项目现状存为该阶段候选（`interrupted`），后续从它继续（P0 / P1 若还没改动项目则直接重跑）；评审循环从最新候选重新开始，保留已有评审、检查、熔断与守卫，返工编号接续；审计被打断时恢复已验收候选并交付（`audit_interrupted`）；已交付的运行再次进入时直接返回原结果。
- 时间：控制器在每次注销时写 `records/lifecycle.json`；被打断 epoch 的工作截止于其最后一次注销（或最后一次保存状态），且不晚于本次注册，此后到开始续跑的时长（含等待旧 epoch 退出）视为暂停，不计入预算，整体平移时间窗口与规划截止时间。
- 隔离：续跑 epoch 的 call id 与 SwarmFlow label（`agent()`、`agent_session()` 与 `human()`）带 epoch 标记（label 后缀 `[resume n]`），保证不会命中上一 epoch 的 journal 缓存；未记录的半成品快照移到旁边（不删除），scratch 全部清理，已有验证结果只在运行时版本、候选提交、树和检查摘要全部一致时复用，优先取最新结果。暂停后若旧 epoch 仍在退出、尚未注销，新 epoch 不取项目锁，在 `lh.start` 中最多等待 120 秒再接管，超时则 blocked；旧 epoch 注销时不会删除新 epoch 的原生控制句柄（仍可 pause / stop）。只带 `resume_id` + `script_path`、不带 args 的冷启动 relaunch 使用引擎从 journal 恢复的 args。
- 预算口径：SwarmFlow 单次 workflow 的 token 账本在续跑时靠 journal 命中重新累计，续跑 epoch 不命中缓存，因此该账本每个 epoch 从 0 开始；团队级 token 预算不受影响。
- 打断的回滚：回滚前保存目标候选，结束后清除；续跑时若项目已等于目标则补记，仍等于回滚前候选则重做，否则视为未知状态、不再改动项目。

### Process CLI 无人值守入口

- Beacon 保持原有的 `agent.code.normal` 请求和 `--run-json` 命令，通过 `JIUWENSWARM_EXTRA_ARGS=--lh` 选择内置技能，等价于 `--swarm-skill long-horizon-coding`。不传选项时沿用单 Agent 入口。仅接受新会话，不接受外部脚本、角色覆盖或交互式输入。保留 `common.utils` 的两个路径导出，以便现有 Beacon 初始化脚本导入。
- CLI 创建绑定项目的 `team.code.normal` 会话，仅给该会话的 Leader 装配启动 rail。它在首次模型调用前经 AbilityManager 调用原生工具一次，保留工具权限链。原始题面放入工具参数，避免被当作聊天命令。宿主按会话启用无人值守决策，跳过 `human()`。
- 未指定超时时使用 LH 配置默认值。已有的 `timeout_seconds` 同时约束 CLI 执行，并将扣除启动开销后的剩余时间传给 LH。Harbor 独立执行题目超时，可能提前终止进程。CLI 不推算题目时限，`max_turns` 也不代表团队总调用上限。
- CLI 等待原生异步任务，核对运行、会话、题面、项目及结果 schema。成功交付 `accepted` 或 `partial` 且清理成功时退出 0。判断内部验收须读 `output_json.lh_status`。平台评分依赖独立验证器。超时与取消分别退出 124 和 130。用量取会话累计账本，主成员与其他成员各计一次。
- CLI 保留 JSONL 事件和唯一的终态结果。在 Beacon 环境中把选定的 JSON 记录与评审文本导出到 `/logs/agent/long-horizon/<run_id>/`，不复制 `state.json`、快照或 scratch。原始工作流记录仍保存在团队工作区。

## 与设计的偏差

相对 LH 参考实现的简化（方案 v3 已接受"集成优先、不严格复现"）：

- 续跑只到阶段边界：不做 LH NativeStageRunner 式的轮内续跑（被打断的评审 / 检查调用重新执行，被打断的编码阶段保留现场后进入下一轮）。
- 公开检查复用原版 `PublicCriterionStore` 和按进展延期的规则。原生实现按同一次运行、同一批标准复用，保留有界并发和独立输出目录。没有移植整个 NativeStageRunner，也不跨运行共享结果。
- 不实现用户 supplied verify command、结构化检查、检查定义文件 pinning（`files` 字段仅提示）、public reference helper 与收据。
- 审计修复轮不经过 Planner；审计 clean 但候选已变化时需再次验收。

实现中新增、方案未细化的决定：`require_complete_public_review` 配置开关；交付时的 live 项目漂移检测与 `project_state`；审计恢复冲突降级为 partial；`audit_inconclusive` / `audit_external_change` / `audit_error` 状态；检查定义文件不做 pinning，提示词据实说明 `files` 仅作说明，并要求 Reviewer 核对检查调用的测试文件相对 S0 的改动。

## 实际执行与证据

| 执行日期 / 验证范围 | 实现版本与环境 | 命令 / 复现步骤 / 记录链接 | 实际结果 | 未覆盖项 / 失败原因 |
| --- | --- | --- | --- | --- |
| 2026-12-17 预算与执行策略收敛 | 323e11961 上的本地工作树，macOS，Python 3.14 | `.venv/bin/python -B -m pytest -q --no-cov tests/unit_tests/long_horizon tests/agents/swarm/test_headless_skill_launch.py tests/unit_tests/test_config_template_key_coverage.py tests/unit_tests/test_resource_config.py tests/unit_tests/test_config.py tests/unit_tests/process_cli/test_swarm_skill_runner.py` | 第一阶段 530 项通过，最终合并回归 569 项通过 | 离线验证范围见下文，未重新运行 2 小时或 8 小时真实评测 |
| 2026-12-16 LH 单元与流程测试 | 阶段边界续跑提交；macOS，uv 环境；假 SwarmFlow provider，不调用模型 | `uv run pytest -q --no-cov tests/unit_tests/long_horizon` | 通过：98 passed（含 `test_resume.py` 14 个） | 真实模型输出、真实 Team Code 会话、真实 SwarmFlow 暂停 / 恢复；公开检查生成与复审、澄清 / 规划成功链（见下） |
| 2026-12-16 邻近套件回归 | 同上 | `uv run pytest -q --no-cov tests/agents/swarm tests/unit_tests/long_horizon tests/unit_tests/test_builtin_catalog.py tests/unit_tests/resources tests/unit_tests/test_config_template_key_coverage.py tests/unit_tests/test_resource_config.py tests/unit_tests/test_config.py` | 1078 passed，12 failed；12 项在基线 77b7ff1af 上同样失败 | 基线失败：manifest descriptor（`swarm.group_org_lifecycle`）、response_prompt_rail、web_search spec ×2、team_memory_runtime ×7、force_install_preserves_builtin_catalog（`KeyError: 'code'`） |
| 2026-12-15～16 独立代码评审 | M1 7b0970598、M2 9947019a7、M3/M4 2fec7e95d | 独立评审 Agent 逐里程碑评审 | M1、M2：无阻塞点，建议均已落实；M3/M4：两轮评审共 3 个阻塞点与 8 条建议，均已在后续提交修复，见"实施演进与修订"；第三轮复审（代码 f627b3d88、文档 7fbf8b30c；去掉根索引提交后重写的哈希）结论"评审通过，无阻塞点" | 评审为静态核对，测试计数沿用本表记录 |
| 2026-12-16 交互入口冒烟 | `7ec01fa08`，DeepSeek V4 Flash，Team Code | SWE Marathon VLIW，15 分钟，`wf_737462f8b60f` | 澄清与计划成功，P0 超时，公开复审 0/5，交付 partial | 未进入 P1 或验收。官方容器测得 147,734 cycles，reward 0 |
| 2026-12-16 CLI 安装包冒烟 | macOS，Python 3.11，`uv sync --frozen --no-dev --no-editable`，本地模拟模型服务 | 用 Beacon 的 `jiuwenswarm_trial.py` 执行 seed、rundoc，运行 `jiuwenswarm-process --run-json run.json --lh` 后执行 usage | `wf_a55d78ac20ed`，预算 36,000 秒，P0 通过真实工具改写 example.py，输出唯一终态 partial，usage 读取到 25 次调用 | 模型未提供公开检查所需的调查证据。未运行 Jenkins、Harbor 或线上模型 |

### 编码输出截断后的分步执行（L1，2026-12-17）

已启动的 Worker 禁止引擎直接重试，同一次调用的构建重试提示覆盖不到下一次编码。L1 在编排层使用上一阶段的最终失败请求，要求 `finish_reason` 为 `length` 或 `max_tokens`、调用确已结束、没有悬挂工具、候选提交身份和工作区均可信。仅在下次获准的 P0 补跑、P1 或返工 Worker 请求中加入双语分步执行指引。提示要求尽快调用工具、每次写入一项小改动并用检查结果决定下一步。新调用记录用 `recovery_from` 指向源调用，不复制旧模型输出或工具参数。正常交接清除上次失败。

- 未改动的截断 P0 在剩余软时间至少 60 秒、原生预算允许时最多补跑一次。已有改动时保留成果，按原公开复审条件进入下一阶段。未满足公开复审仍不能进入 P1。
- 截断 P1 可继续验证和诊断。P0、P1 都未改动时也允许在既有准入和守卫内返工。若本次 P1 把已有改动全部撤回至 S0，保留原默认回退。将 P1 的恢复决定随结果持久化，后续返工覆盖失败记录也不会引起续跑误回滚。若余量不足，最新候选可能未经验收便以 partial 交付。
- P1 和返工沿用连续两次无交接且无改动的停止条件。缺失交接禁止验收，模型配置、时限、复审和验收标准保持不变。提示无法保证推理长度，也不能保证实现最终达标。

验证范围：`test_resume.py` 覆盖未改动和有改动的截断、连续失败、续跑及不允许恢复的条件。`test_coding_scope.py` 用 NativeHarness 和模拟流式响应检查第二次请求的提示、参数和隔离。LH、进程入口及配置相关回归共 584 项通过。两份历史截断记录在隔离回放中分别路由到 P0 补跑和首次返工。

真实 DeepSeek Flash 低推理实验中，P0 因 65,536 tokens 截断，补跑后修改了代码并执行本地测试。补跑的 39 次模型请求均未再次截断，最终交接与候选提交一致，工作流进入 Understand。单次样本只验证了这次恢复过程，尚不能证明提示本身降低了截断概率，也不代表最终通过验收。

### 高推理强度下的恢复与全量评测（2026-12-17）

从同一 P1 截断现场单独回放 R1，起点为 1574 cycles。每组 3 次，使用 DeepSeek Flash 直连、相同的分步提示、3849 秒返工预算和独立断网容器。交接一栏要求有候选改进且通过正确性及文件范围检查。

| 推理强度与单次上限 | 再次截断 | 改进并交接 | 各次独立评分的最慢 cycles |
| --- | --- | --- | --- |
| high 默认 64K | 3 | 0 | 1574、1574、1574 |
| high 显式 128K | 1 | 2 | 1255、1172、1574 |
| max 默认 128K | 0 | 3 | 1192、1317、1469 |
| max 显式 256K | 0 | 3 | 1291、1201、1229 |

592 个请求中有 12 个跨过 64K 后成功调用工具，4 个用尽上限且只有推理，没有可续写的代码。256K 组没有用到超过 128K 的空间。12 个结果均未达到严格低于 900 的要求。试验只覆盖一个历史现场，容器缺少 Git，未运行完整 LH 验收。不能由此推断其他任务的通过率或网关的上限。

本次全量评测选择 TokenHub 的 DeepSeek Flash，在 `JIUWENSWARM_EXTRA_ARGS` 传入 `--lh --coding-reasoning-level max --timeout 10560`。该强度从 P0 起适用于本次编码 Worker，复审和其他会话沿用原配置。使用现有 L1 恢复条件、截止与守卫，不新增重试轮次。没有显式设置输出上限，实际额度由提供方决定。按三小时任务上限预留四分钟，CLI 与请求中的时限取较小值。未指定这两项时沿用原行为。仅在截断后动态调整强度仍是待验证的独立方案。

旧版 Beacon 递归发现名为 `result.json` 的试次，导致工作流导出报告被多算一次，已有正式评分的分片也在汇总前失败。Beacon #298 已修复扫描边界。为了兼容旧平台，只将外部副本命名为 `lh-result.json`，保留内部文件、JSONL 和 Harbor 结果。使用三个真实分片的归档副本回放 `capture_receipt.check_trials`，旧版改名前识别两个试次并失败，改名后只识别一个且通过，改回原名故障复现。新版使用两种文件名都通过。

### 可见行为、副作用与证据有效范围

12 月 17 日的收敛回归另有三条离线验证路径。

- 使用真实 NativeHarness 和模拟模型，读取 TaskLoopController 实际接收的单轮时限，对照 LH 编码、非编码和普通调用。
- 使用发布版脚本、真实 SwarmFlow 引擎和 TeamWorkerBackend，替换工作节点执行、澄清、规划与公开复审，模拟 P1 写入半成品后失败。核对仅调用一次 P1、失败提交仍在、项目和交接回到 P0。
- 使用真实 S0 仓库、`generate_public_verification` 和 `PublicCriterionStore`，只替换结构化模型调用。覆盖复审中断、延期后恢复、收据被替换、旧收据不能重复换取延期，以及保存成功后会话清理被打断。以上三条都没有使用外部模型或独立评分器。

流程测试经 SwarmFlow 真实 loader（`load_workflow_source`）加载发布版 `workflow.py`，经真实 `LongHorizonAwareController` 做摘要校验与绑定，在临时目录上使用真实 `RunWorkspace` 快照、scratch、恢复，并由 bash 实际执行公开检查。`agent()` / `agent_session()` / `human()` 由假 provider 提供；评审流程测试另把每条标准的公开检查生成与独立复审（`_criterion`）替换为直接返回 ready 检查的桩，澄清 / 规划 session 返回 `None`，因此这两段只验证了降级路径，完整的澄清 / 规划成功链和公开检查生成 / 复审链尚未贯通验证（定位、记忆、契约校验另有单元测试）。覆盖：验收（en / cn）、Manager 使用自己的 scratch 路径、缺失结论的同会话修复及落盘、无进展停止、`human()` 答复解除未决问题（循环内与循环结束后）、审计缺口修复被接受、审计修复破坏检查后回滚、审计修复出错后恢复、审计修复前的用户修改停止审计且不回滚、审计评审期间的用户修改加评审出错时不回滚、审计现场无法保存时不恢复且报 partial、审计不可用、验收后的外部改动报告为漂移。续跑测试在同一 run id 上先以 `WorkflowAborted` 模拟暂停、再以 `_relaunch_kind="resume"` 重新执行发布版脚本，覆盖：Understand 中断后不重跑 P0 且所有调用带 `[resume 1]` label、P1 中断后保留现场并进入评审、评审循环中断后返工编号接续、审计修复中断后恢复已验收候选、暂停时间不计入预算、状态损坏与 S0 视图被改时返回 `resume_unsupported` 且不动项目、状态字段类型错误时返回 `resume_unsupported`、旧 epoch 未注销时新 epoch 等待接管且保留其控制句柄、等待旧 epoch 的时间不计入预算、冷启动 relaunch 使用引擎恢复的 args、未知现场的审计续跑不报 accepted、已交付运行再次进入返回原结果。阶段约束另以真实 `ReadFileTool` / `GrepTool` 输出经 `StageScopeRail` 进入 LH 调查证据校验。

证据对应上表版本。agent-core 的 SwarmFlow facade、`TeamWorkerBackend`、rail 回调优先级或 `_skip_tool` 约定变化时需重验阶段约束与 Worker 行为；LH 提示词或 clarification 包更新时需重跑流程测试。

## 验证结论

- 已证明范围：宿主绑定与信任、阶段约束、工作区快照与恢复、宿主检查执行、配置解析；完整编排及其后的实现、评审、验收、未决问题、审计与交付治理在假 provider 下的主要分支与停止条件。
- 未覆盖的承诺：公开检查生成与独立复审、完整澄清 / 规划成功链（流程测试中为桩或降级）；真实模型能否遵循各阶段协议（handoff、verdict JSON、审计报告格式）；真实 Team Code 中的权限交互与时延；长预算下的时间准入表现。
- 可支持的交付判断为可进入平台评测。现有冒烟覆盖入口和部分交付，尚无法判断完整流程的解题效果。

### 覆盖与资料同步

已更新内置能力目录（`catalog.md`、父 `SKILL.md` 描述、`legacy_versions.json`）与 `config.yaml` 的 `long_horizon` 段。未更新 AGENTS 或 spec。

## 已知遗留

| 遗留项 | 未处理原因 / 性质 | 影响与现有处置 | 后续入口 / 条件及所需验证 |
| --- | --- | --- | --- |
| 真实模型全流程验收 | 部分验证 | 历史真实 CLI 冒烟止于公开检查或 P1，修复后的真实运行需独立核对 | 后续在平台核对公开检查、P1、复审、独立评分和长任务退出 |
| Worker 子会话历史快照 | 既有兼容问题 | 原生子会话 ID 含路径分隔符，产品会话历史拒绝保存部分上下文快照。已观察到 Worker 继续运行 | 后续区分产品会话和子会话的历史记录边界，保留路径校验 |
| 轮次级续跑 | 有意取舍 | 被打断的评审 / 检查调用会重做，消耗少量预算 | 评测显示损失明显时再持久化轮内状态 |
| 续跑持久性边界 | 已知限制 | 状态写入是尽力而为（失败只记日志）；进程崩溃时以最后一次保存的状态续跑；暂停后立即恢复时，被取消但仍在后台线程运行的快照 / 回滚可能与续跑竞争；检测到未知现场时不报告 accepted，后台线程与续跑重叠时的一致性尚未验证 | 真实 Team Code 暂停 / 恢复验证；需要时在续跑前等待后台线程结束 |
| 续跑信任 artifacts 目录中的状态与快照 | 已知限制 | `state.json` 与快照 manifest 摘要同在运行目录；full 策略的编码 Worker 理论上可改写它们（与现有记录同级的信任边界） | 需要时把状态摘要存到 Worker 不可写的位置 |
| scratch 依赖目录为指向 live 项目的符号链接 | 有意取舍（避免复制大目录） | 写依赖目录的检查会影响 live 项目 | 评测中观察；需要时改为复制或只读挂载 |
| 被取消的工具调用可能缺少 `chat.tool_result` 证据 | 已知限制 | 调查证据可能偏少，澄清阶段降级；缺少结果的调用按未知处理，不补成成功 | 评测中观察 |
| 审计修复 Worker 运行期间的用户修改无法与 Worker 修改区分 | 不适用（2026-12-16 用户确认预设场景为无人值守） | 修复开始前的修改仍会被检测并停止审计 | 若将来支持有人值守的并发编辑，再为修复改用隔离副本 |
| Reviewer 可在 scratch 中改源码后评审改动后的副本 | 已知限制 | 只检测 live 项目漂移，不核对 scratch 源码摘要 | 评测中记录实际写入，再决定是否补摘要核对 |
| 相对 LH 的简化（见"与设计的偏差"） | 有意取舍 | 解题效果可能低于 LH | 评测闭环后按差距逐项补齐 |
| 未新增 spec | 契约仍在迭代 | 结果 schema、配置段、rail provider 名称目前以本记录和代码为准 | 评测接入稳定后在 specs 中登记 |
| Windows | 未验证 | 宿主检查依赖 bash，流程测试在 Windows 上跳过 | 需要支持 Windows 时补充 shell 适配与测试 |


## 实施演进与修订（发生时填写）

### 2026-12-17 对齐 legacy 的时间准入与失败处理

- 取消了给 P0 单独分配的 30%T 和复查的 15%T。保留产品默认总预算 600 分钟，外部更短的请求上限仍然有效。定位、Manager、Planner 和失败归因等调用由阶段剩余和单次 6 小时上限约束。Reviewer 格式修复按调用时的剩余时间重算 Reviewer 时限。有外层时限的 LH 非编码单次调用不再另受自动生成的 teammate 单轮 600 秒限制。普通 Team、原生会话和 agent-core 不变。
- 验收预留 A 取 600 秒、近期耗时最大值的 1.25 倍和初始 5%T 中的最大值。记录从创建验收工作区到检查、Manager、Reviewer 和格式修复结束的总耗时。仅同一范围内按时通过完整验收的三棵不同候选树才能取消 5%T 底值。Manager 降级、失败和超时不会凑足三份样本。2 小时与 8 小时的初始 A 分别为 600 秒和 1440 秒。
- 宿主只给已绑定 LH 运行的单次编码调用限制透明重试。Worker 进入执行后出现后端异常，借用原生 `BackendError(retryable=False)` 让引擎返回失败，交由 LH 保存快照。取消、暂停和预算耗尽沿原控制流传播。未能确认停止、存在外部修改或无法核对候选时不覆盖现场。
- P1 默认失败路径保留失败快照，恢复已封存的父候选和对应交接，以 `partial` 交付。暂停与失败分开处理。续跑时沿用 P1 启动时的恢复策略，若打断了回滚则先核对项目再完成恢复。过程证据和模型参数覆盖仍需显式开启。

### 2026-12-17 验证仓库、编码时限和失败恢复

- 每次运行需要可用的 Git。宿主在 artifacts 的 `s0/checkpoints.git` 建立独立仓库，不导入原分支、历史或 reflog。无论源目录是否有 Git，S0 和后续候选都由同一套快照条目和 blob 建树，校验路径、mode、符号链接和内容。S0 是唯一根提交，澄清视图和检查生成方使用同一个冻结 ID。候选的父提交取实际上一候选，回滚后从恢复点分叉。检查、Manager 和 Reviewer 在指定提交的 detached worktree 上工作。依赖目录软链保留并由 `info/exclude` 排除，写穿风险仍在。
- 缓存键加入提交和运行时版本，避免遗漏保护文件改过又改回的历史。验收始终全量复验。旧版缺少提交身份的中断快照无法安全续跑，返回 `resume_unsupported`。本次没有修改 agent-core。
- `long_horizon.coding_round_timeout_seconds` 默认 `null`。编码 Worker 在 Rail 初始化时使用本次调用的剩余时间，显式正数只能收紧单轮上限。启动前的构建失败保留引擎重试，所有尝试共享逻辑调用的单调时钟截止。每次调用在 `records/coding-calls/` 记录构建、轮次、请求和工具时间，未获得的推理用量保留为空。
- `coding_max_tokens` 与 `coding_reasoning_level` 默认均为空，互斥且仅在编码 Worker 内生效。显式上限还会使部分正文和已解析工具调用在 `length` 时被原生模型判错。普通 Team 成员、调查及评审继续使用原模型配置。
- 恢复 PACT 返工处理。缺失输出时保存候选、标注本轮不可验收并清空交接资格。确认 Worker 已结束且现场可信才继续验证。有变化时可诊断，无变化的返工跳过 Reviewer。启用实验开关 `recover_failed_p1` 后，P1 也可在已保存成果上首诊和返工，即使与 P0 同树。进入评审循环后，连续两次无有效输出且本轮树未改变时，验证后停止派发。计数随状态保存，树变化或有效输出清零。最终补验同样要求当前提交的有效交接。审计放弃修复后恢复已验收候选的交接和问题，已启动但停止无法确认的失败修复保留现场并报冲突。
- `protect_acceptance_reserve` 默认关闭。时间准入与完整验收耗时统计始终生效。开启保护时，常规检查以 S 减验收预留为界，验收复验以 S 为界，P1、返工与审计修复的 Worker 调用也预扣 A。

### 2026-12-17 过程证据与验证范围

- `long_horizon.process_evidence_enabled` 默认关闭。启用后在生成检查前固定每条 AC 的原文、类型和代码子句。未知表述保持代码标准，混合标准仍需验证代码部分。保持全覆盖开关和非空检查集要求。过程义务单列于 `suite-preparation.json`、`public-review.json`、Reviewer 输入和交付结果。允许进入 P1 不会把无证据的过程义务记为通过。
- 命令收据绑定最后一次编码尝试、提交、树、命令摘要、项目目录和实际退出码。P0 尚无契约，只保留最后一条前台命令。其后可记录结尾连续的多条契约指定命令，遇到可能修改项目的其他操作即中断。无法得到真实回执时保持未验证。只在 scratch 或评分器执行不能补足历史。离线工作需要宿主提供覆盖整个时段的可信策略，CLI 默认无此证明。工作流只记录截至交付的时间观察，CLI 在清理后用实际时长与终态刷新 `output_json.cli_timing` 和证据。强制项缺证据或遭违反时不报 accepted。
- 验证包括真实 NativeHarness 配合模拟模型的缩比时钟、拦截请求的模型隔离、18 组原生输出判错、重试和回滚、阶段续跑、真实 BashTool 回执，以及两类项目各 9 组历史检查回放。只改 kernel 时 ac5 和 ac6 的文件保护检查通过。ac6 第二项原始检查仍因不存在的属性报错，未降低验收标准。真实 DeepSeek 和官方评分器的结果另存于实验记录。
- Python 3.14.5 下合跑 `tests/unit_tests/long_horizon`、`tests/unit_tests/process_cli`、`tests/agents/swarm/test_headless_skill_launch.py` 有 1234 项通过、2 项跳过。2 项深层 JSON 断言在独立检出的基线 `323e11961` 也失败，分别为 `test_deeply_nested_json_is_reported_as_invalid_input` 和 `test_python_sdk_standalone_subprocess_contracts`。

### 2026-12-16 M3/M4 独立评审修复

- 原结论与适用范围：验收结论取回复中任意位置的 JSON 或末行标记；审计修复前不检查外部修改；审计中的普通异常直接结束运行。
- 新证据与原因：独立评审指出 `{"verdict":"continue"}` 后跟 `PACT_COMPLETE`、正文中的示例 JSON 都可能被判为 complete；审计复审完成后、修复开始前的用户修改会被并入修复候选，修复失败回滚时被覆盖。
- 最终变化：只解析结尾的决定，冲突或非最终 JSON 进入格式修复；修复前发现外部修改即停止审计且不回滚；审计可恢复错误先保存现场再恢复已验收候选。同时落实建议：公开检查 lane 异常时取消并收齐、Manager 使用自己的 scratch 路径、提示词不再宣称检查定义文件会被固定、格式修复回复落盘、循环结束后再处理一次未决问题、交付摘要区分"保存的候选已验收"与"当前项目"。
- 旧结论的效力：已撤销，以本节和上文"流程"为准。
- 影响与同步：`flow/governance.py`、`flow/loop.py`、`flow/public_checks.py`、`flow/prompts.py`、`flow/report.py`、`flow/lh.py`、`errors.py` 与对应测试。
- 验证：LH 测试 80 passed（当时版本）。

### 2026-12-16 M3/M4 第二轮评审修复

- 原结论与适用范围：审计中的可恢复错误一律先保存现场再恢复已验收候选；`scene_unsaved` 保护只在候选树不同时生效；代码块中的决定可从块内 JSON 后缀解析。
- 新证据与原因：第二轮评审指出，审计评审期间用户新增文件、随后评审抛错时，保存现场会把用户修改当成本次运行的候选，恢复时被删除，而此时修复 Worker 尚未运行；首个修复改动项目后失败且现场保存失败时，`latest` 仍等于已验收候选，会跳过未知状态保护；`python` 代码块中的 `x = {...}` 仍会被当作决定。
- 最终变化：区分错误发生在修复 Worker 内还是评审 / 检查时，后者先相对最新候选判断漂移，有漂移就不保存为候选、不回滚；`scene_unsaved` 判断前移到候选比较之前，直接报告 `unknown_state`；代码块只接受空语言或 `json`，且整块必须是一个 JSON 对象。另按评审观察，未决问题处理（`human()` 等待与无人值守调用）不再占用验收预留；`audit_error` 摘要改为"项目保持为已验收的候选"。
- 旧结论的效力：上一节审计错误处理的描述被本节局部替代，以上文"流程"为准。
- 影响与同步：`flow/loop.py`、`flow/governance.py`、`flow/report.py` 与对应测试；本文档证据表述收窄（公开检查生成 / 复审与澄清 / 规划成功链在流程测试中为桩或降级）。
- 验证：LH 测试 84 passed；第三轮独立复审结论"评审通过，无阻塞点"，并建议真实 Team Code 冒烟优先贯通澄清 / 规划成功链与公开检查生成 / 复审链。

### 2026-12-16 阶段边界续跑

- 原结论与适用范围：中断后再次进入一律返回 `resume_unsupported`。
- 新证据与原因：用户要求实现"阶段边界续跑"；核对 SwarmFlow 恢复机制后确认 journal 只覆盖 `agent()` 调用，宿主侧工作必须由 LH 自己持久化。
- 最终变化：新增 `flow/resume.py` 与 `records/state.json`，各阶段在 `lh.py` 中先查已保存结果；编码阶段中断保留现场、评审循环从最新候选重启、审计中断交付已验收候选；暂停时间不计入预算；续跑 epoch 使用独立的 call id 与 label；旧 epoch 未注销时等待接管。
- 旧结论的效力：已替代，`resume_unsupported` 只用于状态无法加载的情况。
- 影响与同步：`host/{context,controller,scope,workspace,checks}.py`、`flow/{run,lh,loop,report,governance,implement,resume}.py`、发布版 `workflow.py`（`await lh.start`）、`SKILL.md` 第 4 步，测试 `test_resume.py` 与 `test_flow_p0.py`。
- 验证：LH 测试 94 passed；邻近套件 1073 passed（续跑主提交时），12 个基线已有失败。

### 2026-12-16 阶段边界续跑评审修复

- 原结论与适用范围：旧 epoch 注销总是调用父类注销；控制器只从注册 inputs 解析 args；审计续跑只在候选树不同时检查未知现场；暂停起点取注销时间；epoch 等元数据转换在恢复失败处理之外；`human()` 使用固定 label。
- 新证据与原因：独立评审指出旧 epoch 注销会删除新 epoch 的原生控制句柄；不带 args 的冷启动 relaunch 会被判为无任务；未知现场可能被报 accepted；等待旧 epoch 注销的时间被计入预算；错误字段类型会从 `lh.start` 抛出。
- 最终变化：每个绑定保存自己的 handle，只有父类当前句柄仍是自己时才注销；`lh.start(args)` 在注册未带任务时使用引擎恢复的 args（保留任务一致性校验）；`scene_unsaved` 判断前移；暂停起点不晚于本次注册；所有状态转换纳入恢复失败处理；`human()` 也使用 epoch label。
- 旧结论的效力：已替代，以上文"阶段边界续跑"为准。
- 影响与同步：`host/controller.py`、`flow/{run,lh,resume,loop}.py` 与 `test_resume.py`。
- 验证：LH 测试 98 passed；邻近套件 1078 passed，12 个基线已有失败；独立复审（代码 3093154bd、文档 edefd1744）结论"评审通过，无阻塞点"，建议真实 Team Code 冒烟重点验证原生 pause / resume、续跑后再次 pause / stop，以及立即恢复时的后台线程竞争。

### 2026-12-16 Process CLI 指定技能入口

- 保留原有机器请求格式和 Beacon 参数透传机制。显式选择技能时由 Leader rail 直接发起原生工具调用，避免模型自行决定是否启动或改写题面。启动回执和工作流实际结果分开验证。常驻的 Team 流可能在任务结束后继续等待，CLI 以原生任务终态为准并主动释放 Team。
- 本轮把默认预算从 120 分钟调至 600 分钟。交互会话同样使用新默认值，现有显式配置仍有效。评测入口不新增预算开关。
- Python 3.13 在锁定依赖下运行 `uv run pytest -q --no-cov tests/unit_tests/process_cli tests/unit_tests/long_horizon tests/agents/swarm/test_headless_skill_launch.py tests/agents/swarm/test_swarm_assembly.py::test_enrich_team_spec_for_swarm_rewrites_spec_in_place tests/agents/swarm/test_manifest_catalog.py::test_catalog_matches_openjiuwen_registries tests/unit_tests/test_config_template_key_coverage.py tests/unit_tests/test_resource_config.py tests/unit_tests/test_config.py`，1,386 项通过，2 项跳过（Windows 信号和手动审批标记）。Python 3.14 的 CLI 与 SDK 各有一项深层 JSON 断言失败，在未修改的 `7ec01fa08` 上独立复现。
- 本地进程验证覆盖两种选项、真实文件写入、唯一终态、Beacon 用量提取、请求超时和 P0 期间的 SIGTERM。后两项分别返回 124 和 130。模型响应由本地测试服务生成，未用此结果评估解题能力。

### 2026-12-17　恢复公开复审不完整时的 P0 补写

原版 LH 的 hosted legacy suite 在完整复审未通过后保留 P1 门槛，并允许利用已复审的检查改善草稿。原生实现复用 SwarmFlow Worker、候选快照与宿主执行器。`long_horizon.partial_review_feedback` 默认开启。关闭后只在 P0 上运行已有检查。此开关不改变 P1 准入，补写结果仍是 `partial / public_review_incomplete`。

- 只使用本次运行已保存的 P0 和逐条匹配的已复审命令。首批未全绿时独立复测。用 S0 比较和只读归因区分实现缺陷、超要求断言和证据缺口。作者至少需要 60 秒，另预留两次复测时间。少量未决检查符合条件时允许一次自检。子集全绿后可补找一次遗漏场景，新增命令须经独立复审并重新实测。补检不改变原覆盖率。
- 改稿必须两次实测，在修复可重复失败或自检消除未决项的同时保留原通过项，且不引入新的重复失败。回归稿若已修复本轮交给作者的问题，可针对新失败继续改进，交付前仍与保留稿比较。相同草稿与反馈不再重试。未确认 Worker 已停止或工作区有漂移时不自动恢复。
- `records/partial-review-feedback.json` 记录归因、选稿和每轮证据文件。续跑沿用该分支。中途被打断的作者不重复写入，完整保存的改稿可以重新测量。原版有专门的进程死亡和依赖环境恢复凭据，原生宿主未提供等价凭据，因此仅放行 `completed` 的 P0，缺失依赖保持未验证，不凭推断恢复依赖或重试。
- 用 gate-2h 已保存的契约和 17 条命令回放，原版按 8/10 判定不完整，开启过程分流的原生版为 8/9。P0 两次独立容器执行各 9 通过、8 失败，进入失败归因前停止。未调用模型。补写、选稿和续跑使用模拟模型与真实工作树测试。
