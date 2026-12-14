# 交付流程不作为验收标准（方案 1）

状态：已实现，待实验对比（分支 `feat/lh-delivery-not-criteria`）。

## 问题

DeepSWE 每道题的题面末尾都有一句：

> IMPORTANT: Please work on this in a new branch from main and commit everything when you are done.

Goal Contract 的生成指令要求「保留显式的交付义务」，于是模型把这句话写成一条验收标准（例如
`branch-and-commit-delivery`：在从 main 新建的分支上提交实现）。生成公开检查时，这条标准没有可执行的公开检查：
验证检出是 detached 状态，只有候选自己的提交历史，没有主工作区的分支引用和 reflog，正确的交付也显示为 detached HEAD。
模型因此如实回答 unavailable；补读文件之后仍是 unavailable，于是整个公开评审不完整，P1 无法开始。

这类动作也无法用公开检查证明。LH 的交付路径（`lh/controller.py` 的 `_publish`、`lh/evidence.py` 的
`publish_selection`、run_json 的发布）只导出候选、记录选择，并把文件应用到调用方的工作区；run_json 里唯一的
`git commit` 是在 arena 里建立 S0 基线（`run_json.py:418`）。LH 不建分支、不做交付提交、不推送、不开 PR。在托管评测里，
是 harness 按 `git status` 收集并提交补丁，verifier 只看补丁内容；在普通 CLI 场景下，这些动作由调用方自行决定。

## 证据

- #46、#47：65 次 `evidence_unavailable` 中，62 次停在最后一条标准（criterion_index == required_count，
  completed_count == required_count - 1）。题面末尾那句话产生的标准自然排在最后。
- #49（`--lh-diagnostics-dir` 诊断）：因公开评审停下的 117 次中，105 次卡在这一条标准上。jenkins-5316、5317 的
  `unavailable_reason` 原文即上面的 detached checkout 理由。

## 改法（只改指令，不在代码里事后过滤标准）

所有指令统一只划定范围，不承诺执行：为完成这项工作而进行的版本控制流程，即在分支上工作（包括从 main 新建分支）、
提交（包括提交全部改动、提交次数、提交布局或提交信息）、推送、创建或更新 PR，都不在候选的验收范围内。它们不作为标准，
不在候选里执行，也不据此评判候选；指令不声称 LH 或任何后续步骤会执行它们，只说明由调用方或宿主自行处理。

边界：只排除「完成这项工作时的版本控制流程动作」。以下仍是验收要求：
- 软件本身要实现的 Git 功能，例如为 git 工具实现列出分支的 API、让程序在运行时创建提交、生成 commit message 的函数；
- 对交付内容本身的限制，例如必须或不得修改某文件、必须新增的文件或测试、不得引入的依赖、生成物及其内容。

1. `long_horizon/clarification/prompts.py` 的 Goal Contract 指令：写明上面的范围与边界，并给出 Git 功能和内容限制的例子。
2. 同文件的 Initial Plan 指令：去掉「source branch obligation 由主工作区出处与候选祖先验证」「the primary agent performs
   the final delivery commit after verified promotion」「verify … such as a committed source branch」这几处（它们承诺了
   没有代码依据的提交与验证）；改为这类流程不在验收范围内，不作为 mission、objective 或 verification intent，
   Goal Contract 不含它们；软件本身要有的 Git 行为照常作为 mission 工作。Worker 不得创建、切换或重建分支。
3. `long_horizon/clarification/verification.py` 的公开检查指令：由「仅当题面指定时才要求某个分支或提交布局」
   改为「从不为工作本身要求某个分支、引用或提交布局」，删去「Branch membership needs authoritative refs」，
   并写明关于软件 Git 行为的标准照常检查。
4. `lh/suite.py` 的 task brief（P0/P1 Worker 和 suite manager 都会读到）：这类流程不在候选的验收范围内，候选里不要做，
   也不据此评判候选，由调用方或宿主自行处理；软件要有的 Git 行为和对交付内容的限制照旧适用。同文件中 LH 追加给 Reviewer
   的说明（要求 reviewer 按原始题面提出补充检查的那一段）：不要为它们提出检查，也不要报告为缺口；软件要有的 Git 行为照常评审。
5. `lh/plugins/generic.py` 第三方 agent 的 Goal Contract 提示同步加上同样的范围与边界。

PACT Core 的 Worker 指令本来就要求不管理分支、引用和推送，无需修改。Core 的 Reviewer 指令属于随仓库打包的
vendored `pact_core`，这次没有改：它按原始要求和 Goal Contract 评审，而 Goal Contract 已不含这类标准；reviewer
每轮还会收到上面第 4 条里 LH 追加的说明和读过 task brief 的 manager 的建议。如果实验中仍看到 reviewer 因分支或提交
给出缺口，再单独处理。

## 验证

- `tests/lh/test_delivery_workflow_instructions.py`：
  - 所有相关指令（Goal Contract、Initial Plan、公开检查、task brief）以及脚本化运行中实际发出的 Goal Contract、P1 修复、
    manager、reviewer 和 worker 提示里，都不出现承诺执行的措辞（小写匹配「carried out / performed / completed / done /
    handled by the delivery」「delivery step」「after acceptance / promotion / the checks」「primary agent performs」
    「will create / commit / push / open」）；
  - 指令写明软件本身的 Git 行为仍是标准，并带例子（列出分支的 API、在运行时创建提交）；
  - 指令写明对交付内容的限制仍是标准（必须或不得修改的文件、必须新增的文件或测试、不得引入的依赖）；
  - DeepSWE 原句里的「new branch from main」「committing everything」仍在被排除的动作之列；用脚本化 suite 跑一道题面末尾
    带这句话的任务，流程照常 accepted 并交付。
- 公开检查指令的哈希会变化，已有的 public criterion 检查点不会被复用（按设计重新生成）。
- 实验：与方案 2 并行，用同一 subset 对比公开评审停下的次数与 verifier 通过率。
