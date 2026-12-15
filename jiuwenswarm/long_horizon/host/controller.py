# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Session controller that binds trusted Long Horizon runs to their host.

SwarmFlow registers each run's control handle with the session's
``BackgroundTaskController`` from ``run_swarmflow`` -- synchronously, in the
run's own task, right before the workflow script starts (and again on every
relaunch). This subclass keeps the parent's pause / resume / stop behaviour and
additionally binds an :class:`~.context.LHRunContext` when the run executes the
published Long Horizon workflow. Every other run is untouched.
"""

from __future__ import annotations

import logging
import time
from contextvars import Token
from pathlib import Path
from typing import Any

from openjiuwen.agent_teams.runtime.background_task_controller import (
    BackgroundTaskController,
    SwarmflowRunHandle,
)

from jiuwenswarm.long_horizon.host import locks
from jiuwenswarm.long_horizon.host.context import (
    LHRunContext,
    LongHorizonConfig,
    bind_run,
    compute_deadline,
    parse_run_args,
    reset_run,
    resolve_artifacts_root,
    resolve_run_language,
)
from jiuwenswarm.long_horizon.host.trust import is_published_workflow

logger = logging.getLogger(__name__)

try:  # Keep the marker name in one place when agent-core exposes it.
    from openjiuwen.agent_teams.workflow.tool_swarmflow import _RELAUNCH_KIND_KEY as _RELAUNCH_KEY
except ImportError:  # pragma: no cover - defensive for older agent-core builds
    _RELAUNCH_KEY = "_relaunch_kind"


def _optional_path(value: Any) -> Path | None:
    text = str(value or "").strip()
    return Path(text) if text else None


def build_run_context(handle: SwarmflowRunHandle, *, now: float | None = None) -> LHRunContext | None:
    """Return the LH context for ``handle``, or ``None`` for any other run.

    Args:
        handle: The run handle SwarmFlow is registering.
        now: Wall-clock override for tests.

    Returns:
        The bound-to-be context when the run executes the published LH
        workflow (or any script while ``trust_unpublished_scripts`` is on) and
        the feature is enabled; otherwise ``None``.
    """
    inputs = handle.inputs if isinstance(handle.inputs, dict) else {}
    leader = handle.native
    build_context = getattr(leader, "build_context", None)
    config = LongHorizonConfig.from_mapping(getattr(build_context, "config", None))
    if not config.enabled:
        return None
    script_path = str(inputs.get("script_path") or "")
    if not (is_published_workflow(script_path) or config.trust_unpublished_scripts):
        return None
    current = time.time() if now is None else now
    args = parse_run_args(inputs.get("args"))
    project_dir = _optional_path(getattr(build_context, "project_dir", None))
    team_ws_root = _optional_path(getattr(build_context, "team_ws_root", None))
    context = LHRunContext(
        run_id=handle.run_id,
        session_id=str(handle.session_id or getattr(build_context, "session_id", "") or ""),
        script_path=script_path,
        project_dir=project_dir.resolve() if project_dir is not None else None,
        team_ws_root=team_ws_root.resolve() if team_ws_root is not None else None,
        artifacts_root=resolve_artifacts_root(team_ws_root, handle.run_id),
        args=args,
        relaunch_kind=inputs.get(_RELAUNCH_KEY) if isinstance(inputs.get(_RELAUNCH_KEY), str) else None,
        leader=leader,
        build_context=build_context,
        config=config,
        bound_at=current,
        deadline_unix=compute_deadline(args, config, now=current),
        language=resolve_run_language(build_context),
    )
    if context.project_dir is None:
        context.unavailable_reason = (
            "Long Horizon Coding needs a Team Code session bound to a project directory"
        )
    return context


class LongHorizonAwareController(BackgroundTaskController):
    """``BackgroundTaskController`` that also binds trusted LH runs.

    Binding happens in ``register`` (same task as the workflow, before it
    starts); ``deregister`` only resets the binding, releases the project lock
    and defers to the parent. Run results and interruption records are handled
    by the workflow itself because ``deregister`` does not know whether the run
    completed, failed or was paused.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lh_bindings: dict[str, tuple[Token, LHRunContext]] = {}

    def register(self, handle: SwarmflowRunHandle) -> None:
        """Register the handle, then bind the LH context when applicable."""
        super().register(handle)
        self._unbind(handle.run_id)
        try:
            context = build_run_context(handle)
        except Exception:  # noqa: BLE001 - never break SwarmFlow registration
            logger.warning("[long_horizon] run context build failed for %s", handle.run_id, exc_info=True)
            return
        if context is None:
            return
        if context.unavailable_reason is None and context.project_dir is not None:
            if locks.try_acquire(context.project_dir, context.run_id):
                context.lock_held = True
            else:
                context.unavailable_reason = (
                    "another Long Horizon run is active on this project "
                    f"(run {locks.holder(context.project_dir)})"
                )
        self._lh_bindings[handle.run_id] = (bind_run(context), context)
        logger.info(
            "[long_horizon] bound run %s (resume=%s, project=%s, unavailable=%s)",
            context.run_id, context.is_resume, context.project_dir, context.unavailable_reason,
        )

    def deregister(self, run_id: str) -> None:
        """Reset the binding and release the project lock, then deregister."""
        self._unbind(run_id)
        super().deregister(run_id)

    def bound_context(self, run_id: str) -> LHRunContext | None:
        """Return the LH context bound for ``run_id`` (diagnostics and tests)."""
        binding = self._lh_bindings.get(run_id)
        return binding[1] if binding is not None else None

    def _unbind(self, run_id: str) -> None:
        binding = self._lh_bindings.pop(run_id, None)
        if binding is None:
            return
        token, context = binding
        reset_run(token)
        if context.lock_held and context.project_dir is not None:
            locks.release(context.project_dir, run_id)
            context.lock_held = False


__all__ = ["LongHorizonAwareController", "build_run_context"]
