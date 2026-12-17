# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise hosted review slices without waiting on a model or a wall clock."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jiuwenswarm.long_horizon.clarification.budget import SideCallIntegrityError
from jiuwenswarm.long_horizon.clarification.model import JiuwenClarificationModel
from jiuwenswarm.long_horizon.clarification.verification import PublicCheck, PublicVerification
from jiuwenswarm.long_horizon.flow import public_checks as checks
from jiuwenswarm.long_horizon.flow import resume
from jiuwenswarm.long_horizon.flow.public_progress import PROGRESS
from jiuwenswarm.long_horizon.flow.run import LHRun
from jiuwenswarm.long_horizon.host.context import LHRunContext, LongHorizonConfig, RunArgs
from jiuwenswarm.long_horizon.host.workspace import Candidate


def _run(tmp_path, *, strict=True):
    ctx = LHRunContext(
        run_id="public", session_id="team", script_path="", project_dir=tmp_path, team_ws_root=tmp_path,
        artifacts_root=tmp_path / "artifacts", args=RunArgs(task="Optimize"), relaunch_kind=None,
        leader=None, build_context=None, config=LongHorizonConfig(require_complete_public_review=strict),
        bound_at=1000, deadline_unix=2000,
    )
    run = LHRun.from_context(ctx)
    snapshot = SimpleNamespace(artifact_root=ctx.artifacts_root / "source", manifest_hash="frozen")
    run.ws.s0 = Candidate("s0", snapshot, "original", commit="baseline")
    run.ws.latest = Candidate("p0", snapshot, "draft", commit="sealed")
    run.outcomes["p0"] = {"stage": "p0", "candidate": "p0", "status": "completed"}
    run.planning_deadline = 1250  # Understand started at 1050, after P0.
    run.contract["acceptance_criteria"] = [{"id": key, "text": key} for key in ("first", "second", "third")]
    return run


def _reviewed(key):
    check = PublicCheck(id="check", command="python -m pytest", target_ac_ids=[key], rationale="Exercise it")
    return PublicVerification(schema="jiuwenswarm/pact-public-verification/v1", status="ready",
                              reason="Independently reviewed", checks=[check])


@pytest.fixture
def clock(monkeypatch):
    """Advance only when all currently running lanes are waiting."""
    state = SimpleNamespace(now=1200, boundaries=[], release=asyncio.Event())

    async def wait(tasks, *, timeout, return_when):
        assert return_when == asyncio.FIRST_COMPLETED
        await asyncio.sleep(0)
        done = {task for task in tasks if task.done()}
        if not done:
            state.now += timeout
            state.boundaries.append(state.now)
            state.release.set()
        return done, tasks - done

    monkeypatch.setattr(checks, "time", SimpleNamespace(time=lambda: state.now))
    monkeypatch.setattr(checks.asyncio, "wait", wait)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", [True, False])
async def test_new_progress_keeps_the_same_worker_and_caps_the_last_slice(tmp_path, monkeypatch, clock, finish):
    run = _run(tmp_path)
    started = []

    async def review(run, s0, criterion, prompt, deadline):
        started.append((criterion.id, deadline))
        if criterion.id == "second":
            await clock.release.wait()
        if criterion.id == "third":
            if finish:
                await clock.release.wait()
            else:
                await asyncio.Event().wait()
        return _reviewed(criterion.id), ""

    monkeypatch.setattr(checks, "_criterion", review)
    result = await checks.public_checks(run, run.ws.s0)
    assert started == [("first", 1500), ("second", 1500), ("third", 1500)]
    assert run.planning_deadline == 1250
    assert clock.boundaries == ([1235] if finish else [1235, 1435, 1485])
    assert result.complete is finish
    assert len(result.checks) == (3 if finish else 2)
    if not finish:
        assert result.criteria["third"]["reason"] == "timeout_before_planning_deadline"


@pytest.mark.asyncio
async def test_same_reviewed_set_cannot_buy_a_second_extension(tmp_path, monkeypatch, clock):
    run = _run(tmp_path)

    async def review(run, s0, criterion, prompt, deadline):
        if criterion.id == "third":
            await asyncio.Event().wait()
        return _reviewed(criterion.id), ""

    monkeypatch.setattr(checks, "_criterion", review)
    result = await checks.public_checks(run, run.ws.s0)
    assert clock.boundaries == [1235, 1435]
    assert not result.complete and len(result.checks) == 2


@pytest.mark.asyncio
async def test_unavailable_and_foreign_verification_do_not_extend_the_window(tmp_path, monkeypatch, clock):
    run = _run(tmp_path)

    async def generate(prompt, *, acceptance_criteria):
        key = acceptance_criteria[0].id
        if key == "first":
            return _reviewed("foreign"), {}
        if key == "second":
            return _reviewed(key).model_copy(update={"status": "unavailable", "checks": []}), {}
        await asyncio.Event().wait()

    def model(run, s0, worker, deadline):
        return SimpleNamespace(generate_public_verification=generate)

    monkeypatch.setattr(checks, "build_model", model)
    result = await checks.public_checks(run, run.ws.s0)
    assert clock.boundaries == [1235]
    assert not result.complete and not result.checks
    assert "foreign" in result.criteria["first"]["reason"]
    assert "unavailable" in result.criteria["second"]["reason"]


@pytest.mark.parametrize("case", ["optional", "unchanged", "foreign", "failed", "late", "global", "drift"])
def test_extension_never_shortens_the_original_window_or_loosens_its_eligibility(tmp_path, case):
    run = _run(tmp_path, strict=case != "optional")
    if case == "unchanged":
        run.ws.latest = Candidate("p0", None, "original", commit="sealed")
    elif case == "foreign":
        run.outcomes["p0"]["candidate"] = "another"
    elif case == "failed":
        run.outcomes["p0"]["status"] = "failed"
    elif case == "drift":
        run.external_changes.append({"before_stage": "p0", "expected_candidate": "s0"})
    elif case == "late":
        run.planning_deadline = 1600
    elif case == "global":
        run.windows.soft_deadline = 1260
    soft = checks.public_review_deadline(run)
    assert checks._review_ceiling(run, run.ws.s0, soft) == run.planning_deadline


@pytest.mark.asyncio
async def test_spent_planning_time_never_admits_a_model_on_the_ceiling_alone(tmp_path, clock):
    run = _run(tmp_path)
    clock.now = 1235
    result = await checks.public_checks(run, run.ws.s0)
    assert not result.complete and result.reason == "no_time_before_planning_deadline"
    assert not clock.boundaries


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [SideCallIntegrityError, asyncio.CancelledError])
async def test_interruption_drains_running_and_waiting_lanes(tmp_path, monkeypatch, error):
    run = _run(tmp_path)
    run.contract["acceptance_criteria"] += [{"id": f"extra-{i}", "text": "extra"} for i in range(6)]
    started = []
    finished = []

    async def review(run, s0, criterion, prompt, deadline):
        started.append(criterion.id)
        try:
            if criterion.id == "first":
                await asyncio.sleep(0)
                raise error()
            await asyncio.Event().wait()
        finally:
            finished.append(criterion.id)

    monkeypatch.setattr(checks, "time", SimpleNamespace(time=lambda: 1200))
    monkeypatch.setattr(checks, "_criterion", review)
    with pytest.raises(error):
        await checks.public_checks(run, run.ws.s0)
    assert 1 < len(started) < len(run.contract["acceptance_criteria"])
    assert sorted(started) == sorted(finished)


async def _interrupted(tmp_path, monkeypatch, clock, *, extended):
    """Use actual frozen Git, model checkpoint writes and cancellation; stub only the two LLM passes."""
    template = _run(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    (project / "source.py").write_text("before", encoding="utf-8")
    run = LHRun.from_context(replace(template.ctx, project_dir=project))
    run.planning_deadline = template.planning_deadline
    run.contract = template.contract
    run.outcomes = template.outcomes
    await run.ws.freeze_s0()
    (project / "source.py").write_text("after", encoding="utf-8")
    await run.ws.save("p0")
    calls = SimpleNamespace(pause=True, hold=False, requests=[])

    async def structured(self, stage, prompt, *, response_format, instructions, require_investigation,
                         validate, public_phase):
        payload = prompt.split("Generate checks only for this acceptance criterion: ")[-1]
        key = json.JSONDecoder().raw_decode(payload)[0]["id"]
        calls.requests.append((key, public_phase))
        if key != "first" and calls.pause:
            if extended:
                await clock.release.wait()
            raise asyncio.CancelledError()
        if calls.hold is True or key == calls.hold:
            await asyncio.Event().wait()
        self._public_pass_receipts[stage] = {
            "investigation_session_id": stage + "-investigation", "synthesis_session_id": stage + "-synthesis",
        }
        value = _reviewed(key)
        validate(value)
        return value, {}

    monkeypatch.setattr(JiuwenClarificationModel, "_structured", structured)
    with pytest.raises(asyncio.CancelledError):
        await checks.public_checks(run, run.ws.s0)
    saved = resume.read_state(run)
    assert list(saved["outcomes"][PROGRESS]["receipts"]) == ["first"]
    assert saved["outcomes"][PROGRESS]["extension_seconds"] == (200 if extended else 0)
    calls.requests.clear()
    calls.pause = False
    # A genuine fresh LHRun must recover its window and artifact references from disk.
    resumed = LHRun.from_context(replace(run.ctx, relaunch_kind="resume", bound_at=saved["saved_at"]))
    monkeypatch.setattr(resume, "time", SimpleNamespace(time=lambda: saved["saved_at"] + 600))
    await resume.resume_run(resumed)
    assert resumed.resume_error is None and resumed.paused_seconds == 600
    assert resumed.planning_deadline == 1850
    clock.now += 600
    clock.boundaries.clear()
    return resumed, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
async def test_only_missing_criteria_run_after_restart(tmp_path, monkeypatch, clock, extended):
    run, calls = await _interrupted(tmp_path, monkeypatch, clock, extended=extended)
    if extended:
        clock.now = 1900  # Already beyond the shifted planning deadline.
    result = await checks.public_checks(run, run.ws.s0)
    assert result.complete, result.reason
    assert calls.requests == [(key, phase) for key in ("second", "third") for phase in ("generation", "review")]
    assert [item.name for item in result.checks] == [f"suite-ac{i}-check1" for i in range(1, 4)]


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
async def test_replayed_criterion_never_buys_another_slice(tmp_path, monkeypatch, clock, extended):
    run, calls = await _interrupted(tmp_path, monkeypatch, clock, extended=extended)
    calls.hold = True
    result = await checks.public_checks(run, run.ws.s0)
    assert not result.complete and len(result.checks) == 1
    assert clock.boundaries == ([2035] if extended else [1835])
    assert calls.requests == [("second", "generation"), ("third", "generation")]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["criterion", "model", "receipt", "directory"])
async def test_a_changed_binding_or_receipt_cannot_supply_a_review(tmp_path, monkeypatch, clock, change):
    run, calls = await _interrupted(tmp_path, monkeypatch, clock, extended=False)
    entry = run.outcomes[PROGRESS]["receipts"]["first"]
    if change == "criterion":
        run.contract["acceptance_criteria"][0]["text"] = "A different standard"
    elif change == "model":
        run.ctx.build_context = SimpleNamespace(config={"models": {"defaults": [{"model_id": "different"}]}})
    elif change == "directory":
        entry["attempt"] = "../foreign"
    else:
        root = run.ctx.artifacts_root / "clarification" / "native-attempts" / entry["attempt"]
        path = next(root.glob("public-verification-checkpoints/*/*.json"))
        record = json.loads(path.read_text(encoding="utf-8"))
        # This remains a schema-valid checkpoint. The pinned receipt must still reject it.
        record["provenance"]["review"]["synthesis_session_id"] = "swapped"
        path.write_text(json.dumps(record), encoding="utf-8")
    result = await checks.public_checks(run, run.ws.s0)
    assert result.complete, result.reason
    assert calls.requests[:2] == [("first", "generation"), ("first", "review")]
    assert run.outcomes[PROGRESS]["receipts"]["first"]["attempt"] != entry["attempt"]


@pytest.mark.asyncio
async def test_invalid_receipt_cannot_restore_the_previous_extension(tmp_path, monkeypatch, clock):
    run, calls = await _interrupted(tmp_path, monkeypatch, clock, extended=True)
    run.outcomes[PROGRESS]["receipts"]["first"]["sha256"] = "0" * 64
    clock.now = 1900
    result = await checks.public_checks(run, run.ws.s0)
    assert not result.complete and not result.checks and not calls.requests
    assert result.reason == "no_time_before_planning_deadline"
    assert run.outcomes[PROGRESS]["extension_seconds"] == 0


@pytest.mark.asyncio
async def test_state_write_failure_keeps_fresh_checks_without_granting_progress(tmp_path, monkeypatch, clock):
    run, calls = await _interrupted(tmp_path, monkeypatch, clock, extended=False)
    calls.hold = "third"
    monkeypatch.setattr(run, "write_state", lambda: False)
    result = await checks.public_checks(run, run.ws.s0)
    assert not result.complete and len(result.checks) == 2
    assert result.criteria["second"]["status"] == "reviewed"
    assert result.criteria["second"]["reason"] == "review_receipt_unavailable"
    assert clock.boundaries == [1835]
    assert list(run.outcomes[PROGRESS]["receipts"]) == ["first"]


@pytest.mark.asyncio
async def test_review_sealed_before_slow_session_cleanup_survives_the_boundary(tmp_path, monkeypatch, clock):
    run, calls = await _interrupted(tmp_path, monkeypatch, clock, extended=False)
    calls.hold = "third"
    cleaning = []

    async def slow_close(self):
        cleaning.append(self)
        if len(cleaning) == 1:
            await asyncio.Event().wait()

    monkeypatch.setattr(checks.SwarmflowWorker, "aclose", slow_close)
    result = await checks.public_checks(run, run.ws.s0)
    assert clock.boundaries == [1835, 2035]
    assert not result.complete and len(result.checks) == 2
    assert result.criteria["second"]["status"] == "reviewed"
    assert result.criteria["third"]["status"] == "failed"
    assert calls.requests == [("second", "generation"), ("second", "review"), ("third", "generation")]
