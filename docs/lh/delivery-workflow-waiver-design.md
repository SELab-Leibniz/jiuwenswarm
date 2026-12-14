# 交付类验收标准拿不到公开证据时不阻塞完整评审（方案 2）

状态：已实现，待评测对比。分支 `feat/lh-delivery-nonblocking`，基于 `96ba6428`。
对照组「方案 1」只改 Goal Contract 指令、不把交付要求列为标准；两者用同一组评测对比。

## 问题

`--lh` 托管 suite 在候选完成后做完整公开评审：Goal Contract 的每条验收标准在自己的通道里生成公开检查并独立复审
（`jiuwenswarm/lh/plugins/native_checkpoint.py` 的 `_generate_public_verification`）。模型诚实地回答
`status=unavailable` 时抛出 `PublicEvidenceUnavailable`；补读一次后仍不可得，这条标准被挂起，
`_selected_public_failure` 选出它，整个评审不完整。run 以 `stop_reason=public_evidence_unavailable` 结束，
后续修复轮被阻断，只能交出第一版草稿。

DeepSWE 每道题题面末尾都有「IMPORTANT: Please work on this in a new branch from main and commit everything when you are
done.」。Goal Contract 指令要求保留交付义务，这句话因此总成为最后一条标准（`branch-and-commit-delivery`、
`new-branch-from-main` 等）。验证检出是 detached 的，只有候选自己的历史，没有主工作区的分支引用，这条标准原理上
无法用公开检查证明。这类「完成本次工作时的版本控制流程动作」不在候选的验收范围内：LH 的交付只导出候选、记录选择并把文件
应用到调用方工作区（run_json 里唯一的 `git commit` 是在 arena 里建 S0 基线），不建分支、不提交交付、不推送、不开 PR。
这些动作是否发生、由谁完成，由调用方或宿主自行处理，本方案不作承诺。

## 证据

Jenkins `deepswe_subset` #49（14 题 × 10 次）：因公开评审停下的 117 次中，105 次是这类交付标准，9 次是行为标准
拿不到证据，3 次是模型输出结构不合法。

## 规则

R1. **分类在候选之前确定。** `PactAcceptanceCriterion` 新增可选字段
    `kind: "behavior" | "delivery_workflow"`，默认 `behavior`，由 Goal Contract 生成时给出。分类规则只有一份
    （`types.CRITERION_KIND_RULE`），`kind` 字段描述与 Goal Contract 指令逐字共用：`delivery_workflow` 只用于用户要求在
    交付本次工作时采取、且无法被候选的公开检查观测的版本控制动作（从 main 建分支、提交本次改动、推送、开 PR）。任务要求
    产品自身实现的 Git 功能一律是 `behavior`，例如运行时创建提交、列出或查询分支、生成提交消息、解析 ref；对产物文件的
    约束（必须新增、不得修改、不得引入依赖）也是 `behavior`。指令只在原有段落后插入这一行分类说明，并要求交付动作单独
    成条、不与行为合并；「保留交付义务」的原有文字和语义逐字不变（方案 1 改的正是这一处，两组实验只差这一点）。默认值从不序列化，因此只含 behavior 的契约与旧契约逐字节相同，prompt、公开检查身份和检查点
    键都不变。

R2. **只有契约的分类能豁免。** 评审阶段读的是交给评审的 Goal Contract 里的 `kind`。公开检查的回复（`PublicVerification`，
    字段封闭）不能携带或改变分类；评审在看到候选之后既不重新生成契约，也不改写其中任何字段。

R3. **豁免条件。** 一条 `delivery_workflow` 标准，在它自己的通道里（独立 runner、完整评审模式）以带类型的
    `PublicEvidenceUnavailable`（`stop_class=evidence_unavailable`，阶段为 generation 或 review）结束，并且能像挂起一样
    被本通道的阶段回执证明，就记为 waived：不挂起、不计入失败、不阻挡其它通道的补读，也不阻挡一次延后重放。补证机会照旧：
    兄弟标准未完成而被延后的补读，会在其余标准完成后重放一次，重放后仍不可得才豁免。证据路径已封闭时，照旧把
    unavailable 记录写入规划检查点，同一 Work 的后续调用直接读回并再次豁免，不再发起调用。
    - 拿到了经复审的公开检查（available）的交付标准照常评审，检查照常登记和运行，不豁免。
    - 执行失败、修复额度耗尽、超时、预算、停止和完整性失败不是「拿不到公开证据」，行为不变。
    - behavior 标准 unavailable 时行为与之前完全相同。

R4. **完整性。** 其余每条标准都有经复审的检查时评审完整，`status=ready`，`checks` 只覆盖未豁免的标准（检查 id 仍用原序号
    `ac<序号>-check<n>`），载荷另带 `waived_criteria`：`[{criterion_index, criterion_id, phase, reason}]`。之后照常绑定、
    进入 P1 和修复轮。所有标准都被豁免（没有任何标准经过复审）时不豁免，按原规则以 unavailable 结束。

R5. **绑定边界复核。** `suite.validate_pair` 把契约的 `kind`（只在非默认时）保留在规范化后的契约里，并复核
    `waived_criteria`：只出现在 `requires_complete_review` 且 `status=ready` 的载荷中；按契约顺序、以 1 起的序号和 id
    指向契约中的条目；每一条都必须是契约自己标为 `delivery_workflow` 的；至少留下一条未豁免；公开检查恰好覆盖其余标准。
    不满足即 `RuntimeContractError`。绑定时会再次校验已保存的准备文件，被篡改的豁免同样被拒。

## 计数口径

- `required_count` 不含被豁免的标准；`completed_count` 只在 required 中计数；另报 `waived_count`。
- 所有序号（`criterion_index`、`waived_criteria`）都是原 Goal Contract 中以 1 起的位置，不因豁免重排。
  `required_criteria` 列表仍是原有序全集，用于定位序号。
- `lh.finished.public_review` 增加封闭字段 `waived_count` 与 `waived_criteria`（只放序号），仅在有豁免时出现；
  没有豁免时该块逐字节不变。完整评审原本没有该块；有豁免的完整评审现在输出它（`completed_count == required_count`，
  阶段与停止子类为 `unknown`，没有 `criterion_index`）。不完整评审在原有块里附带这两个字段。
- 恢复回执（`long-horizon/public-review-recovery/v1`）在有豁免时增加 `waived_criteria`（id 列表）和 `waived_count`，
  计数口径同上；缺少这些字段的旧回执视为没有豁免。

## 诊断导出

`--lh-diagnostics-dir` 的 `lh-public-review.json`：`contract.criteria[]` 与 `criteria[]` 每条带 `kind`
（没有该字段的旧契约为 `behavior`；只有 id 没有契约文本时为 `null`）；被豁免的标准 `outcome` 为 `waived`；
`public_review` 增加 `waived_count` 与 `waived_criteria`（序号）。完整评审从绑定 suite 的 `waived_criteria` 读取，
不完整评审从恢复回执读取。

## 兼容

- 没有 `kind` 的旧 Goal Contract 一律按 behavior 处理，行为与之前相同。
- 规划检查点的 unavailable 记录、复审检查点的 schema 均未改变；豁免在读取时由契约的 `kind` 决定。
  规划检查点绑定实现文件哈希，代码变化后旧检查点本就不会复用。
- 旧的 suite 载荷、恢复回执没有新字段时按「没有豁免」读取。

## 不变量

1. 一条标准能被豁免，当且仅当契约（候选之前生成）把它标为 `delivery_workflow`，且它自己的评审以带类型的 unavailable 结束。
2. 拿到经复审检查的标准从不被豁免；被豁免的标准没有已登记的公开检查。
3. 完整评审至少包含一条经复审的标准。
4. behavior 标准和旧契约的评审结果、终态选择与修改前相同。
5. 序号始终指原 Goal Contract 中的位置。
6. 豁免只表示「这条标准无法用公开检查观测、不在候选验收范围内」，不表示任何交付动作会被执行。
