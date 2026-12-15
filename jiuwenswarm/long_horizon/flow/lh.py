# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Public stage API used by the published ``long-horizon-coding`` workflow.

The workflow script only orchestrates; every stage lives here::

    from jiuwenswarm.long_horizon.flow import lh

    async def run(args):
        run = lh.start(args)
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
never reach the host layer.
"""

from __future__ import annotations

import logging
from typing import Any

from jiuwenswarm.long_horizon.flow.implement import CodingOutcome, implement_p0, save_failure_scene
from jiuwenswarm.long_horizon.flow.report import build_report, early_report, summary_text
from jiuwenswarm.long_horizon.flow.run import LHRun, start_run
from jiuwenswarm.long_horizon.flow.understand import Understanding, plan, understand
from jiuwenswarm.long_horizon.host.workspace import Candidate

logger = logging.getLogger(__name__)

try:  # The engine's token-budget stop is a BaseException; deliver what exists.
    from openjiuwen.agent_teams.workflow.engine.errors import BudgetExhausted as _BudgetExhausted
except ImportError:  # pragma: no cover - defensive for older agent-core builds
    class _BudgetExhausted(BaseException):  # type: ignore[no-redef]
        """Placeholder when agent-core does not expose the budget stop."""

RECOVERABLE: tuple[type[BaseException], ...] = (Exception, _BudgetExhausted)


def start(args: Any) -> LHRun:
    """Bind the flow to the host context of this run.

    Args:
        args: The workflow ``args`` (already parsed by the host binding; kept
            for the script's readability).

    Raises:
        LongHorizonHostError: The script was not launched as the trusted
            built-in workflow inside a Team Code session.
    """
    _ = args
    return start_run()


async def freeze(run: LHRun) -> Candidate:
    """Freeze S0 (the pre-run project state and its read-only view)."""
    record = run.begin_stage("s0")
    s0 = await run.ws.freeze_s0()
    run.end_stage(record, "completed", candidate=s0.name)
    run.note(f"S0 frozen: {len(s0.files)} files")
    run.checkpoint()
    return s0


async def deliver(run: LHRun, outcome: CodingOutcome | None = None) -> dict[str, Any]:
    """Return the run result for the current state (no acceptance yet in this stage set)."""
    if run.acceptance and run.acceptance.get("accepted"):
        return build_report(run, status="accepted", summary=summary_text(run, "accepted"),
                            stop_reason=run.stop_reason or "accepted")
    stage = outcome.stage if outcome is not None else (run.latest.name if run.latest else "s0")
    status = outcome.status if outcome is not None else "completed"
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
    "RECOVERABLE",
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
