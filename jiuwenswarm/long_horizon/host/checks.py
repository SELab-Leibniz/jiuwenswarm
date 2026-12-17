# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Host-executed public checks.

Checks run on the host, never through a model: the command, the directory (a
scratch copy of the candidate), the environment and the timeout are explicit.
The executor is the Leader's ``sys_operation`` shell -- the Leader harness
hosts the run and stays alive for its whole duration, while a SwarmFlow
worker's ``sys_operation`` is torn down with the worker. Without a Leader
shell (tests, detached runs) a local subprocess is used.

A :class:`Verification` binds its results to a checkpoint, tree, runtime
contract and check definitions. Identical trees can have different histories.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_TAIL_CHARS = 12_000
_MIN_CHECK_SECONDS = 5.0
DEFAULT_CHECK_TIMEOUT_SECONDS = 1800.0
VERIFICATION_RUNTIME = "detached-checkpoint-v1"


def verification_key(commit: str, tree: str, digest: str) -> str:
    """Bind history-sensitive checks to this version of the checkout contract."""
    if not commit:
        raise ValueError("a verification cache key requires a candidate commit")
    return f"verify:{VERIFICATION_RUNTIME}:{commit}:{tree}:{digest}"


@dataclass(frozen=True)
class CheckSpec:
    """One public check definition.

    Attributes:
        name: Stable check name.
        command: Shell command, run from the candidate root.
        requirement: The task requirement the check evidences.
        source: ``supplied`` (user), ``suite`` (S0 public verification) or
            ``role`` (proposed by a Worker / Reviewer).
        disposition: ``pending`` / ``admitted`` / ``suspended``.
        version: Bumped when the definition changes.
    """

    name: str
    command: str
    requirement: str = ""
    source: str = "suite"
    disposition: str = "pending"
    version: int = 1

    def fingerprint(self) -> str:
        """Digest of the definition (name, command, requirement)."""
        payload = json.dumps([self.name, self.command, self.requirement], ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def checks_digest(checks: list[CheckSpec]) -> str:
    """Digest of the active check definitions, order-independent."""
    rows = sorted(check.fingerprint() for check in checks if check.disposition != "suspended")
    return hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()


@dataclass
class CheckResult:
    """Outcome of one check command."""

    name: str
    command: str
    fingerprint: str
    status: str  # passed | failed | timeout | error | skipped
    exit_code: int | None
    stdout_tail: str
    stderr_tail: str
    duration_seconds: float


@dataclass
class Verification:
    """All active checks run once against one candidate.

    Attributes:
        candidate: Candidate name.
        candidate_tree: Candidate content digest the results are bound to.
        checks_digest: Digest of the definitions that ran.
        status: ``passed`` / ``failed`` / ``timeout`` / ``unavailable``
            (``unavailable`` = no check to run).
        results: Per-check results in run order.
    """

    candidate: str
    candidate_tree: str
    checks_digest: str
    status: str
    results: list[CheckResult] = field(default_factory=list)
    started_at: float = 0.0
    duration_seconds: float = 0.0
    candidate_commit: str = ""
    runtime_contract: str = VERIFICATION_RUNTIME

    @property
    def passed(self) -> bool:
        """Whether every active check passed."""
        return self.status == "passed"

    def bound_to(self, candidate_tree: str, digest: str, *, commit: str = "") -> bool:
        """Check every input, including the history visible to git log."""
        return (self.runtime_contract == VERIFICATION_RUNTIME and self.candidate_commit == commit
                and self.candidate_tree == candidate_tree and self.checks_digest == digest)

    def to_dict(self) -> dict:
        """JSON-ready form for run records and prompts."""
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "Verification":
        """Rebuild a verification saved with :meth:`to_dict` (resume)."""
        return cls(
            candidate=str(value["candidate"]),
            candidate_tree=str(value["candidate_tree"]),
            candidate_commit=str(value.get("candidate_commit") or ""),
            runtime_contract=str(value.get("runtime_contract") or ""),
            checks_digest=str(value["checks_digest"]),
            status=str(value["status"]),
            results=[CheckResult(**row) for row in value.get("results") or []],
            started_at=float(value.get("started_at") or 0.0),
            duration_seconds=float(value.get("duration_seconds") or 0.0),
        )

    def summary(self, limit: int = 8000) -> str:
        """Compact text for prompts (untrusted diagnostic data)."""
        lines = [f"Public checks on candidate {self.candidate}: {self.status}"]
        for result in self.results:
            lines.append(f"- {result.name}: {result.status} (exit {result.exit_code}) $ {result.command}")
            if result.status != "passed":
                tail = (result.stderr_tail or result.stdout_tail)[-1500:]
                if tail.strip():
                    lines.append("  " + tail.strip().replace("\n", "\n  "))
        text = "\n".join(lines)
        return text if len(text) <= limit else text[: limit - 20] + "\n...[truncated]"


def _tail(text: Any) -> str:
    value = text if isinstance(text, str) else ("" if text is None else str(text))
    return value[-_TAIL_CHARS:]


def _leader_operation(leader: Any) -> Any:
    sys_operation = getattr(leader, "sys_operation", None)
    if sys_operation is None:
        config = getattr(leader, "deep_config", None)
        sys_operation = getattr(config, "sys_operation", None)
    return sys_operation


def _is_sandbox(sys_operation: Any) -> bool:
    mode = getattr(sys_operation, "mode", None)
    return str(getattr(mode, "value", mode) or "").lower() == "sandbox"


def _shell_of(sys_operation: Any) -> Any:
    factory = getattr(sys_operation, "shell", None)
    if not callable(factory):
        return None
    try:
        return factory()
    except Exception:  # noqa: BLE001 - treated as unavailable
        logger.debug("[long_horizon] leader shell unavailable", exc_info=True)
        return None


async def _run_with_shell(shell: Any, command: str, cwd: Path, timeout: float,
                          environment: dict[str, str] | None) -> tuple[int | None, str, str, bool]:
    result = await shell.execute_cmd(
        command, cwd=str(cwd), timeout=max(1, int(timeout)), environment=environment,
        shell_type="bash" if os.name != "nt" else "auto",
    )
    data = getattr(result, "data", None)
    code = getattr(result, "code", 0)
    if data is None:
        message = str(getattr(result, "message", "") or "")
        return None, "", message, "timeout" in message.lower()
    timed_out = bool(getattr(data, "timed_out", False))
    if code not in (0, None) and not timed_out and getattr(data, "exit_code", None) is None:
        return None, _tail(getattr(data, "stdout", "")), str(getattr(result, "message", "") or ""), False
    return (getattr(data, "exit_code", None), _tail(getattr(data, "stdout", "")),
            _tail(getattr(data, "stderr", "")), timed_out)


async def _run_local(command: str, cwd: Path, timeout: float,
                     environment: dict[str, str] | None) -> tuple[int | None, str, str, bool]:
    env = dict(os.environ)
    if environment:
        env.update(environment)
    if os.name == "nt":
        process = await asyncio.create_subprocess_shell(
            command, cwd=str(cwd), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    else:
        process = await asyncio.create_subprocess_exec(
            "bash", "-c", command, cwd=str(cwd), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None, "", "", True
    return (process.returncode, _tail(stdout.decode("utf-8", "replace")),
            _tail(stderr.decode("utf-8", "replace")), False)


async def run_command(command: str, cwd: Path, *, timeout: float, leader: Any = None,
                      environment: dict[str, str] | None = None) -> tuple[int | None, str, str, bool]:
    """Run one shell command on the host.

    Returns:
        ``(exit_code, stdout_tail, stderr_tail, timed_out)``; ``exit_code`` is
        ``None`` when the command could not run or timed out.
    """
    sys_operation = _leader_operation(leader) if leader is not None else None
    sandboxed = sys_operation is not None and _is_sandbox(sys_operation)
    shell = _shell_of(sys_operation) if sys_operation is not None else None
    if shell is not None and callable(getattr(shell, "execute_cmd", None)):
        try:
            return await _run_with_shell(shell, command, cwd, timeout, environment)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the command may or may not have run
            # Never re-run: the command's effects are unknown, and a sandboxed
            # check must never move onto the host.
            logger.warning("[long_horizon] leader shell failed for a check", exc_info=True)
            return None, "", f"check execution failed (outcome unknown): {exc}", False
    if sandboxed:
        return None, "", "sandbox shell operation is unavailable", False
    return await _run_local(command, cwd, timeout, environment)


async def run_checks(checks: list[CheckSpec], *, cwd: Path, candidate: str, candidate_tree: str,
                     deadline_unix: float | None, leader: Any = None,
                     candidate_commit: str = "",
                     environment: dict[str, str] | None = None,
                     timeout_seconds: float = DEFAULT_CHECK_TIMEOUT_SECONDS) -> Verification:
    """Run every active check in ``cwd`` and bind the results to the candidate.

    Checks run in order; a failed check does not stop later ones. The overall
    time is bounded by ``timeout_seconds`` and the run deadline; checks that
    cannot start before it are recorded as ``skipped`` and the verification as
    ``timeout``.
    """
    active = [check for check in checks if check.disposition != "suspended"]
    digest = checks_digest(checks)
    started = time.time()
    verification = Verification(candidate=candidate, candidate_tree=candidate_tree, checks_digest=digest,
                                status="unavailable", started_at=started, candidate_commit=candidate_commit)
    if not active:
        return verification
    end = started + float(timeout_seconds)
    if deadline_unix is not None:
        end = min(end, deadline_unix)
    any_failed = False
    any_timeout = False
    for check in active:
        remaining = end - time.time()
        if remaining < _MIN_CHECK_SECONDS:
            verification.results.append(CheckResult(check.name, check.command, check.fingerprint(), "skipped",
                                                    None, "", "check budget exhausted", 0.0))
            any_timeout = True
            continue
        begin = time.monotonic()
        exit_code, stdout, stderr, timed_out = await run_command(
            check.command, cwd, timeout=remaining, leader=leader, environment=environment,
        )
        if timed_out:
            status = "timeout"
            any_timeout = True
        elif exit_code is None:
            status = "error"
            any_failed = True
        elif exit_code == 0:
            status = "passed"
        else:
            status = "failed"
            any_failed = True
        verification.results.append(CheckResult(check.name, check.command, check.fingerprint(), status, exit_code,
                                                stdout, stderr, round(time.monotonic() - begin, 3)))
    verification.status = "timeout" if any_timeout else ("failed" if any_failed else "passed")
    verification.duration_seconds = round(time.time() - started, 3)
    return verification


__all__ = [
    "CheckResult",
    "CheckSpec",
    "DEFAULT_CHECK_TIMEOUT_SECONDS",
    "Verification",
    "checks_digest",
    "run_checks",
    "run_command",
    "verification_key",
]
