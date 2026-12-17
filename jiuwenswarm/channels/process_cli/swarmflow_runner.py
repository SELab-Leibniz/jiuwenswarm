# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Opt-in one-shot entry to the native Team Code leader and SwarmFlow."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from typing import Any

from jiuwenswarm.channels.process_cli.app import _is_terminal_team_event
from jiuwenswarm.channels.process_cli.client import InProcessRuntimeClient
from jiuwenswarm.channels.process_cli.machine import (
    CHANNEL_ID,
    MachineRunError,
    _INTERACTION_EVENTS,
    _MachineRun,
    _workspace_params,
    execute_machine_run,
)
from jiuwenswarm.channels.process_cli.machine_io import MachineInputError, OneShotWriter
from jiuwenswarm.channels.process_cli.protocol import OneShotRunInput, OneShotRunResult
from jiuwenswarm.common.i18n.translate import detect_query_language, resolved_runtime_language
from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.runtime.session_provisioner import SessionCreateInput

logger = logging.getLogger(__name__)
_TEAM_CODE = "team.code.normal"


def _query(task: str, project_dir: str) -> str:
    """Select the tool explicitly while leaving the workflow to the leader."""
    language = detect_query_language(task) or resolved_runtime_language()
    instruction = (
        "请调用原生 swarmflow 工具自主完成以下编码任务，无需等待人工回复。"
        f"请把项目绝对路径 {project_dir} 传给执行者，确认最终改动已应用到该目录。"
        if language in {"cn", "zh"} else
        "Use the native swarmflow tool to complete the following coding task without human input. "
        f"Give workers the absolute project path {project_dir} and ensure final changes are applied there."
    )
    return f"{instruction}\n\n{task}"


def _team_usage(snapshot: dict[str, Any]) -> dict[str, int]:
    """Aggregate each provider call once, retaining unknown counters as absent."""
    buckets = (snapshot["main"], snapshot["others"])
    usage = {"model_calls": sum(bucket["calls_total"] for bucket in buckets)}
    for key in ("input_tokens", "output_tokens"):
        calls_key = key.replace("_tokens", "_calls")
        if all(
            not bucket["calls_total"] or (
                bucket[key] is not None and bucket.get(calls_key, bucket["calls_total"]) == bucket["calls_total"]
            ) for bucket in buckets
        ):
            usage[key] = sum(bucket[key] or 0 for bucket in buckets)
    if "input_tokens" in usage and "output_tokens" in usage:
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    return usage


class _SwarmFlowRun(_MachineRun):
    """Own a fresh Team session until the leader and its workflows settle."""

    def __init__(self, run_input: OneShotRunInput, writer: OneShotWriter) -> None:
        super().__init__(run_input, writer)
        self.runs: dict[str, dict[str, Any]] = {}
        self.usage: dict[str, int] = {}
        self.owns_extensions = False

    async def execute(self, client_factory: Callable[[], InProcessRuntimeClient]) -> None:
        from jiuwenswarm.extensions_v2.assembly import get_extension_bus, install_extensions
        from jiuwenswarm.server.runtime.session.project_store import find_or_create_code_project_for_dir

        self.client = client_factory()
        await self.client.start()
        if get_extension_bus() is None:
            self.owns_extensions = True
            if await install_extensions() is None:
                raise MachineRunError("Team extensions unavailable.", code="TEAM_UNAVAILABLE")
        params = _workspace_params(self.run_input, resumed=False)
        project_dir = params["project_dir"]
        project = await asyncio.to_thread(find_or_create_code_project_for_dir, project_dir)
        if not project:
            raise MachineRunError("Cannot bind the code project.", code="INVALID_WORKSPACE")
        if self.run_input.model:
            params["model_name"] = self.client.resolve_model_capability(self.run_input.model).selection_key
        prepared = await self.client.prepare_session_create(SessionCreateInput(
            channel_id=CHANNEL_ID, create_token=uuid.uuid4().hex, mode=_TEAM_CODE,
            work_mode="code", is_swarm=True, team_hint=True, project_id=project.project_id,
            project_dir=project_dir, cwd=params["cwd"], title="SwarmFlow",
            persist_session=True, persist_session_supplied=True,
        ))
        try:
            session = await self.client.commit_session_provision(prepared, timing=prepared.commit_timing)
        except BaseException:
            await self.cleanup_step("abort_provision", lambda: self.client.abort_session_provision(prepared))
            raise
        self.writer.session_id = session.session_id
        if session.canonical_mode != _TEAM_CODE or Path(session.project_dir).resolve() != Path(project_dir).resolve():
            raise MachineRunError("Unexpected Team project or mode.", code="TEAM_SESSION_MISMATCH")

        query = _query(self.run_input.input, project_dir)
        params.update({
            "session_id": session.session_id, "project_id": project.project_id,
            "query": query, "content": query, "mode": _TEAM_CODE, "work_mode": "code",
            "team": True, "team_leader_harness": "jiuwen", "enable_swarmflow": True,
            "supports_user_interaction": False, "supports_permission_approval": False,
        })
        self.request = AgentRequest(
            request_id=self.writer.request_id, channel_id=CHANNEL_ID, session_id=session.session_id,
            req_method=ReqMethod.CHAT_SEND, is_stream=True, timestamp=time.time(), params=params,
        )
        async with aclosing(self.client.stream(self.request)) as stream:
            async for event in stream:
                self.observe(event)
                if self.error is not None:
                    return
                payload = event.payload or {}
                if payload.get("session_usage"):
                    self.usage = _team_usage(payload["session_usage"])
                if event.event_type in _INTERACTION_EVENTS:
                    raise MachineRunError("Interaction required.", code="INTERACTION_REQUIRED")
                if event.event_type == "workflow.updated":
                    flow = payload.get("workflow") or {}
                    if flow.get("id") and flow.get("status"):
                        self.runs[flow["id"]] = {
                            key: flow.get(key) for key in ("id", "status", "agent_count", "completed_agent_count")
                        }
                # A Team stream persists across rounds and may emit several finals.
                if _is_terminal_team_event(self.request, event):
                    self._check_runs()
                    return
        raise MachineRunError("Team stream ended before round completion.", code="INCOMPLETE_RUN")

    def _check_runs(self) -> None:
        if not self.runs:
            raise MachineRunError("No SwarmFlow run observed.", code="SWARMFLOW_NOT_STARTED")
        statuses = {run["status"] for run in self.runs.values()}
        worker_run = any(
            run["status"] == "completed" and (run["agent_count"] or 0) > 0 for run in self.runs.values()
        )
        if not worker_run or not statuses <= {"completed", "failed", "stopped"}:
            raise MachineRunError("SwarmFlow did not complete.", code="SWARMFLOW_INCOMPLETE")

    async def cleanup(self) -> None:
        from jiuwenswarm.agents.harness.team.team_manager import stop_team_session_runtime_across_managers
        from jiuwenswarm.extensions_v2.assembly import shutdown_extensions
        from jiuwenswarm.server.runtime.session.session_token_usage import get_session_token_usage

        session_id = self.writer.session_id
        try:
            if session_id and not self.error:
                await self.cleanup_step("team_stop", lambda: stop_team_session_runtime_across_managers(
                    session_id, reason="One-shot SwarmFlow command ended",
                ))
            # Run teardown outside the stream consumer's cancellation scope.
            await asyncio.create_task(super().cleanup())
            if session_id:
                try:
                    snapshot = await asyncio.to_thread(get_session_token_usage, session_id)
                    if snapshot["revision"]:
                        self.usage = _team_usage(snapshot)
                except Exception:
                    logger.warning("Team usage ledger unavailable")
        finally:
            if self.owns_extensions:
                await self.cleanup_step("extensions", shutdown_extensions)
            self._record_cleanup_errors()

    def result(self) -> OneShotRunResult:
        return replace(
            super().result(),
            output_json={"mode": _TEAM_CODE, "workflow_runs": list(self.runs.values())},
            usage=self.usage,
        )


async def run_swarmflow(run_input: OneShotRunInput, writer: OneShotWriter) -> OneShotRunResult:
    """Accept the single-run code envelope, without widening the public SDK modes."""
    if (run_input.mode != "agent.code.normal" or run_input.session_id or run_input.agent
            or run_input.skills is not None or run_input.mcp is not None or run_input.permissions is not None
            or run_input.output_schema is not None or run_input.max_budget_usd is not None or run_input.host_tools):
        raise MachineInputError("SwarmFlow needs a fresh code request without single-Agent overrides.")
    return await execute_machine_run(_SwarmFlowRun(run_input, writer), InProcessRuntimeClient)
