"""Shared review limits; an attempt includes snapshot, model and cleanup time."""
from __future__ import annotations


OVERALL_REVIEW_TIMEOUT_SECONDS = 900
GOAL_REVIEW_TIMEOUT_SECONDS = 180
REVIEW_MAX_ATTEMPTS = 2
PROCESS_CLEANUP_RESERVE_SECONDS = 5
REVIEW_RETURN_RESERVE_SECONDS = 10

# Allow two complete overall attempts plus setup and return overhead. The
# original trial deadline remains an independent, potentially tighter bound.
STOP_HOOK_TIMEOUT_SECONDS = (
    REVIEW_MAX_ATTEMPTS * OVERALL_REVIEW_TIMEOUT_SECONDS
    + 2 * REVIEW_RETURN_RESERVE_SECONDS
)


def review_attempt_seconds(scope: str) -> int:
    if scope == "overall":
        return OVERALL_REVIEW_TIMEOUT_SECONDS
    if scope == "goal":
        return GOAL_REVIEW_TIMEOUT_SECONDS
    raise ValueError(f"Unknown review scope: {scope!r}")


def review_attempt_deadline(
    scope: str, *, started_at: float, trial_deadline_unix: float,
    execution_deadline_unix: float | None = None,
    packet_deadline_unix: float | None = None,
    attempt_deadline_unix: float | None = None,
) -> float:
    """Apply every enclosing deadline without renewing an existing attempt."""
    return min(
        started_at + review_attempt_seconds(scope),
        trial_deadline_unix,
        *(deadline for deadline in (
            execution_deadline_unix, packet_deadline_unix, attempt_deadline_unix,
        ) if deadline is not None),
    )
