# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Public stage API used by the published ``long-horizon-coding`` workflow.

The workflow script only orchestrates; every stage lives here::

    from jiuwenswarm.long_horizon.flow import lh

    async def run(args):
        run = await lh.start(args)
        early = lh.early_report(run)
        if early is not None:
            return early
        try:
            s0 = await lh.freeze(run)
            p0 = await lh.implement_p0(run, s0)
            ...
            return await lh.deliver(run, outcome)
        except lh.RECOVERABLE as exc:
            return await lh.deliver_failure(run, exc)

``lh.start`` raises a host error when the script was not launched as the
trusted built-in workflow (no bound host context), so an unpublished copy can
never reach the host layer. On a SwarmFlow resume it reloads the saved state;
every stage then returns its saved outcome instead of running again (see
:mod:`.resume`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from jiuwenswarm.long_horizon.errors import RECOVERABLE
from jiuwenswarm.long_horizon.errors import BudgetExhausted as _BudgetExhausted
from jiuwenswarm.long_horizon.flow import resume
from jiuwenswarm.long_horizon.flow.implement import CodingOutcome, save_failure_scene
from jiuwenswarm.long_horizon.flow.implement import implement_p0 as _implement_p0
from jiuwenswarm.long_horizon.flow.loop import LoopOutcome, audit_triggered, early_audit, review_loop
from jiuwenswarm.long_horizon.flow.loop import implement_p1 as _implement_p1
from jiuwenswarm.long_horizon.flow.public_checks import PublicChecks, adopt_checks, verify
from jiuwenswarm.long_horizon.flow.public_checks import public_checks as _public_checks
from jiuwenswarm.long_horizon.flow.report import build_report, early_report, restore_conflict_text, summary_text
from jiuwenswarm.long_horizon.flow.run import LHRun, start_run
from jiuwenswarm.long_horizon.flow.understand import Understanding
from jiuwenswarm.long_horizon.flow.understand import plan as _plan
from jiuwenswarm.long_horizon.flow.understand import understand as _understand
from jiuwenswarm.long_horizon.host.workspace import Candidate, view_identity

logger = logging.getLogger(__name__)


async def start(args: Any) -> LHRun:
    """Bind the flow to the host context of this run; on a resume, reload its saved state.

    Args:
        args: The workflow ``args`` the engine passed to ``run``; used when the
            registration carried none (a cold-start relaunch recovers them
            from the SwarmFlow journal).

    Raises:
        LongHorizonHostError: The script was not launched as the trusted
            built-in workflow inside a Team Code session.
    """
    run = start_run(args)
    if run.ctx.waiting_for_previous:
        await _wait_for_previous(run)
    if run.unavailable_reason() is None:
        if run.is_resume:
            await resume.resume_run(run)
        else:
            run.checkpoint()
    return run


PREVIOUS_EPOCH_WAIT_SECONDS = 120.0
_PREVIOUS_EPOCH_POLL_SECONDS = 0.5


async def _wait_for_previous(run: LHRun) -> None:
    """A resume arrived while the interrupted epoch was still unwinding: wait for it."""
    deadline = time.monotonic() + PREVIOUS_EPOCH_WAIT_SECONDS
    take_over = run.ctx.take_over
    while take_over is not None and not take_over():
        if time.monotonic() >= deadline:
            run.ctx.unavailable_reason = (
                "the interrupted run did not stop in time, or another Long Horizon run holds the project"
            )
            return
        await asyncio.sleep(_PREVIOUS_EPOCH_POLL_SECONDS)


async def freeze(run: LHRun) -> Candidate:
    """Freeze S0 (the pre-run project state and its read-only view)."""
    if run.ws.s0 is not None and "s0" in run.outcomes:
        return run.ws.s0
    record = run.begin_stage("s0")
    s0 = await run.ws.freeze_s0()
    identity = await asyncio.to_thread(view_identity, run.ws.s0_view())
    run.end_stage(record, "completed", candidate=s0.name)
    run.note(f"S0 frozen: {len(s0.files)} files")
    resume.mark_done(run, "s0", {"view_identity": identity})
    return s0


async def implement_p0(run: LHRun, s0: Candidate) -> CodingOutcome:
    """P0: the first implementation draft on the live project."""
    saved = resume.coding_outcome(run, "p0")
    if saved is not None:
        return saved
    outcome = await _implement_p0(run, s0)
    resume.store_coding_outcome(run, "p0", outcome)
    return outcome


async def understand(run: LHRun, s0: Candidate) -> Understanding | None:
    """Clarification, recall and localization on S0 (``None`` when Plan already finished)."""
    if "plan" in run.outcomes:
        return None
    return await _understand(run, s0)


async def plan(run: LHRun, s0: Candidate, understanding: Understanding | None) -> None:
    """Goal Contract, Initial Plan and the brief (skipped when already finished)."""
    if "plan" in run.outcomes or understanding is None:
        return
    await _plan(run, s0, understanding)
    resume.mark_done(run, "plan")


async def public_checks(run: LHRun, s0: Candidate) -> PublicChecks:
    """Generate and independently review public checks; adopt them when P1 may use them."""
    saved = resume.public_checks_outcome(run)
    if saved is not None:
        return saved
    result = await _public_checks(run, s0)
    if result.complete or not run.ctx.config.require_complete_public_review:
        adopt_checks(run, result)
    resume.store_public_checks(run, result)
    return result


async def implement_p1(run: LHRun, p0: CodingOutcome) -> CodingOutcome:
    """P1: the planned implementation on top of P0."""
    saved = resume.coding_outcome(run, "p1")
    if saved is not None:
        return saved
    outcome = await _implement_p1(run, p0)
    resume.store_coding_outcome(run, "p1", outcome)
    return outcome


def may_implement(run: LHRun, checks: PublicChecks) -> bool:
    """LH all-or-nothing rule (configurable): P1 needs a complete public review."""
    return checks.complete or not run.ctx.config.require_complete_public_review


_AUDIT_SUMMARY = {"fallback_retained": "audit_fallback", "audit_error": "audit_error",
                  "audit_interrupted": "audit_interrupted"}


async def _check_drift(run: LHRun) -> None:
    """Record whether the live project still equals the latest saved candidate."""
    latest = run.latest
    if latest is None or run.workspace is None:
        return
    try:
        run.project_drift = not await run.ws.project_matches(latest)
    except OSError:
        run.project_drift = True


async def deliver_partial(run: LHRun, p0: CodingOutcome, checks: PublicChecks) -> dict[str, Any]:
    """Incomplete public review: keep P0 and report the reviewed checks' results on it."""
    adopt_checks(run, checks)
    if p0.candidate is not None and run.checks:
        await verify(run, p0.candidate, label="p0-partial")
    await _check_drift(run)
    return build_report(run, status="partial", summary=summary_text(run, "review_incomplete"),
                        stop_reason="public_review_incomplete")


async def review(run: LHRun, p1: CodingOutcome) -> LoopOutcome:
    """The review loop, then the early coverage audit of an accepted candidate.

    After an interruption the loop starts again from the latest candidate; an
    interrupted audit is not repeated: the accepted candidate is delivered.
    """
    outcome = resume.loop_outcome(run)
    if outcome is None:
        start, outcome = resume.review_start(run, p1)
        if outcome is None:
            outcome = await review_loop(run, start)
        resume.store_loop_outcome(run, outcome)
    if not outcome.accepted or outcome.candidate is None or "audit" in run.outcomes:
        return outcome
    if resume.audit_interrupted(run):
        run.audit_status = await resume.recover_audit(run)
    elif audit_triggered(run):
        run.audit_status = await early_audit(run, run.latest or outcome.candidate)
    else:
        return outcome
    resume.mark_done(run, "audit", run.audit_status)
    return outcome


async def deliver(run: LHRun, outcome: CodingOutcome | LoopOutcome | None = None) -> dict[str, Any]:
    """Return the run result for the current state."""
    await _check_drift(run)
    if run.acceptance and run.acceptance.get("accepted"):
        candidate = run.acceptance.get("candidate")
        conflict = run.acceptance.get("restore_conflict")
        if conflict:
            # The run's own unaccepted changes may be in the project: do not report it as accepted.
            return build_report(run, status="partial", stop_reason="audit_restore_conflict",
                                summary=summary_text(run, "restore_conflict", candidate=candidate,
                                                     reason=restore_conflict_text(run, conflict)))
        key = _AUDIT_SUMMARY.get(run.audit_status or "", "accepted")
        if run.project_drift:
            key = "accepted_drift"
        return build_report(run, status="accepted", summary=summary_text(run, key, candidate=candidate),
                            stop_reason="accepted")
    latest = run.latest
    stage = latest.name if latest is not None else "s0"
    if isinstance(outcome, LoopOutcome):
        return build_report(run, status="partial",
                            summary=summary_text(run, "not_accepted", stage=stage, reason=outcome.stop_reason),
                            stop_reason=outcome.stop_reason)
    if isinstance(outcome, CodingOutcome):
        stage, status = outcome.stage, outcome.status
    else:
        status = "completed"
    return build_report(run, status="partial", summary=summary_text(run, "partial", stage=stage, status=status),
                        stop_reason=run.stop_reason or "not_accepted")


async def deliver_failure(run: LHRun, exc: BaseException) -> dict[str, Any]:
    """Return a ``stopped`` result after an unexpected error (no rollback)."""
    logger.warning("[long_horizon] run %s stopped by an error", run.run_id, exc_info=exc)
    try:
        await save_failure_scene(run, "stop")
    except Exception:  # noqa: BLE001 - reported through scene_unsaved
        run.scene_unsaved = True
    kind = type(exc).__name__
    stop_reason = "token_budget_exhausted" if isinstance(exc, _BudgetExhausted) else "error"
    message = str(exc)[:600] or kind
    try:
        return build_report(
            run, status="stopped", summary=summary_text(run, "stopped"),
            stop_reason=stop_reason, error=f"{kind}: {message}",
        )
    except Exception:  # noqa: BLE001 - never mask the original failure with a reporting error
        logger.warning("[long_horizon] failure report incomplete", exc_info=True)
        return {"status": "stopped", "stop_reason": stop_reason, "error": f"{kind}: {message}",
                "artifacts_dir": str(run.ctx.artifacts_root)}


__all__ = [
    "LoopOutcome",
    "PublicChecks",
    "RECOVERABLE",
    "deliver_partial",
    "implement_p1",
    "may_implement",
    "public_checks",
    "review",
    "Understanding",
    "plan",
    "understand",
    "deliver",
    "deliver_failure",
    "early_report",
    "freeze",
    "implement_p0",
    "start",
]
