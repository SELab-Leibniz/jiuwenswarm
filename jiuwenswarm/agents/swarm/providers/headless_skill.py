# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Launch one designated SwarmFlow through a headless Team Code leader."""

from __future__ import annotations

import json
import uuid
from typing import Any

from openjiuwen.agent_teams.harness.manifest import ElementKind, harness_element
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.base import DeepAgentRail

from jiuwenswarm.agents.swarm.context import SwarmBuildContext
from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, active_launch

HEADLESS_SKILL_LAUNCH = "swarm.headless_skill_launch"


class HeadlessSkillLaunchRail(DeepAgentRail):
    """Replace every leader model turn with a single session-scoped launch.

    The outer NativeHarness owns background tasks. The inner ReActAgent's
    callback context supplies the current session and the tool hook chain.
    The CLI awaits the native task separately after a successful launch.
    """

    def __init__(self, launch: HeadlessLaunch) -> None:
        super().__init__()
        self._launch = launch
        self._native: Any = None

    def init(self, agent: Any) -> None:
        self._native = agent

    def uninit(self, agent: Any) -> None:
        self._native = None

    async def before_model_call(self, ctx: AgentCallbackContext) -> None:
        """Keep the leader silent, including on async completion injections."""
        ctx.request_force_finish({"output": "", "result_type": "answer"})
        launch = self._launch
        if launch.claimed:
            return
        # Claim before yielding. A replacement harness shares this receipt.
        launch.claimed = True
        try:
            manager = self._native.ability_manager
            if manager.get("swarmflow") is None:
                launch.fail("The Team leader has no registered swarmflow tool.")
                return
            call = ToolCall(
                id=f"skill-{uuid.uuid4().hex}",
                name="swarmflow",
                type="function",
                arguments=json.dumps(launch.inputs, ensure_ascii=False),
            )
            results = await manager.execute(
                ctx=ctx, tool_call=call, session=ctx.session, parallel_tool_calls=False,
            )
            result = results[0][0] if results else None
            data = getattr(result, "data", None)
            if (
                getattr(result, "success", None) is not True
                or not isinstance(data, dict)
                or data.get("status") != "launched"
                or data.get("script_path") != launch.inputs["script_path"]
                or not all(isinstance(data.get(key), str) and data[key].strip() for key in ("task_id", "run_id"))
            ):
                launch.fail("The swarmflow tool did not return a valid launch receipt.")
                return
            launch.started(self._native, data["task_id"], data["run_id"])
        except Exception as exc:
            # The stream may outlive this round. Wake the CLI on this error
            # without echoing arbitrary tool input into its machine result.
            launch.fail(f"SwarmFlow launch failed ({type(exc).__name__}).")


@harness_element(
    kind=ElementKind.RAIL,
    name=HEADLESS_SKILL_LAUNCH,
    description="Run a designated built-in Swarm Skill once on a headless Team Code leader.",
)
def build_headless_skill_launch(
    params: dict[str, Any],
    context: SwarmBuildContext,
) -> HeadlessSkillLaunchRail:
    """Require the CLI's live registration, never accept inputs from a spec."""
    launch = active_launch(context.session_id)
    if launch is None or context.role != "leader":
        raise ValueError("Headless skill launch requires the registered Team leader.")
    return HeadlessSkillLaunchRail(launch)
