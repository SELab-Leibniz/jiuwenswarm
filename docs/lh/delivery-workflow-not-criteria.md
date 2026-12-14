# 交付流程不作为验收标准（方案 1）

状态：已实现，待实验对比（分支 `feat/lh-delivery-not-criteria`）。

## 问题

DeepSWE 每道题的题面末尾都有一句：

> IMPORTANT: Please work on this in a new branch from main and commit everything when you are done.

Goal Contract 的生成指令要求「保留显式的交付义务」，于是模型把这句话写成一条验收标准（例如
`branch-and-commit-delivery`：在从 main 新建的分支上提交实现）。生成公开检查时，这条标准没有可执行的公开检查：
验证检出是 detached 状态，只有候选自己的提交历史，没有主工作区的分支引用和 reflog，正确的交付也显示为 detached HEAD。
模型因此如实回答 unavailable；补读文件之后仍是 unavailable，于是整个公开评审不完整，P1 无法开始。

在托管评测里，这件事本来就不由 LH 负责：harness 按 `git status` 收集补丁并提交，verifier 只看补丁内容，
不看分支与提交方式。

## 证据

- #46、#47：65 次 `evidence_unavailable` 中，62 次停在最后一条标准（criterion_index == required_count，
  completed_count == required_count - 1）。题面末尾那句话产生的标准自然排在最后。
- #49（`--lh-diagnostics-dir` 诊断）：因公开评审停下的 117 次中，105 次卡在这一条标准上。jenkins-5316、5317 的
  `unavailable_reason` 原文即上面的 detached checkout 理由。

## 改法（只改指令，不在代码里事后过滤标准）

1. `long_horizon/clarification/prompts.py` 的 Goal Contract 指令：版本控制工作流不是验收标准。
   具体包括在分支上工作（包括从 main 新建分支）、提交（包括提交全部改动、提交次数、提交布局或提交信息）、推送、
   创建或更新 PR。这些由收集并提交成品的交付环节完成，候选上的任何检查都观察不到，所以不写成标准，也不并入其它标准。
   边界：只排除这些工作流动作；对交付内容本身的限制仍是标准，例如必须或不得修改的文件、必须新增的文件或测试、
   不得引入的依赖、生成物及其内容。
2. 同文件的 Initial Plan 指令：去掉「source branch obligation 由主工作区出处与候选祖先验证」「verify … such as a
   committed source branch」这两处；改为分支、提交、推送和 PR 属于验证晋升之后的交付流程，不作为 mission、objective
   或 verification intent；Worker 不得创建、切换或重建分支。
3. `long_horizon/clarification/verification.py` 的公开检查指令：由「仅当题面指定时才要求某个分支或提交布局」
   改为「从不要求某个分支、引用或提交布局」，并删去「Branch membership needs authoritative refs」。
4. `lh/suite.py` 的 task brief（P0/P1 Worker 和 suite manager 都会读到）：题面要求的分支、提交、推送和 PR
   由验收之后的交付环节完成，候选里不要做，也不要以此评判候选；对交付内容本身的限制照旧适用。
   同文件中 LH 追加给 Reviewer 的说明（要求 reviewer 按原始题面提出补充检查的那一段）也加上：这类工作流在验收之后完成，
   不要为它们提出检查，也不要把它们报告为缺口。
5. `lh/plugins/generic.py` 第三方 agent 的 Goal Contract 提示同步加上同一句说明。

PACT Core 的 Worker 指令本来就要求不管理分支、引用和推送，无需修改。Core 的 Reviewer 指令属于随仓库打包的
vendored `pact_core`，这次没有改：它按原始要求和 Goal Contract 评审，而 Goal Contract 已不含这类标准；reviewer
每轮还会收到上面第 4 条里 LH 追加的说明和读过 task brief 的 manager 的建议。如果实验中仍看到 reviewer 因分支或提交
给出缺口，再单独处理。

## 验证

- `tests/lh/test_delivery_workflow_instructions.py`：四处指令的排除说明与边界；Initial Plan 与公开检查指令里
  不再出现分支或提交要求；用脚本化 suite 跑一道题面末尾带上述句子的任务，流程照常 accepted 并交付，
  Goal Contract 提示与 P1 提示都带上说明。
- 公开检查指令的哈希会变化，已有的 public criterion 检查点不会被复用（按设计重新生成）。
- 实验：与方案 2 并行，用同一 subset 对比公开评审停下的次数与 verifier 通过率。
