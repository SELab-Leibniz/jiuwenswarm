# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stage-boundary resume: a paused run continues from its saved state."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from openjiuwen.agent_teams.runtime.background_task_controller import SwarmflowRunHandle
from openjiuwen.agent_teams.workflow.engine import seam
from openjiuwen.agent_teams.workflow.engine.errors import WorkflowAborted
from openjiuwen.agent_teams.workflow.engine.loader import load_workflow_source
from openjiuwen.agent_teams.workflow.engine.seam import use_provider

from jiuwenswarm.long_horizon.flow import public_checks as public_checks_module
from jiuwenswarm.long_horizon.flow.governance import ProgressGuard, ReviewAdmissions
from jiuwenswarm.long_horizon.host.controller import LongHorizonAwareController
from jiuwenswarm.long_horizon.host.scope import active_scope
from jiuwenswarm.long_horizon.host.trust import _PUBLISHED_WORKFLOW

pytestmark = pytest.mark.skipif(os.name == "nt", reason="host checks run through bash")

_CONTINUE = 'Not yet.\n<pact-gaps>\n["document the flag"]\n</pact-gaps>\n{"verdict": "continue"}'
_COMPLETE = '<pact-gaps>\n[]\n</pact-gaps>\n{"verdict": "complete"}'
_AUDIT_GAPS = ('<pact-coverage-audit>{"verdict":"gaps","checked":[],"gaps":[{"requirement":"usage",'
               '"expected":"a usage note","observed":"none"}]}</pact-coverage-audit>')


class _Session:
    def __init__(self, provider):
        self.provider = provider

    async def send(self, prompt, *, schema=None):
        scope = active_scope()
        if scope.stage == "reviewer":
            self.provider.reviews.append(prompt)
            return self.provider.review_reply(prompt)
        return None

    async def aclose(self):
        return None


class _Provider:
    def __init__(self, *, coding, review_reply=lambda prompt: _COMPLETE, on_side_call=None):
        self.coding = coding
        self.review_reply = review_reply
        self.on_side_call = on_side_call
        self.coding_stages = []
        self.labels = []
        self.reviews = []

    async def agent(self, prompt, *, label=None, phase=None, schema=None, options=None):
        scope = active_scope()
        self.labels.append(label)
        if scope.stage in ("localization", "manager", "planner"):
            if self.on_side_call is not None:
                self.on_side_call(scope.stage)
            return {"manager": "Check that feature.py prints ok."}.get(scope.stage)
        self.coding_stages.append(scope.stage)
        return await self.coding(scope, prompt)

    def agent_session(self, *, label=None, phase=None, instructions=None, options=None):
        self.labels.append(label)
        return _Session(self)

    async def human(self, prompt, *, schema=None, label=None, phase=None, options=None):
        return None

    def phase(self, title):
        return None

    def log(self, message):
        return None


def _handle(tmp_path, *, relaunch=None, budget_minutes=30):
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    if not (project / "app.py").exists():
        (project / "app.py").write_text("print('hi')\n", encoding="utf-8")
    build_context = SimpleNamespace(config={"long_horizon": {"human_question_timeout_seconds": 5}},
                                    project_dir=str(project), team_ws_root=str(tmp_path / "team"),
                                    session_id="sess-1", language="en")
    inputs = {"script_path": str(_PUBLISHED_WORKFLOW),
              "args": json.dumps({"task": "Add feature.py that prints ok", "time_budget_minutes": budget_minutes})}
    if relaunch:
        inputs["_relaunch_kind"] = relaunch
    return SwarmflowRunHandle(task_id="t", run_id="run-1", abort_event=None, backend=None,
                              native=SimpleNamespace(build_context=build_context), inputs=inputs,
                              session_id="sess-1")


async def _run(provider, handle):
    controller = LongHorizonAwareController()
    controller.register(handle)
    token = use_provider(provider)
    try:
        loaded = load_workflow_source(str(_PUBLISHED_WORKFLOW))
        return await loaded.module.run(handle.inputs["args"])
    finally:
        seam._provider.reset(token)
        controller.deregister(handle.run_id)


async def _paused(provider, handle):
    with pytest.raises(WorkflowAborted):
        await _run(provider, handle)


def _records(tmp_path):
    return tmp_path / "team" / "long-horizon" / "run-1" / "records"


@pytest.fixture
def reviewed_checks(monkeypatch):
    async def criterion(run, s0, criterion, prompt, deadline):
        check = SimpleNamespace(command="test \"$(python3 feature.py)\" = ok", rationale="prints ok")
        return SimpleNamespace(status="ready", checks=[check], reason="ok"), ""

    monkeypatch.setattr(public_checks_module, "_criterion", criterion)


def _writes(text):
    async def coding(scope, prompt):
        (scope.root / "feature.py").write_text(text, encoding="utf-8")
        return "Implemented.\nPACT_REVIEW_READY"

    return coding


@pytest.mark.asyncio
async def test_a_pause_during_understand_resumes_without_repeating_p0(tmp_path, reviewed_checks):
    def pause_on_localization(stage):
        if stage == "localization":
            raise WorkflowAborted()

    await _paused(_Provider(coding=_writes("print('ok')\n"), on_side_call=pause_on_localization), _handle(tmp_path))
    resumed = _Provider(coding=_writes("print('ok')\n"))
    report = await _run(resumed, _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "accepted", report
    assert resumed.coding_stages == ["p1"]
    assert report["resumed"] == 1
    assert {"name": "understand", "status": "interrupted", "candidate": None} in report["stages"]
    assert all("[resume 1]" in label for label in resumed.labels)


@pytest.mark.asyncio
async def test_an_interrupted_p1_keeps_its_partial_changes_and_the_review_goes_on(tmp_path, reviewed_checks):
    async def pause_in_p1(scope, prompt):
        if scope.stage == "p1":
            (scope.root / "feature.py").write_text("print('ok')\n", encoding="utf-8")
            raise WorkflowAborted()
        (scope.root / "feature.py").write_text("print('draft')\n", encoding="utf-8")
        return "Draft."

    await _paused(_Provider(coding=pause_in_p1), _handle(tmp_path))
    resumed = _Provider(coding=_writes("print('ok')\n"))
    report = await _run(resumed, _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "accepted", report
    assert resumed.coding_stages == ["r1"]
    assert {"name": "p1", "status": "interrupted", "candidate": "p1"} in report["stages"]
    assert report["acceptance"]["candidate"] == "r1"


@pytest.mark.asyncio
async def test_a_pause_inside_the_review_loop_continues_the_rework_numbering(tmp_path, reviewed_checks):
    async def pause_in_r2(scope, prompt):
        (scope.root / "feature.py").write_text("print('ok')\n", encoding="utf-8")
        if scope.stage == "r2":
            (scope.root / "notes.md").write_text("half\n", encoding="utf-8")
            raise WorkflowAborted()
        (scope.root / f"{scope.stage}.txt").write_text("x", encoding="utf-8")
        return "Another pass.\nPACT_REVIEW_READY"

    await _paused(_Provider(coding=pause_in_r2, review_reply=lambda prompt: _CONTINUE), _handle(tmp_path))
    resumed = _Provider(coding=_writes("print('ok')\n"))
    report = await _run(resumed, _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "accepted", report
    assert resumed.coding_stages == ["r3"]
    assert {"name": "r2", "status": "interrupted", "candidate": "r2"} in report["stages"]
    assert (tmp_path / "project" / "notes.md").read_text(encoding="utf-8") == "half\n"


@pytest.mark.asyncio
async def test_an_interrupted_audit_fix_is_rolled_back_and_the_accepted_candidate_delivered(tmp_path,
                                                                                            reviewed_checks):
    async def pause_in_fix(scope, prompt):
        if scope.stage.startswith("a"):
            (scope.root / "feature.py").write_text("print('broken')\n", encoding="utf-8")
            raise WorkflowAborted()
        (scope.root / "feature.py").write_text("print('ok')\n", encoding="utf-8")
        return "Implemented.\nPACT_REVIEW_READY"

    def review_reply(prompt):
        return _AUDIT_GAPS if "[SUITE_COVERAGE_AUDIT]" in prompt else _COMPLETE

    await _paused(_Provider(coding=pause_in_fix, review_reply=review_reply), _handle(tmp_path, budget_minutes=120))
    resumed = _Provider(coding=_writes("print('never')\n"))
    report = await _run(resumed, _handle(tmp_path, relaunch="resume", budget_minutes=120))
    assert report["status"] == "accepted", report
    assert report["audit"] == "audit_interrupted"
    assert report["acceptance"]["candidate"] == "p1"
    assert resumed.coding_stages == [] and resumed.reviews == []
    assert (tmp_path / "project" / "feature.py").read_text(encoding="utf-8") == "print('ok')\n"


@pytest.mark.asyncio
async def test_paused_time_is_not_charged_to_the_time_budget(tmp_path, reviewed_checks):
    def pause_on_localization(stage):
        if stage == "localization":
            raise WorkflowAborted()

    await _paused(_Provider(coding=_writes("print('ok')\n"), on_side_call=pause_on_localization), _handle(tmp_path))
    records = _records(tmp_path)
    state = json.loads((records / "state.json").read_text(encoding="utf-8"))
    soft_before = state["windows"]["soft_deadline"]
    # Pretend the run was paused for ten minutes.
    state["saved_at"] -= 600
    (records / "state.json").write_text(json.dumps(state), encoding="utf-8")
    lifecycle = json.loads((records / "lifecycle.json").read_text(encoding="utf-8"))
    lifecycle[-1]["unbound_at"] -= 600
    (records / "lifecycle.json").write_text(json.dumps(lifecycle), encoding="utf-8")
    report = await _run(_Provider(coding=_writes("print('ok')\n")), _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "accepted", report
    assert report["paused_seconds"] >= 600
    shifted = json.loads((records / "state.json").read_text(encoding="utf-8"))["windows"]["soft_deadline"]
    assert 600 <= shifted - soft_before < 660


@pytest.mark.asyncio
async def test_an_unreadable_state_returns_resume_unsupported_and_leaves_the_project(tmp_path, reviewed_checks):
    async def pause_in_p1(scope, prompt):
        (scope.root / "feature.py").write_text(f"print('{scope.stage}')\n", encoding="utf-8")
        if scope.stage == "p1":
            raise WorkflowAborted()
        return "Draft."

    await _paused(_Provider(coding=pause_in_p1), _handle(tmp_path))
    (_records(tmp_path) / "state.json").write_text("{", encoding="utf-8")

    async def never(scope, prompt):
        raise AssertionError("no worker may run")

    report = await _run(_Provider(coding=never), _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "resume_unsupported"
    assert "cannot be read" in report["resume_error"]
    assert (tmp_path / "project" / "feature.py").read_text(encoding="utf-8") == "print('p1')\n"


@pytest.mark.asyncio
async def test_a_changed_s0_view_refuses_to_resume(tmp_path, reviewed_checks):
    async def pause_in_p1(scope, prompt):
        if scope.stage == "p1":
            raise WorkflowAborted()
        return "Draft."

    await _paused(_Provider(coding=pause_in_p1), _handle(tmp_path))
    state = json.loads((_records(tmp_path) / "state.json").read_text(encoding="utf-8"))
    s0_root = tmp_path / "team" / "long-horizon" / "run-1" / state["workspace"]["s0"]["snapshot"]
    manifest = json.loads((s0_root / "manifest.json").read_text(encoding="utf-8"))
    view = Path(manifest["roots"][0]["view_root"])
    target = view / "app.py"
    view.chmod(0o755)
    target.chmod(0o644)
    target.write_text("print('tampered')\n", encoding="utf-8")
    report = await _run(_Provider(coding=_writes("x")), _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "resume_unsupported"
    assert "S0 view changed" in report["resume_error"]


def test_review_governance_survives_the_state_round_trip():
    admissions = ReviewAdmissions()
    admissions.admit("feedback", "k1")
    admissions.admit("acceptance", "k2")
    admissions.progressed()
    restored = ReviewAdmissions.from_dict(json.loads(json.dumps(admissions.to_dict())))
    assert restored == admissions
    guard = ProgressGuard()
    guard.observe(purpose="feedback", gaps=["gap:a", "gap:b"], failures=1, tree="t1")
    assert ProgressGuard.from_dict(json.loads(json.dumps(guard.to_dict()))) == guard


@pytest.mark.asyncio
async def test_a_resume_waits_until_the_interrupted_epoch_is_unbound(tmp_path, monkeypatch):
    import asyncio

    from jiuwenswarm.long_horizon.flow import lh
    from jiuwenswarm.long_horizon.host import locks
    from jiuwenswarm.long_horizon.host.context import current_run

    monkeypatch.setattr(lh, "_PREVIOUS_EPOCH_POLL_SECONDS", 0.01)
    controller = LongHorizonAwareController()
    first_bound, release = asyncio.Event(), asyncio.Event()

    async def first_epoch():
        controller.register(_handle(tmp_path))
        first_bound.set()
        await release.wait()
        controller.deregister("run-1")

    async def second_epoch():
        await first_bound.wait()
        controller.register(_handle(tmp_path, relaunch="resume"))
        context = current_run()
        assert context.waiting_for_previous and not context.lock_held
        waiter = asyncio.create_task(lh._wait_for_previous(SimpleNamespace(ctx=context)))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        release.set()
        await asyncio.wait_for(waiter, 2)
        assert context.lock_held and context.unavailable_reason is None
        assert locks.holder(tmp_path / "project") == "run-1"
        controller.deregister("run-1")

    await asyncio.gather(first_epoch(), second_epoch())
    assert locks.holder(tmp_path / "project") is None
    assert controller.bound_context("run-1") is None


@pytest.mark.asyncio
async def test_a_p1_interrupted_before_any_change_runs_again(tmp_path, reviewed_checks):
    async def pause_in_p1(scope, prompt):
        if scope.stage == "p1":
            raise WorkflowAborted()
        (scope.root / "feature.py").write_text("print('draft')\n", encoding="utf-8")
        return "Draft."

    await _paused(_Provider(coding=pause_in_p1), _handle(tmp_path))
    resumed = _Provider(coding=_writes("print('ok')\n"))
    report = await _run(resumed, _handle(tmp_path, relaunch="resume"))
    assert report["status"] == "accepted", report
    assert resumed.coding_stages == ["p1"]
    assert report["acceptance"]["candidate"] == "p1"
