# `--lh`：long-horizon 控制器

本目录是 [long-horizon-controller](https://github.com/SELab-Leibniz/long-horizon-controller)
`193a46487966b6a1c0ef52f86c7b24dca2d7bbe9` 中与 agent 无关的共享控制器核心，
只保留 JiuwenSwarm 原生 worker 插件和通用插件。Harbor/Terminal-Bench、Chrys、
Chrys ACP、C7 基线和固定公共 CA overlay 仍留在控制器仓库，不随本集成发布。
候选归档、公开检查回执和交付使用的通用辅助函数随核心一起迁入；
来源与本地适配记录在 `SOURCE.json`。

suite 支持以下流程：

- 按当前 Work、输入与来源绑定的规划断点，以及独立 criterion 的并发复审和恢复。
- 隔离的可执行 Reviewer、检查方法诊断、审查准入与修复调度。
- 交付预留时间、检查生命周期、候选归档，以及基于完整需求的提前验收审计。
- 公开参考程序的多检查点比较；参考不可用、候选差异与可信回执分别记录。
- 原生事件的有界保留、内存压力证据、只读阶段的状态与日志隔离，以及 shell 进程终止保护。
- 原生公开验证在同一 criterion、同一 generation/review 阶段内最多一次定向补证：只允许读取本阶段成功 grep
  已发现、仍在冻结快照内且尚未读取的公开文件；补证复用原调查/无工具综合会话、原截止时间和既有准入，
  新证据只把增量块追加到既有综合会话并受独立上限保护；消费标志在调用前写入稳定的 Work 会话命名空间，
  UUID 变化不会重放同一不可变 criterion 阶段，绑定错误或不安全存储会 fail closed。普通
  JSON/schema/coverage 修复不会触发补证，未知异常不重试。
- 宿主 run-json 的 legacy suite 使用隐式默认澄清比例时，原生强制公开复审可在已运行任务上跨过澄清软截止：
  仅当同一绑定下出现新的、已校验且绑定公开来源的 criterion 检查点并构成严格超集时，才再推进一个切片，
  每个有进展的窗口至多一次；绝对上限仍取原 purpose/window、原 cutoff、完成预留、下游检查与发布时间和
  原预算半程锚点的最早值，控制器阶段截止不变。显式 `--clarification-budget-ratio` 退出该延续并保持原软截止。
- 强制公开复审中，一条 criterion 的复审以结构化的 `unavailable` 结果和同一冻结快照的阶段回执证明其公开证据
  确实不可得时，只挂起这一条，其它 criterion 继续各自的生成、复审和检查点保存。补证来源已封闭时，挂起记录连同
  原始要求与原因持久保存在本 Work 的规划断点中，后续调用对同一输入不再派发，输入改变才重新派发。一条
  criterion 自己的原生调用执行失败（证据目录位于该 criterion 自己的原生根下，且不是超时、预算、配置或协议错误）
  时同样只挂起这一条且不持久保存，后续调用会重新询问；同一次复审中后续的这种失败，只有在上一次之后另有原始
  criterion 新完成经复审的检查时才同样挂起（缓存命中和同一失败的再次询问不算新进展），否则不再视为局部，按共享
  失败立即结束整组，已有的各条原始执行失败一起参与终态选择，结果不取决于哪条先发生。超时、预算耗尽、停止、
  完整性与存储失败也照旧立即结束整组。只要还有 criterion 缺少已复审检查，完整契约就不算完成，各通道结束后
  复审以原始失败关闭。
- 强制公开复审未能完成并关闭时，`lh.finished` 的 `public_review` 块只携带原始 1-based criterion 序号、
  generation/review/aggregate/unknown 阶段、封闭的停止子类、已完成/必需数量和补证指标；不输出
  `criterion_id`，也不包含模型理由、路径、命令、文件内容、凭据或逐步推理。

使用 `--work-id` 与 `--expected-revision` 可以续跑已保存的原生 suite Work。
如果当前候选有符合条件的公开检查失败，控制器会把用例、检查点和复现方法交给
后续实际运行的 Worker、Planner 和独立 Reviewer。各角色沿用原 Goal Contract
和验收项 ID。新 Work 从自己的证据开始。

共享恢复逻辑支持由调用方确认旧执行器已停止并已切换会话的情况。重试前会校验
已封存的 P0 和中断的 P1 操作，并恢复原截止时间与连续停滞记录。持久会话切换由上游
external driver 管理。普通原生续跑遇到未封存的 P1 时会报告中断，供调用方检查。

## 入口

不带 `--lh` 时，`jiuwenswarm` 与 `jiuwenswarm-process` 的行为完全不变。带上
`--lh` 时，两个入口都在原有参数解析之前转到本控制器：

```bash
jiuwenswarm --lh "修复 issue #123" --cwd /path/to/repo
jiuwenswarm-process --lh --task task.md --cwd /path/to/repo --verify "pytest -q"
python -m jiuwenswarm.lh --task task.md --workdir /path/to/repo --output /tmp/lh-out
```

### 与 `--run-json` 组合（Beacon `JIUWENSWARM_EXTRA_ARGS`）

```bash
jiuwenswarm-process --run-json /tmp/jiuwenswarm_run.json --lh [控制器参数...]
```

- run JSON 提供题目（`input`）、工作区（`workspace.cwd`）和可选的 `timeout_seconds`（无显式
  `--budget-seconds` 时作为控制器/模型预算和 accepted 发布时钟，但不是 partial 发布的 hard 上限；
  有显式 CLI 模型预算且无宿主时 JSON 不改变该预算；显式宿主上限生效时，更早的 JSON timeout 仍是
  accepted 与 partial 共同的 hard 上限）；`--lh` 之后的参数配置控制器，如 `--verify`、`--control-profile`。
  不能再给 prompt、`--task`、`--cwd`；未知参数、`mode` 非 `agent.code.normal`、带
  `session_id`/`model`/`output_schema`/`host_tools` 时，输出 `failed` 的 `result` 记录并以 2 退出。
- 控制器在工作区的私有副本里运行，`.pact` 账本和角色 worktree 不进入原仓库；结束后只把导出的
  候选补丁写回原工作区，由调用方采集 diff。对已验收的候选，写回前核对工作区仍与 S0 或候选一致，
  写回后逐项核对文件内容、可执行位和符号链接目标。子模块检出按私有副本记录的文件逐项核对，调用方索引中的
  gitlink 本身不算差异。Git 检出时会转换的文件（例如 `.gitattributes` 以 `eol=crlf` 检出的文件），除与 blob
  逐字节相同外，只接受 Git 为该 blob 检出的字节；其余改动（包括只改换行）仍算差异。`lh.finished` 事件的
  `verified_workspace_tree` 字段记录核对通过的 Git 树。
  候选新增的文件在调用方已存在时，发布器会比较内容、类型和可执行位。相同的文件可原样保留，
  符号链接按链接目标比较。其余补丁通过 Git 预检并写入后，发布器才根据完整候选树记录交付。
  强制公开复审被关闭时，同一事件另带 `public_review` 块，包含固定基线键（schema、阶段、停止子类、
  原始序号、完成/必需数量和补证计数）并可能带有可选诊断。该块不输出 `criterion_id`。强制公开复审
  未关闭时，同一条 `lh.finished` 事件省略 `public_review`，但仍可能带有 `runtime_error_category`。
  工作区已包含相同候选时直接返回，部分候选仍可导出供外部评分，`verified_workspace_tree` 为 `null`。
- 标准输出仍是机器协议 JSONL：启动时一条 `lh.enabled` 事件（启用证据，含 workflow、预算、
  控制器输出目录），结束时一条 `lh.finished` 事件（stop_reason、应用的文件），最后一条
  `result`，其 `usage` 为全部原生 worker 调用的 `usage.json` 之和。
- 退出码：0 已应用候选；4 无可导出候选；3 控制器内部失败；1 未发布 selection；5 补丁应用失败。

### 宿主截止时间与 run JSON 预算

run JSON 的 `timeout_seconds` 是控制器/模型时限：无显式 `--budget-seconds` 时它决定模型预算，并作为
accepted 发布的截止时钟；单独使用时它不是 hard 上限，因此控制器晚返回后，已封存的 partial 仍可实际写回。
run-json 专用参数 `--host-timeout-seconds` 与可选的绝对 `JIUWENSWARM_HOST_DEADLINE_UNIX` 才是 hard 上限。
它们都从一次性入口起算；存在宿主时，更早的 JSON timeout 会与宿主上限取最早值，并作为 accepted 与 partial
共同的 hard 上限。硬截止时间取生效上限的最早值，不随 `--budget-started-at-unix` 移动，arena/资源准备耗时
也计入其中。

没有绝对计时器的宿主应把相对预算作为额外 CLI 字符串传入；例如宿主允许的墙钟预算为 10200 秒时：

```bash
jiuwenswarm-process --run-json /tmp/jiuwenswarm_run.json --lh --host-timeout-seconds 10200
```

掌握真实墙钟的宿主也可以提供绝对 Unix 时间戳：

```bash
JIUWENSWARM_HOST_DEADLINE_UNIX=1767225600 \
  jiuwenswarm-process --run-json /tmp/jiuwenswarm_run.json --lh
```

控制器/模型预算单独计算：显式 `--budget-seconds` 优先；否则在 run JSON `timeout_seconds` 是唯一提供的
时长时使用它（包括长于 benchmark 隐式默认值的情况）；否则使用既有工作流默认值。无宿主时 JSON timeout
只约束控制器和 accepted 发布时钟，不是独立 hard bound；显式 CLI 模型预算仍优先于 JSON timeout。有宿主时
真实上限仍相互约束：CLI/模型预算可以比硬上限更严格，但永远不能延长硬上限，JSON/宿主硬上限也不会因更长
的 CLI 预算而放宽。存在显式宿主上限时，控制器会在硬截止前保留一段有界
`finish_grace_seconds(hard_duration)` 供导出；若显式模型预算本来就在该保留点之前安全结束，则不再缩短。
没有显式宿主上限时，unhosted 的 JSON-only/默认预算保持原有精确值；该参数只在 run JSON 入口接受，直接的
`--lh` 不接受。

`--deadline-only-turns` 下，显式 `--turn-timeout` 必须等于原始未裁切的任务时长（显式
`--budget-seconds`，否则 JSON-only 的 `timeout_seconds`）。仅当该值匹配且宿主收紧有效预算时，入口才把
turn timeout 同步为收紧后的模型预算；不匹配会在创建 arena 前返回 `INVALID_ARGUMENTS`，未显式给出
turn timeout 时仍按原规则推导。

非法、非有限、无法表示为 UTC 时间或已过期的时间值会在准备 arena 前返回 `INVALID_ARGUMENTS` structured
result。显式存在但为空的 `JIUWENSWARM_HOST_DEADLINE_UNIX` 按非法处理（fail closed），而不是当作未设置；
非法或超出标准 Unix epoch 可表示范围的值也不会回退到其它预算来源。毫秒级 epoch 会因超出可表示范围而被
拒绝。arena/资源准备完成后、控制器启动前还会再次检查是否过期。

只有存在显式宿主上限时才增加时钟字段。此时 `lh.enabled` 与 `lh.finished` 会报告具体的有效控制器
`budget_seconds`、`budget_source`、模型截止 `deadline_unix`、最早的 `hard_deadline_unix` 及其来源、
显式 `host_deadline_unix` 和 `publish_reserve_seconds`。当控制器截止取
`min(model, hard - reserve)` 中的宿主保留点时，发布获得完整的端到端硬窗口（accepted 与 partial 一致）；
只有显式模型截止早于该保留点时，才沿用更早的模型窗口，accepted 时钟绝不会被延长。没有宿主上限时机器
输出保持原形状；此时显式 CLI 预算优先，run JSON `timeout_seconds` 仅在无显式 CLI 预算时作为控制器预算和
accepted 发布时钟，partial 发布不受该 JSON 时钟的 hard 约束，控制器晚返回后仍可写回。

截止检查是协作式的：发布在每次 Git/文件操作前后采样时钟，不会抢占已经阻塞在内核中的文件操作。该操作
返回后若已超过适用截止时间，结果会被拒绝，不能据此完成发布或验收；已经开始的 apply 也可能只留下部分
写入。只有在核对成功后才记录发布证据，失败、超时或取消时仍整键省略 `publication`。

发布函数完成对调用方工作树的真实核对后，`lh.finished` 可能增加 `publication` 诊断块：`selected_tree`
是已核对的选中树，`has_task_changes` 表示该树是否不同于 S0。该块只在核对成功时出现，绝不从
`applied_files` 推断任务是否有改动——幂等候选可能已经存在，因而返回空的 changed 路径但仍有任务改动。
partial 候选的 `verified_workspace_tree` 仍为 `null`，也不会被标记为已验收；核对失败、超时或取消时整键省略。

控制器以内部失败结束，且能导出的唯一封存候选与 S0 完全相同时，没有可交付的改动：`outcome.candidate_available`
为 false，不执行发布，`publication` 整键省略，退出码仍为 3，`selection.json` 的 `export_status` 为
`exported_without_task_changes`。已封存且不同于 S0 的候选在失败停止时照常发布；非失败停止的行为不变。

`lh.finished` 还可能带有三个其它可选诊断，均使用封闭取值，字段不适用时整键省略。顶层的
`runtime_error_category` 仅在 `internal_failure` 为 true 且最先捕获的异常仍决定最终 `runtime_error`
时出现，其六个固定标签为 `pact_state`、`pact_contract`、`timeout`、`os_error`、`subprocess` 和
`unknown`。`public_review.cause` 给出所选复审失败的原因。`public_review.supplement_decision` 记录
针对所选原始 criterion 及其 generation 或 review 阶段作出的补证决定，若没有唯一选定的 criterion
和阶段，即使汇总的 `supplement_attempts` 非零也整键省略。`supplement_attempts` 和
`supplement_new_files` 汇总所有参与复审的通道。这三个可选诊断只披露固定标签，不含原始错误、异常文本、
模型文本、地址或路径。

保存候选之前，控制器按任务容器 cgroup 的内存余量做一次准入。准入因内存压力被拒绝时，本次保存尚未封存任何内容，
控制器仍独占该角色工作树：它最多等待 10 秒，且不超过当前模型窗口的剩余时间，期间只读取 cgroup 文件、不启动进程；
等待还会在硬截止之前、原预算的正常收尾预留（`--finish-reserve-seconds` 的默认值）开始处结束，即使选了更小的预留
也是如此，因为拒绝本身仍需在硬截止前完成清理和上报。同一预算回落到同一阈值以下后，按原条件重新准入一次。
内存回落不等于可以保存：结束等待的那次采样之后，以及重新准入返回之后，控制器都会重新读取停止请求、截止时间和
该操作的归属，全部仍然允许才交给 Core 保存。最后这次复查就是边界：在它之后才到达的停止请求，面对的是一次已经
开始的保存，与未经等待的保存相同。取消、模型窗口已结束、读数无法判定、限额发生变化，或压力持续到时限，仍以
`memory_pressure` 结束，与此前相同。角色不会被再次调用，同一候选也不会保存两次。若等待期间该 Work 的操作标记
已转给其他所有者，拒绝路径只释放自己的句柄，不改动该标记。

默认工作流为 `suite`：S0 → P0 → S0 上澄清/定位 → Goal Contract / Initial Plan →
P1 → 审查与修复循环 → 验收与交付，由 PACT Core 管理公开检查与接纳。各阶段
模型调用通过 `jiuwenswarm-process --run-json -` 进入原生机器接口
（`jiuwenswarm.long_horizon.worker.JiuwenWorker`）。

bounded 和 legacy 两条路径都会把可复现的公开命令交给 P1。由公开复审准备好的检查同时列出 ID
和目标准则。若 Core 已暂停同名检查，或当前命令与该准则已审过的方法不同，P1 会省略这条方法。
调用方提供的普通 `--verify` 命令标为 `supplied`，即使没有生成检查也会列出。宿主专用检查只标为
`host_only`，由 Core 执行。bounded P1 仍能看到公开失败断言，宿主传输地址和回执指针会被过滤。
两种来源共用一个长度限制，多行命令整条保留或整条省略，并给出省略数。
P1 可以在临时检出中复测。只有 Core 在候选上实际运行检查后，才会产生验证结果。

| 参数 | 默认值 |
| --- | --- |
| `--cwd` / `--workdir` | 当前目录（必须是 git 仓库） |
| `--output` | `$TMPDIR/jiuwenswarm-lh/<task-id>-<trial-id>`，必须在仓库外且为新目录 |
| `--worker-bin` | 与当前 Python 同目录的 `jiuwenswarm-process`，否则取 `PATH` |
| `--config-template` | 当前激活的 `config.yaml`；必须不含明文密钥（用环境变量引用） |
| `--budget-seconds` / `--timeout` | suite 48 小时，benchmark 1 小时 |

两种模式默认按原截止时间运行，实施轮数和角色调用总数均无默认上限。
`--max-stalled-turns N`（兼容拼写 `--max-turns N`）只限制连续无效的实施轮次。
例如，原有公开检查从失败转为通过，或独立审查确认剩余缺口减少，会把停滞计数清零，
并重新开放诊断和验收审查。相同的失败重复 N 轮后，控制器以
`implementation_stalled` 停止派发 Worker。换树、重复读取同一回执和恢复会话本身都不会补充额度。
累计调用、原截止时间以及调用方显式设置的 `--max-role-calls` 总开销上限保存在原 Work 账本里。

`--finish-reserve-seconds` / `--cutoff-at-unix` 绑定交付时间边界；
`--review-diagnosis-limit` / `--review-acceptance-limit` 设置审查熔断上限；
`--clarification-max-rounds` 限制无人值守下连续未解的问题轮次。待解决问题减少或修复通过检查会清零该计数，澄清时间仍受 `--clarification-budget-ratio` 约束。
`--early-audit-max-rounds` 限制早期验收后连续无效的覆盖修复轮次。新的进展会恢复审查和修复额度，替换已验收候选仍需通过公开检查和新一轮验收。
无人值守时默认按 suite 策略处理未决问题，`--allow-user-interaction` 保留人工答复等待。
`--no-dependency-materialization` 为 hosted native suite 关闭下文所述的离线 pnpm/npm 捕获与逐角色、逐验证物化；
benchmark、unhosted 和直接 `--lh` 不受影响。
`--lh-diagnostics-dir <目录>` 在运行结束时向该目录原子写入 `lh-public-review.json`（不超过 1 MB）：Goal Contract 的各条标准、
公开评审如何结束及模型给出的 unavailable 理由、每条标准的结局与公开检查数、supplement 补读的相对路径；不含 prompt、证据、文件内容、
命令输出或补丁。写入失败不影响运行，只体现在 `lh.finished.diagnostics` 中；不传时行为不变。
在 LH 的 `--run-json` 入口显式传入 `--debug`（同义参数 `--lh-debug`）后，才会在诊断目录下增量保存
`lh-research/`。Jenkins 的 `JIUWENSWARM_EXTRA_ARGS` 可在原参数后追加
`--lh-diagnostics-dir /logs/agent --debug`。单独使用目录参数仍只生成上面的轻量摘要。
单独开启研究日志时默认目录为 `/logs/agent`。普通模式的终端调试开关保持原有行为。

从子构建下载 `lh-research/manifest.json` 并按清单中的相对路径和 SHA-256 核对文件。
`candidates/index.json` 按保存顺序记录 P0、P1、修复和最终候选的树、检查点以及补丁哈希。
相同补丁共用一个文件，每次验证按当时的检查点独立记录。公开检查没有执行时结果为 `not_run`。
`verification/check-outputs.jsonl.gz` 中的输出按运行序号与检查结果关联。评审、归因拒绝、反例、
选稿、阶段耗时和异常仅根据实际记录导出。
逐次检查结果的 `command_sha256` 与归因记录使用相同算法。命令或输出经过脱敏时，
对应的 `command_redacted` 或 `redacted` 为真。仅在命令完整且未脱敏时重放。
控制器预算回执保存在 `review/role-costs.jsonl`。
原生 worker 写入用量回执后，`review/native-usage.jsonl` 逐次记录阶段、起止时间、退出状态和上报的
token 计数。缺失的计数保持未知。核算时将其与时间线的总量对照，避免与角色预算重复相加。

研究目录须在调用方工作区之外，每次运行使用独立目录。文件按阶段原子替换，清单最后更新。
提前终止时清单可能停在 `running`。总上限 50 MiB，单份补丁上限 8 MiB，单条输出流超过 64 KiB
时回退到回执尾部。清单记录截断、脱敏和写入错误。日志排除会话、环境字典和源码快照，
命中敏感信息规则或包含二进制内容的补丁会跳过。补丁和检查命令可能包含项目代码，仅限受控的研究归档。
诊断异常不参与验收或选稿。独立 verifier 的得分由外部评测报告提供。

`--dependency-parity verifier`（只在 hosted suite 下生效）把任务镜像原地安装的依赖树逐字节交给检查，与 verifier 运行补丁时使用的树一致：
不看布局与 lock，只要求每个外层 `node_modules` 是真实目录、其下没有入库文件、其中的每个文件和链接都被入库规则忽略（目录本身不必，
`git status` 不会列出它，例如 `**/node_modules/**`）；指向工作区内（包括 arena 所拷贝的调用方
工作区内）的绝对链接改写为指向检出中同一位置的相对链接，指向工作区外的（以及调用方的 `.git`、`.pact`）保持原样并记警告；候选自己的 `node_modules` 不阻止交接。默认 `lock` 仍先证明依赖树与入库 lock 一致。
Linux root 环境下可通过 `--reviewer-uid` / `--reviewer-gid` 配置专用 Reviewer 身份。

### Hosted pnpm/npm 依赖物化

仅批准的 native hosted suite（`--run-json` 且存在真实宿主上限、`--workflow suite`）会在 P0/P1 和公开检查中保留
离线 pnpm/npm 工具，同时避免被忽略的依赖树进入 Core。Core 启动前，控制器在不跟随符号链接的前提下扫描一次性
arena 中所有外层 `node_modules`。pnpm 工程只有每个 root 都具备被跟踪的 package manifest、是根
`pnpm-lock.yaml` 中声明的 importer、与已安装的 pnpm lock/metadata 一致，并且被仓库忽略规则覆盖时，整组
才会被接受。npm 工程只接受根目录唯一的 `node_modules`：根 `package-lock.json` 或 `npm-shrinkwrap.json`
（二者只能有一个，lockfile 版本 2 及以上）被跟踪，npm 安装记录 `node_modules/.package-lock.json` 中的每个包
都在被跟踪的锁文件中且版本（及来源、完整性值，若两边都有）相同，没有其它包管理器的锁文件或标记，并且被忽略规则覆盖。
另外接受两种布局，二者都只由入库锁文件决定预期的依赖树。规则 B：npm workspace 的锁文件在 workspace 包下安装了包
（`<P>/node_modules/...`）时，这些根也一并接受；锁文件中的每个安装位置、每个已安装包的每条依赖边（在锁文件内按 Node
的查找顺序解析，区分必需与可选，peer 按 `peerDependenciesMeta.optional`）、每个 workspace 链接和每个 `.bin` 链接都必须
与磁盘一致：必需边的落点已安装且版本满足声明的范围；根与各 workspace 的声明与锁文件源码条目相同；磁盘、安装记录与
锁文件按位置三方一致；磁盘上没有锁文件未列出的包，包旁边没有多余文件；每个 `.bin` 项逐字链接到所在 `node_modules`
中唯一提供该命令的直接子包的 bin 文件，且可执行（包自己的 bin 按 npm 的规则规范化后与锁文件比较：字符串 `bin` 以去掉 scope 的包名为命令名，
没有 `bin`（或 npm 会删除的空 `bin`，如 `{}`、`null`）时像 npm 一样递归展开 `directories.bin` 目录中的普通文件；该目录路径上有链接、两个文件争同一命令名时拒绝，目录不存在即没有命令；
任一侧无法规范化时不视为一致）。规则 D：pnpm 10、`nodeLinker: isolated`、lockfile v9、根目录没有
入库 `package.json`（入库 `pnpm-workspace.yaml`）的工作区，根 `node_modules` 必须是纯虚拟 store（只有
`.modules.yaml`、`.pnpm`、`.pnpm-workspace-state-v1.json`），其余每个根都是 importer；importer 链接、store 包及其依赖
链接、`.modules.yaml` 记录的私有提升链接和每个 `.bin` shim 都由锁文件与 pnpm 10 的 store 命名推出并与磁盘核对。
包名按每条入边绑定：普通说明符要求落点真名等于依赖名，只有显式 npm 别名（`npm:<真名>@<范围>`）才绑定到另一个真名，
按真名和范围核对；同一来源在多个字段声明的同名依赖各自成边、都要满足；npm 自己容忍的 peer 边（锁文件中没有落点或版本
不满足范围）只记录，锁文件给出的落点缺失时仍拒绝（否则会落到祖先的另一版本）；安装记录的版本与类型必须与锁文件一致，
每个 workspace 都要有根级链接，包目录内任意深度多出的 `node_modules` 判遮蔽；每个有直接子包的 `node_modules` 层都按
提供者推导应有的命令，`.bin` 目录缺失同样拒绝，只有未构建、且上层 PATH 中没有同名命令的 workspace 包命令可以没有
`.bin` 项；同一层有多个直接子包提供同名命令时，链接逐字指向其中任一个即可，最终文件必须真实位于所选提供者内，指向更深层
的包仍拒绝；链接还要求真实解析位置等于预期目标；`node_modules`
顶层以 `.` 开头的目录（运行器缓存，没有包名以 `.` 开头）照常复制并监控，以 `.` 开头的文件仍算遮蔽。
pnpm 用哈希缩短的 store 名、推不出的别名、固定语法（精确版本、`^`、`~`、比较符、交集、`||`、`x`/`*`、连字符区间；
从不调用项目自己的 `semver`；并集的每个分支先全部解析）之外的范围，以及写了绝对 `NODE_PATH` 的 pnpm 10 shim
（`pnpm_shim_absolute_node_path`：它指向调用方原始的树，不在检出内、也不受监控），都在支持范围之外；相对 `NODE_PATH`、
非 `node` 解释程序则直接拒绝，shim 的全部问题都记录，安全问题优先。
此前已支持的布局中，这些解析结论只记录（`resolution_warnings`，peer 警告在所有布局都记于此）不拒绝，只有锁文件声明的
workspace 链接执行新的链接契约。将被材料化的每个路径都必须被入库的 `.gitignore` 忽略（一次批量 `check-ignore --stdin -z -v -n`；匹配规则是
取反规则即「未忽略」，`info/exclude` 和用户级 excludes 不是合法来源）。否则整组拒绝，任何角色都不会获得工具。接受的 root 会移入控制器私有存储，仅在对应 P0/P1
调用期间私有复制到该 writer checkout，并在 Core 捕获候选前删除。捕获被跳过时会保留调用方受跟踪文件；
仅角色本地的依赖副本是可选的，调用方原始 checkout 不会被修改。依赖清单以紧凑 JSON 写入，写入前就按读取上限
（16 MiB）检查；超过上限的捕获会被跳过并把 root 放回 arena，不会出现采集成功、角色却读不了的情况。
清单与每个被捕获文件一样设为只读；任何一次 chmod 失败都记入捕获记录的 `seal`（`complete`、`failures`、
`failure_count`），不会被静默忽略。权限位不是硬边界：候选能以同一用户运行任意项目代码，真正的边界是进程身份与
文件系统。因此捕获记录同时带 `manifest_sha256`，即实际写出的清单字节的 sha256（另有 `basis: "tracked-lock"`
和失败时的封闭 `reason_code`）。控制器在内存中持有这个摘要，writer 复制、每次验证的检查包装器（经命令行传入）
和 baseline 观测都核对同一个值，从不以磁盘重读的结果自我认证。清单（`long-horizon/dependency-manifest/v2`）还带
`expected` 预期条目、依赖 `edges`、`bundled` 包与 `layout`，并把每个 identity 文件记为 `"<mode> <blob>"`，
Git mode 改变也算 identity 变化；v1 清单仍可读。

Core 每次公开验证都会从候选提交新建一次性检出，其中没有被忽略的依赖。只有当候选中被跟踪的 manifest、
锁文件与工作区配置逐个 blob 与捕获时相同，检查包装器才会在第一条检查前把私有依赖复制进该检出：目标必须空闲、
位于真实目录下且被候选自己的忽略规则覆盖，每个文件按清单的大小和摘要核对，失败时逐个删除已复制的 root 并确认
已不存在。候选改了 manifest 或锁文件时不复制，因为已安装的工具不再是锁定的版本。包装器只读一次清单：读出的字节
先按控制器给出的摘要核对，再解析，解析出的对象交给复制和监控，之后不再读取清单。每条派生检查的结果带
`dependency_handoff`：原有的 `status`（`materialized` 或 `skipped`）与原因不变，新增 `state` 给出下表中的细分状态。
复制的依赖属于被忽略文件，不会进入候选提交，Core 移除检出时随之删除。

| `state` | 含义 | 后续检查 |
| --- | --- | --- |
| （无 `dependency_handoff`） | 本次运行没有捕获 | 照常运行，无依赖 |
| `identity_changed` | 候选改了 manifest 或锁文件 | 照常运行，无依赖 |
| `occupied` | 目标或其父目录被候选内容占用 | 照常运行，无依赖 |
| `candidate_resolution_root` | 候选提交的 `node_modules` 位于某条已捕获依赖边的查找路径上（或清单没有完整的边集合） | 照常运行，无依赖 |
| `unsealed` | 检出不是封存的候选检出，拿不到可信的初始状态 | 照常运行，不交接 |
| `copy_failed_clean` | 未复制（目标未被候选规则忽略）或复制失败，清理后确认目标不存在 | 照常运行，无依赖 |
| `capture_invalid` | 摘要不符、清单不可读或格式错误 | **全部拒绝** |
| `copy_failed_dirty` | 复制失败且清理未确认 | **全部拒绝** |
| `materialized_watched` | 复制完成，全部材料化路径被候选入库规则忽略，预期条目核对通过，监控已建立 | 运行，受监控 |
| `materialized_unwatched` | 复制完成，但交接后校验失败或监控建不起来 | **全部拒绝** |

复制完成后、任何命令拿到副本之前，包装器在真实目录上按候选的规则批量查询全部材料化路径；未被忽略或规则不来自入库
`.gitignore` 时删除副本（`copy_failed_clean`，原因 `not_ignored_by_candidate`；删除无法确认则 `copy_failed_dirty`）。
随后按清单的预期条目核对副本：每个安装位置的 `package.json`、每个声明链接的目标逐字相同、每个 `.bin` 项解析到提供者
的可执行文件；监控每次复原后重做这项核对，writer 副本也做同样的核对。

检出自己的外层 `node_modules`（候选提交的内容）在检出封存后、复制之前记录初始状态。每条命令对它们（以及之后新长出的
根）的改动记入该命令结果的 `outer_root_residue`；第一条派生检查之前、派生检查之间和最后一条命令之后，先把检出放回候选，
再删除新增的、未跟踪且被忽略的条目，然后确认这些根与初始状态相同（目录只按 inode 和 mode）。supplied 命令之间仍共享
检出。初始文件记录大小、mode、inode 与时间，等长改写也可见。任何扫描、删除、恢复或确认失败都进入一个不可逆的完整性
失败状态，其后的所有命令（supplied 与派生检查）都以 `dependency_integrity` 拒绝。有交接的派生检查结果带 `acceptance_eligible` 与
封闭的 `acceptance_reason`：只有从受监控副本启动、没有改动安装放置的条目、外层根保持不变，且自身输出中有测试汇总
（Jest、Vitest、TAP / node:test、Mocha）并至少执行了一个测试（只计 passed、failed，skipped、todo、pending 不算）的检查，才可作为「交接的依赖执行到真实断言」的证据。

「全部拒绝」作用于本次观测的整个检查集合：任务提供方的 supplied 命令与派生检查共用同一检出，所以它们同样不启动，
每一行都失败并带 `dependency_prerequisite`（`dependency_integrity`，`value` 为 `not run`）。

复制完成后，包装器记下每个副本条目的 lstat 身份（内容或元数据改动会更新 ctime，替换会换 inode，增删条目会更新所在目录的
mtime）。每条派生检查结束时及下一条派生检查开始前逐项比对，只列出时间变化的目录：检查改动、删除或新增的条目写入该检查结果的
`dependency_residue`；改动或删除的条目按清单的大小和摘要从私有捕获重新复制，新增的条目（例如缓存）删除。复原不跟随
符号链接，不写依赖根以外的位置，因此每条派生检查都从捕获时的依赖开始，结论不随检查顺序变化。任务提供方的命令保持原有的
共享顺序，只在第一条派生检查开始前复原。无法复原时（例如捕获本身已与清单不符），之后的派生检查不再运行，结果为失败并带
`dependency_prerequisite`（`dependency_integrity`）；派生检查改动或删除了安装放置的条目（所声明依赖包安装位置内的文件，
或 `.bin` 项）后自身失败，也带此标记。依赖根下不由安装放置的条目（例如测试运行器每次运行都改写的结果缓存）同样记录、
同样复原，但改写它们不决定检查自身的结论：同一断言失败无论该文件捕获时是否已存在、写回的字节是否相同，都仍交回作者。
检查改动依赖后自身通过的结果保留原状，只以 `dependency_residue` 记录，由复审判断该方法。

派生检查失败时，若其命令直接或经其运行的 package 脚本点名了项目依赖提供的可执行文件（捕获清单中的
`node_modules/.bin` 项或 npm 锁文件中依赖包的 `bin`），而检查开始时和结束时该检出的各个 `node_modules/.bin`
都没有提供它（悬空链接不算提供），结果会带 `dependency_prerequisite`（`project_tool`）。退出码是 127
还是被包装成 1 都一样。命令按路径点名项目所声明依赖包安装位置内的文件时（npm 锁文件中的安装位置、根
`package.json` 的依赖或捕获清单中的包），例如 `node node_modules/<包>/bin/cli.js`，若检查开始和结束时该文件
都不存在，且候选的忽略规则把该位置排除在候选提交之外，也同样记录。同一文件写在由 shell 给出的目录之下时
（`"$PWD/node_modules/..."`、`"$(pwd)/..."`、`"$dir/..."`），按失败运行自己打印的内容判断，与目录的写法无关：
输出以绝对路径点名检出中该文件本身时，说明运行就在缺失的位置找程序，结果带同样的记录；输出点名的副本实际存在时
（例如从别处运行的工具的调用栈），不作记录；两者都没有点名时（例如检查丢弃了输出，或点名的只是别处同样不存在的副本），记录带
`"launch": "unconfirmed"`，表示工具是否启动未决，该失败同样不作为候选的证据。
带 `project_tool` 或 `dependency_integrity` 的失败按运行环境处理：不完整复审之后的反馈阶段、
完整复审之后的 P1 路由（`method_routing.method_diagnosis`）和交给后续 Worker 的回归记录（`regression_handoff`）
都用同一判断（`method_routing.recorded_environment`：只认结果为失败、退出码为整数且标记完整的行；行是否属于当前
候选与当前登记的定义，由各消费方照旧核对），不作为候选缺陷交回作者。P1 路由把它作为方法前提失败处理：先让复审修正方法并在同一候选上重验，仍只剩这类失败时以
`public_check_method_unresolved` 停止。检查自己装上了该工具，或缺失的是项目自身（根 package）应提供的可执行文件时，
都不在此列，仍是候选缺陷；已安装工具运行候选后出现的断言失败、候选漏交本地源码，也仍交回作者；
未声明的包、项目自己跟踪的依赖目录、经已安装链接解析到项目自身文件的路径同样如此。若工具确实从检出之外的副本运行、
经 shell 给出的目录到达、自身不打印任何路径，而检出又缺少该包，则记为未决，而不是候选的失败。

包管理器与环境配置（例如 `.npmrc`、`.env`）按名称排除，绝不读取、哈希或复制。全程不使用网络、不安装包、
不执行 lifecycle 脚本、不读取私有凭据。`--no-dependency-materialization` 会为 hosted suite 关闭整个特性，
包括捕获与阶段报告；`benchmark`、unhosted run-json 和普通直接 `--lh` 行为不变。

`lh.finished` 带封闭的 `dependency_capture` 块：`preflight_status`、`preflight_reason_code`、`capture_status`、
`basis`、`layout`、`roots_count`、`reason_code`。`capture_status` 每种情况都有取值：未启用为 `disabled`，
非 hosted 为 `not_applicable`，没有 `node_modules` 为 `empty`，其余为捕获自己的 `ready`、`skipped` 或
`rejected`。不包含路径、原因文本或 Git 输出。

### 依赖预检与普通运行路由

`--run-json … --lh` 只有一个外层入口：它记录一次起点时间，只解析一次 run JSON（在写任何记录之前确定 request ID，
输入里有就用输入的），只建一个预算对象，并统一持有标准输出、信号处理、日志和唯一的终止 `result`。随后按预检结果
分派给 LH 或普通单次运行；两者用同一个 writer 和同一份预算。

预检返回判定对象 `{status, reason_code, layout}`，路由只看下表：

| `status` | 例子 | 路由 |
| --- | --- | --- |
| `supported` | 根 pnpm、根 npm + 入库锁文件、规则 B（npm workspace 子根）、规则 D（pnpm 根目录无 package.json） | 否，跑 LH |
| `unsupported_layout` | `npm_untracked_lock`、`foreign_lock`、`npm_multi_root_independent`、`pnpm_no_root_manifest`（规则 D 超出支持的 pnpm 范围）、`range_unsupported`、`npm_alias_unsupported`、`package_manager_mismatch`、`npm_lock_v1` | **是** |
| `unsafe` | 只有 `install_drift`、`nested_install_record`、`root_not_ignored` 三个子码 | **是** |
| `unsafe` | 其他（标记有歧义、根下有入库文件、根是链接等） | 否，捕获会拒绝并由 LH 记录 |
| `resource` | 各类上限 | 否 |
| `inspection_failed` | Git 失败、读取失败、截止时间到、`worktree_diverges` | 否 |
| `invalid_arguments` | 控制器参数校验失败 | 否，由 LH 原样报错 |
| `not_applicable` | 无 `node_modules`、非 suite、显式关闭、平台不支持、非 hosted、stdin、`--control-profile bounded`、显式 `--work-id`、任何显式 `--verify`、`JIUWENSWARM_LH_ROUTING=off` | 否 |

预检跑完全部检查后按固定优先级汇总：`not_applicable` > 参数校验失败 > `inspection_failed` > `resource` >
不可路由的 `unsafe` > 可路由的 `unsafe`（`install_drift` > `nested_install_record` > `root_not_ignored`） >
`unsupported_layout` > `supported`。`install_drift`、`nested_install_record` 只在 npm workspace 域里判定；
同一布局有可路由的码（安装偏离或超出支持范围的布局限制，如 `pnpm_shim_absolute_node_path`）时，由安装状态推出的
`.bin`、遮蔽与链接发现按该码判定，计划外的安全检查、上限与读取失败不受影响。包内发布的测试目录（`test`、`tests`、`__tests__`、`spec`、`fixtures` 等）下的夹具 `node_modules`，在子树里没有 lock
安装位置、本身与其中的 scope 都是真实目录、其中没有 lock 出现过的包名（含 `runner.js` 这类文件形式、pnpm snapshot 中的 alias
与锁定的内建同名包）、入口（含 `exports` 通配、链接与包内子目录自己的 `package.json`）不指向该目录、包的其他源码也没有相对路径指向它时，只记警告
`nested_fixture_node_modules`（包内名为 `node_modules` 的链接即使悬空也参与判定，链接形式的子目录 manifest 使其不算夹具，
夹具内更深层的每个 `node_modules` 同样须满足以上条件）；
交接的 workspace 命令文件在每个恢复边界与每条派生检查启动前按提供者、真实位置与内容核对，命令所在目录到其包之间的 `node_modules`
也计入交接前的候选根检查（交接前按副本放置后的文件系统解析命令路径：副本内的分量读清单，其余读候选检出；一条路径最多跟随 40 个
链接，超过上限或 Node 与系统解析到不同文件时，候选的任何初始根都阻止交接）；
可由 lock 与入库 manifest 判定的 workspace 声明错误使用独立的 `workspace_declaration_mismatch`，从不折叠；pnpm 包自己的 bin 可以出现在
它自己的 `node_modules/.bin`。多个独立 npm 子项目（根目录可以有一个不涉及任何子项目的 npm lock）只做通用安全检查。正式捕获在同一组发现上
按同一优先级给出原因。

进入布局检查之前，先对选项副本执行控制器完整的 `BenchmarkArguments` / `BenchConfig` 校验（不建目录、不写任务文件）。
预检读的是调用方 HEAD，而 LH 实际从工作区副本新建的 S0 出发，所以可能路由的结论还要证明两边一致，否则判为
`inspection_failed`（`worktree_diverges`）：工作区是仓库根；一次读出的全部 Git 配置记录中 `core.autocrlf` 只能为
`false`，没有 `core.eol`、`core.attributesFile`、`attr.tree`、`init.templateDir`、`include.*`、
`includeIf.*`，用户级 attributes 与仓库 `info/attributes` 没有有效规则；manifest、锁文件、
`.gitignore`、`.gitattributes` 在磁盘（不运行 clean 过滤器的 blob）、索引与 HEAD 三处相同；依赖根下没有索引条目；
磁盘上未入库的 manifest/锁文件与依赖根下的全部文件都被忽略；按新仓库继承的 excludes 文件（只看 system、global 作用域，
否则为 XDG 默认），已入库的相关文件不会被忽略（或已在调用方强制加入集合中）；每个根内的符号链接都是相对的且不离开工作区；只靠 `info/exclude` 或用户级 excludes 才被忽略、因而新仓库的
`git add -A` 会多收录的文件（只用入库 `.gitignore` 的 `ls-files --others` 减去调用方视角的结果）不在依赖根下，也不是
manifest、npm/pnpm 锁文件、workspace 文件或规则文件（其他包管理器的锁文件只会让捕获更倾向拒绝，允许）；忽略与属性的
答案在 `core.ignoreCase` 为 true/false 时相同；这些入库文件没有 `filter`、`ident`、`working-tree-encoding`，带 `text`、
`eol`、`crlf` 的文件磁盘字节里没有 CR（入库时只把 CRLF 规范成 LF，没有 CR 就是恒等）。

预检耗时计入同一预算。路由时先写一条 `lh.routed` 事件（封闭字段 `decision`、`stage`、`status`、`reason_code`、
`layout`、`roots_count`、`controller_rev`），stderr 另留一行说明，然后在同一 JSONL 流中运行普通单次运行；其主截止为
`min(模型截止, 硬截止 − 35 秒)`（模型截止保留调用方起点之前已用掉的时间），每一步清理不超过距硬截止的剩余时间。
预算在预检期间耗尽时以 `timed_out` 结束，不启动模型。`lh.enabled` 之前失败的启动，其 `result.error.details`
在原有内容之外加入封闭的 `preflight_status` 与 `startup_failed: true`。输出中断时不重试、不再写入，以非零码退出。

## MemGraph（默认关闭）

原 ContextGraph 集成已改名为 MemGraph，默认关闭：

- 控制器侧：只有同时提供 `--memgraph-command` 与 `--memgraph-receipt` 才启用只读
  语料查询；未配置时记录为 unavailable。
- 原生 worker 侧：只有设置 `JIUWENSWARM_MEMGRAPH_ENABLED=1` 并提供
  `MEMGRAPH_HTTP_URL`、`MEMGRAPH_EXPECTED_RECEIPT_SHA256`、`MEMGRAPH_EXPECTED_CORPUS`
  （以及调用 journal `MEMGRAPH_CALL_AUDIT_PATH`）时，才注册
  `jiuwenswarm.long_horizon.memgraph_mcp` 只读 MCP。

## 从 PR 安装

在本分支根目录使用 Python 3.11–3.13。WorkSwarm 随仓库提供 [PACT Core WorkRuntime 源码](../pact_core/)。默认的 `suite` 和原始任务 `benchmark` 都导入这份源码。快照过滤器需要的 `pathspec` 已纳入默认运行依赖；安装时无需 extra。`lh` extra 名称保留为兼容别名。完整审计范围与条件可选依赖见 [运行依赖检查](DEPENDENCIES.md)。

```bash
uv sync --frozen --no-dev --no-editable
uv run --no-sync jiuwenswarm-process --lh --help
uv run --no-sync python -I -m jiuwenswarm.lh.initialization_smoke --check-native-imports
```

初始化 smoke 使用临时 Git 仓库和非空 `.gitignore`，通过真实控制器、WorkRuntime 与原生快照实现完成 S0，在 P0 前停止，并禁止模型 worker 执行。它不需要 pytest 或开发依赖。可用 `--output /path/to/fresh-directory` 保留检查报告和 `selection.json`。该检查覆盖初始化，不代表模型执行、完整工作流或外部评测通过。

`--check-native-imports` 另在隔离子进程中用包内完整配置执行原生预检：按 Beacon seed 规则准备独立的数据目录，调用真实 `JiuwenWorker.run()`，分别验证可写、只读和禁用工具的角色配置隔离及请求 schema。检查在原生启动边界硬停止，不启动模型进程；环境变量名称保持原样。随后检查原生日志／状态目录和 Process CLI runtime 导入。全程禁止网络访问，保留配置快照、请求和 JSON 诊断；任一步失败或超时都会让整个 smoke 失败。

CI 在全新 Linux/Python 3.11 环境中按上述默认生产安装方式安装，再从源码目录之外、禁用网络的容器运行 smoke，避免开发依赖或源码路径掩盖安装缺漏。

默认配置的 `browser.decision.api_key_env` 填写环境变量名。OpenRouter 使用 `OPENROUTER_API_KEY`，TypeSafe 使用 `TYPESAFE_API_KEY`，共用主模型密钥时可填 `API_KEY`。密钥值由运行环境提供。

离线部署若使用 `--no-deps` 手动配置依赖，可用下列命令从仓库安装 `pathspec` 并核验 SHA-256。正常默认安装不需要此附加步骤。

```bash
python -m pip install -r jiuwenswarm/lh/requirements.txt
```

## 从单个 WorkSwarm wheel 安装

`uv build` 生成的 WorkSwarm wheel 和源码发行包均包含 WorkRuntime 的 Python 文件、角色配置和仪表盘资源。如果已有 JiuwenSwarm 基础依赖，下面的命令可用单个 WorkSwarm wheel 完成离线安装。解包步骤为 pip 提供内附的 `pathspec`。

```bash
python -m zipfile -e workswarm-0.2.5b1-py3-none-any.whl unpacked
python -m pip install -r unpacked/jiuwenswarm/lh/requirements.txt
python -m pip install --no-index --no-deps --force-reinstall ./workswarm-0.2.5b1-py3-none-any.whl
jiuwenswarm-process --lh --help
```

从旧的 `python -m jiuwenswarm.long_horizon` 迁移时，用 `jiuwenswarm-process --lh --workflow suite --task task.md --cwd /path/to/repo` 启动新 Work。运行原始任务流程时将 `suite` 改为 `benchmark`。[Core 版本、来源和源码校验值](SOURCE.json)

## 未变更草稿重试（可选）

`--retry-unchanged-draft` 默认关闭，仅对 `Code` 配置生效。开启后，若首次 P0 已完成并封存，
其候选树与冻结的 S0 完全一致，没有已通过或已选中的公开检查，也尚未进入澄清、审查、验收或
交付，则允许在澄清前再执行一次未变更草稿重试。该重试最多一次：第二次草稿无论是否修改树，
都不会再次触发；已有澄清尝试（包括 partial/exhausted/failed 公开证据）也会阻止重试。

重试不会购买新窗口。它复用首次 P0 准入时记录的原始绝对 purpose deadline，覆盖准备、封存和
公开检查；不会采用 bounded 阶段在原配额耗尽后回退到的 Worker deadline。若该边界已过，或剩余
时间不足 `min(60, max(1, turn_timeout_seconds))`，则跳过。原始 P0 回执、快照和原始进度保留在
重试标记中；若第二次草稿已保存但尚未封存，恢复时先封存并终结该标记，不会重放外部调用。
默认关闭时冻结输入不变，旧 Work 的配置字节保持不变。

## 公开检查的执行环境

宿主托管的原生套件自动生成公开检查时，会在启动进程的 `PATH` 中查找一组固定的工具名。
各条标准的生成和独立复审共用同一次查询。只查绝对路径，跳过相对目录和空条目，并在结果中标注查询范围。
查询过程不执行工具，也不连接服务。复审会从启动步骤检查到第一个行为断言，核实可选工具和服务依赖。
用户指定的命令、项目本地工具和有条件的备用路径仍可使用。检查须保留所要求的 API 行为和
服务提供方语义，环境启动失败不能算作通过。

开启研究日志后，`verification/runtime.json` 记录查询状态、找到和未找到的工具名。
逐条检查结果的 `runtime_mentions` 只列出命令中提到且查询未找到的工具名，并标记可能的服务引用。
有备用路径或仅使用示例地址的检查也可能触发提示。无论是否开启调试，公开检查的提示词和检查点
标识都使用同一份查询结果。

## shell 无法读取的公开检查

每条已登记的公开检查都是一条命令行：Core 的检查运行器用 `/bin/sh -c` 启动它；用 shebang 或 `pipefail`
前导声明 Bash 的命令由 suite 交给 `/bin/bash`。原样交给 shell 的其它运行时脚本（例如 JavaScript 或 Python
源码）在任何候选上都会停在 shell 的语法错误处，到不了它要断言的内容。这样的检查不用于返修，也不用于选稿：

- 生成：每次公开验证合成（每条准则的生成与独立复审）都让登记可能选用的 shell 只读取、不执行每条命令（`-n`）。
  所有这些 shell 都无法读取的命令作为校验错误退回同一合成会话，附上 shell 自己的第一条诊断，并提示在命令行上
  启动运行该脚本的程序（例如通过 here-document 交给它）。沿用普通的修复轮次；轮次用尽时该准则不完成复审
  （`native_repair_exhausted`），此前已复审准则的检查保留，该准则保持待核。
- 执行：派生检查启动前，Core 检查运行器的包装层先让运行它的 shell 只读取同一文本（`-n`）。shell 拒绝读取、
  且检查随后以同一状态和同一诊断失败时，结果记录 `method_prerequisite`
  `{"kind": "shell_syntax", "value": <shell>, "diagnostic": ...}`。这覆盖任何途径登记的方法：P1 或 benchmark
  角色的 `<pact-checks>`，以及本版本之前复审的检查点。与其它方法前置条件一样，这一行不是候选的证据：反馈阶段
  记为 `environment`，既不交给作者，也不用于选稿；Worker 路径上交给诊断复审，由它修订或暂停该方法，未变化的候选
  在下一个 Worker 之前用修订后的方法重新验证；只剩这类失败时以 `public_check_method_unresolved` 停止；回归交接
  不纳入这一行。
- shell 能读取的命令无论其启动的进程如何结束，都保留自己的结果：断言进程自行以状态 2 退出、解释器报告的候选
  自身语法错误、普通 shell 断言、包装解释器的 shell 脚本，都照旧判定。不从输出文本猜语言，也不给命令自动套
  解释器。每一行恰好都能读作 shell 命令的脚本（例如只有 `import` 和 `assert` 语句）失败于命令查找，shell
  无法把它与候选应交付却缺失的程序区分，仍按候选失败处理。

## 公开复审未完成时的检查反馈

宿主 run-json 的 legacy suite 由原生插件执行强制的完整公开复审。只要有一项准则无法复审，复审即关闭，
Work 回到 `p0_saved`，本次调用交付已保存的首稿。此前已经完成严格复审的准则各自留下了可执行的检查，
原始预算往往还有剩余。此时控制器默认执行一个反馈阶段：

- 只使用本 Work、本次输入中仍能自证的已复审准则检查点。检查按完整复审发布时的名字
  （`suite-ac<序号>-check<n>`）注册为 Core 的待定检查，由 Core 在候选检查点的独立检出中执行，
  不生成、修补或推断任何检查，也不发起模型调用。未复审的准则保持待核，Goal Contract 和任务要求不变。
- 同一候选至多观测两次。两次都通过记为 `passed`；两次都失败且症状相同记为 `reproduced`；两次都失败
  但症状不同记为 `inconsistent`；一次通过一次失败记为 `unreliable`；检查运行器记录了缺失的前置条件
  （运行时工具、shell 选项、临时目录、shell 无法读取的命令、检出中缺少的项目依赖工具）或命令未能启动记为 `environment`；
  截止前未能跑完记为 `not_run`。
  症状按退出码和两路输出比较，比较前只屏蔽已知在同一失败的多次运行之间必然不同的文本：所有行中本次检出的目录名和
  临时目录下的目录名，以及整行可确认是测试运行器自身耗时报告的行中的时间（pytest 的 `=== 1 failed in 0.12s ===`、
  unittest 的 `Ran 1 test in 0.001s`、Node 的 `duration_ms`、Jest 的 `Time:`、Vitest 的 `Duration` 与 `Start at`、
  带状态标记和 `(12 ms)` 的用例或文件行、go test 与 cargo test 的汇总）。其余文本不论是否带引号都按原样比较：
  别处的时长、时刻或十六进制值，包括多行差异中的行（如 `+   color: 0xff2200,`），可能就是被断言的内容，产品无法
  把它与检查自己打印的文本区分，两次运行在此不同即记为 `inconsistent`，并把每次运行都给作者看。运行器在 12,000
  字符处截断的输出若含换行，只比较截断点之后的完整行；不含换行的单行按原样比较。原始输出字节不必相同，同为退出码
  1 的两条不同断言也不算同一失败。
- 每次运行还在私有回执中记录这条命令本身（安全摘要）、工作目录语义、是否启动进程、框架是否启动、是否完成收集、实际
  执行的用例/断言数量、退出码、脱敏后的首因和最终摘要，以及有界长日志对应的完整私有证据引用和定位；公开投影和模型
  只能看到计数与封闭标签。只有输出明确给出阶段、前置条件证据证明命令未启动、或命令本身是内联断言程序且退出码就是
  断言结果时，才记录该阶段；其余一律为 `unknown`。测试运行器退出 0 但零用例、全部跳过或完全没有执行断言时记为
  `unknown`，不能当作 `passed`；仅 shell 启动不等于测试启动。运行器既可由命令词识别，也可由该次运行自己打印的运行器
  报告（`Ran N tests`、`collected N items`、TAP 计数）识别，所以由内联程序启动的运行器同样按它报告的用例数计，全跳过
  或零用例仍是 `unknown`，程序里用例体为空时报告的通过同样如此。
- 记录把三件事分开：命令是否运行、以什么状态结束；框架是否报告了用例；以及这条检查究竟有没有测到行为
  （`verification_observed`）。只有第三件成立，退出 0 才算 `passed`。命令本身就是整段内联程序（heredoc、`-c`、`-e`）
  时，按它实际是的程序读：顺序执行到的 `assert`，或把自身比较结果作为退出码的写法（`sys.exit(0 if ... else 1)`、
  `if ...: sys.exit(2)`），都是这次运行必然执行的检查；而注释里、打印字符串里、没人调用的函数里、或只是被某个条件
  守着的断言都不算。无法读取的程序（别的运行时、`assert` 被 `-O` 编译掉、文本先被 shell 改写）只在其退出码来自自身
  比较时才算。只运行了检出里某个程序、或只输出文字的命令没有可指明的测量，记 `unknown`；而 `test -f`、文件比较、
  编译/构建、以及只问工具自身版本的启动检查，仍以自己的退出码证明它本来要检查的那次操作。属于哪一类只看 shell 实际
  返回状态的那一步真正执行的词——它的程序名以及该程序需要的子命令/旗标——绝不看某个词里带的文本：`printf "gcc
  --version"` 并没有运行编译器。shell 自己做出的比较以 0 表示条件成立、1 表示不成立，1 就是这条检查的失败；其它状态
  是该程序根本没做出比较，不算断言结果。这类命令除非本来就写了打印，否则不会输出操作数，这里也不编造：回执只记下
  比较返回 1、且没有展示操作数。未记录命令的回执按原样读取。旧回执缺少这些字段时仍按原分类读取。
- 对未通过（`failed`、`environment`、`unknown`）的检查，本阶段把**同一条**已注册命令在冻结基线上再跑一次：基线是本
  Work 初始化时封存的 S0 检查点，由 Core 自己的 `verification_worktree` 在原工作区仓库里检出（先用 Git 核对该提交的
  树确实等于阶段记录冻结的树），再由 `pact_core.verification.run_verification` 执行——与候选同一个入口、同一种一次性
  分离检出、同一组受控 `PACT_*` 产物。清单直接复用候选清单自己的 `checks` 数组（逐字节、保持顺序），所以每个上游
  supplied 检查和其他已注册方法在两边都排在被比较项前面；命令行复用候选实际观测到的 `command`，只替换私有清单路径
  和其摘要，解释器、包装器、运行器和已捕获依赖参数都是同一批词。
- 两边是否可比，只看各自回执而不靠约定：注册定义与命令词的摘要、共同运行器入口在启动每条检查时写下的回执（该检查
  自己的启动目录、它确实是该清单提交的干净分离检出、交付变量名的摘要与交付配置的摘要、被按名扣留的凭据类/Git 重
  定向计数、按角色核对过的每轮 `PACT_*`），以及各自核实的依赖捕获与交接状态。进程没有真正启动的检查没有回执，不拿
  别的检查或运行开始时的状态替代；两边都读不到依赖捕获不算等价。任何一项不等价时记 `not_comparable` 与 `unknown`，
  不据此归因。共同运行器入口对两边的检查子进程交付同一份受限配置（按名去掉凭据类变量和会把 Git 指向别的仓库的变量，
  `GIT_CONFIG_*` 作为整体交付），它不改动本进程环境，所以不影响同一控制器里的其他 worker。
- 比较只回答“这一版是否改变了行为”：基线能进入真实测试而候选在测试前失败（导入、编译、框架启动等），是实证的启动
  退步，直接把证据交给作者返工；基线通过而候选到达并失败于自己的断言，是一次被见证的行为改变，它可能正是任务要求
  的改动，所以要由语义判断来定向；两边在测试前以相同症状失败，或两边有相同的既有断言失败，优先归为方法/环境。
- 程序采集的事实不回答“这条断言是不是公开要求的义务”。所以在 Core 的结果行与作者路由之间，本阶段用 LH 既有的只读
  审查角色（现成的侧调用、准入和预算）就同一候选的全部真实断言失败批量提问一次：审查方看到原始任务与显式约束、该
  检查自己的准则原文、准确命令、脱敏有界的失败摘录（含实际记录到的预期/实际）、以及已有对照与其可比性。回复只能在
  封闭集合里选路由（`author_defect`、`check_beyond_requirement`、`insufficient_evidence`、`not_observed`），义务必须
  逐字引用公开文本的完整子句（原始任务或显式约束；由要求派生出的准则只是线索，单凭它不足以要求改产品），观察必须
  逐字引用该检查自己记录到的输出。没有判断、超时、引用不存在、路由形态非法、对不上检查或超出批量的，逐行拒绝：原始
  红灯按原样保留，归属为空，既不算通过也不触发业务返工。模型不能伪造运行事实、改写原要求或宣布验收通过；一次提问
  按证据缓存，重入和时间都不会再问。
- `author_defect` 把失败连同准确复现命令和实际记录到的预期/实际交给作者，即使基线同样红、缺基线或对照暂不可比；
  `check_beyond_requirement` 把它从作者路线上取下，记为“方法待修”（公开计数 `method_pending`），命令保持注册、草稿
  保持未验证，绝不要求作者去迎合检查。缺 Chromium 之类根本没测到功能的失败不会进入语义提问，也不会据模型推测让
  作者改业务代码。
- 没有任何可执行测试/断言证据的全部检查都受阻时，停止标签为 `verification_blocked`，公开计数保留 `environment`/
  `unknown`/`method_pending`/`not_run`，绝不把该候选标成通过；部分检查通过、部分受阻时保留部分覆盖并同样报告受阻。
  存在真实 `reproduced`/`inconsistent` 失败时优先把真实证据交给作者返工，受阻项继续在“不可结论”中展示。同一候选、
  同一命令、同一环境/证据已经诊断过且没有新的可执行证据时，时间和重入都不再触发第二轮诊断。
- 只有当某条检查自己的运行记录显示它缺少的条件已经被放回（同一检查在该次或其后的运行里记下恢复了控制器捕获的依赖
  副本）时，才用同一批已审命令再观测一次，而且实际只再执行一次；别的检查的恢复不算它的证据。该次尝试在运行前就记为
  已消费，所以中断、重入和再看都不会重复；因预算或停止而没跑则不算消费，留给后续调用。新证据决定了先前无法决定的
  检查才采用这次观测，否则记 `unchanged` 并报告受阻。
- 恢复必须是同一件东西。前置证据指名一条捕获路径时，只有同一条路径被放回才算修复。指名的是一个工具时，依据是放回
  这次运行自己在检出里的解析结果：放回副本之后，它按 shell 的方式查项目声明的工具——`.bin` 目录里的条目，沿链接一路
  解析，最终要落在一个存在且可执行的文件上——并记下此刻能启动的名字（`tools`）。任何路径都不作为该事实：`alpha-helper`、
  另处的 `alpha.txt`、该工具自己包里的其它文件（`package.json`、`README.md`、源码）、别的包里的 `bin/alpha.js`，以及
  目标仍然缺失的链接，都没有让这个名字变得可启动。缺少放回路径或缺少这次解析记录的回执，不算对该条件的恢复。检查自己
  新增的文件不是捕获的条目，清理时删掉它并没有把任何东西放回，所以只按数量记录，不作为恢复证据。
- 本轮子集的决策点是：对本次调用将要交付的稿件，首次观测到每个已注册检查都通过——无论该稿是保存的首稿，还是
  反馈轮返修后的稿件。此时向写出这些命令的一方提问一次：仅依据公开契约和冻结基线，不看候选，判断是否存在某条
  已复审准则写明、而其任何已注册命令都未进入的义务。一条准则可以写明两个条件并承诺两者同时成立时的结果；若命令
  调用接口时其中一个条件未满足，它断言的是另一种情形，于是在遵守该承诺的实现和忽略它的实现上都会通过。
  单条准则的提案须引用该准则写明的义务。如果原始需求或显式约束承诺了跨准则的行为，提案须引用
  完整条款，以消费者准则为归属，在 `uses_criterion_ids` 中列出已复审的生产者准则。独立审核者
  可以对照原始需求和双方已有的公开检查，核实新命令确实把生产者的输出或状态交给公开消费者。
  例如，读写往返须恢复原字段时，检查应断言读回的字段；额外指定一种转义写法不能作为返工依据。
  命令须符合注册要求，能独立执行，
  并在已有命令之外观察新的行为。直接运行项目测试文件的命令会被拒绝。每条准则最多一个提案，总计最多四个。已注册命令按
  两种形式识别——复审返回的原文，以及注册路径实际执行的形式（声明 Bash 的脚本会交给 `/bin/bash`，两者因而不同）
  ——以任一形式重复提出，都在付出审核之前被拒绝。
- 同一次提问也列出本次复审找不到公开检查方法的准则及原因。补检须逐字引用原任务或显式约束中的完整义务，
  再由独立审核者检查命令。审核者认可原命令后才会实际执行。检查复现了违反需求的行为时，
  作者会收到失败证据。严格复审计数仍取自原复审记录，余下的缺口可在 `uncovered_criteria` 中查看。
- 逐字引用需求、命令能运行，都不足以采纳这样一个命令：命令可以引用一条真实义务的措辞，却断言与该承诺相反的结果，
  于是在所有遵守承诺的实现上都失败。因此每个被采纳的提案都交由未提出它的一方审核——独立的阶段与会话、冻结基线、
  不看候选——对照原始要求，并沿用生成公开方法时独立复审所依据的同一套指令；该审核返回它愿意担保的命令。只有按
  注册路径读取后与被审核命令逐字节相同的回复才算核准，核准结果绑定这些确切字节记录下来。审核改写了命令、认定该
  义务无可观测的公开检查、回复不可用或无法进行时，已注册子集、交付的稿件和已取得的证据全部保持原样，也不会有
  任何内容交给作者。
- 被核准的提案成为该准则的普通派生检查，与其它检查一样被观测：只有每次运行都失败才会交给作者，后续稿仍须在不破坏
  任何通过检查的前提下修好它。它以任何生成方法都无法占用的名字注册：一次生成回复最多含 100 条检查，复审为一条
  准则发布的是 `check1` 至 `check100`，新增观测则从 `suite-ac<序号>-check101` 起命名。因此之后的复审若为该准则
  带来或发布另一条方法，该方法仍以自己的名字、自己的命令注册，与新增观测并存。
  提案被拒、回复未给出提案、以及观测结果为通过，同样让交付的稿件和结束原因保持原样。
  该提问每个 Work 只进行一次——已记录的回答、重复恢复、准入耗尽、以及没有新公开证据的回复都会结束该阶段，而不会
  再次提问。被核准的观测会带入同一 Work 的后续调用并在那里重新注册，且仅在携带的核准仍绑定其自身命令字节时有效。
  组合检查恢复时还会核对原始要求、引用的条款和双方已复审的方法。如果生产者的方法被替换，
  或 Core 中同名检查的命令已变更，本轮反馈会排除原组合检查。Core 仍保留已有登记，后续完整复审
  可以按当时的证据决定采用或暂停该方法。
- 只有 `reproduced` 和 `inconsistent` 会交给原作者一轮修复。提示保留完整的原始要求，说明检查只覆盖
  部分准则。子集中含有覆盖提问新增的观测时，提示会点名该检查，并只陈述对它实际做过的事：它在复审关闭之后由
  写出其它检查的一方提出，再由未提出它的一方单独对照原始要求审核这一条命令并原样返回。
  `reproduced` 引用一次运行的输出；`inconsistent` 逐次引用每次运行的输出，并说明其中任何
  一次都不能当作原因。`unreliable`、`environment` 只列出名称，不作为修改依据。
- 作者的一轮沿用原实现用途的准入、原绝对截止和普通的候选保存路径，并在截止前为新稿留出两次观测的时间。
  准入标记在外部调用之前落盘。
- 新稿只有在此前每次都失败的某项检查现在两次都通过、且此前通过的检查无一例外仍然通过时才被选用，
  随后针对剩余的失败继续下一轮，连续停滞计数清零。未修复、发生倒退、树未变化、无法在截止前判定或观测条件变化时，
  交付的仍是上一份稿。是否再给一轮单独判定：被拒绝的新稿若修好了本轮交给它的某项检查、仍有每次都失败的检查，
  且其观测完整、对应 Core 当前的确切候选，就从这份稿再给作者一轮，交给它这份稿自己的失败记录、它修好的检查，
  以及在交付稿上通过而在它上面未通过的检查；新一轮的稿仍与交付稿比较决定是否选用。本轮没有修好交给它的任何检查、
  失败已交过作者、剩下的失败无一可由作者处理（不稳定、环境、未运行）、树未变化、无法判定，或遇到停止、截止和
  准入拒绝时，阶段结束；交付稿必须仍可导出，其封存导出不再通过校验时从 Core 自己的检查点重新导出。
  同一棵树的同一组失败只交给作者一次；修好了交给它的检查的一轮也会把连续停滞计数清零。
  进展按检查（命令）计：一条准则的两条独立检查
  可以分两轮各自修好并各算一次进展；一条命令同时断言两项行为时，只修好其中一项的稿件退出状态仍是失败，
  报错换成另一条断言既不证明进展也不算修复（检查运行器只提供整条命令的退出码与输出，不提供逐断言结果）。
- Core 不能把较早的稿重新设为当前候选，未被选用的新稿仍是 Core 的当前候选，交付以本阶段在 Work 中的
  记录为准（`selection.json` 的 `export_status` 为 `exported_from_partial_review_feedback`）。
  同一 Work 的后续调用在开始复审之前先读取该记录：准入后未保存的一轮不重放（`not_auto_resumable`）；
  已保存但未判定的稿先判定，不再调用作者；此前保留了旧稿的 Work 直接交付旧稿，不再复审，也不进入绑定和 P1。
- 该阶段不是公开验证：`selection.json` 的 `public_verification` 保持为空，复审仍未完成，
  不产生 P1 准入、验收或交付，`stop_reason` 仍是复审关闭的原因。作者这一轮自身超时只记入该轮记录；
  只有原生配置漂移会像其它任何一轮那样把 `stop_reason` 记为 `configuration_drift`。

阶段的完整记录写入私有输出目录的 `partial-review-feedback.json` 和 `selection.json` 的
`long_horizon.partial_review_feedback`。`lh.finished` 在该阶段运行过时增加 `partial_review_feedback`
块，只含计数和封闭标签：`status`、`stop`、`reviewed_checks`、`rounds`、`rounds_selected`、
`selected`（`first_draft` 或 `later_draft`）、首稿和所选稿的六类计数——各自基于观测该稿时已注册的子集——以及
`coverage_checks`：覆盖提问新增并通过核准的观测数量，仅在确有新增时出现；不含检查名、命令、输出、路径或模型文本。
阶段未运行时整键省略。

`--no-partial-review-feedback` 关闭该阶段，行为与此前一致。关闭会写入冻结输入，默认开启时冻结输入不变，
旧 Work 的配置字节保持不变。benchmark 流程、带 `--verify` 的 suite、bounded 配置和非宿主入口没有
强制的完整公开复审，不执行该阶段。
