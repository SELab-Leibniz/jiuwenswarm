# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Run a designated built-in Swarm Skill in a fresh Process CLI Team session."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack, aclosing
from dataclasses import replace
from pathlib import Path
from typing import Any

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
from jiuwenswarm.common.schema.agent import AgentRequest
from jiuwenswarm.common.schema.message import ReqMethod
from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, bind_launch
from jiuwenswarm.long_horizon.host.trust import SKILL_NAME, published_workflow_path
from jiuwenswarm.runtime.session_provisioner import SessionCreateInput

logger = logging.getLogger(__name__)
_TEAM_MODE = "team.code.normal"
_REPORT_KEYS = (
    "schema", "stop_reason", "candidate", "changed_files", "project_state",
    "public_checks", "process_evidence", "partial_review_feedback", "audit", "stages", "artifacts_dir",
)


def _export_records(root: Path, run_id: str, destination: Path) -> None:
    """Copy selected evidence outside the submission, excluding blobs and scratch."""
    records = root / "records"
    if not records.is_dir() or records.is_symlink():
        return
    target = destination / "long-horizon" / run_id
    target.mkdir(parents=True, exist_ok=False)
    for path in records.iterdir():
        if path.is_symlink():
            continue
        if path.is_file() and path.suffix == ".json" and path.name != "state.json":
            # Beacon treats every nested result.json as a Harbor trial.
            export_name = "lh-result.json" if path.name == "result.json" else path.name
            shutil.copyfile(path, target / export_name)
        elif path.name == "reviews" and path.is_dir():
            reviews = target / "reviews"
            reviews.mkdir()
            for review in path.glob("*.md"):
                if not review.is_symlink() and review.is_file():
                    shutil.copyfile(review, reviews / review.name)


def _team_usage(snapshot: dict[str, Any]) -> dict[str, int]:
    """Fold the two disjoint buckets of the cumulative Team session ledger."""
    buckets = (snapshot["main"], snapshot["others"])
    inputs = sum(bucket["input_tokens"] for bucket in buckets)
    outputs = sum(bucket["output_tokens"] for bucket in buckets)
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
        "model_calls": sum(bucket["calls_total"] for bucket in buckets),
    }


class _SkillRun(_MachineRun):
    """Own one trusted launch and its event stream through native completion."""

    def __init__(self, run_input: OneShotRunInput, writer: OneShotWriter) -> None:
        super().__init__(run_input, writer)
        self.launch = HeadlessLaunch(inputs={}, timeout_seconds=run_input.timeout_seconds)
        self.bindings = ExitStack()
        self.owns_extensions = False
        self.usage: dict[str, int] = {}
        self.report: dict[str, Any] = {}
        self.started_at = time.monotonic()
        self.launch.started_monotonic = self.started_at

    async def execute(self, client_factory: Callable[[], InProcessRuntimeClient]) -> None:
        from jiuwenswarm.extensions_v2.assembly import get_extension_bus, install_extensions
        from jiuwenswarm.server.runtime.session.project_store import find_or_create_code_project_for_dir

        script = published_workflow_path()
        if not script.is_file():
            raise MachineRunError("Published workflow is missing.", code="SKILL_UNAVAILABLE")
        self.client = client_factory()
        await self.client.start()
        if get_extension_bus() is None:
            self.owns_extensions = True
            if await install_extensions() is None:
                raise MachineRunError("Team extensions are unavailable.", code="SKILL_UNAVAILABLE")
        params = _workspace_params(self.run_input, resumed=False)
        project_dir = params["project_dir"]
        project = await asyncio.to_thread(find_or_create_code_project_for_dir, project_dir)
        if not project:
            raise MachineRunError("Cannot bind the code project.", code="INVALID_WORKSPACE")
        if self.run_input.model:
            params["model_name"] = self.client.resolve_model_capability(self.run_input.model).selection_key
        prepared = await self.client.prepare_session_create(SessionCreateInput(
            channel_id=CHANNEL_ID, create_token=uuid.uuid4().hex, mode=_TEAM_MODE,
            work_mode="code", is_swarm=True, team_hint=True, project_id=project.project_id,
            project_dir=project_dir, cwd=params["cwd"], title=SKILL_NAME,
            persist_session=True, persist_session_supplied=True,
        ))
        try:
            session = await self.client.commit_session_provision(prepared, timing=prepared.commit_timing)
        except BaseException:
            await self.cleanup_step("abort_provision", lambda: self.client.abort_session_provision(prepared))
            raise
        self.writer.session_id = session.session_id
        if session.canonical_mode != _TEAM_MODE or Path(session.project_dir).resolve() != Path(project_dir).resolve():
            raise MachineRunError("Unexpected Team project or mode.", code="SKILL_SESSION_MISMATCH")

        args: dict[str, Any] = {"task": self.run_input.input}
        if self.run_input.timeout_seconds is not None:
            remaining = self.run_input.timeout_seconds - (time.monotonic() - self.started_at)
            if remaining <= 0:
                await asyncio.sleep(0)  # Deliver the enclosing command deadline.
                raise TimeoutError
            args["time_budget_minutes"] = remaining / 60
        self.launch.inputs = {"script_path": str(script), "args": json.dumps(args, ensure_ascii=False)}
        self.bindings.enter_context(bind_launch(session.session_id, self.launch))
        # The task travels only in the native tool arguments. The leader has no
        # model-authored launch turn, and a task cannot become a slash command.
        params.update({
            "session_id": session.session_id, "project_id": project.project_id,
            "query": SKILL_NAME, "content": SKILL_NAME,
            "mode": _TEAM_MODE, "work_mode": "code", "team": True,
            "team_leader_harness": "jiuwen", "enable_swarmflow": True,
            "supports_user_interaction": False, "supports_permission_approval": False,
        })
        self.request = AgentRequest(
            request_id=self.writer.request_id, channel_id=CHANNEL_ID, session_id=session.session_id,
            req_method=ReqMethod.CHAT_SEND, is_stream=True, timestamp=time.time(), params=params,
        )
        await self._run_team()

    async def _events(self) -> None:
        """Drain the stream in its owning task, including worker tool events."""
        async with aclosing(self.client.stream(self.request)) as stream:
            async for event in stream:
                self.writer.write_event(event)
                payload = event.payload or {}
                if payload.get("session_usage"):
                    self.usage = _team_usage(payload["session_usage"])
                if not event.ok or event.event_type == "chat.error":
                    raise MachineRunError("Team execution failed.", code="SKILL_TEAM_ERROR")
                if event.event_type in _INTERACTION_EVENTS:
                    raise MachineRunError("Interaction required.", code="INTERACTION_REQUIRED")
        if not self.launch.ready.is_set():
            self.launch.fail("Team ended before launching the skill.")

    async def _wait_for_result(self) -> dict[str, Any]:
        from jiuwenswarm.long_horizon.flow.report import REPORT_SCHEMA

        launch = self.launch
        try:
            async with asyncio.timeout(120):
                await launch.ready.wait()
        except TimeoutError as exc:
            raise MachineRunError("No workflow launch receipt.", code="SKILL_LAUNCH_FAILED") from exc
        if launch.error or not launch.native:
            raise MachineRunError(launch.error or "Skill launch failed.", code="SKILL_LAUNCH_FAILED")
        runtime = launch.native.async_tool_runtime
        while True:
            record = await runtime.wait(launch.task_id, timeout=30)
            if record is None or record.status != "running":
                break
        if record is None or record.status != "completed":
            raise MachineRunError("Workflow did not complete.", code="SKILL_WORKFLOW_FAILED")
        context = launch.context
        if (launch.error or context is None or launch.run_id != context.run_id
                or context.session_id != self.writer.session_id
                or context.args.task != self.run_input.input.strip()
                or context.project_dir != Path(self.request.params["project_dir"]).resolve()):
            raise MachineRunError("Unconfirmed skill host binding.", code="SKILL_BINDING_MISMATCH")
        report = record.result
        if not isinstance(report, dict) or report.get("schema") != REPORT_SCHEMA:
            raise MachineRunError("Invalid workflow result.", code="SKILL_RESULT_INVALID")
        return report

    async def _run_team(self) -> None:
        events = asyncio.create_task(self._events())
        result = asyncio.create_task(self._wait_for_result())
        try:
            done, _ = await asyncio.wait((events, result), return_when=asyncio.FIRST_COMPLETED)
            if events in done:
                await events
            self.report = await result
            # The persistent Team stream may never close. Drain already queued
            # events, then use the durable ledger during shutdown for usage.
            await asyncio.sleep(0)
            if events.done():
                await events
            if self.report.get("status") not in {"accepted", "partial"}:
                raise MachineRunError("Skill stopped without delivery.", code="SKILL_NOT_DELIVERED")
        finally:
            for task in (events, result):
                if not task.done():
                    task.cancel()
            await asyncio.gather(events, result, return_exceptions=True)

    async def cleanup(self) -> None:
        from jiuwenswarm.agents.harness.team.team_manager import stop_team_session_runtime_across_managers
        from jiuwenswarm.extensions_v2.assembly import shutdown_extensions
        from jiuwenswarm.server.runtime.session.session_token_usage import get_session_token_usage

        launch = self.launch
        try:
            if self.error and launch.native and launch.run_id:
                controller = launch.native.background_task_controller
                if controller is not None:
                    await self.cleanup_step("workflow_stop", lambda: controller.stop(launch.run_id))
            # The persistent Team producer outlives a successful request. On
            # failure the base cleanup already stops it via client.cancel().
            if self.writer.session_id and self.error is None:
                await self.cleanup_step("team_stop", lambda: stop_team_session_runtime_across_managers(
                    self.writer.session_id, reason="Headless skill command ended",
                ))
            # The stream has already closed in its owning task. Run client
            # teardown in a fresh task so Team monitors can distinguish their
            # own cancelled producers from a new interruption of cleanup.
            await asyncio.create_task(super().cleanup())
            if self.writer.session_id:
                try:
                    snapshot = await asyncio.to_thread(get_session_token_usage, self.writer.session_id)
                    if snapshot["revision"]:
                        self.usage = _team_usage(snapshot)
                except Exception:
                    logger.warning("Team usage ledger unavailable")
            if launch.context and os.environ.get("BEACON_BENCHMARK") and Path("/logs/agent").is_dir():
                await self.cleanup_step("export", lambda: asyncio.to_thread(
                    _export_records, launch.context.artifacts_root, launch.context.run_id, Path("/logs/agent")
                ))
        finally:
            self.bindings.close()
            if self.owns_extensions:
                await self.cleanup_step("extensions", shutdown_extensions)
            self._record_cleanup_errors()

    def result(self) -> OneShotRunResult:
        details = {key: self.report[key] for key in _REPORT_KEYS if key in self.report}
        summary = self.report.get("summary")
        status = self.report.get("status")
        config = getattr(self.launch.context, "config", None)
        if config and config.process_evidence_enabled:
            from jiuwenswarm.long_horizon.flow.process_evidence import evidence_blocker, terminal_evidence

            finished = time.monotonic()
            details["cli_timing"] = {
                "started_monotonic": self.started_at, "finished_monotonic": finished,
                "elapsed_seconds": finished - self.started_at, "timeout_seconds": self.run_input.timeout_seconds,
                "terminal": True, "status": self.status, "exit_code": self.exit_code,
            }
            if details.get("process_evidence"):
                rows = terminal_evidence(details["process_evidence"], details["cli_timing"])
                details["process_evidence"] = rows
                blocker = evidence_blocker(rows)
                if status == "accepted" and blocker:
                    status = "partial"
                    details["stop_reason"] = blocker
                    summary = ("项目改动已保留，最终执行记录未能确认全部过程要求。"
                               if self.launch.context.language == "cn" else
                               "Changes are retained. The final execution record did not confirm all process requirements.")
        details.update(
            swarm_skill=SKILL_NAME, task_id=self.launch.task_id or None, run_id=self.launch.run_id or None,
            lh_status=status,
        )
        return replace(super().result(), output=summary, output_json=details, usage=self.usage)


async def run_swarm_skill(
    run_input: OneShotRunInput, writer: OneShotWriter, *, skill_name: str,
    coding_reasoning_level: str | None = None,
) -> OneShotRunResult:
    """Execute the explicit skill selector without widening the SDK mode enum."""
    if skill_name != SKILL_NAME or run_input.mode != "agent.code.normal":
        raise MachineInputError("This Swarm Skill requires agent.code.normal.")
    if (run_input.session_id or run_input.agent or run_input.skills is not None
            or run_input.mcp is not None or run_input.permissions is not None
            or run_input.output_schema is not None or run_input.max_budget_usd is not None
            or run_input.host_tools):
        raise MachineInputError("Swarm Skills require a fresh run without single-Agent overrides.")
    command = _SkillRun(run_input, writer)
    command.launch.coding_reasoning_level = coding_reasoning_level
    return await execute_machine_run(command, InProcessRuntimeClient)
