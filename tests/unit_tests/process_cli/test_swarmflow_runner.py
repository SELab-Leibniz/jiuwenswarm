# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""SwarmFlow CLI dispatch and native Team round boundaries without a model."""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from jiuwenswarm.channels.process_cli import machine, machine_entry, main, swarmflow_runner as runner
from jiuwenswarm.channels.process_cli.machine_io import MachineInputError, OneShotWriter
from jiuwenswarm.channels.process_cli.protocol import OneShotRunInput, WorkspaceSpec
from jiuwenswarm.runtime.events import RuntimeEvent


def test_seed_imports_resolve_to_the_native_paths() -> None:
    from jiuwenswarm.common import paths, utils

    assert utils.get_config_dir is paths.get_config_dir
    assert utils.get_env_file is paths.get_env_file


@pytest.mark.parametrize(
    "tail,valid",
    [
        ([], True), (["--timeout", "10560"], True), (["--timeout=5"], True),
        (["--timeout", "inf"], False), (["--timeout", "0"], False),
        (["--mode", "code.normal"], False), (["--swarmflow"], False),
        (["--timeout", "3", "prompt"], False),
    ],
)
def test_explicit_selector_only(monkeypatch, tail, valid) -> None:
    calls = []

    def execute(source, *, conflicting_arguments, swarmflow, timeout):
        calls.append((source, conflicting_arguments, swarmflow, timeout))
        return 0 if not conflicting_arguments else 2

    monkeypatch.setattr(machine_entry, "execute_source", execute)
    monkeypatch.setattr(sys, "argv", ["cli", "--run-json", "task.json", "--swarmflow", *tail])
    with pytest.raises(SystemExit) as caught:
        main.main()
    assert caught.value.code == (0 if valid else 2)
    assert calls[0][:3] == ("task.json", not valid, True)
    if tail == ["--timeout", "10560"]:
        assert calls[0][3] == 10560


def _writer():
    return OneShotWriter(io.StringIO(), request_id="trial")


@pytest.mark.asyncio
async def test_timeout_only_tightens_request_deadline(monkeypatch, tmp_path):
    from jiuwenswarm.common import paths, utils

    root = tmp_path / "runtime"
    configured_in = []
    monkeypatch.setattr(paths, "get_user_workspace_dir", lambda: root)
    monkeypatch.setattr(utils, "configure_openjiuwen_runtime_logging", lambda: configured_in.append(("runtime", Path.cwd())))
    monkeypatch.setattr(utils, "configure_openjiuwen_core_logging", lambda: configured_in.append(("core", Path.cwd())))
    cwd = Path.cwd()
    source = tmp_path / "input.json"
    source.write_text('{"type":"run","schema_version":"0.1","request_id":"abc","input":"task"}')
    execute = AsyncMock()
    monkeypatch.setattr(runner, "run_swarmflow", execute)
    writer = _writer()
    await machine_entry._execute_document(str(source), writer, swarmflow=True, timeout=30)
    assert execute.await_args.args[0].timeout_seconds == 30
    assert writer.request_id == "abc"
    source.write_text('{"type":"run","schema_version":"0.1","input":"task","timeout_seconds":10}')
    await machine_entry._execute_document(str(source), writer, swarmflow=True, timeout=30)
    assert execute.await_args.args[0].timeout_seconds == 10
    assert configured_in == [("runtime", root), ("core", root)] * 2
    assert Path.cwd() == cwd


@pytest.mark.parametrize("override", [
    {"session_id": "existing"}, {"mode": "agent.work.normal"}, {"mode": "agent.code.plan"},
    {"permissions": {"tools": {}}}, {"mcp": ()}, {"skills": ()}, {"max_budget_usd": 3},
    {"output_schema": {"type": "object"}},
])
@pytest.mark.asyncio
async def test_reject_unsupported_overrides_before_team_start(override):
    with pytest.raises(MachineInputError):
        await runner.run_swarmflow(OneShotRunInput(input="task", **override), _writer())


def _flow(status, name="wf_1"):
    return {"event_type": "workflow.updated", "workflow": {
        "id": name, "status": status, "agent_count": 1,
        "completed_agent_count": int(status == "completed"),
    }}


_END = {"event_type": "chat.processing_status", "is_processing": False, "is_complete": True}
_FINAL = {"event_type": "chat.final", "content": "leader text"}


@pytest.mark.parametrize("events,expected", [
    ([_FINAL, _flow("running"), _flow("completed"), _FINAL, _END], None),
    ([_FINAL, _END], "SWARMFLOW_NOT_STARTED"),
    ([_flow("completed"), _FINAL], "INCOMPLETE_RUN"),
    ([_flow("completed"), _flow("running", "wf_2"), _END], "SWARMFLOW_INCOMPLETE"),
    ([_flow("failed"), _END], "SWARMFLOW_INCOMPLETE"),
    ([_flow("failed"), _flow("completed", "wf_retry"), _END], None),
    ([{"event_type": "workflow.updated", "workflow": {
        "id": "wf_empty", "status": "completed", "agent_count": 0,
    }}, _END], "SWARMFLOW_INCOMPLETE"),
    ([_flow("paused"), _END], "SWARMFLOW_INCOMPLETE"),
    ([_flow("stopped"), _END], "SWARMFLOW_INCOMPLETE"),
    ([_flow("running"), {"event_type": "chat.ask_user_question"}], "INTERACTION_REQUIRED"),
    ([_flow("running"), {"event_type": "team.error", "code": "TEAM_FAULT"}], "TEAM_FAULT"),
    ([_flow("running"), None], "TIMEOUT"),
])
@pytest.mark.asyncio
async def test_team_round_lifetime(monkeypatch, tmp_path, events, expected):
    from jiuwenswarm.agents.harness.team import team_manager
    from jiuwenswarm.extensions_v2 import assembly
    from jiuwenswarm.server.runtime.session import project_store, session_token_usage

    stopped = AsyncMock()
    monkeypatch.setattr(team_manager, "stop_team_session_runtime_across_managers", stopped)
    monkeypatch.setattr(machine, "_flush_session_writes", AsyncMock())
    monkeypatch.setattr(assembly, "get_extension_bus", lambda: object())
    monkeypatch.setattr(project_store, "find_or_create_code_project_for_dir",
                        lambda path: SimpleNamespace(project_id="p1"))
    ledger = {
        "revision": 5, "main": {"input_tokens": 100, "output_tokens": 10, "calls_total": 1},
        "others": {"input_tokens": 400, "output_tokens": 40, "calls_total": 4},
    }
    monkeypatch.setattr(session_token_usage, "get_session_token_usage", lambda sid: ledger)
    requests = []

    async def stream(request):
        requests.append(request)
        for payload in events:
            if payload is None:
                await asyncio.Event().wait()
            yield RuntimeEvent(request_id="trial", channel_id="process_cli", session_id="s1",
                               payload=payload, is_complete=payload == _FINAL)
        if events[-1] == _END:
            pytest.fail("The persistent stream must not be polled after the round closes")

    session = SimpleNamespace(session_id="s1", canonical_mode="team.code.normal", project_dir=str(tmp_path))
    client = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(), cleanup_session=AsyncMock(), cancel=AsyncMock(),
        prepare_session_create=AsyncMock(return_value=SimpleNamespace(commit_timing=None)),
        commit_session_provision=AsyncMock(return_value=session), stream=stream,
    )
    monkeypatch.setattr(runner, "InProcessRuntimeClient", lambda: client)
    request = OneShotRunInput(
        input="Fix the bug", max_turns=500, timeout_seconds=0.15 if expected == "TIMEOUT" else 5,
        workspace=WorkspaceSpec(cwd=str(tmp_path), project_dir=str(tmp_path)),
    )
    result = await runner.run_swarmflow(request, _writer())
    params = requests[0].params
    assert params["mode"] == "team.code.normal" and params["enable_swarmflow"] is True
    assert params["project_id"] == "p1" and params["project_dir"] == str(tmp_path)
    assert params["supports_user_interaction"] is False
    assert "swarmflow" in params["query"] and str(tmp_path) in params["query"]
    assert params["query"].endswith(request.input)
    assert result.usage == {"input_tokens": 500, "output_tokens": 50, "total_tokens": 550, "model_calls": 5}
    assert (result.error.code if result.error else None) == expected
    if expected:
        assert result.exit_code == (124 if expected == "TIMEOUT" else 1)
        client.cancel.assert_awaited_once()
    else:
        assert result.exit_code == 0
        assert list(result.output_json["workflow_runs"]) == [
            e["workflow"] for e in events if e.get("workflow", {}).get("status") in {"completed", "failed"}
        ]
        stopped.assert_awaited_once()
    client.cleanup_session.assert_awaited_once()
    client.close.assert_awaited_once()


def test_partial_usage_does_not_turn_into_a_total():
    usage = runner._team_usage({
        "main": {"calls_total": 2, "input_tokens": 400, "input_calls": 1, "output_tokens": 60},
        "others": {"calls_total": 0, "input_tokens": None, "output_tokens": None},
    })
    assert usage == {"output_tokens": 60, "model_calls": 2}
