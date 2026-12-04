"""Review-only deadline views and cancellation cleanup on real native types."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.lh.file_artifacts import ClarificationBudgetExhausted, FileArtifacts
from jiuwenswarm.lh.plugins.native import NativeClarification, PublicRepairCap
from jiuwenswarm.lh.plugins.native_checkpoint import NativeStageRunner
from jiuwenswarm.lh.ports import PlanningWindow
from jiuwenswarm.lh.public_review import PlanningWindowElapsed
from jiuwenswarm.long_horizon.clarification.budget import SideCallBudgetExhausted
from jiuwenswarm.long_horizon.pact.long_horizon_evidence import BenchSideCallAdmission
from jiuwenswarm.long_horizon.worker import WorkerExecutionError, WorkerResult
from jiuwenswarm.pact_core.benchmark.budget import BenchBudget
from jiuwenswarm.pact_core.benchmark.types import BenchConfig

OWNER = "clarification_ratio_default"


class _Stopped(Exception):
    pass


def _budget(tmp_path: Path, *, limit: int = 1) -> BenchBudget:
    return BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="review-bound", trial_id="t", budget_seconds=600, max_role_calls=limit),
        "work",
    )


def _file_admission(budget: BenchBudget, tmp_path: Path, deadline: float):
    return FileArtifacts().make_admission(
        budget,
        deadline=deadline,
        workdir=tmp_path,
        adapter_id="file",
        stop_requested=lambda: False,
    )


def _native_admission(budget: BenchBudget, tmp_path: Path, deadline: float):
    return BenchSideCallAdmission(
        budget,
        deadline=deadline,
        workdir=tmp_path,
        adapter_id="native",
        stop_requested=lambda: False,
    )


@pytest.mark.parametrize(
    ("make", "exhausted"),
    [
        pytest.param(_file_admission, ClarificationBudgetExhausted, id="file"),
        pytest.param(_native_admission, SideCallBudgetExhausted, id="native"),
    ],
)
def test_deadline_view_shares_owner_refusal_and_accounting(tmp_path, make, exhausted):
    budget = _budget(tmp_path)
    deadline = time.time() + 60
    owner = make(budget, tmp_path, deadline)
    review = owner.with_deadline(deadline + 60)
    assert review is not owner
    assert (review.deadline if hasattr(review, "deadline") else review._deadline) == deadline + 60
    ticket = review.admit("first")
    review.finish(ticket, status="completed")
    with pytest.raises(exhausted):
        review.admit("second")
    assert review.refused == owner.refused == "role_budget_exhausted"
    assert owner.admitted == ["first"]
    assert budget.snapshot()["role_calls"] == 1


def test_public_repair_cap_deadline_view_keeps_capped_and_forwarding(tmp_path):
    budget = _budget(tmp_path)
    inner = _native_admission(budget, tmp_path, time.time() + 60)
    owner = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    first = "requirement-clarification-public-verification:ac1:attempt-4"
    second = "requirement-clarification-public-verification:ac2:attempt-4"
    with pytest.raises(SideCallBudgetExhausted):
        owner.admit(first)
    review = owner.with_deadline(time.time() + 120)
    assert isinstance(review, PublicRepairCap)
    assert review.capped is owner.capped
    assert review.refused is None
    with pytest.raises(SideCallBudgetExhausted):
        review.admit(second)
    assert owner.capped == [first, second]
    ticket = review.admit("ordinary")
    review.finish(ticket, status="completed")
    with pytest.raises(SideCallBudgetExhausted):
        review.admit("ordinary-2")
    assert review.refused == owner.refused == "role_budget_exhausted"
    assert inner.admitted == ["ordinary"]
    assert budget.snapshot()["role_calls"] == 1


def test_public_repair_cap_keeps_legacy_path_without_a_deadline_view():
    class NoView:
        refused = None

        def admit(self, stage):
            return object()

    assert PublicRepairCap(NoView(), SideCallBudgetExhausted, attempts=3).with_deadline(1.0) is None


def test_planning_call_cache_keeps_the_original_key_outside_the_review_lane(tmp_path):
    plugin = object.__new__(NativeClarification)
    plugin._planning_call_managers = {}
    first = SimpleNamespace(binding="binding", deadline=100.0)
    second = SimpleNamespace(binding="binding", deadline=200.0)
    normal_key = (str(tmp_path.absolute()), "binding")
    plugin._register_planning_calls(tmp_path, "binding", first)
    assert set(plugin._planning_call_managers) == {normal_key}
    plugin._register_planning_calls(tmp_path, "binding", second)
    assert plugin._planning_call_managers[normal_key] is first
    review_key = (*normal_key, "public-review:200.0")
    plugin.public_calls = second
    plugin._register_planning_calls(tmp_path, "binding", second)
    assert plugin._planning_call_managers[review_key] is second


def _watchdog_plugin() -> NativeClarification:
    plugin = object.__new__(NativeClarification)
    plugin._side_context = {"abort": threading.Event()}
    plugin.artifacts = SimpleNamespace(stopped=_Stopped)
    return plugin


def _window(*, soft: float, ceiling: float) -> PlanningWindow:
    return PlanningWindow(owner=OWNER, soft_deadline=soft, ceiling=ceiling, slice_seconds=0.5)


@pytest.mark.asyncio
async def test_outer_cancellation_during_child_cleanup_is_preserved(monkeypatch):
    monkeypatch.setattr(
        "jiuwenswarm.lh.plugins.native.PUBLIC_VERIFICATION_DEADLINE_MARGIN_SECONDS", 0.01
    )
    cleanup_started = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleaned = False

    class Runner:
        def public_review_progress(self, prompt, criteria, *, validated=False):
            return ()

        async def generate_public_verification(self, prompt, *, acceptance_criteria):
            nonlocal cleaned
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cleanup_started.set()
                await cleanup_release.wait()
                cleaned = True
                raise

    started = time.time()
    task = asyncio.create_task(
        _watchdog_plugin()._watch_public_review(
            Runner(),
            "prompt",
            (),
            window=_window(soft=started + 0.05, ceiling=started + 1.0),
            clock=time.time,
        )
    )
    await asyncio.wait_for(cleanup_started.wait(), timeout=1.0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned


@pytest.mark.asyncio
async def test_watchdog_keeps_a_child_result_that_wins_the_cancel_race(monkeypatch):
    monkeypatch.setattr(
        "jiuwenswarm.lh.plugins.native.PUBLIC_VERIFICATION_DEADLINE_MARGIN_SECONDS", 0.01
    )

    class Runner:
        def public_review_progress(self, prompt, criteria, *, validated=False):
            return ()

        async def generate_public_verification(self, prompt, *, acceptance_criteria):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                return "late", {"ok": True}

    started = time.time()
    result = await _watchdog_plugin()._watch_public_review(
        Runner(),
        "prompt",
        (),
        window=_window(soft=started + 0.05, ceiling=started + 1.0),
        clock=time.time,
    )
    assert result == ("late", {"ok": True})


def _stage_runner(tmp_path: Path, *, now: float, soft: float, ceiling: float):
    runner = object.__new__(NativeStageRunner)
    runner.clock = lambda: now
    runner.context = SimpleNamespace(deadline=soft)
    runner.review_window = None
    runner.review_ceiling = ceiling
    runner._public_review_depth = 1
    runner.public_review_progress_validated = False
    runner.checkpoint = SimpleNamespace(binding="binding")
    runner.exhausted = _Stopped
    runner.guard = lambda: None
    return runner


def _transport_failure(tmp_path: Path) -> WorkerExecutionError:
    return WorkerExecutionError(
        "transport",
        code="NATIVE_FAILED",
        output_dir=tmp_path,
        result=WorkerResult(
            final_text="", events=[], session_id="s", usage={}, status="failed", exit_code=1
        ),
    )


@pytest.mark.asyncio
async def test_transport_retry_before_validated_progress_keeps_the_soft_bound(tmp_path, monkeypatch):
    import jiuwenswarm.lh.plugins.native_checkpoint as checkpoint_module

    proof = {"reason": "transport_idle_stream", "failed_request_id": "r1"}
    monkeypatch.setattr(checkpoint_module, "_public_stream_failure", lambda *args: proof)
    child = SimpleNamespace(output_dir=tmp_path / "child")
    child.output_dir.mkdir()
    calls: list[int] = []
    failure = _transport_failure(tmp_path)

    async def generate(prompt, *, acceptance_criteria):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise failure
        return SimpleNamespace(), {}

    child.generate_public_verification = generate
    now = 1050.0
    runner = _stage_runner(tmp_path, now=now, soft=1000.0, ceiling=1200.0)

    with pytest.raises(WorkerExecutionError):
        await runner.public_invoke("prompt", SimpleNamespace(id="ac1"), {}, child)
    assert failure.public_transport_stop is not None
    assert failure.public_transport_stop.reason == "public_transport_retry_no_time"
    assert calls == [1]

    # A completed checkpoint proves progress, so the review ceiling applies.
    runner.public_review_progress_validated = True

    async def no_sleep(seconds):
        assert seconds >= 0

    monkeypatch.setattr(checkpoint_module.asyncio, "sleep", no_sleep)
    value, usage = await runner.public_invoke("prompt", SimpleNamespace(id="ac1"), {}, child)
    assert value is not None and usage == {}
    assert calls == [1, 2]
