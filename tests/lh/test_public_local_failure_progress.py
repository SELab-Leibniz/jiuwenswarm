# Copyright (c) 2026 Chrys. All rights reserved.

"""When a criterion's own native call fails to run, which other work goes on.

Each original criterion of a parallel public review has its own native runner
and evidence directory. A native call that fails to run there is local to that
criterion. A later such failure in the same review stays local only when
another original criterion has completed a new reviewed check since the
previous one; otherwise nothing shows that the shared runtime still answers and
the review ends as before.

The plugin, trial budget, shared admission, native model, stage receipts,
criterion store and planning checkpoint are real. Only the native worker is
scripted, and every ordering is fixed by its events, never by sleeping. Each
scenario returns what it observed, so ``tools/record_orders.py`` of the
handoff can record the same runs on another tree without asserting.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip(
    "jiuwenswarm",
    reason="native Jiuwen tests require the reviewed Jiuwen source on PYTHONPATH",
)

from jiuwenswarm.long_horizon.clarification import types
from jiuwenswarm.long_horizon.clarification.budget import SideCallBudgetExhausted, SideCallIntegrityError
from jiuwenswarm.long_horizon.worker import WorkerConfigurationError, WorkerExecutionError, WorkerProtocolError

from jiuwenswarm.lh.public_review import public_failure_metadata, public_review_failure
from test_public_criterion_lanes import criterion_prompt_id
from test_public_independent_criteria import (
    ORDINARY,
    SHORT,
    EventWorker,
    reached,
    reached_while_running,
    stages,
    started,
    resumed,
)
from test_public_pending_sibling import PROMPT, Arm

GEN_INV = "generation-investigation"
GEN_SYNTH = "generation-synthesis"
REVIEW_INV = "review-investigation"
REVIEW_SYNTH = "review-synthesis"


class FailingWorker(EventWorker):
    """EventWorker whose native process exits before it answers at chosen calls.

    Args:
        tmp_path: Directory for the launcher material of this worker.
        failing: Criterion id to the short stage at which its native call fails.
        kinds: Criterion id to the kind of that failure: ``execution`` (the
            default, evidence in the call's own directory), ``outside``
            (evidence in a directory every criterion shares),
            ``configuration`` or ``protocol``.
        hold: ``(criterion, stage)`` calls that wait for their release event.
    """

    def __init__(
        self,
        tmp_path: Path,
        *,
        failing: dict[str, str] | None = None,
        kinds: dict[str, str] | None = None,
        hold: set[tuple[str, str]] | None = None,
    ) -> None:
        super().__init__(tmp_path, hold=hold)
        self.failing = dict(failing or {})
        self.kinds = dict(kinds or {})
        # Once set, every native call that returns from now on fails to run:
        # a fault of the runtime all criteria share.
        self.broken = False
        self.failed: list[tuple[str, str]] = []
        self.order: list[tuple[str, str, str]] = []

    def failure(self, criterion: str, stage: str, output: Path) -> BaseException:
        self.failed.append((criterion, stage))
        self.order.append(("failed", criterion, stage))
        kind = self.kinds.get(criterion, "execution")
        message = "scripted native process exited before it answered"
        if kind == "configuration":
            return WorkerConfigurationError(message, code="NATIVE_CONFIGURATION", output_dir=output)
        if kind == "protocol":
            return WorkerProtocolError(message, code="NATIVE_PROTOCOL", output_dir=output)
        evidence = output.parent.parent / "shared-native-state" if kind == "outside" else output
        return WorkerExecutionError(message, code="NATIVE_FAILED", output_dir=evidence)

    async def run(self, **kwargs):
        output = Path(kwargs["output_dir"])
        criterion = self.names.get(output.parent) or criterion_prompt_id(kwargs["prompt"])
        self.names.setdefault(output.parent, criterion)
        stage = SHORT[kwargs["stage"]]
        key = (criterion, stage)
        self.order.append(("started", criterion, stage))
        try:
            if self.failing.get(criterion) == stage:
                self.calls.append((criterion, stage, False))
                if key in self.release:
                    self.reached[key].set()
                    await self.release[key].wait()
                raise self.failure(criterion, stage, output)
            result = await super().run(**kwargs)
        except asyncio.CancelledError:
            if key not in self.cancelled:
                self.cancelled.append(key)
            self.order.append(("cancelled", criterion, stage))
            raise
        if self.broken:
            raise self.failure(criterion, stage, output)
        self.order.append(("returned", criterion, stage))
        return result


def make_repository(path: Path) -> Path:
    """The ``git_repo_factory`` fixture as a plain function, for the handoff's recorder."""
    import subprocess

    path.mkdir(parents=True)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True, stdin=subprocess.DEVNULL)

    git("init", "-b", "main")
    git("config", "user.email", "prototype@example.invalid")
    git("config", "user.name", "Prototype test")
    (path / "src").mkdir()
    (path / "src/README.md").write_text("Baseline repository.\n")
    git("add", ".")
    git("commit", "-m", "Baseline")
    return path


async def outcome(task: asyncio.Task) -> BaseException | None:
    """The exception the review task ended with, or ``None`` when it returned."""
    try:
        await asyncio.wait_for(task, 20)
    except BaseException as exc:  # The scenario records every ending, cancellation included.
        return exc
    return None


def describe(error: BaseException | None) -> dict[str, Any]:
    if error is None:
        return {"type": None}
    summary: dict[str, Any] = {"type": type(error).__module__ + "." + type(error).__qualname__}
    if not isinstance(error, asyncio.CancelledError):
        summary["metadata"] = list(public_failure_metadata(error))
        summary["also_failed"] = [
            int(note.split()[3]) for note in getattr(error, "__notes__", ()) if note.startswith("public criterion chain ")
        ]
    return summary


def review_progress(error: BaseException | None) -> dict[str, Any] | None:
    """What the suite's review entry recorded on the recoverable failure, if it raised one."""
    progress = public_review_failure(error) if isinstance(error, Exception) else None
    if progress is None:
        return None
    return {
        "reason": progress.reason,
        "cause": progress.cause,
        "phase": progress.phase,
        "criterion_index": progress.criterion_index,
        "criterion_id": progress.criterion_id,
        "completed_criteria": list(progress.completed_criteria),
        "completed_count": progress.completed_count,
        "required_count": progress.required_count,
    }


def observe(
    arm: Arm, worker: FailingWorker, error: BaseException | None, steps: dict[str, Any], *, entry: bool = False,
) -> dict[str, Any]:
    """Everything a scenario left behind, as plain data; ``error`` is kept for the assertions.

    The suite's entry writes its own review prompt, so its checkpoint keys are
    counted rather than named.
    """
    runner = arm.runner
    names = [criterion.id for criterion in arm.criteria]
    calls = {name: stages(worker, name) for name in names}
    outer = arm.outer_rows()
    rows = {row["stage"] for row in outer}
    snapshot = arm.budget.snapshot()
    return {
        "steps": steps,
        "order": [list(item) for item in worker.order],
        "calls": calls,
        "never_called": [name for name in names if not calls[name]],
        "failed": [list(item) for item in worker.failed],
        "cancelled": sorted(list(item) for item in worker.cancelled),
        "completed": [name for name in names if name in runner.public_review_completed],
        "reviewed_checkpoints": None if entry else [
            name for index, name in enumerate(names, 1) if arm.outer_key(index) in rows
        ],
        "reviewed_checkpoint_count": len(outer),
        "outcome": describe(error),
        "progress": review_progress(error),
        "role_calls": dict(sorted(Counter(call["status"] for call in snapshot["calls"]).items())),
        "joined": {
            "planning_calls_active": len(runner.calls.active),
            "planning_calls_unfinished": sum(
                call.state in {"running", "registered", "paused_joined"} for call in runner.calls.history.values()
            ),
            "budget_calls_started": sum(call["status"] == "started" for call in snapshot["calls"]),
            "lane_tasks_alive": sum(task.get_name() == "public-criterion-lanes" for task in asyncio.all_tasks()),
        },
        "error": error,
    }


def joined(seen: dict[str, Any]) -> bool:
    return all(value == 0 for value in seen["joined"].values())


@asynccontextmanager
async def running(review):
    """Run one review coroutine as a task and always join it before the scenario returns."""
    task = asyncio.create_task(review)
    try:
        yield task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def entry_review(arm: Arm):
    """The suite's own public review entry around the scheduler, for this arm's criteria."""
    goal = types.PactGoalContract(
        schema="pact-runtime/goal-contract/v1", goal=PROMPT, acceptance_criteria=list(arm.criteria), non_goals=[],
    )
    plan = types.PactInitialPlan(
        schema="pact-runtime/initial-plan/v1",
        constraints=[],
        missions=[
            {
                "id": "m1",
                "objective": PROMPT,
                "target_ac_ids": [criterion.id for criterion in arm.criteria],
                "dependencies": [],
                "verification_intent": "Check every criterion",
            }
        ],
    )
    return arm.plugin._bounded_public_verification(
        arm.runner,
        arm.context,
        arm.admission,
        SimpleNamespace(rendered=PROMPT),
        SimpleNamespace(delta=""),
        SimpleNamespace(goal_contract=goal, initial_plan=plan),
    )


# -- scenarios ------------------------------------------------------------------


async def new_check_between_failures(
    tmp_path: Path, repository=make_repository, *, entry: bool = False,
) -> dict[str, Any]:
    """A local failure, then a new reviewed check, then a second local failure, with work still queued.

    ``entry`` runs the review through the suite's entry instead of the scheduler call.
    """
    hold = {
        ("ac1", GEN_SYNTH),  # fails to run when released
        ("ac2", REVIEW_SYNTH),  # completes a new reviewed check when released
        ("ac3", GEN_SYNTH),  # fails to run when released
        ("ac4", REVIEW_INV),  # checks generated, strict review admitted
        ("ac5", GEN_INV),
        ("ac6", GEN_INV),
        ("ac7", GEN_INV),  # the last queued original
    }
    worker = FailingWorker(tmp_path, failing={"ac1": GEN_SYNTH, "ac3": GEN_SYNTH}, hold=hold)
    arm = await Arm(tmp_path, repository, count=7, limit=None, worker=worker).prepare()
    steps: dict[str, Any] = {}
    async with running(entry_review(arm) if entry else arm.run()) as task:
        await reached(worker, ("ac1", GEN_SYNTH), ("ac2", REVIEW_SYNTH), ("ac3", GEN_SYNTH), ("ac4", REVIEW_INV))
        worker.release[("ac1", GEN_SYNTH)].set()
        steps["ac5_dispatched_after_the_first_failure"] = await reached_while_running(
            task, worker.reached[("ac5", GEN_INV)]
        )
        worker.release[("ac2", REVIEW_SYNTH)].set()
        steps["ac6_dispatched_after_the_new_check_of_ac2"] = await reached_while_running(
            task, worker.reached[("ac6", GEN_INV)]
        )
        steps["completed_before_the_second_failure"] = sorted(arm.runner.public_review_completed)
        worker.release[("ac3", GEN_SYNTH)].set()
        steps["ac7_dispatched_after_the_second_failure"] = await reached_while_running(
            task, worker.reached[("ac7", GEN_INV)]
        )
        steps["cancelled_when_the_second_failure_was_handled"] = sorted(list(item) for item in worker.cancelled)
        worker.release_all()
        error = await outcome(task)
    return observe(arm, worker, error, steps, entry=entry)


async def failures_without_new_check(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """Two local failures with no new reviewed check between them, work in flight and queued."""
    hold = {("ac1", GEN_SYNTH), ("ac2", GEN_SYNTH), ("ac3", REVIEW_INV), ("ac4", REVIEW_INV), ("ac5", GEN_INV)}
    worker = FailingWorker(tmp_path, failing={"ac1": GEN_SYNTH, "ac2": GEN_SYNTH}, hold=hold)
    arm = await Arm(tmp_path, repository, count=6, limit=None, worker=worker).prepare()
    steps: dict[str, Any] = {}
    async with started(arm) as task:
        await reached(worker, ("ac1", GEN_SYNTH), ("ac2", GEN_SYNTH), ("ac3", REVIEW_INV), ("ac4", REVIEW_INV))
        worker.release[("ac1", GEN_SYNTH)].set()
        steps["ac5_dispatched_after_the_first_failure"] = await reached_while_running(
            task, worker.reached[("ac5", GEN_INV)]
        )
        worker.release[("ac2", GEN_SYNTH)].set()
        error = await outcome(task)
    return observe(arm, worker, error, steps)


async def serial_failures_and_checks(tmp_path: Path, stage: str, repository=make_repository) -> dict[str, Any]:
    """One lane: ac1, ac3 and ac5 fail to run at ``stage``; ac2, ac4 and ac6 complete in between."""
    worker = FailingWorker(tmp_path, failing={"ac1": stage, "ac3": stage, "ac5": stage})
    arm = await Arm(tmp_path, repository, count=6, limit=None, worker=worker).prepare()
    arm.runner.public_concurrency = 1
    error = await outcome(asyncio.create_task(arm.run()))
    return observe(arm, worker, error, {})


async def cache_and_repeated_failure(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """A resumed Work: cached checks and the same failure again are no new progress."""
    worker = FailingWorker(tmp_path, failing={"ac1": GEN_SYNTH}, hold={("ac3", GEN_INV)})
    arm = await Arm(tmp_path, repository, count=4, limit=None, worker=worker).prepare()
    arm.runner.public_concurrency = 1
    async with started(arm) as task:
        await reached(worker, ("ac3", GEN_INV))
        task.cancel()
        error = await outcome(task)
    first = observe(arm, worker, error, {})

    # The same Work again: ac2 is read from its checkpoint, ac1 fails the same
    # way again and ac3 now fails as well; ac4 is still queued.
    worker.calls.clear()
    worker.order.clear()
    worker.failed.clear()
    worker.cancelled.clear()
    worker.release, worker.reached = {}, {}
    worker.failing["ac3"] = GEN_SYNTH
    await resumed(arm)
    arm.runner.public_concurrency = 1
    error = await outcome(asyncio.create_task(arm.run()))
    return {"first": first, "second": observe(arm, worker, error, {})}


async def runtime_breaks(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """The shared runtime stops answering after a local failure and a new reviewed check."""
    hold = {
        ("ac1", GEN_SYNTH),
        ("ac2", REVIEW_SYNTH),
        ("ac3", REVIEW_INV),
        ("ac4", REVIEW_INV),
        ("ac5", GEN_INV),
        ("ac6", GEN_INV),
    }
    worker = FailingWorker(tmp_path, failing={"ac1": GEN_SYNTH}, hold=hold)
    arm = await Arm(tmp_path, repository, count=7, limit=None, worker=worker).prepare()
    steps: dict[str, Any] = {}
    async with started(arm) as task:
        await reached(worker, ("ac1", GEN_SYNTH), ("ac2", REVIEW_SYNTH), ("ac3", REVIEW_INV), ("ac4", REVIEW_INV))
        worker.release[("ac1", GEN_SYNTH)].set()
        steps["ac5_dispatched_after_the_first_failure"] = await reached_while_running(
            task, worker.reached[("ac5", GEN_INV)]
        )
        worker.release[("ac2", REVIEW_SYNTH)].set()
        steps["ac6_dispatched_after_the_new_check_of_ac2"] = await reached_while_running(
            task, worker.reached[("ac6", GEN_INV)]
        )
        worker.broken = True
        # Only ac3 is let go; ac4, ac5 and ac6 stay in flight.
        worker.release[("ac3", REVIEW_INV)].set()
        error = await outcome(task)
    return observe(arm, worker, error, steps)


async def other_failure_after_new_check(tmp_path: Path, kind: str, repository=make_repository) -> dict[str, Any]:
    """A local failure, a new reviewed check, then a failure of ``kind`` in ac3."""
    hold = {("ac1", GEN_SYNTH), ("ac2", REVIEW_SYNTH), ("ac3", GEN_SYNTH), ("ac4", REVIEW_INV), ("ac5", GEN_INV),
            ("ac6", GEN_INV)}
    worker = FailingWorker(
        tmp_path, failing={"ac1": GEN_SYNTH, "ac3": GEN_SYNTH}, kinds={"ac3": kind}, hold=hold,
    )
    arm = await Arm(tmp_path, repository, count=7, limit=None, worker=worker).prepare()
    steps: dict[str, Any] = {}
    async with started(arm) as task:
        await reached(worker, ("ac1", GEN_SYNTH), ("ac2", REVIEW_SYNTH), ("ac3", GEN_SYNTH), ("ac4", REVIEW_INV))
        worker.release[("ac1", GEN_SYNTH)].set()
        steps["ac5_dispatched_after_the_first_failure"] = await reached_while_running(
            task, worker.reached[("ac5", GEN_INV)]
        )
        worker.release[("ac2", REVIEW_SYNTH)].set()
        steps["ac6_dispatched_after_the_new_check_of_ac2"] = await reached_while_running(
            task, worker.reached[("ac6", GEN_INV)]
        )
        worker.release[("ac3", GEN_SYNTH)].set()
        error = await outcome(task)
    return observe(arm, worker, error, steps)


async def global_stop_after_local_failure(tmp_path: Path, stop: str, repository=make_repository) -> dict[str, Any]:
    """Two lanes: ac1 fails to run, its lane takes ac3, then the whole review is stopped."""
    hold = {("ac1", GEN_SYNTH), ("ac2", GEN_INV), ("ac3", GEN_INV)}
    worker = FailingWorker(tmp_path, failing={"ac1": GEN_SYNTH}, hold=hold)
    arm = await Arm(tmp_path, repository, count=5, limit=None, worker=worker).prepare()
    arm.runner.public_concurrency = 2
    steps: dict[str, Any] = {}
    async with started(arm) as task:
        await reached(worker, ("ac1", GEN_SYNTH), ("ac2", GEN_INV))
        worker.release[("ac1", GEN_SYNTH)].set()
        steps["ac3_dispatched_after_the_first_failure"] = await reached_while_running(
            task, worker.reached[("ac3", GEN_INV)]
        )
        if stop == "cancel":
            task.cancel()
        else:
            if stop == "abort":
                arm.runner.abort.set()
            else:
                arm.context.deadline = time.time() - 1
            worker.release_all()
        error = await outcome(task)
    seen = observe(arm, worker, error, steps)
    seen["expected_type"] = {"cancel": asyncio.CancelledError, "abort": arm.runner.stopped}.get(
        stop, arm.runner.exhausted
    )
    return seen


async def budget_refusal_after_local_failure(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """Two lanes under a seven-call trial limit: ac1 fails to run, then a mandatory call is refused."""
    hold = {("ac2", GEN_INV), ("ac3", GEN_INV)}
    worker = FailingWorker(tmp_path, failing={"ac1": GEN_SYNTH}, hold=hold)
    arm = await Arm(tmp_path, repository, count=3, limit=7, worker=worker).prepare()
    arm.runner.public_concurrency = 2
    steps: dict[str, Any] = {}
    async with started(arm) as task:
        await reached(worker, ("ac2", GEN_INV))
        steps["ac3_dispatched_after_the_first_failure"] = await reached_while_running(
            task, worker.reached[("ac3", GEN_INV)]
        )
        worker.release_all()
        error = await outcome(task)
    seen = observe(arm, worker, error, steps)
    seen["refused"] = arm.inner.refused
    return seen


async def review_entry(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """The planner's case through the suite's own review entry."""
    return await new_check_between_failures(tmp_path, repository, entry=True)


# -- tests ----------------------------------------------------------------------


def run(scenario, *args) -> dict[str, Any]:
    return asyncio.run(scenario(*args))


def test_a_new_reviewed_check_between_two_execution_failures_keeps_the_queue(tmp_path, git_repo_factory):
    seen = run(new_check_between_failures, tmp_path, git_repo_factory)
    steps = seen["steps"]
    assert steps["ac5_dispatched_after_the_first_failure"]
    assert steps["ac6_dispatched_after_the_new_check_of_ac2"]
    assert steps["completed_before_the_second_failure"] == ["ac2"]
    # ac2 completed a new reviewed check after the first failure, so the second
    # one is local too: the last queued original is dispatched while ac4, ac5
    # and ac6 are still in flight, and nothing is cancelled.
    assert steps["ac7_dispatched_after_the_second_failure"]
    assert steps["cancelled_when_the_second_failure_was_handled"] == []
    reviewed = ["ac2", "ac4", "ac5", "ac6", "ac7"]
    assert seen["completed"] == seen["reviewed_checkpoints"] == reviewed
    for criterion in reviewed:
        assert seen["calls"][criterion] == ORDINARY
    # New checks completed after ac1 failed, so ac1 is asked once more after
    # the lanes joined; it fails again and ac3 is not retried.
    assert seen["calls"]["ac1"] == [GEN_INV, GEN_SYNTH, GEN_INV, GEN_SYNTH]
    assert seen["calls"]["ac3"] == [GEN_INV, GEN_SYNTH]
    assert seen["failed"] == [["ac1", GEN_SYNTH], ["ac3", GEN_SYNTH], ["ac1", GEN_SYNTH]]
    assert seen["cancelled"] == [] and seen["never_called"] == []
    # Both original failures stand; the full contract stays incomplete.
    assert isinstance(seen["error"], WorkerExecutionError)
    assert seen["outcome"]["metadata"][2] == 1 and seen["outcome"]["also_failed"] == [3]
    assert seen["role_calls"] == {"completed": 23, "error": 3}
    assert joined(seen)


def test_two_execution_failures_without_a_new_reviewed_check_end_the_review(tmp_path, git_repo_factory):
    seen = run(failures_without_new_check, tmp_path, git_repo_factory)
    assert seen["steps"]["ac5_dispatched_after_the_first_failure"]
    # Nothing shows that the shared runtime still answers: the second failure
    # ends the review, its in-flight siblings are cancelled and joined and the
    # last queued original is never dispatched.
    assert seen["failed"] == [["ac1", GEN_SYNTH], ["ac2", GEN_SYNTH]]
    assert seen["cancelled"] == [["ac3", REVIEW_INV], ["ac4", REVIEW_INV], ["ac5", GEN_INV]]
    assert seen["never_called"] == ["ac6"]
    assert seen["completed"] == seen["reviewed_checkpoints"] == []
    assert isinstance(seen["error"], WorkerExecutionError)
    assert seen["outcome"]["metadata"][2] == 1 and seen["outcome"]["also_failed"] == [2]
    assert joined(seen)


@pytest.mark.parametrize("stage", [GEN_INV, REVIEW_SYNTH])
def test_each_new_reviewed_check_keeps_the_next_execution_failure_local(tmp_path, git_repo_factory, stage):
    seen = run(serial_failures_and_checks, tmp_path, stage, git_repo_factory)
    # ac1 is retried once after the lanes joined and fails again.
    assert seen["failed"] == [["ac1", stage], ["ac3", stage], ["ac5", stage], ["ac1", stage]]
    assert seen["completed"] == seen["reviewed_checkpoints"] == ["ac2", "ac4", "ac6"]
    assert seen["never_called"] == [] and seen["cancelled"] == []
    assert isinstance(seen["error"], WorkerExecutionError)
    assert seen["outcome"]["metadata"][2] == 1 and seen["outcome"]["also_failed"] == [3, 5]
    assert joined(seen)


def test_cached_checks_and_a_repeated_failure_are_not_new_progress(tmp_path, git_repo_factory):
    seen = run(cache_and_repeated_failure, tmp_path, git_repo_factory)
    first, second = seen["first"], seen["second"]
    assert isinstance(first["error"], asyncio.CancelledError)
    assert first["completed"] == first["reviewed_checkpoints"] == ["ac2"]
    # ac2 is only read from its checkpoint and ac1 fails as before: when ac3
    # fails, no new reviewed check exists since ac1's failure.
    assert second["calls"]["ac2"] == []
    assert second["completed"] == ["ac2"]
    assert second["failed"] == [["ac1", GEN_SYNTH], ["ac3", GEN_SYNTH]]
    assert second["never_called"] == ["ac2", "ac4"]
    assert isinstance(second["error"], WorkerExecutionError)
    assert second["outcome"]["metadata"][2] == 1 and second["outcome"]["also_failed"] == [3]
    assert joined(first) and joined(second)


def test_a_runtime_that_stops_answering_ends_the_review_without_new_progress(tmp_path, git_repo_factory):
    seen = run(runtime_breaks, tmp_path, git_repo_factory)
    assert seen["steps"]["ac5_dispatched_after_the_first_failure"]
    assert seen["steps"]["ac6_dispatched_after_the_new_check_of_ac2"]
    # ac3 is the first failure since ac2's new check and stays local, so its
    # lane takes ac7. ac7 fails at once with no new check in between: that
    # ends the review, and ac4, ac5 and ac6 are cancelled and joined.
    assert seen["failed"] == [["ac1", GEN_SYNTH], ["ac3", REVIEW_INV], ["ac7", GEN_INV]]
    assert seen["cancelled"] == [["ac4", REVIEW_INV], ["ac5", GEN_INV], ["ac6", GEN_INV]]
    assert seen["completed"] == ["ac2"] and seen["never_called"] == []
    assert isinstance(seen["error"], WorkerExecutionError)
    assert seen["outcome"]["metadata"][2] == 1 and seen["outcome"]["also_failed"] == [3, 7]
    assert joined(seen)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("outside", WorkerExecutionError),
        ("configuration", WorkerConfigurationError),
        ("protocol", SideCallIntegrityError),
    ],
)
def test_a_failure_that_is_not_local_ends_the_review_despite_a_new_check(tmp_path, git_repo_factory, kind, expected):
    seen = run(other_failure_after_new_check, tmp_path, kind, git_repo_factory)
    assert seen["steps"]["ac5_dispatched_after_the_first_failure"]
    assert seen["steps"]["ac6_dispatched_after_the_new_check_of_ac2"]
    assert seen["failed"] == [["ac1", GEN_SYNTH], ["ac3", GEN_SYNTH]]
    assert seen["cancelled"] == [["ac4", REVIEW_INV], ["ac5", GEN_INV], ["ac6", GEN_INV]]
    assert seen["never_called"] == ["ac7"]
    assert seen["completed"] == ["ac2"]
    assert isinstance(seen["error"], expected)
    assert seen["outcome"]["metadata"][2] == 3
    assert joined(seen)


@pytest.mark.parametrize("stop", ["cancel", "abort", "deadline"])
def test_a_global_stop_after_a_local_failure_keeps_its_original_path(tmp_path, git_repo_factory, stop):
    seen = run(global_stop_after_local_failure, tmp_path, stop, git_repo_factory)
    assert seen["steps"]["ac3_dispatched_after_the_first_failure"]
    assert isinstance(seen["error"], seen["expected_type"])
    assert not isinstance(seen["error"], WorkerExecutionError)
    if stop == "cancel":
        assert seen["cancelled"] == [["ac2", GEN_INV], ["ac3", GEN_INV]]
    assert seen["never_called"] == ["ac4", "ac5"]
    assert seen["completed"] == []
    assert joined(seen)


def test_a_budget_refusal_after_a_local_failure_keeps_its_original_path(tmp_path, git_repo_factory):
    seen = run(budget_refusal_after_local_failure, tmp_path, git_repo_factory)
    assert seen["steps"]["ac3_dispatched_after_the_first_failure"]
    assert isinstance(seen["error"], SideCallBudgetExhausted)
    assert not isinstance(seen["error"], WorkerExecutionError)
    assert seen["refused"]
    assert sum(seen["role_calls"].values()) <= 7
    assert seen["completed"] == []
    assert joined(seen)


def test_the_review_entry_reports_every_reviewed_criterion_and_the_first_failure(tmp_path, git_repo_factory):
    seen = run(review_entry, tmp_path, git_repo_factory)
    assert seen["steps"]["ac7_dispatched_after_the_second_failure"]
    progress = seen["progress"]
    assert progress is not None
    assert (progress["cause"], progress["phase"], progress["criterion_index"], progress["criterion_id"]) == (
        "worker_execution", "generation", 1, "ac1",
    )
    # The contract stays incomplete; every other criterion's reviewed check is on record.
    assert progress["completed_criteria"] == ["ac2", "ac4", "ac5", "ac6", "ac7"]
    assert (progress["completed_count"], progress["required_count"]) == (5, 7)
    assert seen["reviewed_checkpoint_count"] == 5
    assert seen["failed"] == [["ac1", GEN_SYNTH], ["ac3", GEN_SYNTH], ["ac1", GEN_SYNTH]]
    assert seen["cancelled"] == [] and seen["never_called"] == []
    assert joined(seen)


class OnceFailingWorker(FailingWorker):
    """FailingWorker whose scripted failures each happen only on the first call."""

    def failure(self, criterion: str, stage: str, output: Path) -> BaseException:
        self.failing.pop(criterion, None)
        return super().failure(criterion, stage, output)


async def transient_failure_then_checks(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """One lane: ac1's native call fails once, then ac2 and ac3 complete new reviewed checks."""
    worker = OnceFailingWorker(tmp_path, failing={"ac1": GEN_SYNTH})
    arm = await Arm(tmp_path, repository, count=3, limit=None, worker=worker).prepare()
    arm.runner.public_concurrency = 1
    error = await outcome(asyncio.create_task(arm.run()))
    return observe(arm, worker, error, {})


async def failure_without_later_check(tmp_path: Path, repository=make_repository) -> dict[str, Any]:
    """One lane: ac1 and ac2 complete, then ac3's native call fails once with nothing after it."""
    worker = OnceFailingWorker(tmp_path, failing={"ac3": GEN_SYNTH})
    arm = await Arm(tmp_path, repository, count=3, limit=None, worker=worker).prepare()
    arm.runner.public_concurrency = 1
    error = await outcome(asyncio.create_task(arm.run()))
    return observe(arm, worker, error, {})


def test_a_transient_local_failure_is_asked_again_once_the_runtime_answers(tmp_path, git_repo_factory):
    seen = run(transient_failure_then_checks, tmp_path, git_repo_factory)
    # ac2 and ac3 completed new reviewed checks after ac1's call failed to run,
    # so ac1 is asked once more on a fresh runner and the review completes.
    assert seen["failed"] == [["ac1", GEN_SYNTH]]
    assert seen["error"] is None
    assert seen["completed"] == seen["reviewed_checkpoints"] == ["ac1", "ac2", "ac3"]
    assert seen["calls"]["ac1"] == [GEN_INV, GEN_SYNTH, *ORDINARY]
    assert joined(seen)


def test_a_local_failure_with_no_later_check_is_not_asked_again(tmp_path, git_repo_factory):
    seen = run(failure_without_later_check, tmp_path, git_repo_factory)
    # Nothing completed after ac3 failed: nothing shows the runtime answers again.
    assert seen["failed"] == [["ac3", GEN_SYNTH]]
    assert seen["calls"]["ac3"] == [GEN_INV, GEN_SYNTH]
    assert isinstance(seen["error"], WorkerExecutionError)
    assert seen["completed"] == ["ac1", "ac2"]
    assert joined(seen)


@pytest.mark.parametrize(
    ("message", "retryable"),
    [
        (
            "[181001] model call failed, reason: openAI API async stream error: RemoteProtocolError: "
            "peer closed connection without sending complete message body (incomplete chunked read)",
            True,
        ),
        ("[181001] model call failed, reason: openAI API async stream error: ReadError", True),
        ("[181001] model call failed, reason: openAI API async stream error: AuthenticationError", False),
        ("RemoteProtocolError: peer closed connection", False),
    ],
)
def test_a_peer_closed_stream_is_a_retryable_public_transport_failure(message, retryable):
    from jiuwenswarm.lh.plugins.native_checkpoint import _RETRYABLE_STREAM

    assert bool(_RETRYABLE_STREAM.match(message)) is retryable


# -- settling a retried native failure ----------------------------------------


class RetryKindWorker(FailingWorker):
    """FailingWorker whose chosen criterion fails once, then meets ``retry`` on its next call."""

    def __init__(self, tmp_path: Path, *, criterion: str, retry: BaseException | None, **kwargs) -> None:
        super().__init__(tmp_path, failing={criterion: GEN_SYNTH}, **kwargs)
        self.target = criterion
        self.retry = retry
        self.seen = 0

    def failure(self, criterion: str, stage: str, output: Path) -> BaseException:
        self.failing.pop(criterion, None)
        return super().failure(criterion, stage, output)

    async def run(self, **kwargs):
        output = Path(kwargs["output_dir"])
        criterion = self.names.get(output.parent) or criterion_prompt_id(kwargs["prompt"])
        if criterion == self.target and self.target not in self.failing:
            self.seen += 1
            if self.seen == 1 and self.retry is not None:
                self.calls.append((criterion, SHORT[kwargs["stage"]], False))
                raise self.retry
        return await super().run(**kwargs)


async def retry_meets(tmp_path: Path, retry: BaseException | None, limit: int | None,
                      repository=make_repository) -> dict[str, Any]:
    """One lane: ac1 fails to run, ac2 and ac3 complete, then ac1's retry meets ``retry``."""
    worker = RetryKindWorker(tmp_path, criterion="ac1", retry=retry)
    arm = await Arm(tmp_path, repository, count=3, limit=limit, worker=worker).prepare()
    arm.runner.public_concurrency = 1
    error = await outcome(asyncio.create_task(arm.run()))
    seen = observe(arm, worker, error, {})
    seen["budget_calls"] = len(arm.budget.snapshot()["calls"])
    seen["ac1_input_tokens"] = next(
        (
            row["payload"]["original_usage"].get("input_tokens")
            for row in arm.outer_rows()
            if row["stage"] == arm.outer_key(1)
        ),
        None,
    )
    return seen


def test_a_new_failure_during_the_retry_is_not_reported_as_the_old_one(tmp_path, git_repo_factory):
    denied = PermissionError("retry native root unavailable")
    seen = run(retry_meets, tmp_path, denied, None, git_repo_factory)
    # The retry met a failure of its own; it is not the first native failure again.
    assert seen["error"] is denied
    assert public_failure_metadata(seen["error"])[2] == 1
    assert seen["completed"] == ["ac2", "ac3"]
    assert joined(seen)


def test_a_retry_that_cannot_afford_its_mandatory_calls_is_not_started(tmp_path, git_repo_factory):
    # ac1's failed pair and the four calls of ac2 and ac3 leave fewer than the
    # four a fresh generation and review need.
    seen = run(retry_meets, tmp_path, None, 12, git_repo_factory)
    assert seen["calls"]["ac1"] == [GEN_INV, GEN_SYNTH]
    assert isinstance(seen["error"], WorkerExecutionError)
    assert seen["completed"] == ["ac2", "ac3"]
    assert seen["budget_calls"] <= 12
    assert joined(seen)


def test_a_successful_retry_keeps_the_failed_attempts_usage(tmp_path, git_repo_factory):
    seen = run(retry_meets, tmp_path, None, None, git_repo_factory)
    assert seen["error"] is None
    assert seen["completed"] == ["ac1", "ac2", "ac3"]
    assert seen["calls"]["ac1"] == [GEN_INV, GEN_SYNTH, *ORDINARY]
    # Every completed native call reports one input token. ac1's stored usage
    # holds its four retried calls and the investigation of the failed attempt.
    assert seen["ac1_input_tokens"] == len(ORDINARY) + 1
    assert joined(seen)


class _Projection:
    """An admission whose projection answers for one deadline and records each stage plan."""

    supports_following_optional_projection = True

    def __init__(self, deadline: float, now: float, *, stop: BaseException | None = None) -> None:
        self.deadline, self.now, self.stop = deadline, now, stop
        self.plans: list[tuple[str, ...]] = []

    def raise_if_optional_stopped(self, stage: str) -> None:
        if self.stop is not None:
            raise self.stop

    def optional_pair_stop(self, first: str, second: str, *, following_stages=()) -> str | None:
        self.plans.append((first, second, *following_stages))
        return None if self.now < self.deadline else "window_budget_exhausted"


def _retry_runner(context_admission: _Projection, now: float, ceiling: float) -> SimpleNamespace:
    from jiuwenswarm.lh.plugins.native_checkpoint import NativeStageRunner

    runner = SimpleNamespace(
        guard=lambda: None,
        active_deadline=ceiling,
        clock=lambda: now,
        context=SimpleNamespace(admission=context_admission),
    )
    return lambda child: NativeStageRunner._native_retry_allowed(runner, child)


def test_a_retry_is_projected_in_the_extended_review_window():
    # The original soft deadline 100 has passed at 110; the review was extended to 200.
    soft, review = _Projection(100.0, 110.0), _Projection(200.0, 110.0)
    allowed = _retry_runner(soft, 110.0, 200.0)
    assert allowed(SimpleNamespace(side_call_admission=review)) is True
    assert review.plans == [(
        "public-verification-ac1-investigation", "public-verification-ac1-synthesis",
        "public-verification-review-ac1-investigation", "public-verification-review-ac1-synthesis",
    )]
    assert soft.plans == []
    # Without a failed child the planning admission still decides, as before.
    assert allowed(None) is False


def test_a_hard_stop_of_the_review_window_propagates_from_the_retry_check():
    stopped = SideCallBudgetExhausted("trial budget exhausted")
    review = _Projection(200.0, 110.0, stop=stopped)
    allowed = _retry_runner(_Projection(100.0, 110.0), 110.0, 200.0)
    with pytest.raises(SideCallBudgetExhausted) as raised:
        allowed(SimpleNamespace(side_call_admission=review))
    assert raised.value is stopped
    assert review.plans == []
