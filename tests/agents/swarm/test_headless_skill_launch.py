# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Headless Swarm Skill leader enrollment and native tool invocation."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openjiuwen.agent_teams.schema.blueprint import LeaderSpec, TeamAgentSpec
from openjiuwen.agent_teams.schema.deep_agent_spec import DeepAgentSpec
from openjiuwen.core.foundation.tool.schema import ToolOutput
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.schema import deep_agent_spec

from jiuwenswarm.agents.swarm import assembly, registry
from jiuwenswarm.agents.swarm.providers.headless_skill import HeadlessSkillLaunchRail
from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, bind_launch


def _launch() -> HeadlessLaunch:
    return HeadlessLaunch(inputs={
        "script_path": "/skills/workflow.py",
        "args": json.dumps({"task": "任务 'a b'\nnext line"}, ensure_ascii=False),
    })


def _enrich(session_id: str) -> TeamAgentSpec:
    spec = TeamAgentSpec(
        agents={"leader": DeepAgentSpec(), "teammate": DeepAgentSpec()},
        team_name="headless_test_team",
        leader=LeaderSpec(member_name="team_leader"),
    )
    assembly.enrich_team_spec_for_swarm(
        spec, session_id=session_id, mode="team.code.normal", channel_id="process_cli", config_base={},
    )
    return spec


def test_only_the_registered_leader_gets_a_headless_launch_rail(tmp_path, monkeypatch):
    monkeypatch.setattr(assembly, "get_agent_skills_dir", lambda: tmp_path / "skills")
    monkeypatch.setattr(assembly, "configure_global_skills_dir", lambda path: None)
    launch = _launch()
    with bind_launch("test-headless", launch):
        other = _enrich("other")
        spec = _enrich("test-headless")
        for member in (other.agents["leader"], spec.agents["teammate"]):
            assert all(rail.type != registry.HEADLESS_SKILL_LAUNCH for rail in member.rails)
        entry, = [rail for rail in spec.agents["leader"].rails if rail.type == registry.HEADLESS_SKILL_LAUNCH]
        assert not entry.params
        context = spec.build_context.derive(role="leader")
        assert isinstance(entry.build(language="en", context=context), HeadlessSkillLaunchRail)
        with pytest.raises(ValueError, match="registered Team leader"):
            entry.build(language="en", context=context.derive(role="teammate"))
    with pytest.raises(ValueError, match="registered Team leader"):
        entry.build(language="en", context=context)


def test_missing_launch_provider_fails_before_the_leader_can_run(tmp_path, monkeypatch):
    monkeypatch.setattr(assembly, "get_agent_skills_dir", lambda: tmp_path / "skills")
    monkeypatch.setattr(assembly, "configure_global_skills_dir", lambda path: None)
    registry.register_swarm_providers()
    monkeypatch.delitem(deep_agent_spec._RAIL_PROVIDER_REGISTRY, registry.HEADLESS_SKILL_LAUNCH)
    with bind_launch("no-provider", _launch()), pytest.raises(RuntimeError, match="provider is not registered"):
        _enrich("no-provider")


@pytest.mark.asyncio
async def test_leader_claims_once_even_during_reentry_and_completion():
    launch = _launch()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def execute(*, ctx, tool_call, session, parallel_tool_calls):
        assert ctx is outer and session is ctx.session
        assert not parallel_tool_calls and tool_call.name == "swarmflow"
        assert json.loads(tool_call.arguments) == launch.inputs
        entered.set()
        await release.wait()
        return [(ToolOutput(success=True, data={
            "status": "launched", "script_path": launch.inputs["script_path"], "run_id": "wf", "task_id": "t",
        }), None)]

    manager = SimpleNamespace(get=lambda name: object(), execute=AsyncMock(side_effect=execute))
    native = SimpleNamespace(ability_manager=manager)
    rail = HeadlessSkillLaunchRail(launch)
    rail.init(native)
    outer = AgentCallbackContext(agent=object(), session=object())
    task = asyncio.create_task(rail.before_model_call(outer))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        during = AgentCallbackContext(agent=object())
        await HeadlessSkillLaunchRail(launch).before_model_call(during)
        assert during.has_force_finish_request and not launch.ready.is_set()
    finally:
        release.set()
        await task
    follow_up = AgentCallbackContext(agent=object())
    await rail.before_model_call(follow_up)
    assert outer.has_force_finish_request and follow_up.has_force_finish_request
    assert launch.ready.is_set() and not launch.error
    assert (launch.native, launch.task_id, launch.run_id) == (native, "t", "wf")
    manager.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "rejected", "mismatched", "exception", "no_ids", "empty"])
async def test_launch_failure_never_falls_back_to_leader_model(case):
    launch = _launch()
    data = {"status": "launched", "script_path": launch.inputs["script_path"]}
    if case == "mismatched":
        data.update(script_path="/other", run_id="wf", task_id="t")
    execute = AsyncMock(return_value=[] if case == "empty" else [
        (ToolOutput(success=case != "rejected", data=data), None),
    ])
    if case == "exception":
        execute.side_effect = RuntimeError("input text")
    manager = SimpleNamespace(get=lambda name: None if case == "missing" else object(), execute=execute)
    rail = HeadlessSkillLaunchRail(launch)
    rail.init(SimpleNamespace(ability_manager=manager))
    ctx = AgentCallbackContext(agent=object())
    await rail.before_model_call(ctx)
    assert ctx.has_force_finish_request
    assert launch.claimed and launch.ready.is_set() and launch.error
    assert "input text" not in launch.error
    assert not launch.task_id and not launch.run_id
