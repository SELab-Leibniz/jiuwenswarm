"""Optional, per-invocation research evidence for the hosted LH entry.

The controller is the only producer. Never crawl an arena, follow paths in
model JSON, publish chat logs or derive a grade from a public check.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import re
import stat
import threading
import time
import traceback
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4

from .verification_diagnosis import secret_values

_MIB = 1024 * 1024
MAX_BYTES = 50 * _MIB
_OUTPUT_LIMIT = 8 * _MIB
_STREAM_LIMIT = 64 * 1024
_PATCH_LIMIT = 8 * _MIB
_NOT_RUN = {"status": "not_run"}
_CURRENT: ContextVar[ResearchLog | None] = ContextVar("lh_research", default=None)
_PRIVATE = re.compile(
    r"(?i)(?:^|[_-])(?:session(?:s|_id|_dir)?|messages?|transcript|conversation|prompt|"
    r"env(?:ironment)?|environ|headers?|cookie|authorization|password|passwd|secret|"
    r"private_key|api[_-]?key|access_token|refresh_token|credential[s]?|snapshot|file_contents?)$"
)
_SECRET = re.compile(
    r"(?i)-----BEGIN [^\r\n]*PRIVATE KEY-----|(?:(?:sk|pk|ghp|glpat|xox[baprs])[-_][a-z0-9_-]{12,}"
    r"|gh[pousr]_[a-z0-9_]{16,}"
    r"|github_pat_[a-z0-9_]+|AKIA[A-Z0-9]{16})|(?:https?|ssh)://[^/\s]+@|"
    r"\b(?:bearer|basic)\s+[a-z0-9+/_=-]{8,}|"
    r"(?:authorization|cookie|password|passwd|credential|secret|token|api[-_]?key)"
    r"""['"]?\s*[:=]\s*['"]?[^\s"'$]{3,}"""
)
_PRIVATE_PATCH = re.compile(
    rb"(?im)^(?:diff --git |--- |\+\+\+ ).*(?:/\.env(?:[.\s]|$)|/\.netrc|/\.ssh/|/id_rsa|"
    rb"/\.npmrc|/\.pypirc|/\.codex/sessions/|/\.claude/projects/|/credentials(?:[.\s]|$)|\.(?:pem|p12|key)(?:\s|$))|^GIT binary patch"
)
# A typed parameter or the result of a string operation is not a token
# literal. Mask only the syntactic separator for this one heuristic. Keep
# scanning the original values, including the rest of the same line.
_TOKEN_PARAMETER = re.compile(r"([,(][ \t]*token[ \t]*):(?=[ \t]*string[ \t]*[,)])")
_TOKEN_DECLARATION = re.compile(
    r"^([+ -][ \t]*(?:export[ \t]+)?(?:const|let|var)[ \t]+(?:[\w$]+)?[Tt]oken[ \t]*)="
    r"(?=[ \t]*(?:[\w$]+\.(?:trim|slice|substring|split|toLowerCase|toUpperCase)\("
    # Optional chaining and indexed captures with an empty fallback are
    # parser expressions. Never exempt a quoted value or an arbitrary RHS.
    r"|(?:[\w$]+\?|[\w$]+\[\d+\]!?|\([\w$]+\[\d+\][ \t]*\?\?[ \t]*(?:''|\"\")\))\.trim\(\)"
    r"|\([ \t]*[\w$]+[ \t]*:[ \t]*string[ \t]*[,)]))"
)


def _patch_has_secret(text: str) -> bool:
    if not _SECRET.search(text):
        return False
    typescript = False
    lines = []
    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            typescript = line.rstrip().endswith((".ts", ".tsx"))
        elif typescript and "token" in line.lower():
            line = _TOKEN_DECLARATION.sub(r"\1 ", line)
            line = _TOKEN_PARAMETER.sub(r"\1 ", line)
        lines.append(line)
    return bool(_SECRET.search("".join(lines)))


def _pick(data: dict, *keys: str) -> dict:
    return {key: data[key] for key in keys if key in data}


def _usage_counts(usage: Any) -> dict[str, int] | None:
    if not isinstance(usage, dict):
        return None
    names = ("input_tokens", "output_tokens", "cache_tokens", "total_tokens", "model_calls")
    return {k: usage[k] for k in names if type(usage.get(k)) is int and usage[k] >= 0} or None


def _bytes(value: Any) -> bytes:
    return (json.dumps(value, separators=(",", ":"), allow_nan=False, ensure_ascii=True) + "\n").encode()


def _read(path: Path, limit: int) -> bytes | None:
    """Read a bounded regular file only. Never block on a substituted pipe."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if stat.S_ISREG(info.st_mode) and info.st_size <= limit:
            data = stream.read(limit + 1)
            if len(data) == info.st_size:
                return data
    return None


class ResearchLog:
    """Keep only the latest atomic view of each file, with a manifest written last."""

    def __init__(self, directory: Path, target: Path) -> None:
        directory = directory.expanduser().absolute()
        if directory.is_symlink() or directory.resolve().is_relative_to(target.resolve()):
            raise ValueError("unsafe diagnostics root")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = directory / "lh-research"
        self.root.mkdir(mode=0o700)  # Exclusive. Never mix two trials or reuse an untrusted tree.
        self.fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        self.lock = threading.RLock()
        self.files: dict[str, dict] = {}
        self.omitted: set[str] = set()
        self.errors = self.redactions = self.repairs = self.seq = self.run_id = 0
        self.started = time.monotonic()
        self.stage = "start"
        self.status = "running"
        self.candidates: list[dict] = []
        self.paths: dict[str, str] = {}
        self.results: dict[str, list] = {}
        self.result_bytes = 0
        self.planned: dict[str, dict] = {}
        self.previous: dict[str, str] = {}
        self.final_size = 0
        # Cover the check runner's credential names and compact names such as APIKEY.
        self.secrets = tuple(set(secret_values()).union(
            val for key, val in os.environ.items()
            if len(val) >= 4 and re.search(r"(?i)secret|password|passwd|token|key|credential|cookie", key)
        ))

    def _sensitive(self, text: str) -> bool:
        return bool(_SECRET.search(text)) or any(value in text for value in self.secrets)

    def _sensitive_patch(self, data: bytes) -> bool:
        if _PRIVATE_PATCH.search(data):
            return True
        text = data.decode("utf-8", "replace")
        return any(value in text for value in self.secrets) or _patch_has_secret(text)

    def _clean(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                self._clean(str(key)): self._clean(item) for key, item in value.items()
                if not _PRIVATE.search(str(key)) or (key == "environment" and type(item) is int)
            }
        if isinstance(value, (list, tuple)):
            return [self._clean(item) for item in value]
        if isinstance(value, str):
            if self._sensitive(value):
                self.redactions += 1
                return "[redacted]"
            if len(value) > _STREAM_LIMIT:
                self.omitted.add("long_field")
                return value[:_STREAM_LIMIT] + "[truncated]"
            return value
        return value if isinstance(value, (int, float, bool)) or value is None else None

    def _write(self, name: str, data: bytes, *, append: bool = False) -> bool:
        """All names are internal. Pin the directory and replace even an existing file atomically."""
        manifest = name == "manifest.json"
        old = self.files.get(name, {}).get("bytes", 0)
        size = len(data) + (old if append else 0)
        used = sum(item["bytes"] for item in self.files.values())
        limit = _OUTPUT_LIMIT if name.endswith(".gz") else _PATCH_LIMIT
        # Reserve room for the last index, error receipts and the manifest.
        reserve = 0 if manifest else 256 * 1024 if name in {
            "candidates/index.json", "selection.json", "errors/publication.json", "errors/exceptions.jsonl"
        } else 2 * _MIB
        if size > limit or used + size - old > MAX_BYTES - reserve:
            self.omitted.add(name)
            return False
        parts = name.split("/")
        if len(parts) > 2 or any(not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", part) for part in parts):
            raise ValueError("invalid research file name")
        parent = self.fd
        if len(parts) == 2:
            with contextlib.suppress(FileExistsError):
                os.mkdir(parts[0], 0o700, dir_fd=self.fd)
            parent = os.open(parts[0], os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self.fd)
        dest = parts[-1]
        tmp = "." + uuid4().hex
        digest = hashlib.sha256()
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(tmp, flags, 0o600, dir_fd=parent), "wb") as stream:
                if append and old:
                    fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    with os.fdopen(fd, "rb") as source:
                        info = os.fstat(fd)
                        if not stat.S_ISREG(info.st_mode) or info.st_size != old:
                            raise ValueError("modified research file")
                        remaining = old
                        while remaining:
                            chunk = source.read(min(remaining, 65536))
                            if not chunk:
                                raise ValueError("short research file")
                            stream.write(chunk)
                            digest.update(chunk)
                            remaining -= len(chunk)
                        if digest.hexdigest() != self.files[name]["sha256"]:
                            raise ValueError("modified research file")
                digest.update(data)
                stream.write(data)
            os.replace(tmp, dest, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=parent)
            if parent != self.fd:
                os.close(parent)
        if manifest:
            self.final_size = used + size
        else:
            self.files[name] = {"bytes": size, "sha256": digest.hexdigest()}
        return True

    def _json(self, name: str, value: Any) -> None:
        data = _bytes(self._clean(value))
        if self.files.get(name, {}).get("sha256") != hashlib.sha256(data).hexdigest():
            self._write(name, data)

    def _line(self, name: str, value: dict) -> None:
        data = _bytes(self._clean(value))
        if name.endswith(".gz"):
            data = gzip.compress(data, compresslevel=3, mtime=0)
        self._write(name, data, append=True)

    def _manifest(self) -> None:
        self._write("manifest.json", _bytes({
            "schema": "jiuwenswarm/lh-research/v1", "status": self.status, "phase": self.stage,
            "files": self.files, "limit_bytes": MAX_BYTES, "redactions": self.redactions,
            "truncated": sorted(self.omitted), "write_errors": self.errors,
            "external_verifier": "not_run",
        }))

    def _timeline(self, event: str, **fields: Any) -> None:
        self.seq += 1
        self._line("timeline.jsonl", {
            "seq": self.seq, "event": event, "phase": self.stage, "unix": time.time(),
            "elapsed_seconds": round(time.monotonic() - self.started, 4), **fields,
        })

    def start(self) -> None:
        self._timeline("start")
        for side in ("baseline", "p0", "p1"):
            self._json(f"verification/{side}-results.json", _NOT_RUN)
        self._json("candidates/index.json", [])


    def _candidate(self, stage: str, ref: Any, path: Path, expected: str | None = None) -> None:
        if len(self.candidates) >= 128 and stage != "final":
            self.omitted.add("candidate_count")
            return
        row = {"stage": stage, "tree": ref.tree, "checkpoint": ref.checkpoint, "patch": None}
        self.candidates.append(row)
        data = _read(path, _PATCH_LIMIT)
        name = f"candidates/{stage}.patch"
        if data is None:
            row["reason"] = "oversized_or_unavailable"
        else:
            digest = hashlib.sha256(data).hexdigest()
            row.update(sha256=digest, bytes=len(data))
            if expected and digest != expected:
                row["reason"] = "digest_mismatch"
            elif digest in self.paths:
                row.update(patch=self.paths[digest], reused=True)
            elif self._sensitive_patch(data):
                self.redactions += 1
                row["reason"] = "sensitive_or_binary"
            elif self._write(name, data):
                self.paths[digest] = name
                row["patch"] = name
            else:
                row["reason"] = "quota"
        if not row["patch"]:
            self.omitted.add(name)
        self._json("candidates/index.json", self.candidates)
        self._timeline("candidate", **row)

    def candidate(self, ref: Any, patch: Path) -> None:
        label = {"p0_started": "p0", "p1_started": "p1"}.get(self.stage)
        if not label or any(item["stage"] == label for item in self.candidates):
            self.repairs += 1
            label = f"repair-{self.repairs:03d}"
        self._candidate(label, ref, patch)

    def planning(self, stage: str, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        value = payload.get("value", payload)
        if not isinstance(value, dict):
            return
        if value.get("schema") == "pact-runtime/goal-contract/v1":
            self._json("goal-contract.json", value)
        elif value.get("schema") == "pact-runtime/initial-plan/v1":
            self._json("initial-plan.json", value)
        elif isinstance(value.get("checks"), list):
            self.planned[stage] = _pick(value, "status", "reason", "checks", "criterion_id")
            self._json("verification/public-checks.json", list(self.planned.values()))
        elif payload.get("schema") == "long-horizon/public-criterion-unavailable/v1":
            self._line("review/reviewer-decisions.jsonl", _pick(payload, "schema", "reason", "criterion_index"))
        else:
            return
        self._timeline("planning", step=stage)

    def phase(self, phase: str, state: Any, updates: dict) -> None:
        self.stage = phase
        self._timeline("transition", revision=state.revision, tree=state.candidate.tree)
        suite = state.advisory.get("long_horizon_suite", {})
        if suite and "initial-plan.json" not in self.files:
            self.planning("contract", suite.get("goal_contract"))
            self.planning("plan", suite.get("initial_plan"))
        if suite.get("public_verification") and phase in {"p0_review_ready", "p1_started", "p1_saved"}:
            self._json("verification/public-checks.json", suite["public_verification"])
        marker = updates.get("partial_review_feedback")
        if isinstance(marker, dict):
            self._json("feedback/partial-review-feedback.json", marker)
            for key, name in (("routing", "failure-routing"), ("coverage", "coverage-counterexamples"),
                              ("self_check", "self-check")):
                if key in marker:
                    self._json(f"feedback/{name}.json", marker[key])
            for index, row in enumerate(marker.get("rounds", [])):
                if row.get("reason"):
                    self._once("review/candidate-comparisons.jsonl", str(index), {
                        "round": index + 1, **_pick(row, "status", "decision", "reason", "selected",
                                                  "from_tree", "from_checkpoint", "candidate_tree",
                                                  "candidate_checkpoint", "fixed", "lost", "progress"),
                    })

    def comparison(self, point: str, decision: dict) -> None:
        self._line("review/candidate-comparisons.jsonl", {"action": point, **decision})

    def replan(self, ref: Any, status: str, plan: dict) -> None:
        self._line("review/planning.jsonl", {
            "tree": ref.tree, "checkpoint": ref.checkpoint, "status": status, "plan": plan,
        })
        self._timeline("replan", status=status, tree=ref.tree)

    def _once(self, file: str, key: str, item: dict) -> None:
        digest = hashlib.sha256(_bytes(item)).hexdigest()
        if self.previous.get(file + key) != digest:
            self._line(file, item)
            self.previous[file + key] = digest

    def _stream(self, path: Path | None, tail: str) -> dict:
        raw = None
        if path is not None:
            with contextlib.suppress(OSError):
                raw = _read(path, _STREAM_LIMIT)
        if raw is not None:
            text = raw.decode("utf-8", "replace")
            if (tail and text.endswith(tail)) or (not tail and not text):
                return {"text": text, "truncated": False}
        self.omitted.add("check_output_tail_only")
        return {"text": tail[-_STREAM_LIMIT:], "truncated": True}

    def _checks(self, stage: str, identity: dict, rows: list, logs: dict) -> None:
        self.run_id += 1
        results = []
        for index, row in enumerate(rows, 1):
            result = _pick(row, "name", "source", "command", "fingerprint", "status", "exit_code",
                           "duration_seconds", "stdout_tail", "stderr_tail")
            command = result.get("command")
            if isinstance(command, str) and command:
                from .failure_routing import command_digest

                # Route records use the exact executed command, before redaction
                # or display limits. A masked command must never look replayable.
                result["command_sha256"] = command_digest(command)
                result["command_redacted"] = self._sensitive(command)
                result["command_truncated"] = not result["command_redacted"] and len(command) > _STREAM_LIMIT
            results.append(self._clean(result))
            name = row.get("name")
            streams = {}
            for stream in ("stdout", "stderr"):
                path = logs.get(name, {}).get(stream, {}).get("path")
                streams[stream] = self._stream(Path(path) if path else None, row.get(stream + "_tail") or "")
                streams[stream]["redacted"] = self._sensitive(streams[stream]["text"])
            self._line("verification/check-outputs.jsonl.gz", {
                "run": self.run_id, "stage": stage, "index": index, "name": name, **streams,
            })
        run = {"run": self.run_id, **identity, "checks": results}
        self._timeline("checks", run=self.run_id, side=stage, **identity)
        bucket = self.results.setdefault(stage, [])
        size = len(_bytes(run))
        if len(bucket) < 128 and self.result_bytes + size <= 8 * _MIB:
            self.result_bytes += size
            bucket.append(run)
            self._json(f"verification/{stage}-results.json", {"status": "observed", "runs": bucket})
        else:
            self.omitted.add(f"verification/{stage}-results.json")

    def baseline(self, data: dict) -> None:
        identity = _pick(data.get("identity", {}), "checkpoint", "tree", "checks_fingerprint")
        identity.update(_pick(data, "status", "reason"))
        self._checks("baseline", identity, list(data.get("rows", {}).values()), data.get("logs", {}))

    def evaluate(self, action: str, state: Any, reused: bool) -> None:
        ref = state.candidate
        identity = {"tree": ref.tree, "checkpoint": ref.checkpoint, "revision": state.revision}
        if action != "verify":
            review = state.review
            decision = {"action": action, **identity, "accepted": state.acceptance is not None,
                        "reused_verification": reused}
            if review is not None:
                decision.update(complete=review.complete, reasons=review.reasons, feedback=review.feedback)
            self._line("review/reviewer-decisions.jsonl", decision)
            if action == "accept":
                self._json("review/acceptance.json", decision)
        evidence = state.verification
        if reused or not evidence or evidence.candidate != ref:
            return
        label = next((item["stage"] for item in reversed(self.candidates)
                      if item["checkpoint"] == ref.checkpoint and item["tree"] == ref.tree), "other")
        rows = list(evidence.check_results)
        logs = {}
        if rows:
            root = evidence.artifact.parent
            bound = _read(root / "check-results.json", 4 * _MIB)
            if bound and json.loads(bound).get("results") == rows:
                for i, row in enumerate(rows, 1):
                    logs[row["name"]] = {
                        s: {"path": root / f"check-{i:03d}-{s}.log"} for s in ("stdout", "stderr")
                    }
        elif evidence.command:
            rows.append({"name": "host", "command": evidence.command, "exit_code": evidence.exit_code,
                         "status": evidence.status, "stdout_tail": evidence.stdout_tail,
                         "stderr_tail": evidence.stderr_tail})
        self._checks(label, {**identity, "status": evidence.status, "action": action}, rows, logs)

    def native_usage(self, receipt: dict) -> None:
        # Overlapping calls are recorded in completion order, with their own
        # stage and timing. The controller ledger can lack native token counts.
        self._line("review/native-usage.jsonl", {
            "phase_at_finish": self.stage,
            **_pick(receipt, "stage", "status", "exit_code", "started_at", "finished_at",
                    "observed_duration_seconds", "terminal_received"),
            "usage": _usage_counts(receipt.get("usage")),
        })

    def error(self, exc: BaseException, stage: str) -> None:
        # Wrappers often replace a precise integrity error with a generic contract
        # error. Preserve the explicit chain without capturing locals or source.
        seen: set[int] = set()
        chain = []
        current: BaseException | None = exc
        while current is not None and id(current) not in seen and len(chain) < 8:
            seen.add(id(current))
            frames = [
                {"file": Path(f.f_code.co_filename).name, "function": f.f_code.co_name, "line": line}
                for f, line in traceback.walk_tb(current.__traceback__)
            ]
            chain.append({"type": type(current).__name__, "detail": str(current)[:4096], "frames": frames[-64:]})
            if current.__cause__ is not None or current.__suppress_context__:
                current = current.__cause__
            else:
                current = current.__context__
        self._line("errors/exceptions.jsonl", {
            "stage": stage, "phase": self.stage, **chain[0], "causes": chain[1:],
            "chain_truncated": current is not None,
        })
        self._timeline("exception", where=stage, type=type(exc).__name__)

    def selection(self, report: dict, receipt: Any) -> None:
        selection = _pick(report, "stop_reason", "status", "internal_accepted", "delivered",
                          "export_status", "export_error", "export_diagnostics", "internal_failure",
                          "baseline_commit", "source_head_commit", "original_task_sha256", "generation_status")
        for key in ("candidate", "core_candidate"):
            selection[key] = _pick(report.get(key) or {}, "tree", "checkpoint")
        public = report.get("public_verification") or {}
        # Only the selection's own receipt binds evidence to the chosen checkpoint.
        # A preceding run on an identical tree may belong to a different save.
        selection["selected_verification"] = None
        if public:
            selection["selected_verification"] = {
                **_pick(public.get("candidate") or {}, "tree", "checkpoint"),
                **_pick(public, "status", "exit_code"),
                "sha256": report.get("public_verification_sha256"),
            }
        selection["latest_check_error"] = report.get("latest_check_error")
        horizon = report.get("long_horizon") or {}
        selection.update(_pick(horizon, "phase", "workflow", "first_review", "resolution_round_count",
                               "p0_direct_review", "p0_check_summary"))
        selection["clarification_attempts"] = [
            _pick(item, "status", "admitted_calls", "reason", "started_at", "finished_at")
            for item in horizon.get("clarification_attempts", []) if isinstance(item, dict)
        ]
        budget = report.get("budget") or {}
        selection["budget"] = _pick(budget, "started_at", "deadline", "usage", "role_calls",
                                    "worker_calls", "reviewer_calls", "remaining_seconds")
        self._json("selection.json", selection)
        if receipt is not None:
            self._candidate("final", receipt.candidate, receipt.patch, receipt.artifact_hashes.get("candidate.patch"))
        self._line("review/candidate-comparisons.jsonl", {
            "action": "export", **_pick(selection, "candidate", "core_candidate", "export_status",
                                          "stop_reason", "export_diagnostics", "selected_verification"),
        })
        suite = horizon.get("suite") or {}
        self.planning("contract", suite.get("goal_contract"))
        self.planning("plan", suite.get("initial_plan"))
        if suite.get("public_verification"):
            self._json("verification/public-checks.json", suite["public_verification"])
        costs = [
            _pick(call, "role", "purpose", "status", "started_at", "finished_at", "timeout_seconds",
                  "observed_duration_seconds", "usage") for call in budget.get("calls", [])
        ]
        if costs:
            self._write("review/role-costs.jsonl", b"".join(_bytes(self._clean(call)) for call in costs))
        self._timeline("selection", **_pick(selection, "stop_reason", "export_status"))

    def finish(self, payload: dict, usage: Any) -> None:
        if payload.get("memory_pressure"):
            self._json("errors/memory-pressure.json", payload["memory_pressure"])
        self._json("errors/publication.json", _pick(
            payload, "apply_error", "verified_workspace_tree", "publication", "runtime_error_category",
        ))
        if payload.get("dependency_capture"):
            self._json("dependency.json", payload["dependency_capture"])
        self._timeline("finish", elapsed=payload["elapsed_seconds"], usage=_usage_counts(usage))
        self.status = "finished"


def native_usage_observer() -> Callable[[dict], None] | None:
    log = _CURRENT.get()
    if log is None:
        return None
    return lambda row: _emit(log, "native_usage", row)


def observer() -> Callable[..., None]:
    """Bind only the invocation's log, even for a save dispatched to a plain thread."""
    log = _CURRENT.get()

    def record(event: str, *args: Any) -> None:
        _emit(log, event, *args)

    return record


def emit(event: str, *args: Any) -> None:
    _emit(_CURRENT.get(), event, *args)


def _emit(log: ResearchLog | None, event: str, *args: Any) -> None:
    """A failing observer must never change a controller decision or suppress its exception."""
    if log is None:
        return
    with log.lock:
        if log.fd < 0:
            return
        try:
            getattr(log, event)(*args)
        except Exception:
            log.errors += 1
        try:
            log._manifest()
        except Exception:
            log.errors += 1


@contextlib.contextmanager
def recording(enabled: bool, directory: Path | None, target: Path) -> Iterator[ResearchLog | None]:
    log = None
    if enabled:
        with contextlib.suppress(Exception):
            log = ResearchLog(directory or Path("/logs/agent"), target)
    token = _CURRENT.set(log)
    try:
        emit("start")
        yield log
    except BaseException as exc:
        emit("error", exc, "run_json")
        raise
    finally:
        _CURRENT.reset(token)
        if log is not None:
            with log.lock, contextlib.suppress(Exception):
                if log.status != "finished":
                    log.status = "interrupted"
                    log._manifest()
                os.close(log.fd)
                log.fd = -1
                log.secrets = ()
                log.results.clear()
                log.planned.clear()
