# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Adapted from the LH research branch (lh/plugins/native.py public verification,
# lh/suite.py suite checks, c7a6938): the per-criterion generation, investigation
# and independent review are the LH clarification model's; the lane scheduling,
# persistent criterion caches and hosted watchdog are replaced by a bounded
# concurrent pass without resume.

"""Public checks: reviewed executable checks per acceptance criterion, run on the host.

For every criterion of the Goal Contract, one LH clarification model (its own
native root and sessions) investigates the frozen S0 view, synthesizes a
public check, and an independent reviewer investigates and confirms it. The
complete set becomes the run's ``suite-*`` checks; the host runs them on
scratch copies of each candidate.

LH treats an incomplete review as all-or-nothing: without a reviewed check for
every criterion, P1 does not start and the run delivers P0. The
``long_horizon.require_complete_public_review`` setting (default true) keeps
that rule; turning it off continues with the reviewed subset.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Any

from jiuwenswarm.long_horizon.clarification.budget import SideCallIntegrityError, SideCallInterrupted
from jiuwenswarm.long_horizon.flow.prompts import public_verification_context
from jiuwenswarm.long_horizon.flow.run import LHRun
from jiuwenswarm.long_horizon.flow.understand import build_model, planning_deadline
from jiuwenswarm.long_horizon.host.checks import CheckSpec, Verification, checks_digest, run_checks
from jiuwenswarm.long_horizon.host.worker import SwarmflowWorker
from jiuwenswarm.long_horizon.host.workspace import Candidate

# LH hosted planning ceiling: public review may run until start + T/2.
PUBLIC_REVIEW_SHARE = 0.50
CRITERION_LANES = 4
SUITE_CHECK_REASON = "S0-generated public methods; pending independent Reviewer admission; original checks retained"

_BASH_SHEBANG = re.compile(r"#![ \t]*(?:(/bin/bash|/usr/bin/bash)(?:[ \t]+(-[eEufx]+))?|/usr/bin/env[ \t]+bash)[ \t]*")
_PIPEFAIL_PROLOGUE = re.compile(r"set[ \t]+(?:-[a-zA-Z]+[ \t]+)*-[a-zA-Z]*o[ \t]+pipefail(?=$|[ \t;&|])")


@dataclass
class PublicChecks:
    """Outcome of the public review.

    Attributes:
        complete: Every criterion has a reviewed check.
        checks: Registered ``suite-*`` checks (reviewed ones only).
        criteria: Per criterion id: ``status`` (``reviewed`` / ``failed``),
            ``reason`` and the reviewed raw checks.
        reason: Why the review is incomplete ('' when complete).
    """

    complete: bool
    checks: list[CheckSpec]
    criteria: dict[str, dict[str, Any]] = field(default_factory=dict)
    reason: str = ""


def suite_shell_command(command: str) -> str:
    """Honor Bash shebangs and strict pipeline prologues (LH ``_suite_shell_command``)."""
    if os.name == "posix":
        lines = command.split("\n")
        shebang = _BASH_SHEBANG.fullmatch(lines[0])
        if shebang:
            interpreter, options = shebang.groups()
            args = ["exec", interpreter or "/bin/bash"]
            if options:
                args.append(options)
            return shlex.join([*args, "-c", command])
        for line in lines:
            line = line.lstrip(" \t")
            if not line or line.startswith("#") and not line.startswith("#!"):
                continue
            if _PIPEFAIL_PROLOGUE.match(line):
                return shlex.join(["exec", "/bin/bash", "-c", command])
            break
    return command


def public_review_deadline(run: LHRun) -> float:
    """Public review may run past planning, up to start + T/2 (never past ``S``)."""
    ceiling = min(run.windows.started_at + PUBLIC_REVIEW_SHARE * run.windows.total, run.windows.soft_deadline)
    return max(planning_deadline(run), ceiling)


def base_prompt(run: LHRun) -> str:
    """LH public verification context shared by generation and review (run language)."""
    from jiuwenswarm.long_horizon.clarification.types import RequirementRevision

    revision = RequirementRevision(number=1, messages=(run.task,))
    return public_verification_context(revision.rendered, run.clarification_delta, run.contract, run.plan,
                                       run.language)


async def _criterion(run: LHRun, s0: Candidate, criterion: Any, prompt: str, deadline: float) -> tuple[Any, str]:
    worker = SwarmflowWorker(run.ctx, phase="Public checks")
    try:
        model = build_model(run, s0, worker, deadline)
        verification, _usage = await model.generate_public_verification(prompt, acceptance_criteria=(criterion,))
    except (SideCallIntegrityError, SideCallInterrupted):
        raise
    except Exception as exc:  # noqa: BLE001 - recorded per criterion; the review stays incomplete
        return None, f"{type(exc).__name__}: {str(exc)[:400]}"
    finally:
        await worker.aclose()
    if verification.status != "ready" or not verification.checks:
        return None, "unavailable: " + str(verification.reason)[:400]
    return verification, ""


async def public_checks(run: LHRun, s0: Candidate) -> PublicChecks:
    """Generate and independently review one public check set per criterion."""
    from jiuwenswarm.long_horizon.clarification.types import PactAcceptanceCriterion

    record = run.begin_stage("public-checks")
    deadline = public_review_deadline(run)
    if deadline - time.time() <= 0:
        result = PublicChecks(complete=False, checks=[], reason="no_time_before_planning_deadline")
        run.end_stage(record, "skipped", detail=result.reason)
        return result
    rows = list(run.contract.get("acceptance_criteria") or [])
    criteria = [PactAcceptanceCriterion(id=row["id"], text=row["text"]) for row in rows]
    prompt = base_prompt(run)
    lanes = asyncio.Semaphore(CRITERION_LANES)

    async def lane(index: int, criterion: Any) -> tuple[int, Any, Any, str]:
        async with lanes:
            verification, reason = await _criterion(run, s0, criterion, prompt, deadline)
            return index, criterion, verification, reason

    tasks = [asyncio.create_task(lane(index, criterion)) for index, criterion in enumerate(criteria, start=1)]
    try:
        outcomes = await asyncio.gather(*tasks)
    except BaseException:
        # One lane ended the phase (integrity, interrupt, pause): stop and drain
        # the others, including lanes still waiting for a slot, then propagate.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    goal = str(run.contract.get("goal") or run.task)
    checks: list[CheckSpec] = []
    summary: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    for index, criterion, verification, reason in outcomes:
        if verification is None:
            summary[criterion.id] = {"status": "failed", "reason": reason, "checks": []}
            failures.append(f"{criterion.id}: {reason}")
            continue
        raw = []
        for number, check in enumerate(verification.checks, start=1):
            check_id = f"ac{index}-check{number}"
            raw.append({"id": check_id, "command": check.command, "target_ac_ids": [criterion.id],
                        "rationale": check.rationale})
            checks.append(CheckSpec(name="suite-" + check_id, command=suite_shell_command(check.command),
                                    requirement=goal, source="suite", disposition="pending"))
        summary[criterion.id] = {"status": "reviewed", "reason": "", "checks": raw}
    complete = not failures and bool(checks)
    result = PublicChecks(complete=complete, checks=checks, criteria=summary,
                          reason="" if complete else "; ".join(failures)[:2000] or "no reviewed checks")
    run.public_review = {"complete": complete, "reason": result.reason, "criteria": summary}
    run.write_json("public-review.json", run.public_review)
    run.note(f"public checks: {len(checks)} reviewed checks for {len(criteria)} criteria"
             + ("" if complete else f" (incomplete: {result.reason[:200]})"))
    run.end_stage(record, "completed" if complete else "incomplete", detail=result.reason[:300])
    run.checkpoint()
    return result


def adopt_checks(run: LHRun, result: PublicChecks) -> None:
    """Register the reviewed suite checks with the run (idempotent by name)."""
    known = {check.name for check in run.checks}
    for check in result.checks:
        if check.name not in known:
            run.checks.append(check)
            known.add(check.name)


async def verify(run: LHRun, candidate: Candidate, *, label: str) -> Verification:
    """Run the active checks on a scratch copy of ``candidate`` (once per tree and definitions)."""
    digest = checks_digest(run.checks)
    key = f"verify:{candidate.tree}:{digest}"
    specs = list(run.checks)

    async def compute() -> Verification:
        scratch = await run.ws.scratch(candidate, f"check-{label}")
        try:
            return await run_checks(specs, cwd=scratch, candidate=candidate.name, candidate_tree=candidate.tree,
                                    deadline_unix=run.windows.hard_deadline, leader=run.ctx.leader)
        finally:
            await run.ws.discard_scratch(scratch)

    started = time.monotonic()
    verification = await run.ctx.once(key, compute)
    if verification not in run.verifications:
        run.verifications.append(verification)
        run.timings.checks.append(time.monotonic() - started)
        if verification.passed:
            run.passed_candidates.append(candidate.name)
    return verification


__all__ = [
    "PublicChecks",
    "adopt_checks",
    "base_prompt",
    "public_checks",
    "suite_shell_command",
    "verify",
]
