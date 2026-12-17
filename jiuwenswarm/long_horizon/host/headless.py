# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Rendezvous for the CLI, the Team leader and its trusted workflow host."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:
    from jiuwenswarm.long_horizon.host.context import LHRunContext


@dataclass(frozen=True)
class OfflinePolicy:
    """Trusted host attestation for project execution, never populated from workflow arguments."""

    source: str
    target: str
    started_monotonic: float
    enforced_until_monotonic: float


@dataclass
class HeadlessLaunch:
    """One session's launch receipt and host binding, in either arrival order."""

    inputs: dict[str, str]
    claimed: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    native: Any = None
    task_id: str = ""
    run_id: str = ""
    context: LHRunContext | None = None
    error: str = ""
    started_monotonic: float | None = None
    timeout_seconds: float | None = None
    offline_policy: OfflinePolicy | None = None
    coding_reasoning_level: str | None = None

    def started(self, native: Any, task_id: str, run_id: str) -> None:
        """Remember the native async tool, never a model-authored receipt."""
        if self.ready.is_set() or not task_id or not run_id:
            self.fail("Invalid or duplicate workflow launch.")
            return
        self.native = native
        self.task_id = task_id
        self.run_id = run_id
        self.ready.set()

    def bound(self, context: LHRunContext) -> None:
        """Capture the host context only after the controller's trust check."""
        if self.context is not None:
            self.fail("Duplicate workflow binding.")
            return
        if self.coding_reasoning_level is not None:
            if context.config.coding_max_tokens is not None:
                context.unavailable_reason = "coding_max_tokens and coding_reasoning_level are mutually exclusive"
            else:
                context.config = replace(context.config, coding_reasoning_level=self.coding_reasoning_level)
        self.context = context

    def fail(self, message: str) -> None:
        """Unblock the caller if the leader could not launch the workflow."""
        self.error = message
        self.ready.set()


# Team supervisors may predate the invocation and not inherit its ContextVars.
# Only the CLI can enroll a freshly provisioned session, never a chat parameter.
_LAUNCHES: dict[str, HeadlessLaunch] = {}


def active_launch(session_id: str) -> HeadlessLaunch | None:
    """Look up the local request for exactly this Team session."""
    return _LAUNCHES.get(session_id)


@contextmanager
def bind_launch(session_id: str, launch: HeadlessLaunch) -> Iterator[HeadlessLaunch]:
    """Keep a single launch visible through completion and cancellation."""
    if not session_id or session_id in _LAUNCHES:
        raise ValueError("A new Team session is required.")
    _LAUNCHES[session_id] = launch
    try:
        yield launch
    finally:
        del _LAUNCHES[session_id]
