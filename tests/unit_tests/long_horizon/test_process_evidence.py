# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replay the archived AC split without replacing a failed code check by a process claim."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.long_horizon.flow import public_checks as checks
from jiuwenswarm.long_horizon.flow.lh import may_implement
from jiuwenswarm.long_horizon.flow.process_evidence import (
    acceptance_blocker,
    capture_coding_evidence,
    evidence_plan,
    process_evidence,
    reviewer_evidence,
)
from jiuwenswarm.long_horizon.flow.report import build_report
from jiuwenswarm.long_horizon.flow.run import LHRun
from jiuwenswarm.long_horizon.host.context import LHRunContext, LongHorizonConfig, RunArgs
from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, OfflinePolicy, bind_launch
from jiuwenswarm.long_horizon.host.scope import CallRecord
from jiuwenswarm.long_horizon.host.workspace import Candidate

_ARCHIVE = json.loads((Path(__file__).parent / "fixtures" / "process_criteria.json").read_text(encoding="utf-8"))
_COMMAND = "(cd tests && python3 -m unittest submission_tests -v)"


def _run(tmp_path: Path, *, enabled: bool = True) -> LHRun:
    now = time.time()
    ctx = LHRunContext(
        run_id="run-ac", session_id="session-ac", script_path="", project_dir=tmp_path, team_ws_root=tmp_path,
        artifacts_root=tmp_path / "run", args=RunArgs(task="Optimize"), relaunch_kind=None,
        leader=None, build_context=None, config=LongHorizonConfig(process_evidence_enabled=enabled),
        bound_at=now, deadline_unix=now + 7200,
    )
    run = LHRun.from_context(ctx)
    run.contract["acceptance_criteria"] = _ARCHIVE["criteria"]
    run.ws.latest = Candidate("p1", None, "tree", commit="p1-commit")
    return run


def _stub_review(monkeypatch, *, omit=None):
    seen = {}

    async def review(run, s0, criterion, prompt, deadline):
        seen[criterion.id] = (criterion.text, prompt)
        count = _ARCHIVE["reviewed_checks"].get(criterion.id, 1)
        if not count or criterion.id == omit:
            return None, "PublicEvidenceUnavailable"
        check = SimpleNamespace(command="python -V", rationale="Archived coverage")
        return SimpleNamespace(checks=[check] * count), ""

    monkeypatch.setattr(checks, "_criterion", review)
    return seen


@pytest.mark.asyncio
async def test_archived_public_review_routes_history_before_generation_and_leaves_it_unverified(tmp_path, monkeypatch):
    run = _run(tmp_path)
    seen = _stub_review(monkeypatch)
    result = await checks.public_checks(run, run.latest)
    assert run.ctx.config.require_complete_public_review and may_implement(run, result)
    assert len(result.checks) == 9
    assert {key for key, count in _ARCHIVE["reviewed_checks"].items() if count} == set(seen)
    assert "suite-ac11-check1" in {check.name for check in result.checks}
    review = json.loads((run.records_dir / "public-review.json").read_text(encoding="utf-8"))
    assert review["code_coverage"] == {"required": 8, "reviewed": 8, "checks": 9}
    evidence = review["process_evidence"]
    assert {item["source"] for item in evidence} == {"duration", "offline", "command"}
    assert all(item["status"] == "unverified" and item["reason"] for item in evidence)
    assert all(item["id"] in reviewer_evidence(run, run.latest) for item in evidence)
    report = build_report(run, status="partial", summary="No host evidence")
    assert report["process_evidence"] == evidence
    assert acceptance_blocker(run, run.latest) == "process_evidence_unverified"


@pytest.mark.asyncio
async def test_switch_off_reproduces_archived_all_or_nothing_result(tmp_path, monkeypatch):
    run = _run(tmp_path, enabled=False)
    seen = _stub_review(monkeypatch)
    result = await checks.public_checks(run, run.latest)
    assert len(seen) == 11 and len(result.checks) == 9 and not may_implement(run, result)
    assert "process_evidence" not in run.public_review and not reviewer_evidence(run, run.latest)


@pytest.mark.asyncio
async def test_failed_code_check_and_mixed_criteria_still_block_p1(tmp_path, monkeypatch):
    run = _run(tmp_path)
    _stub_review(monkeypatch, omit="cycle-count-below-900")
    result = await checks.public_checks(run, run.latest)
    assert not may_implement(run, result) and "cycle-count-below-900" in result.reason
    mixed = _ARCHIVE["mixed"]
    run.contract["acceptance_criteria"] = [mixed, _ARCHIVE["criteria"][1]]
    seen = _stub_review(monkeypatch, omit=mixed["id"])
    result = await checks.public_checks(run, run.latest)
    assert not may_implement(run, result) and len(result.checks) == 1
    text, prompt = seen[mixed["id"]]
    assert "<900" in text and _COMMAND not in text and "host separately records" in prompt
    assert run.public_review["process_evidence"][0]["text"] == mixed["text"]


@pytest.mark.asyncio
async def test_unknown_code_and_pure_process_only_do_not_open_gate(tmp_path, monkeypatch):
    run = _run(tmp_path)
    run.contract["acceptance_criteria"] = [
        {"id": "offline-work", "text": "All work is performed offline and the app must work offline."},
        {"id": "deadline", "text": "The whole build must finish within two hours."},
        {"id": "cycle", "text": "运行 `pytest` 且性能必须严格低于 900。"},
    ]
    assert [row["kind"] for row in evidence_plan(run)] == ["code", "code", "mixed"]
    run.contract["acceptance_criteria"] = [_ARCHIVE["criteria"][8]]
    seen = _stub_review(monkeypatch)
    result = await checks.public_checks(run, run.latest)
    assert not may_implement(run, result) and not seen


def _call(run, *, command=_COMMAND, cwd=None, code=0, success=True, background=False):
    call = CallRecord("call-1", run.latest.name)
    attempt = call.begin_build()
    args = {"command": command, "run_in_background": background}
    call.add_event("chat.tool_call", {"tool_call": {
        "tool_name": "bash", "tool_call_id": "tc1", "arguments": args,
    }}, attempt=attempt)
    call.add_event("chat.tool_result", {"tool_result": {
        "tool_name": "bash", "tool_call_id": "tc1", "success": success, "exit_code": code,
        "cwd": str(cwd or run.project_dir), "rendered_result": "private worker output",
    }}, attempt=attempt)
    return call


def _launch(run):
    now = time.monotonic()
    return HeadlessLaunch(inputs={}, context=run.ctx, run_id=run.run_id, timeout_seconds=7200,
                          started_monotonic=now - 1,
                          offline_policy=OfflinePolicy("execution sandbox", "all_task_execution", now - 3, now + 7200))


def test_host_receipts_are_bound_to_checkpoint_and_cli_elapsed_is_only_as_of_review(tmp_path):
    run = _run(tmp_path)
    capture_coding_evidence(run, run.latest, _call(run))
    with bind_launch(run.ctx.session_id, _launch(run)) as launch:
        rows = process_evidence(run, run.latest)
        assert [row["status"] for row in rows] == ["observed", "observed_so_far", "observed_so_far"]
        assert rows[-1]["receipt"]["terminal"] is False
        assert rows[0]["receipt"]["exit_code"] == 0
        assert "private worker output" not in reviewer_evidence(run, run.latest)
        assert "private worker output" not in json.dumps(run.state())
        assert acceptance_blocker(run, run.latest) is None
        other = replace(run.latest, commit="new-commit")
        assert acceptance_blocker(run, other) == "process_command_missing"
        launch.started_monotonic = time.monotonic() - 7201
        assert acceptance_blocker(run, run.latest) == "process_constraint_violated"
        run.acceptance = {"accepted": True}
        report = build_report(run, status="accepted", summary="Premature")
        assert report["status"] == "partial" and report["acceptance"]["accepted"] is False


def test_missing_offline_coverage_and_inconsistent_clocks_never_count_as_success(tmp_path):
    run = _run(tmp_path)
    capture_coding_evidence(run, run.latest, _call(run))
    with bind_launch(run.ctx.session_id, _launch(run)) as launch:
        policy = launch.offline_policy
        launch.offline_policy = None
        assert acceptance_blocker(run, run.latest) == "process_evidence_unverified"
        launch.offline_policy = replace(policy, target="verifier")
        assert process_evidence(run, run.latest)[1]["status"] == "unverified"
        launch.offline_policy = replace(policy, started_monotonic=time.monotonic())
        assert process_evidence(run, run.latest)[1]["status"] == "unverified"
        launch.offline_policy = policy
        launch.started_monotonic = time.monotonic() + 30
        assert process_evidence(run, run.latest)[2]["reason"] == "inconsistent_host_clock"
        launch.run_id = "another"
        assert process_evidence(run, run.latest)[2]["status"] == "unverified"


@pytest.mark.parametrize("case", ["scratch", "background", "incomplete", "conflict", "later_write", "partial"])
def test_nonmatching_commands_and_contradictory_receipts_cannot_authorize_delivery(tmp_path, case):
    run = _run(tmp_path)
    call = _call(run, cwd=tmp_path / "scratch" if case == "scratch" else tmp_path,
                 code=None if case == "incomplete" else 1 if case == "conflict" else 0,
                 background=case == "background", command=_COMMAND + " || true" if case == "partial" else _COMMAND)
    if case == "later_write":
        call.add_event("chat.tool_call", {"tool_call": {"tool_name": "write_file"}}, attempt=1)
    capture_coding_evidence(run, run.latest, call)
    with bind_launch(run.ctx.session_id, _launch(run)):
        assert acceptance_blocker(run, run.latest)
        assert process_evidence(run, run.latest)[0]["status"] == "unverified"


def test_same_tree_command_receipt_changes_admission_but_elapsed_time_does_not(tmp_path):
    from jiuwenswarm.long_horizon.flow.loop import _acceptance_input

    run = _run(tmp_path)
    with bind_launch(run.ctx.session_id, _launch(run)) as launch:
        first = _acceptance_input(run, run.latest, None)
        assert "process_command_missing" in first
        capture_coding_evidence(run, run.latest, _call(run))
        second = _acceptance_input(run, run.latest, None)
        assert first != second
        launch.started_monotonic -= 1
        assert second == _acceptance_input(run, run.latest, None)


@pytest.mark.asyncio
async def test_bash_tool_exit_receipts_use_real_shell_and_are_worker_local(tmp_path):
    from uuid import uuid4

    from openjiuwen.core.single_agent.ability_manager import AbilityManager
    from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperation, SysOperationCard
    from openjiuwen.harness.tools.shell.bash._tool import BashTool

    from jiuwenswarm.long_horizon.host.coding import CodingCall
    from jiuwenswarm.long_horizon.host.scope import POLICY_FULL, StageScope
    from jiuwenswarm.long_horizon.host.scope_rail import StageScopeRail

    run = _run(tmp_path)
    owner = uuid4().hex
    operation = SysOperation(SysOperationCard(id=owner, mode=OperationMode.LOCAL, work_config=LocalWorkConfig()))
    shell = operation.shell()
    tool, sibling = BashTool(operation, agent_id=owner), BashTool(operation)
    manager = AbilityManager(owner_id=owner)
    manager.add_ability(tool.card, tool)
    agent = SimpleNamespace(ability_manager=manager, deep_config=SimpleNamespace())
    call = CallRecord("p1-1", "p1")
    call.coding = CodingCall(run.ctx, call, timeout=30)
    scope = StageScope(run.run_id, "p1", tmp_path, POLICY_FULL, False, (), call)
    rail = StageScopeRail(scope, build_attempt=call.begin_build())
    rail.init(agent)
    try:
        for code in (7, 0):
            call_id = f"bash-{code}"
            args = {"command": f"python3 -c 'raise SystemExit({code})'", "workdir": str(tmp_path)}
            inputs = SimpleNamespace(tool_call=SimpleNamespace(name="bash", id=call_id, arguments=args),
                                     tool_name="bash", tool_args=args, tool_msg=None)
            ctx = SimpleNamespace(inputs=inputs, exception=None)
            await rail.before_tool_call(ctx)
            assert sibling._operation is operation and operation.shell() is shell
            assert tool._operation.shell().__class__ is shell.__class__
            inputs.tool_result = await tool.invoke(args)
            await rail.after_tool_call(ctx)
            event = call.events()[-1]["payload"]["tool_result"]
            assert event["exit_code"] == code
            assert event["success"] is (code == 0)
        assert sibling._operation.shell() is shell and tool._operation is not operation
    finally:
        rail.uninit(agent)
        manager.teardown_tools()
    assert tool._operation is operation


def test_a_trailing_batch_can_prove_multiple_distinct_required_commands(tmp_path):
    run = _run(tmp_path)
    run.contract["acceptance_criteria"] = [
        {"id": "checks", "text": "Run `pytest`."}, {"id": "types", "text": "Run `mypy`."},
    ]
    call = _call(run, command="pytest")
    for event in _call(run, command="mypy").events():
        call.add_event(event["event_type"], event["payload"], attempt=1)
    capture_coding_evidence(run, run.latest, call)
    assert {item["command"] for item in process_evidence(run, run.latest)} == {"pytest", "mypy"}
    assert acceptance_blocker(run, run.latest) is None
    resumed = _run(tmp_path)
    resumed.apply_state(run.state())
    assert acceptance_blocker(resumed, run.latest) is None


@pytest.mark.parametrize("elapsed,expect", [(20, "accepted"), (7201, "partial")])
def test_cli_adds_actual_terminal_timing_and_rechecks_delivery_after_cleanup(tmp_path, elapsed, expect):
    import io

    from jiuwenswarm.channels.process_cli.machine_io import OneShotWriter
    from jiuwenswarm.channels.process_cli.protocol import OneShotRunInput
    from jiuwenswarm.channels.process_cli.swarm_skill_runner import _SkillRun

    run = _run(tmp_path)
    run.contract["acceptance_criteria"] = [_ARCHIVE["criteria"][9]]
    command = _SkillRun(OneShotRunInput(input="Optimize", timeout_seconds=7200),
                        OneShotWriter(io.StringIO(), request_id="cli-clock"))
    command.writer.session_id = run.ctx.session_id
    command.launch.bound(run.ctx)
    command.launch.run_id = run.run_id
    with bind_launch(run.ctx.session_id, command.launch):
        command.report = build_report(run, status="accepted", summary="Earlier review accepted")
    command.started_at -= elapsed
    result = command.result()
    assert result.output_json["lh_status"] == expect
    terminal = result.output_json["cli_timing"]
    assert terminal["elapsed_seconds"] >= elapsed and terminal["timeout_seconds"] == 7200
    assert terminal["terminal"] and terminal["status"] == "completed"
    assert result.output_json["process_evidence"][0]["status"] == ("observed" if elapsed == 20 else "violated")
    assert command.report["process_evidence"][0]["status"] == "observed_so_far"


@pytest.mark.asyncio
async def test_no_review_time_still_records_unverified_process_obligations(tmp_path, monkeypatch):
    run = _run(tmp_path)
    monkeypatch.setattr(checks, "public_review_deadline", lambda current: 0.0)
    result = await checks.public_checks(run, run.latest)
    assert not may_implement(run, result)
    assert run.public_review["code_coverage"] == {"required": 8, "reviewed": 0, "checks": 0}
    assert len(run.public_review["process_evidence"]) == 3
    assert all(row["status"] == "unverified" for row in run.public_review["process_evidence"])
