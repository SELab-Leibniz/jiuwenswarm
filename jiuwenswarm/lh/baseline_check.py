# Copyright (c) 2026 Chrys. All rights reserved.

"""Run the registered checks once on the frozen baseline, the way Core ran them.

The baseline run is not a copy of a directory with a guessed commit.  It is the
sealed initialization checkpoint of this Work, checked out by Core's own
``CheckpointStore.verification_worktree`` in the original workspace repository
and executed by ``pact_core.verification.run_verification``: the same entry, the
same disposable detached checkout, the same controlled ``PACT_*`` variables and
the same shared runner entry (``check_prerequisites``) that observed the
candidate.

What makes the two runs comparable is read from each side's own receipts, never
assumed:

* the registered check definitions are the candidate manifest's own ``checks``
  array, byte for byte and in its order, so every upstream supplied check and
  every other registered method stays ahead of the compared one on both sides;
* the command line is the candidate's own observed ``command``, with only the
  private manifest path and its digest replaced, so the interpreter, the
  wrapper, the runner and the captured dependency argument are the same words;
* the start directory and the delivered environment are the receipt the shared
  runner entry wrote while it launched each check (``launch``): a witness that
  the cwd was that run's sealed checkout of its own manifest commit, and a
  digest of the variable *names* delivered to the check.  No value of the
  controller's environment is read, recorded or hashed, and nothing in this
  module changes the host environment of any other worker.

Every failure to establish the baseline is recorded with a reason.  A row is
never guessed, and an unestablished baseline is never a pass.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from .verification_diagnosis import redact

SCHEMA = "long-horizon/baseline-check/v3"
# The receipt the shared runner entry writes on a derived check row.
LAUNCH_SCHEMA = "long-horizon/check-launch/v1"
CHECK_RUN_SCHEMA = "pact-runtime/check-run/v1"
CHECK_RESULTS_SCHEMA = "pact-runtime/check-results/v1"
VERIFICATION_RECEIPT_SCHEMA = "pact-core/verification/v1"
_CHECK_ROUTINE = re.compile(r"round-(\d+)-verification\.json\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_BASELINE_TIMEOUT_SECONDS = 600.0


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode()
    ).hexdigest()


def _digest_files(paths: tuple[Path, ...]) -> str:
    value = hashlib.sha256()
    for path in paths:
        try:
            value.update(path.read_bytes())
        except OSError:
            value.update(b"unavailable")
        value.update(b"\0")
    return value.hexdigest()


def runner_identity(argv: list[str]) -> str:
    """The program bytes one observed command line actually executes.

    Only the files the command names are read: the runner, and the wrapper when
    the command runs through it.  A command naming neither is not Core's runner.
    """
    programs = tuple(
        Path(word)
        for word in argv[1:]
        if word.endswith(".py") and Path(word).is_file() and not Path(word).is_symlink()
    )
    return _digest_files(programs) if programs else ""


def command_identity(argv: list[str], slot: int) -> str:
    """The words of one observed command line, with each side's private manifest masked.

    Everything else is compared as it was launched: the interpreter and its
    flags, the wrapper, the runner and the captured dependency argument.
    """
    words = list(argv)
    words[slot], words[slot + 1] = "<manifest>", "<manifest-digest>"
    return _digest(words)


def dependency_identity(dependency_input: Any) -> dict[str, Any] | None:
    """The captured dependency binding, bound to the digest its capture recorded.

    ``dependency_input`` is the controller's ``DependencyBinding``: the input
    directory and the manifest digest from the capture record. The digest is
    that recorded value, never one recomputed from disk; the manifest is read
    only to name its identity and roots, and only when its bytes still match the
    recorded digest. Without a recorded digest (or when the manifest no longer
    matches it) the binding is ``unavailable``, which is never comparable.
    """
    if dependency_input is None:
        return None
    digest = getattr(dependency_input, "manifest_sha256", None)
    directory = getattr(dependency_input, "input_dir", None)
    if directory is None or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        return {"status": "unavailable"}
    manifest = Path(directory) / "manifest.json"
    try:
        info = manifest.lstat()
        if not manifest.is_file() or manifest.is_symlink() or info.st_size > _MAX_MANIFEST_BYTES:
            return {"status": "unavailable"}
        raw = manifest.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            return {"status": "unavailable"}
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return {"status": "unavailable"}
        identity = payload.get("identity")
        roots = payload.get("roots")
        return {
            "status": "bound",
            "manifest_sha256": digest,
            "identity_sha256": _digest(identity if isinstance(identity, dict) else {}),
            "roots": sorted(str(root) for root in roots) if isinstance(roots, list) else [],
        }
    except (OSError, ValueError):
        return {"status": "unavailable"}


def execution_key(dependency_input: Any = None) -> str:
    """A stable key for re-entry: the captured dependencies and the runner bytes.

    This is never a hash of the controller's process environment.  It names what
    the stage itself supplies to a check run, so a re-entry made with another
    capture or another runner is not mistaken for the same evidence.
    """
    from jiuwenswarm.pact_core.runtime import check_runner

    programs = (Path(check_runner.__file__), Path(__file__).with_name("check_prerequisites.py"))
    return _digest({"runner": _digest_files(programs), "dependency": dependency_identity(dependency_input)})


def launch_of(row: object) -> dict[str, Any] | None:
    """The launch receipt of one check's own run, or ``None`` when it has none.

    A check whose program never started carries no receipt, and no other
    check's receipt stands in for it: where that check would have run, and
    under what configuration, is then not established.
    """
    launch = row.get("launch") if isinstance(row, dict) else None
    if isinstance(launch, dict) and launch.get("schema") == LAUNCH_SCHEMA:
        return launch
    return None


def started_in(row: object) -> str:
    """The start directory one check reported, from its own receipt.

    Core removes its disposable checkout when ``verify_candidate`` returns, so
    the directory is gone by the time this is read; the path is still the text
    that run's output names, which is what a comparison has to mask.
    """
    launch = launch_of(row)
    return str(launch.get("cwd") or "") if launch is not None else ""


def _handoff_of(row: object) -> str | None:
    """What the captured dependencies did for this check: its own hand-over state.

    The detailed ``state`` is read when the wrapper recorded one; an older row
    carries only the two-valued ``status``.
    """
    handoff = row.get("dependency_handoff") if isinstance(row, dict) else None
    if isinstance(handoff, dict) and isinstance(handoff.get("state"), str) and handoff["state"]:
        return str(handoff["state"])
    if isinstance(handoff, dict) and isinstance(handoff.get("status"), str):
        return str(handoff["status"])
    return None


def _row_facts(rows: dict[str, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Each check's own launch receipt and its own dependency hand-over status."""
    return (
        {name: launch_of(row) for name, row in rows.items()},
        {name: _handoff_of(row) for name, row in rows.items()},
    )


_SHARED_FACTS = (
    "side",
    "checkpoint",
    "tree",
    "definitions_sha256",
    "checks_fingerprint",
    "command_sha256",
    "runner_sha256",
    "dependency",
    "verification_status",
)


def check_identity(side: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    """One side's identity for one check: the run's shared facts and that check's own receipts.

    The launch receipt and the hand-over status are the ones recorded for this
    check, never another check's and never the other side's.
    """
    if not isinstance(side, dict):
        return None
    return {
        "check": name,
        **{key: side.get(key) for key in _SHARED_FACTS},
        "launch": (side.get("launches") or {}).get(name),
        "handoff": (side.get("handoffs") or {}).get(name),
    }


def _definitions_digest(checks: list[dict[str, Any]]) -> str:
    """The registered definitions of one manifest, with no output text in the digest."""
    return _digest(
        [
            {
                "name": row.get("name"),
                "source": row.get("source"),
                "command": redact(row.get("command") if isinstance(row.get("command"), str) else ""),
                "fingerprint": row.get("fingerprint"),
                "files": row.get("files") or {},
            }
            for row in checks
        ]
    )


def _read_manifest(path: Path, digest: str) -> dict[str, Any] | None:
    try:
        info = path.lstat()
        if not path.is_file() or path.is_symlink() or info.st_size > _MAX_MANIFEST_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(raw).hexdigest() != digest:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != CHECK_RUN_SCHEMA
        or not isinstance(payload.get("checks"), list)
        or not isinstance(payload.get("candidate"), str)
    ):
        return None
    return payload


def observed_command(command: object) -> tuple[list[str], int, dict[str, Any]] | None:
    """One observed verification command, its sealed manifest slot and that manifest.

    The manifest is identified by the command itself: the word that names a
    readable check-run manifest whose digest is the next word.  Nothing about
    the position of the interpreter, the wrapper or the runner is assumed.
    """
    if not isinstance(command, str) or not command.strip():
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if shlex.join(argv) != command:
        return None
    for index in range(1, len(argv) - 1):
        manifest = _read_manifest(Path(argv[index]), argv[index + 1])
        if manifest is not None:
            return argv, index, manifest
    return None


def candidate_observation(
    verification: Any, definitions: list[dict[str, Any]], dependency_input: Any = None,
) -> dict[str, Any]:
    """What Core actually ran for the candidate, read from Core's own receipts.

    Raises ``ValueError`` with a reason when the verification receipt, its
    command, the sealed manifest, the check results, the registered definitions
    or the original output logs are missing, changed or unbound.
    """
    artifact = Path(str(getattr(verification, "artifact", "")))
    try:
        payload = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("candidate_verification_unavailable") from exc
    if not isinstance(payload, dict) or payload.get("schema") != VERIFICATION_RECEIPT_SCHEMA:
        raise ValueError("candidate_verification_unbound")
    observed = observed_command(payload.get("command"))
    if observed is None:
        raise ValueError("candidate_command_not_core")
    argv, slot, manifest = observed
    results_path = artifact.parent / "check-results.json"
    try:
        data = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("candidate_check_results_unavailable") from exc
    candidate = getattr(verification, "candidate", None)
    checkpoint = str(getattr(candidate, "checkpoint", "")) or None
    if (
        not isinstance(data, dict)
        or data.get("schema") != CHECK_RESULTS_SCHEMA
        or not isinstance(data.get("results"), list)
        or data.get("checks_fingerprint") != manifest.get("checks_fingerprint")
        or manifest["candidate"] != (checkpoint or manifest["candidate"])
        or data.get("candidate") != manifest["candidate"]
    ):
        raise ValueError("candidate_check_results_unbound")
    try:
        rows, logs = _selected(data["results"], manifest["checks"], definitions, artifact.parent)
    except ValueError as exc:
        raise ValueError(f"candidate_{exc}") from exc
    launches, handoffs = _row_facts(rows)
    return {
        "schema": SCHEMA,
        "side": "candidate",
        "argv": argv,
        "manifest_slot": slot,
        "checks": manifest["checks"],
        "checks_fingerprint": manifest.get("checks_fingerprint"),
        "definitions_sha256": _definitions_digest(manifest["checks"]),
        "command_sha256": command_identity(argv, slot),
        "checkpoint": manifest["candidate"],
        "tree": str(getattr(candidate, "tree", "")) or None,
        "verification_status": str(payload.get("status")) if payload.get("status") is not None else None,
        "runner_sha256": runner_identity(argv),
        # Each compared check's own launch receipt and its own hand-over state.
        "launches": launches,
        "handoffs": handoffs,
        "dependency": dependency_identity(dependency_input),
        "rows": rows,
        "logs": logs,
        "result": str(results_path),
        "verification": str(artifact),
    }


def _selected(
    results: list[Any],
    checks: list[dict[str, Any]],
    definitions: list[dict[str, Any]],
    logs_root: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Rows and original logs of the wanted definitions, bound to the manifest order.

    A result row belongs to the manifest slot it was written for; a definition
    is matched only when that slot's name, source, command and fingerprint are
    the ones registered for it.
    """
    wanted = {str(row.get("name")): row for row in definitions}
    rows: dict[str, dict[str, Any]] = {}
    logs: dict[str, Any] = {}
    identity = ("name", "source", "command", "fingerprint")
    for index, registered in enumerate(checks, 1):
        name = str(registered.get("name"))
        definition = wanted.get(name)
        if definition is None or index > len(results):
            continue
        row = results[index - 1]
        if not isinstance(row, dict) or any(row.get(key) != registered.get(key) for key in identity):
            raise ValueError("check_result_not_bound")
        if any(registered.get(key) != definition.get(key) for key in identity if key in definition):
            raise ValueError("check_definition_not_registered")
        rows[name] = row
        entry: dict[str, Any] = {}
        for stream in ("stdout", "stderr"):
            path = logs_root / f"check-{index:03d}-{stream}.log"
            if path.is_symlink() or not path.is_file():
                raise ValueError("check_log_not_bound")
            entry[stream] = {"path": str(path), "bytes": path.stat().st_size}
        logs[name] = entry
    if sorted(set(wanted) - set(rows)):
        raise ValueError("check_result_missing")
    return rows, logs


def _git(arguments: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Git on the original workspace repository, configured as Core configures it."""
    environment = os.environ.copy()
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(
        ["git", *arguments],
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        timeout=60,
    )


def _baseline_argv(candidate: dict[str, Any], manifest_path: Path, digest: str) -> list[str]:
    argv = list(candidate["argv"])
    slot = int(candidate["manifest_slot"])
    argv[slot], argv[slot + 1] = str(manifest_path), digest
    return argv


def run(
    *,
    workspace: Path,
    worktree_root: Path | None,
    baseline_commit: str,
    expected_tree: str,
    candidate: dict[str, Any],
    dependency_input: Any,
    destination: Path,
    deadline: float | None,
) -> dict[str, Any]:
    """Run the candidate's own registered checks on the frozen baseline checkpoint.

    ``baseline_commit`` is the sealed initialization checkpoint of this Work and
    ``expected_tree`` the tree the stage record froze for it: the commit is used
    only after Git itself says the two belong together.
    """
    record: dict[str, Any] = {
        "schema": SCHEMA,
        "side": "baseline",
        "destination": str(destination),
        "checkpoint": baseline_commit,
        "tree": expected_tree,
        "status": "unavailable",
        "reason": None,
        "rows": {},
        "logs": {},
        "launch": None,
        "identity": None,
        "verification": None,
        "result": None,
        "duration_seconds": None,
    }
    if deadline is not None and time.time() >= deadline:
        record.update(status="timeout", reason="baseline_deadline_reached")
        return record
    if not _COMMIT.fullmatch(str(baseline_commit)) or not isinstance(expected_tree, str) or not expected_tree:
        record["reason"] = "baseline_checkpoint_not_bound"
        return record
    try:
        readable = _git(["rev-parse", "--verify", "--quiet", f"{baseline_commit}^{{commit}}"], workspace)
        tree = _git(["rev-parse", "--verify", "--quiet", f"{baseline_commit}^{{tree}}"], workspace)
    except (OSError, subprocess.SubprocessError) as exc:
        record["reason"] = f"baseline_repository_unavailable: {type(exc).__name__}"
        return record
    if readable.returncode != 0 or readable.stdout.strip() != baseline_commit:
        record["reason"] = "baseline_checkpoint_unreadable"
        return record
    if tree.returncode != 0 or tree.stdout.strip() != expected_tree:
        # The frozen record and the repository disagree about what S0 is.
        record["reason"] = "baseline_tree_not_bound"
        return record
    started = time.monotonic()
    loop = destination / "loop"
    try:
        loop.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        record["reason"] = f"baseline_workspace_unavailable: {type(exc).__name__}"
        return record
    manifest_path = destination / "checks.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema": CHECK_RUN_SCHEMA,
                # The candidate manifest's own checks, byte for byte and in order.
                "candidate": baseline_commit,
                "checks": candidate["checks"],
                "checks_fingerprint": candidate["checks_fingerprint"],
                "deadline": deadline,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    patch = destination / "baseline.patch"
    patch.write_bytes(b"")
    argv = _baseline_argv(candidate, manifest_path, digest)
    record["command_sha256"] = command_identity(argv, int(candidate["manifest_slot"]))
    try:
        from jiuwenswarm.pact_core.checkpoint import CheckpointStore
        from jiuwenswarm.pact_core.schemas import VERIFICATION_SCHEMA
        from jiuwenswarm.pact_core.verification import run_verification

        store = CheckpointStore(
            Path(workspace), "baseline-" + uuid4().hex[:16], worktree_root=Path(worktree_root) if worktree_root else None
        )
        record["workspace_root"] = str(store.loop_root)
        with store.verification_worktree(round_number=1, checkpoint=baseline_commit) as workdir:
            record["workspace"] = str(workdir)
            result = run_verification(
                workspace=Path(workspace),
                workdir=workdir,
                checkpoint_commit=baseline_commit,
                baseline_commit=baseline_commit,
                namespace_violations=[],
                required_artifacts=[],
                command=shlex.join(argv),
                timeout_seconds=_BASELINE_TIMEOUT_SECONDS,
                loop_dir=loop,
                round_number=1,
                patch_path=patch,
                deadline=deadline,
            )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        record.update(status="unavailable", reason=f"baseline_run_failed: {type(exc).__name__}")
        return record
    finally:
        shutil.rmtree(record.get("workspace_root") or "", ignore_errors=True)
    record["duration_seconds"] = round(time.monotonic() - started, 3)
    verification_path = loop / "verification.json"
    try:
        verification_path.write_text(
            json.dumps({"schema": VERIFICATION_SCHEMA, "round": 1, **asdict(result)}, ensure_ascii=False),
            encoding="utf-8",
        )
        record["verification"] = str(verification_path)
    except OSError:
        record["verification"] = None
    record["verification_status"] = str(result.status)
    record["stderr_tail"] = redact((result.stderr_tail or "")[-2000:])
    if result.status == "timeout":
        record.update(status="timeout", reason="baseline_deadline_reached")
        return record
    if result.status not in ("passed", "failed"):
        record.update(status="unavailable", reason=f"baseline_verification_{result.status}")
        return record
    results_path = loop / "check-results.json"
    record["result"] = str(results_path)
    try:
        data = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record.update(status="unavailable", reason="baseline_runner_left_no_result")
        return record
    if (
        not isinstance(data, dict)
        or data.get("schema") != CHECK_RESULTS_SCHEMA
        or data.get("candidate") != baseline_commit
        or data.get("checks_fingerprint") != candidate["checks_fingerprint"]
        or not isinstance(data.get("results"), list)
    ):
        record.update(status="unavailable", reason="baseline_runner_result_not_bound")
        return record
    definitions = [{"name": name} for name in candidate["rows"]]
    try:
        rows, logs = _selected(data["results"], candidate["checks"], definitions, loop)
    except ValueError as exc:
        record.update(status="incomplete", reason=f"baseline_{exc}")
        return record
    record["rows"] = {name: dict(row) for name, row in rows.items()}
    record["logs"] = logs
    # This run's own launch receipts and its own hand-over states; nothing of
    # the candidate's is carried over as if it had been observed here.
    launches, handoffs = _row_facts(rows)
    record["launches"] = launches
    record["handoffs"] = handoffs
    record["identity"] = {
        "schema": SCHEMA,
        "side": "baseline",
        "checkpoint": baseline_commit,
        "tree": expected_tree,
        "checks_fingerprint": candidate["checks_fingerprint"],
        "definitions_sha256": _definitions_digest(candidate["checks"]),
        "command_sha256": record["command_sha256"],
        "runner_sha256": runner_identity(argv),
        "launches": launches,
        "handoffs": handoffs,
        "dependency": dependency_identity(dependency_input),
        "verification_status": str(result.status),
    }
    record["status"] = "completed"
    return record


__all__ = [
    "CHECK_RESULTS_SCHEMA",
    "CHECK_RUN_SCHEMA",
    "LAUNCH_SCHEMA",
    "SCHEMA",
    "candidate_observation",
    "check_identity",
    "command_identity",
    "dependency_identity",
    "execution_key",
    "launch_of",
    "observed_command",
    "run",
    "runner_identity",
    "started_in",
]
