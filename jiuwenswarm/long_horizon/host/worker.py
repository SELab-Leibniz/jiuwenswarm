# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""SwarmFlow-backed drop-in for the LH worker transport.

The LH libraries (clarification, localization, planning ...) issue every model
call through ``await worker.run(...) -> WorkerResult`` and may continue a turn
by passing the returned ``session_id`` back. :class:`SwarmflowWorker` serves
that contract with native SwarmFlow workers:

* every new call opens a :class:`~.scope.ScopedSession` pinned to the stage
  (root = the requested ``workspace``, tool policy from ``read_only`` /
  ``tool_policy``), so a later continuation reuses the same avatar;
* the LH schema instruction is appended to the prompt exactly as the LH native
  worker did, and the libraries parse ``final_text`` themselves (no native
  ``schema``), keeping their correction loops unchanged;
* tool evidence comes from the stage rail's :class:`~.scope.CallRecord`, in the
  native ``chat.tool_call`` / ``chat.tool_result`` shape;
* the run deadline caps every turn; SwarmFlow pause/stop and token-budget
  signals propagate untouched.

Idle sessions are closed LRU-first and all of them on :meth:`aclose`, so a
phase never keeps more avatars than it uses.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jiuwenswarm.long_horizon.host.scope import (
    POLICIES,
    POLICY_FULL,
    POLICY_NONE,
    POLICY_READ_ONLY,
    ScopedSession,
    render_events_json,
)
from jiuwenswarm.long_horizon.transport import (
    WorkerBudgetExhaustedError,
    WorkerConfigurationError,
    WorkerExecutionError,
    WorkerResult,
    WorkerTimeoutError,
)

logger = logging.getLogger(__name__)

_DEFAULT_MAX_SESSIONS = 8
_SCHEMA_INSTRUCTION = "\n\nReturn ONLY one JSON value satisfying this JSON Schema, without Markdown fences:\n"


@dataclass
class _Lease:
    session: ScopedSession
    identity: str
    active: bool = False
    usable: bool = True


def _identity(stage: str, workspace: Path, policy: str, schema: dict | None) -> str:
    payload = json.dumps(
        {"stage": stage, "workspace": str(workspace), "policy": policy, "schema": schema},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def read_only_prompt(prompt: str, workspace: Path) -> str:
    """Prefix a read-only stage prompt with its source boundary (LH wording)."""
    return (
        "Read-only stage source boundary:\n"
        f"The authoritative frozen source view is the absolute path {workspace}; it is also "
        "your working directory. Resolve task source paths under that view and inspect it "
        "without changing it.\n"
        "\nOriginal role request follows verbatim:\n" + prompt
    )


def schema_prompt(prompt: str, schema: dict | None) -> str:
    """Append the LH structured-reply instruction for ``schema``."""
    if schema is None:
        return prompt
    return prompt + _SCHEMA_INSTRUCTION + json.dumps(schema, ensure_ascii=False, allow_nan=False)


class SwarmflowWorker:
    """LH worker transport served by native SwarmFlow sessions.

    Args:
        run: The bound :class:`~.context.LHRunContext`.
        phase: SwarmFlow progress phase shown for this worker's calls.
        default_timeout_seconds: Turn timeout when the caller gives none
            (``None`` = until the run deadline).
        max_sessions: Idle sessions kept open for continuation.
        policy_overrides: Optional ``stage -> policy`` map for stages that need
            a policy other than the ``read_only`` / ``tool_policy`` default.
        extra_tools: Stage tool factories mounted on every session.
    """

    def __init__(self, run: Any, *, phase: str | None = None,
                 default_timeout_seconds: float | None = None,
                 max_sessions: int = _DEFAULT_MAX_SESSIONS,
                 policy_overrides: dict[str, str] | None = None,
                 extra_tools: tuple[Any, ...] = ()) -> None:
        self._run = run
        self._phase = phase
        self.default_timeout_seconds = default_timeout_seconds
        self._max_sessions = max(1, int(max_sessions))
        self._policy_overrides = dict(policy_overrides or {})
        self._extra_tools = tuple(extra_tools)
        self._sessions: "OrderedDict[str, _Lease]" = OrderedDict()

    # ------------------------------------------------------------------
    # transport contract
    # ------------------------------------------------------------------

    async def run(self, *, stage: str, prompt: str, workspace: Path, output_dir: Path,
                  read_only: bool = False, schema: dict | None = None,
                  timeout_seconds: float | None = None, session_id: str | None = None,
                  tool_policy: str = "configured", reviewer_launch_policy: Any = None,
                  environment: dict[str, str] | None = None) -> WorkerResult:
        """Run (or continue) one role turn; see the module docstring."""
        _ = reviewer_launch_policy, environment  # process-only knobs of the LH transport
        output_dir = Path(output_dir).resolve()
        workspace = Path(workspace).resolve()
        if tool_policy not in ("configured", "none"):
            raise WorkerConfigurationError("Native tool policy must be configured or none.",
                                           code="INVALID_TOOL_POLICY", output_dir=output_dir)
        timeout = self._timeout(timeout_seconds, output_dir)
        policy = self._policy(stage, read_only=read_only, tool_policy=tool_policy)
        identity = _identity(stage, workspace, policy, schema)
        text = read_only_prompt(prompt, workspace) if read_only else prompt
        text = schema_prompt(text, schema)

        lease = self._lease(session_id, identity, output_dir, stage=stage, workspace=workspace,
                            policy=policy)
        record = lease.session.record
        lease.active = True
        try:
            final = await lease.session.send(text, timeout=timeout)
        except TimeoutError as exc:
            lease.usable = False
            result = self._result(record, "", status="timeout", exit_code=124)
            self._write(output_dir, text, result)
            raise WorkerTimeoutError(f"{stage} timed out after {timeout:.0f}s", code="timeout",
                                     output_dir=output_dir, result=result) from exc
        except asyncio.CancelledError:
            lease.usable = False
            raise
        finally:
            lease.active = False
            self._sessions.move_to_end(record.call_id)
        if final is None:
            lease.usable = False
            result = self._result(record, "", status="failed", exit_code=1)
            self._write(output_dir, text, result)
            raise WorkerExecutionError(f"{stage} native worker failed", code="failed",
                                       output_dir=output_dir, result=result)
        result = self._result(record, final if isinstance(final, str) else json.dumps(final, ensure_ascii=False),
                              status="completed", exit_code=0)
        self._write(output_dir, text, result)
        await self._evict()
        return result

    async def aclose(self) -> None:
        """Close every session this worker opened (idempotent)."""
        leases = list(self._sessions.values())
        self._sessions.clear()
        for lease in leases:
            await self._close(lease)

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _timeout(self, requested: float | None, output_dir: Path) -> float:
        timeout = self.default_timeout_seconds if requested is None else requested
        remaining = self._run.remaining_seconds() if hasattr(self._run, "remaining_seconds") else None
        if remaining is not None and remaining <= 0:
            raise WorkerBudgetExhaustedError("Long Horizon time budget exhausted",
                                             code="budget_exhausted", output_dir=output_dir)
        if timeout is None:
            timeout = remaining
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not math.isfinite(timeout) or timeout <= 0):
            raise WorkerConfigurationError("Stage timeout must be finite and positive.",
                                           code="INVALID_TIMEOUT", output_dir=output_dir)
        if remaining is not None:
            timeout = remaining if timeout is None else min(float(timeout), remaining)
        if timeout is None:
            raise WorkerConfigurationError("Stage timeout must be finite and positive.",
                                           code="INVALID_TIMEOUT", output_dir=output_dir)
        return float(timeout)

    def _policy(self, stage: str, *, read_only: bool, tool_policy: str) -> str:
        override = self._policy_overrides.get(stage)
        if override is not None:
            if override not in POLICIES:
                raise ValueError(f"unknown stage policy {override!r}")
            return override
        if tool_policy == "none":
            return POLICY_NONE
        return POLICY_READ_ONLY if read_only else POLICY_FULL

    def _lease(self, session_id: str | None, identity: str, output_dir: Path, *, stage: str,
               workspace: Path, policy: str) -> _Lease:
        if session_id is not None:
            lease = self._sessions.get(session_id)
            reason = None
            if lease is None:
                reason = "UNKNOWN_SESSION"
            elif lease.active:
                reason = "SESSION_BUSY"
            elif not lease.usable:
                reason = "SESSION_NOT_RESUMABLE"
            elif lease.identity != identity:
                reason = "CONTINUATION_IDENTITY_MISMATCH"
            if reason is not None:
                raise WorkerConfigurationError(f"Cannot continue session {session_id}: {reason}",
                                               code=reason, output_dir=output_dir)
            return lease
        session = ScopedSession(
            self._run, stage=stage, root=workspace, policy=policy, phase=self._phase,
            extra_tools=self._extra_tools if policy == POLICY_FULL else (),
        )
        lease = _Lease(session=session, identity=identity)
        self._sessions[session.record.call_id] = lease
        return lease

    async def _evict(self) -> None:
        while len(self._sessions) > self._max_sessions:
            victim_id = next((key for key, lease in self._sessions.items() if not lease.active), None)
            if victim_id is None:
                return
            await self._close(self._sessions.pop(victim_id))

    @staticmethod
    async def _close(lease: _Lease) -> None:
        try:
            await lease.session.aclose()
        except Exception:  # noqa: BLE001 - closing an avatar is best effort
            logger.debug("[long_horizon] session close failed", exc_info=True)

    @staticmethod
    def _result(record: Any, final_text: str, *, status: str, exit_code: int) -> WorkerResult:
        return WorkerResult(
            final_text=final_text,
            events=record.events(turn=record.turn),
            session_id=record.session_id,
            usage={},
            status=status,
            exit_code=exit_code,
        )

    @staticmethod
    def _write(output_dir: Path, prompt: str, result: WorkerResult) -> None:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "prompt.md").write_text(prompt, encoding="utf-8")
            (output_dir / "final.txt").write_text(result.final_text, encoding="utf-8")
            (output_dir / "events.json").write_text(render_events_json(result.events), encoding="utf-8")
            (output_dir / "result.json").write_text(json.dumps({
                "session_id": result.session_id, "status": result.status,
                "exit_code": result.exit_code, "event_count": len(result.events),
            }, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        except OSError:
            logger.warning("[long_horizon] worker artifacts not written to %s", output_dir, exc_info=True)


__all__ = ["SwarmflowWorker", "read_only_prompt", "schema_prompt"]
