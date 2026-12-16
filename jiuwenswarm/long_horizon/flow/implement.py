# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Coding stages: P0 draft, P1 repair and review-driven rework.

Every coding stage is one native SwarmFlow worker rooted at the user's project
with the full tool surface (the Team Code teammate tools). After the worker
returns -- completed, failed or timed out -- the project is captured as a new
candidate, so the run always knows what the worker left behind.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from jiuwenswarm.long_horizon.flow.protocol import milestone_ready, review_ready
from jiuwenswarm.long_horizon.flow.run import LHRun
from jiuwenswarm.long_horizon.guidance import worker_evidence_guidance
from jiuwenswarm.long_horizon.host.scope import POLICY_FULL, scoped_agent
from jiuwenswarm.long_horizon.host.workspace import Candidate
from jiuwenswarm.long_horizon.pact.prompts import build_runtime_handoff_instructions

# P0 gets a bounded share of the run so the understanding, planning and review
# stages keep their time (LH runs P0 before any of them).
P0_SHARE = 0.30
MIN_STAGE_SECONDS = 120.0


@dataclass
class CodingOutcome:
    """Result of one coding stage.

    Attributes:
        stage: Stage name (``p0``, ``p1``, ``r<n>`` ...).
        status: ``completed`` / ``failed`` / ``timeout`` / ``skipped``, or
            ``interrupted`` (a resumed run kept the partial changes).
        candidate: The candidate saved after the worker (``None`` if skipped).
        text: The worker's final reply ('' when it failed).
        ready: The worker flagged the full task ready for acceptance.
        milestone: The worker flagged an intermediate milestone.
        changed: Whether the candidate differs from the stage's input.
    """

    stage: str
    status: str
    candidate: Candidate | None
    text: str = ""
    ready: bool = False
    milestone: bool = False
    changed: bool = False


def contract_block(run: LHRun) -> str:
    """The authoritative requirement block (plus unverified Leader context)."""
    contract = json.dumps(run.contract, ensure_ascii=False, indent=2)
    if run.language == "cn":
        return (f"原始需求：\n{contract}\n"
                + (f"Leader 提供的上下文（未经核实的提示，不是需求）：\n{run.notes}\n" if run.notes else ""))
    return (f"Original requirement:\n{contract}\n"
            + (f"Leader context (unverified hints, not requirements):\n{run.notes}\n" if run.notes else ""))


_P0_TEXT = {
    "en": {
        "first": ("Implement the task below in this project. This is the first implementation draft; later stages "
                  "clarify the requirement, plan, add public checks and review your result. "),
        "retry": ("Re-check the task against the existing project before editing. This is one additional "
                  "implementation draft after the previous completed turn left the project exactly equal to its "
                  "starting state. Inspect the current files first: if the project already satisfies the original "
                  "requirement, make no change and explain the evidence; an already-correct tree is legitimate. "
                  "Otherwise implement only the requested behavior and leave working code alone. "),
        "body": ("The original requirement below is authoritative. The user is not available during this stage; "
                 "document uncertainty without inventing an answer or weakening the task. Keep all changes in this "
                 "project directory. When the full task is ready for independent acceptance, optionally put "
                 "PACT_REVIEW_READY on its own line. For an intermediate functional milestone, optionally put "
                 "PACT_MILESTONE_READY on its own line. Both hints are advisory; their absence is valid.\n\n"),
    },
    "cn": {
        "first": "在本项目中实现下面的任务。这是第一版实现草稿；后续阶段会澄清需求、制定计划、补充公开检查并评审你的结果。",
        "retry": ("修改之前，先对照现有项目重新核查任务。上一轮已完成的草稿让项目与初始状态完全一致，这是追加的一版实现"
                  "草稿。先查看当前文件：如果项目已经满足原始需求，就不做改动并说明证据，本来就正确的代码是合理结果；"
                  "否则只实现所要求的行为，不要改动正常工作的代码。"),
        "body": ("下面的原始需求是权威依据。本阶段用户不在场；如实记录不确定之处，不要编造答案，也不要削弱任务。所有改动"
                 "都限定在本项目目录内。整个任务可以交给独立验收时，可以单独一行写 PACT_REVIEW_READY；对于中间的功能"
                 "里程碑，可以单独一行写 PACT_MILESTONE_READY。这两个提示都是建议性的，不写也有效。\n\n"),
    },
}


def p0_prompt(run: LHRun, *, unchanged_draft_retry: bool = False) -> str:
    """The P0 draft prompt (LH ``_p0_prompt`` adapted to a live project)."""
    text = _P0_TEXT["cn" if run.language == "cn" else "en"]
    return (
        text["retry" if unchanged_draft_retry else "first"]
        + text["body"]
        + contract_block(run)
        + "\n" + build_runtime_handoff_instructions(run.language) + worker_evidence_guidance(run.language)
    )


def stage_timeout(run: LHRun, share: float) -> float | None:
    """Seconds a stage may use: ``share`` of the run, capped by the soft deadline."""
    remaining = run.windows.soft_remaining()
    if remaining <= 0:
        return None
    return max(min(remaining, MIN_STAGE_SECONDS), min(remaining, run.windows.total * share))


async def _detect_external_change(run: LHRun, stage: str) -> None:
    latest = run.latest
    if latest is None:
        return
    if not await run.ws.project_matches(latest):
        run.external_changes.append({"before_stage": stage, "expected_candidate": latest.name})
        run.note(f"project changed outside the run before {stage}; continuing on the live project")


async def run_coding_stage(run: LHRun, *, stage: str, prompt: str, phase: str, label: str,
                           timeout: float | None) -> CodingOutcome:
    """Run one coding worker on the project and save the resulting candidate."""
    record = run.begin_stage(stage)
    if timeout is None or timeout <= 0:
        run.end_stage(record, "skipped", detail="no time left before the soft deadline")
        return CodingOutcome(stage=stage, status="skipped", candidate=None)
    await _detect_external_change(run, stage)
    before = run.latest
    status = "completed"
    text = ""
    try:
        result, _call = await scoped_agent(
            run.ctx, stage=stage, prompt=prompt, root=run.project_dir, policy=POLICY_FULL,
            phase=phase, label=label, timeout=timeout,
        )
    except TimeoutError:
        status = "timeout"
    except Exception as exc:
        # The worker may have changed the project before failing: capture the
        # scene so the report reflects it, then let the run stop.
        await save_failure_scene(run, stage)
        run.end_stage(record, "error", candidate=run.latest.name if run.latest else None,
                      detail=f"{type(exc).__name__}: {str(exc)[:300]}")
        run.checkpoint()
        raise
    else:
        if result is None:
            status = "failed"
        else:
            text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    candidate = await run.ws.save(stage)
    changed = before is None or before.tree != candidate.tree
    run.worker_turns += 1
    if text:
        run.last_worker_text = text
        run.record_handoff(text, stage=stage)
        run.write_text(f"{stage}.md", text)
    outcome = CodingOutcome(
        stage=stage, status=status, candidate=candidate, text=text,
        ready=status == "completed" and review_ready(text),
        milestone=status == "completed" and milestone_ready(text),
        changed=changed,
    )
    run.ready, run.milestone_ready = outcome.ready, outcome.milestone
    run.end_stage(record, status, candidate=candidate.name,
                  detail="" if changed else "candidate equals the stage input")
    run.checkpoint()
    return outcome


async def save_failure_scene(run: LHRun, stage: str) -> bool:
    """Capture the live project after a failed stage; ``False`` when it could not be saved."""
    workspace = run.workspace
    if workspace is None or workspace.s0 is None:
        return False
    try:
        latest = workspace.latest
        if latest is not None and await workspace.project_matches(latest):
            return True
        name = f"{stage}-failure"
        suffix = 1
        while name in workspace.candidates:
            suffix += 1
            name = f"{stage}-failure-{suffix}"
        await workspace.save(name)
        return True
    except Exception:  # noqa: BLE001 - reported as an unsaved scene
        run.scene_unsaved = True
        return False


async def implement_p0(run: LHRun, s0: Candidate) -> CodingOutcome:
    """P0: the first implementation draft on the live project.

    A completed P0 that leaves the project unchanged gets one more draft with
    the LH "unchanged draft" lead before the run moves on.
    """
    outcome = await run_coding_stage(
        run, stage="p0", prompt=p0_prompt(run), phase="P0", label="P0 draft",
        timeout=stage_timeout(run, P0_SHARE),
    )
    if outcome.status == "completed" and outcome.candidate is not None and outcome.candidate.tree == s0.tree:
        run.note("P0 left the project unchanged; running one re-check draft")
        retry = await run_coding_stage(
            run, stage="p0-retry", prompt=p0_prompt(run, unchanged_draft_retry=True), phase="P0",
            label="P0 re-check", timeout=stage_timeout(run, P0_SHARE / 2),
        )
        if retry.status != "skipped":
            outcome = retry
    return outcome


__all__ = ["CodingOutcome", "implement_p0", "p0_prompt", "run_coding_stage", "save_failure_scene",
           "stage_timeout"]
