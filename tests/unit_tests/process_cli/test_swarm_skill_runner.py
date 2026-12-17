# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Headless Team command boundaries with an in-memory native task and Runtime."""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from jiuwenswarm.channels.process_cli import machine, swarm_skill_runner as runner
from jiuwenswarm.channels.process_cli.machine_io import MachineInputError, OneShotWriter
from jiuwenswarm.channels.process_cli.protocol import OneShotRunInput, WorkspaceSpec
from jiuwenswarm.long_horizon.flow.report import REPORT_SCHEMA
from jiuwenswarm.long_horizon.host.context import LongHorizonConfig
from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, active_launch
from jiuwenswarm.long_horizon.host.trust import SKILL_NAME, published_workflow_path
from jiuwenswarm.runtime.events import RuntimeEvent


def test_platform_seed_can_import_paths_before_launch():
    from jiuwenswarm.common import paths
    from jiuwenswarm.common.utils import get_config_dir, get_env_file

    assert get_config_dir is paths.get_config_dir
    assert get_env_file is paths.get_env_file


@pytest.fixture
def team(tmp_path, monkeypatch):
    from jiuwenswarm.agents.harness.team import team_manager
    from jiuwenswarm.extensions_v2 import assembly
    from jiuwenswarm.server.runtime.session import project_store, session_token_usage

    monkeypatch.delenv("BEACON_BENCHMARK", raising=False)
    monkeypatch.setattr(machine, "_flush_session_writes", AsyncMock())
    monkeypatch.setattr(assembly, "get_extension_bus", lambda: object())
    monkeypatch.setattr(project_store, "find_or_create_code_project_for_dir", lambda path: SimpleNamespace(project_id="p"))
    monkeypatch.setattr(team_manager, "stop_team_session_runtime_across_managers", AsyncMock(return_value=True))
    snapshot = {
        "revision": 2,
        "main": {"calls_total": 1, "input_tokens": 10, "output_tokens": 5},
        "others": {"calls_total": 3, "input_tokens": 40, "output_tokens": 12},
    }
    monkeypatch.setattr(session_token_usage, "get_session_token_usage", lambda session_id: snapshot)
    project = str(tmp_path.resolve())
    request = OneShotRunInput(
        input="/help\n保留原文", model="flash", max_turns=500,
        workspace=WorkspaceSpec(cwd=project, project_dir=project),
    )
    session = SimpleNamespace(session_id="headless-1", project_dir=project, canonical_mode="team.code.normal")
    host = SimpleNamespace(
        session_id=session.session_id, run_id="wf_1", project_dir=tmp_path.resolve(),
        args=SimpleNamespace(task=request.input), artifacts_root=tmp_path,
    )
    report = {"schema": REPORT_SCHEMA, "status": "accepted", "summary": "delivered", "project_state": "matches_candidate"}
    record = SimpleNamespace(status="completed", result=report)
    native = SimpleNamespace(
        async_tool_runtime=SimpleNamespace(wait=AsyncMock(return_value=record)),
        background_task_controller=SimpleNamespace(stop=AsyncMock()),
    )
    client = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(), cancel=AsyncMock(), cleanup_session=AsyncMock(),
        resolve_model_capability=Mock(return_value=SimpleNamespace(selection_key="flash#0")),
        prepare_session_create=AsyncMock(return_value=SimpleNamespace(commit_timing="now")),
        commit_session_provision=AsyncMock(return_value=session),
    )
    output = io.StringIO()
    state = SimpleNamespace(
        request=request, client=client, host=host, record=record, native=native,
        output=output, writer=OneShotWriter(output, request_id="external"), launch_enabled=True,
    )

    async def stream(message):
        state.params = message.params
        launch = active_launch(message.session_id)
        state.inputs = launch.inputs
        if state.launch_enabled:
            launch.bound(host)
            launch.started(native, "task-1", "wf_1")
        yield RuntimeEvent(
            request_id="internal", session_id=message.session_id, channel_id="process_cli",
            payload={"event_type": "chat.final", "content": "launched", "session_usage": snapshot},
            is_complete=True,
        )

    client.stream = stream
    monkeypatch.setattr(runner, "InProcessRuntimeClient", lambda: client)
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("status,timeout", [("accepted", None), ("partial", 1800)])
async def test_waits_after_leader_final_and_reports_native_delivery(team, status, timeout):
    team.record.result["status"] = status
    if status == "partial":
        team.record.result["partial_review_feedback"] = {"rounds": 1, "selected": "p0-feedback-1"}
    wait = team.native.async_tool_runtime.wait
    wait.side_effect = [SimpleNamespace(status="running"), team.record]
    request = replace(team.request, timeout_seconds=timeout)
    result = await runner.run_swarm_skill(request, team.writer, skill_name=SKILL_NAME)

    assert result.exit_code == 0 and result.status == "completed"
    assert result.output == "delivered"
    assert result.output_json["lh_status"] == status
    assert result.output_json["swarm_skill"] == SKILL_NAME
    assert (result.output_json["task_id"], result.output_json["run_id"]) == ("task-1", "wf_1")
    assert result.output_json["project_state"] == "matches_candidate"
    assert result.output_json.get("partial_review_feedback") == team.record.result.get("partial_review_feedback")
    assert [call.args for call in wait.await_args_list] == [("task-1",), ("task-1",)]
    assert result.usage == {"input_tokens": 50, "output_tokens": 17, "total_tokens": 67, "model_calls": 4}
    assert json.loads(team.output.getvalue())["event_type"] == "chat.final"
    assert team.params["mode"] == "team.code.normal" and team.params["enable_swarmflow"]
    assert team.params["query"] == SKILL_NAME and team.params["model_name"] == "flash#0"
    assert team.inputs["script_path"] == str(published_workflow_path())
    args = json.loads(team.inputs["args"])
    assert args["task"] == request.input
    if timeout is None:
        assert "time_budget_minutes" not in args
    else:
        assert 0 < args["time_budget_minutes"] <= timeout / 60
    team.client.close.assert_awaited_once()
    assert active_launch(result.session_id) is None


def test_coding_effort_preserves_a_conflicting_output_limit_and_blocks_launch():
    host = SimpleNamespace(config=LongHorizonConfig(coding_max_tokens=131072))
    launch = HeadlessLaunch(inputs={}, coding_reasoning_level="max")
    launch.bound(host)
    assert "mutually exclusive" in host.unavailable_reason
    assert host.config.coding_max_tokens == 131072
    assert host.config.coding_reasoning_level is None


@pytest.mark.asyncio
async def test_coding_effort_only_overrides_the_bound_run(team):
    original = LongHorizonConfig(coding_reasoning_level="high")
    team.host.config = original
    request = replace(team.request, timeout_seconds=10560)
    result = await runner.run_swarm_skill(request, team.writer, skill_name=SKILL_NAME, coding_reasoning_level="max")
    assert result.exit_code == 0
    assert team.host.config.coding_reasoning_level == "max"
    assert team.host.config.coding_max_tokens is None
    assert original.coding_reasoning_level == "high"
    assert "coding_reasoning_level" not in team.params
    args = json.loads(team.inputs["args"])
    assert set(args) == {"task", "time_budget_minutes"}
    assert 175 < args["time_budget_minutes"] <= 176


@pytest.mark.asyncio
async def test_persistent_team_stream_does_not_hold_a_completed_workflow_open(team):
    stream = team.client.stream
    closed = asyncio.Event()

    async def persistent(message):
        try:
            async for event in stream(message):
                yield event
            await asyncio.Event().wait()
        finally:
            closed.set()

    team.client.stream = persistent
    request = replace(team.request, timeout_seconds=2)
    result = await runner.run_swarm_skill(request, team.writer, skill_name=SKILL_NAME)
    assert result.exit_code == 0
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("case,code", [
    ("no_launch", "SKILL_LAUNCH_FAILED"), ("wrong_run", "SKILL_BINDING_MISMATCH"),
    ("wrong_task", "SKILL_BINDING_MISMATCH"), ("failed", "SKILL_WORKFLOW_FAILED"),
    ("invalid", "SKILL_RESULT_INVALID"), ("blocked", "SKILL_NOT_DELIVERED"),
])
async def test_final_reply_alone_never_proves_delivery(team, case, code):
    if case == "no_launch":
        team.launch_enabled = False
    elif case == "wrong_run":
        team.host.run_id = "another"
    elif case == "wrong_task":
        team.host.args.task = "another"
    elif case == "failed":
        team.record.status = "failed"
    elif case == "invalid":
        team.record.result["schema"] = "unexpected"
    else:
        team.record.result["status"] = "blocked"
    result = await runner.run_swarm_skill(team.request, team.writer, skill_name=SKILL_NAME)
    assert result.exit_code == 1 and result.error.code == code
    if case == "blocked":
        assert result.output_json["lh_status"] == "blocked"
    team.client.close.assert_awaited_once()
    assert active_launch("headless-1") is None


@pytest.mark.asyncio
async def test_cancellation_stops_the_bound_workflow_and_releases_the_client(team):
    waiting = asyncio.Event()

    async def hold(task_id, timeout):
        waiting.set()
        await asyncio.Event().wait()

    team.native.async_tool_runtime.wait.side_effect = hold
    task = asyncio.create_task(runner.run_swarm_skill(team.request, team.writer, skill_name=SKILL_NAME))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=3)
    finally:
        task.cancel()
        result = await task
    assert result.exit_code == 130 and result.status == "cancelled"
    team.native.background_task_controller.stop.assert_awaited_once_with("wf_1")
    team.client.cancel.assert_awaited_once()
    team.client.close.assert_awaited_once()
    assert active_launch("headless-1") is None


@pytest.mark.asyncio
async def test_request_timeout_includes_startup(team):
    team.client.start.side_effect = asyncio.Event().wait
    request = replace(team.request, timeout_seconds=0.02)
    result = await runner.run_swarm_skill(request, team.writer, skill_name=SKILL_NAME)
    assert result.exit_code == 124 and result.status == "timed_out"
    team.client.prepare_session_create.assert_not_awaited()
    team.client.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [
    {"mode": "agent.code.plan"}, {"session_id": "existing"}, {"skills": ()}, {"mcp": ()},
    {"permissions": {}}, {"output_schema": {"type": "object"}}, {"max_budget_usd": 1},
])
async def test_single_agent_options_are_rejected_before_start(team, options):
    request = replace(team.request, **options)
    with pytest.raises(MachineInputError):
        await runner.run_swarm_skill(request, team.writer, skill_name=SKILL_NAME)
    team.client.start.assert_not_awaited()


def test_export_omits_state_snapshots_and_symlinks(tmp_path):
    records = tmp_path / "records"
    reviews = records / "reviews"
    reviews.mkdir(parents=True)
    result = b'{"status": "partial"}\r\n'
    (records / "result.json").write_bytes(result)
    (records / "run.json").write_bytes(b"{}")
    (records / "state.json").write_text("private", encoding="utf-8")
    (reviews / "decision.md").write_text("decision", encoding="utf-8")
    (tmp_path / "scratch").mkdir()
    try:
        (records / "linked.json").symlink_to(records / "state.json")
        (reviews / "linked.md").symlink_to(records / "state.json")
    except OSError:
        pytest.skip("Platform does not permit file symlinks")
    runner._export_records(tmp_path, "wf_1", tmp_path / "logs")
    export = tmp_path / "logs" / "long-horizon" / "wf_1"
    assert {p.relative_to(export).as_posix() for p in export.rglob("*") if p.is_file()} == {
        "lh-result.json", "run.json", "reviews/decision.md",
    }
    assert (export / "lh-result.json").read_bytes() == result
    assert (records / "result.json").read_bytes() == result
    assert not (records / "lh-result.json").exists()
    assert not list((tmp_path / "logs").rglob("result.json"))
