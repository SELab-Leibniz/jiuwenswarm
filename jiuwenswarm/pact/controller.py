# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Persistent PACT state and the evidence-bound completion decision.

Ported from the Claude Code implementation (``pact_cc.controller`` at commit
``88867a8``). The state model, bindings, finish receipt, review cache, attempt
cap, no-progress rule and halt wording are preserved. What changed is where the
decision is applied: Claude Code returned it from a synchronous Stop hook, while
here the loop in :mod:`jiuwenswarm.pact.loop` asks for it after each worker turn
and starts the next turn itself. Worker claims never grant completion.

Tool evidence comes from the one-shot protocol's ``chat.tool_call`` /
``chat.tool_result`` events rather than Claude Code's PostToolUse hooks. Those
events carry an explicit ``status`` enum, so the Claude Code port's K1 repair
(parsing ``Exit code N`` out of an error string) does not apply here.
"""
from __future__ import annotations

import contextlib
import copy
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any, Literal
import uuid

from jiuwenswarm.pact.rlar import (
    LEGACY_REVIEWER_MODE,
    RLAR_UPSTREAM_MODE,
    is_rlar,
    resolve_inspection_evidence,
    validate_reviewer_mode,
    validate_rlar_verdict,
)
from jiuwenswarm.pact.review_budget import REVIEW_MAX_ATTEMPTS

REVIEW_TERMINAL_PHASES = {"cancelled", "timed_out", "review_error", "review_failed", "paused"}
ACTIVE_PHASES = {"working", "reviewing"}
NO_PROGRESS_TURNS = 3
REVIEW_CACHE_LIMIT = 128
LEGACY_FEEDBACK_LIMIT = 6000
DEFAULT_NEXT_ACTION = "Continue the next goal, then request an overall review."

DecisionKind = Literal["finish", "continue", "halt"]


@dataclass(frozen=True, slots=True)
class Decision:
    """What the loop must do after a worker turn."""

    kind: DecisionKind
    feedback: str = ""
    reason: str = ""

    @property
    def stop_message(self) -> str:
        """The halt wording used by the Claude Code port, preserved verbatim."""
        return "PACT " + self.reason + "; preserve final code and grade it independently."


def fingerprint_workspace(workspace: Path) -> str:
    from jiuwenswarm.pact.artifacts import fingerprint_workspace as fingerprint

    return fingerprint(workspace)


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_text(path: Path, value: str) -> None:
    """Persist reviewer text without trimming or re-encoding its content."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def tool_observations(events: list[dict]) -> list[dict]:
    """Completed tool results from the one-shot event stream.

    ``chat.tool_result`` carries ``tool`` with required ``call_id``, ``name``,
    ``arguments``, ``status`` and ``result``. Only a finished call counts, and a
    failed one counts too: a check that ran and failed is still executed evidence.
    """
    rows = []
    for event in events:
        if not isinstance(event, dict) or event.get("event_type") != "chat.tool_result":
            continue
        payload = event.get("payload")
        tool = payload.get("tool") if isinstance(payload, dict) else None
        if not isinstance(tool, dict):
            continue
        if tool.get("status") not in ("completed", "failed"):
            continue
        if not isinstance(tool.get("call_id"), str) or not isinstance(tool.get("name"), str):
            continue
        rows.append(tool)
    return rows


class Controller:
    """The only supported writer of authoritative state in one run."""

    def __init__(self, run_dir: Path, workspace: Path):
        self.run_dir = Path(run_dir).resolve()
        self.workspace = Path(workspace).resolve()
        if self.run_dir == self.workspace or self.run_dir.is_relative_to(self.workspace):
            raise ValueError("PACT run_dir must be outside the worker workspace")
        self.run_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.state_path = self.run_dir / "state.json"

    # ------------------------------------------------------------------ storage

    @contextlib.contextmanager
    def _locked(self):
        descriptor = os.open(self.run_dir / "state.lock", os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def _save(self, state: dict) -> None:
        state["state_revision"] = state.get("state_revision", 0) + 1
        state["updated_at"] = time.time()
        _atomic_json(self.state_path, state)

    def _event(self, kind: str, payload: object) -> None:
        record = {"event_id": uuid.uuid4().hex, "time": time.time(), "kind": kind, "payload": payload}
        with (self.run_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def read_state(self) -> dict:
        with self._locked():
            return self._load()

    def _invalidate_receipt(self, state: dict) -> None:
        state["finish_receipt"] = None
        (self.run_dir / "finish-receipt.json").unlink(missing_ok=True)

    # --------------------------------------------------------------- lifecycle

    def initialize(
        self,
        task_text: str,
        deadline_unix: float,
        *,
        reviewer_mode: str = LEGACY_REVIEWER_MODE,
        require_inspection_evidence: bool | None = None,
        session_id: str | None = None,
        command: str = "pact",
    ) -> dict:
        if not isinstance(task_text, str) or not task_text.strip():
            raise ValueError("original request is required")
        reviewer_mode = validate_reviewer_mode(reviewer_mode)
        gate = resolve_inspection_evidence(reviewer_mode, require_inspection_evidence)
        with self._locked():
            if self.state_path.exists():
                state = self._load()
                if state["original_request"] != task_text or state["workspace"] != str(self.workspace):
                    raise ValueError("cannot replace an existing run's original task/workspace")
                if state["reviewer_mode"] != reviewer_mode:
                    raise ValueError("cannot change an existing run reviewer_mode")
                return state  # Resume never resets the original deadline.
            now = time.time()
            state = {
                "schema_version": 1,
                "port_schema": 1,
                "run_id": uuid.uuid4().hex,
                "reviewer_mode": reviewer_mode,
                "require_inspection_evidence": gate,
                "command": command,
                "session_id": session_id,
                "task_id": _digest(task_text),
                "workspace": str(self.workspace),
                "original_request": task_text,
                "requirement_revision": 1,
                "requirement_amendments": [],
                "plan_revision": 1,
                "state_revision": 0,
                "started_at": now,
                "deadline_unix": deadline_unix,
                "worker_evidence_cursor": 0,
                "review_evidence_cursor": 0,
                "review_evidence_keys": [],
                "latest_claim": "",
                "phase": "working",
                "turn_count": 0,
                "finish_receipt": None,
                "stop_reason": None,
                "review_cache": {},
                "reviews": {},
                "review_status": "not_started",
                "last_review_id": None,
                "progress": {"binding_key": None, "turn_ids": []},
            }
            self._save(state)
            self._event("initialized", {"task_id": state["task_id"], "deadline_unix": deadline_unix,
                                        "reviewer_mode": reviewer_mode})
            return state

    def cancel(self, reason: str = "user_cancelled") -> Decision:
        with self._locked():
            return self._halt(self._load(), reason, "cancelled")

    def _halt(self, state: dict, reason: str, phase: str = "paused") -> Decision:
        state.update(phase=phase, stop_reason=reason, finish_receipt=None)
        self._invalidate_receipt(state)
        self._save(state)
        self._event("halt", {"reason": reason, "phase": phase})
        return Decision(kind="halt", reason=reason)

    # ---------------------------------------------------------------- evidence

    def record_turn(self, claim: str, events: list[dict], *, turn_id: str | None = None) -> dict:
        """Record one worker turn: its closing text and the tools it actually ran."""
        observations = tool_observations(events)
        with self._locked():
            state = self._load()
            if state["phase"] in REVIEW_TERMINAL_PHASES:
                raise ValueError("run no longer accepts work")
            state["latest_claim"] = claim if isinstance(claim, str) else ""
            state["turn_count"] += 1
            if turn_id:
                state["last_turn_id"] = turn_id
            new_checks = 0
            known = state.setdefault("review_evidence_keys", [])
            with (self.run_dir / "observations.jsonl").open("a", encoding="utf-8") as handle:
                for tool in observations:
                    state["worker_evidence_cursor"] += 1
                    reference = "observation:" + str(state["worker_evidence_cursor"])
                    key = _digest({"name": tool.get("name"), "arguments": tool.get("arguments"),
                                   "status": tool.get("status"), "result": tool.get("result")})
                    fresh = key not in known
                    if fresh:
                        known.append(key)
                        del known[:-512]
                        new_checks += 1
                    handle.write(json.dumps({
                        "source": "one_shot_event", "evidence_ref": reference,
                        "time": time.time(), "deduplicated": not fresh, "tool": tool,
                    }, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            state["review_evidence_cursor"] = state.get("review_evidence_cursor", 0) + new_checks
            if state["phase"] == "finished":
                state["phase"] = "working"
                self._invalidate_receipt(state)
            self._save(state)
            self._event("worker_turn", {"turn_id": turn_id, "claim_digest": _digest(claim),
                                        "tools": len(observations), "new_checks": new_checks})
            return state

    def add_requirement_amendment(self, text: str, *, source: str = "user") -> dict:
        """User-confirmed additions to the task; they invalidate a finish receipt."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("an amendment needs text")
        with self._locked():
            state = self._load()
            if state["phase"] in REVIEW_TERMINAL_PHASES:
                raise ValueError("run no longer accepts amendments")
            state["requirement_revision"] += 1
            state["requirement_amendments"].append(
                {"revision": state["requirement_revision"], "source": source, "text": text})
            self._invalidate_receipt(state)
            if state["phase"] == "finished":
                state["phase"] = "working"
            self._save(state)
            self._event("requirement_amended", {"revision": state["requirement_revision"]})
            return state

    # ----------------------------------------------------------------- binding

    def _binding(self, state: dict, source: str, git_digest: str | None) -> dict:
        mode = state["reviewer_mode"]
        if is_rlar(mode):
            binding = {
                "source_fingerprint": source,
                "requirement_revision": state["requirement_revision"],
                "review_evidence_cursor": state.get("review_evidence_cursor", 0),
                "scope": "overall",
                "reviewer_mode": mode,
            }
            if mode == RLAR_UPSTREAM_MODE:
                # The Reviewer judges commits and branches, so a commit that leaves
                # file contents unchanged must still start a new review.
                binding["git_state_digest"] = git_digest
            return binding
        return {
            "source_fingerprint": source,
            "requirement_revision": state["requirement_revision"],
            "plan_revision": state["plan_revision"],
            "worker_evidence_cursor": state["worker_evidence_cursor"],
            "scope": "overall",
        }

    def _receipt_fields(self, mode: str) -> tuple[str, ...]:
        if is_rlar(mode):
            return ("requirement_revision", "review_evidence_cursor")
        return ("requirement_revision", "plan_revision", "worker_evidence_cursor")

    def _receipt_valid(self, state: dict, source: str, git_digest: str | None) -> bool:
        receipt = state.get("finish_receipt")
        if not receipt or receipt.get("source_fingerprint") != source:
            return False
        mode = state["reviewer_mode"]
        if receipt.get("reviewer_mode", LEGACY_REVIEWER_MODE) != mode:
            return False
        if mode == RLAR_UPSTREAM_MODE and receipt.get("git_state_digest") != git_digest:
            return False
        return all(receipt.get(key) == state.get(key) for key in self._receipt_fields(mode))

    def current_binding(self) -> dict:
        state = self.read_state()
        return self._binding(state, fingerprint_workspace(self.workspace), self._git_digest(state))

    def _git_digest(self, state: dict) -> str | None:
        if state["reviewer_mode"] != RLAR_UPSTREAM_MODE:
            return None
        from jiuwenswarm.pact.rlar_upstream import git_state_digest

        return git_state_digest(self.workspace)

    # ------------------------------------------------------------ review gates

    def open_review(self) -> tuple[Decision | None, dict]:
        """Decide whether a review is needed; return it, or the packet to run.

        A ``Decision`` means no new review runs: a valid receipt finishes, a
        cached verdict repeats, an expired deadline or no progress halts.
        """
        source = fingerprint_workspace(self.workspace)
        with self._locked():
            state = self._load()
            git_digest = self._git_digest(state)
            if state["phase"] in REVIEW_TERMINAL_PHASES:
                return Decision(kind="halt", reason=str(state["stop_reason"])), state
            if time.time() >= state["deadline_unix"]:
                return self._halt(state, "worker_timeout", "timed_out"), state
            if self._receipt_valid(state, source, git_digest):
                return Decision(kind="finish", reason="independently_reviewed"), state
            if state["phase"] == "finished":
                state.update(phase="working")
                self._invalidate_receipt(state)
            binding = self._binding(state, source, git_digest)
            cache_key = _digest(binding)
            turn_id = state.get("last_turn_id") or _digest(state["latest_claim"])
            progress = state.setdefault("progress", {"binding_key": None, "turn_ids": []})
            if progress.get("binding_key") != cache_key:
                progress.update(binding_key=cache_key, turn_ids=[])
            if turn_id not in progress["turn_ids"]:
                progress["turn_ids"].append(turn_id)
            if len(progress["turn_ids"]) >= NO_PROGRESS_TURNS:
                self._save(state)
                return self._halt(state, "no_progress", "paused"), state
            cached = state["review_cache"].get(cache_key)
            if cached is not None:
                self._event("review_reused", {"cache_key": cache_key})
                decision = Decision(kind=cached["kind"], feedback=cached.get("feedback", ""),
                                    reason=cached.get("reason", ""))
                if decision.kind == "finish":
                    state.update(phase="finished", stop_reason="independently_reviewed",
                                 finish_receipt=cached["finish_receipt"], review_status="accepted")
                    _atomic_json(self.run_dir / "finish-receipt.json", cached["finish_receipt"])
                self._save(state)
                return decision, state
            review_id = uuid.uuid4().hex
            packet = {
                **binding,
                "run_id": state["run_id"],
                "review_id": review_id,
                "original_request": state["original_request"],
                "requirement_amendments": state["requirement_amendments"],
                "claim": state["latest_claim"],
                "deadline_unix": state["deadline_unix"],
                "reviewer_mode": state["reviewer_mode"],
                "workspace": str(self.workspace),
            }
            record = {"review_id": review_id, "binding": binding, "cache_key": cache_key,
                      "claim": state["latest_claim"], "status": "pending", "attempts": [],
                      "max_attempts": REVIEW_MAX_ATTEMPTS, "started_at": time.time(),
                      "reviewer_mode": state["reviewer_mode"], "turn_id": turn_id}
            state.update(phase="reviewing", review_status="running", last_review_id=review_id)
            state.setdefault("reviews", {})[review_id] = record
            self._save(state)
            _atomic_json(self.run_dir / "reviews" / review_id / "request.json", packet)
            self._event("review_started", {"review_id": review_id, "binding": binding})
            return None, state

    def record_attempt(self, review_id: str, *, number: int, error: str | None) -> dict:
        with self._locked():
            state = self._load()
            record = state["reviews"][review_id]
            record["attempts"].append({"number": number, "ended_at": time.time(),
                                       "status": "failed" if error else "succeeded",
                                       "error": error})
            self._save(state)
            self._event("review_attempt_finished", {"review_id": review_id, "attempt_no": number,
                                                    "error": error})
            return state

    def attempts_exhausted(self, review_id: str) -> bool:
        state = self.read_state()
        return len(state["reviews"][review_id]["attempts"]) >= REVIEW_MAX_ATTEMPTS

    def fail_review(self, review_id: str, reason: str) -> Decision:
        with self._locked():
            state = self._load()
            record = state.get("reviews", {}).get(review_id)
            if record is not None:
                record.update(status="failed", ended_at=time.time(), failure_reason=reason)
            state.update(review_status="failed")
            self._event("review_failed", {"review_id": review_id, "reason": reason})
            # A deadline that has already passed outranks the review's own reason,
            # exactly as the Claude Code port's _fail_review does.
            expired = time.time() >= state["deadline_unix"]
            return self._halt(state, "worker_timeout" if expired else reason,
                              "timed_out" if expired else "review_failed")

    @staticmethod
    def validate_verdict(result: object, packet: dict) -> dict:
        """Shared validation; the mode decides which contract applies."""
        if not isinstance(result, dict):
            raise ValueError("reviewer must return a JSON object")
        if result.get("snapshot_hash") != packet["source_fingerprint"]:
            raise ValueError("reviewer snapshot_hash does not match the requested source fingerprint")
        mode = packet["reviewer_mode"]
        if is_rlar(mode):
            if mode == RLAR_UPSTREAM_MODE and result.get("git_state_digest") != packet.get("git_state_digest"):
                raise ValueError("reviewer git_state_digest does not match the reviewed candidate")
            return validate_rlar_verdict(result)
        if result.get("scope") != "overall":
            raise ValueError("review scope must match the host's requested scope")
        if result.get("scopeAssessment") not in {"sufficient", "needs_work", "blocked"}:
            raise ValueError("invalid scopeAssessment")
        if result.get("recommendation") not in {"continue", "finish", "pause"}:
            raise ValueError("invalid recommendation")
        if not isinstance(result.get("reason"), str) or not result["reason"].strip():
            raise ValueError("review must explain its judgment")
        references = result.get("evidenceRefs")
        if not isinstance(references, list) or not all(
            isinstance(item, str) and item.strip() for item in references
        ):
            raise ValueError("evidenceRefs must be a list of references")
        if result["scopeAssessment"] == "sufficient" and not references:
            raise ValueError("sufficiency needs independently read evidence references")
        if result["recommendation"] == "finish" and result["scopeAssessment"] != "sufficient":
            raise ValueError("finish requires sufficient assessment")
        if result["scopeAssessment"] == "needs_work" and result["recommendation"] != "continue":
            raise ValueError("needs_work must request continuation")
        if result["scopeAssessment"] == "blocked" and result["recommendation"] != "pause":
            raise ValueError("blocked must request pause")
        if result["scopeAssessment"] == "needs_work" and not result.get("nextAction"):
            raise ValueError("needs_work must give a concrete nextAction")
        for key in ("remainingUncertainty", "stateProposals"):
            if key in result and not isinstance(result[key], list):
                raise ValueError(key + " must be a list")
        return result

    def accept_review(self, review_id: str, result: dict) -> Decision:
        """Apply one validated verdict. ``needs_work`` is not a retryable error."""
        source = fingerprint_workspace(self.workspace)
        with self._locked():
            state = self._load()
            record = state["reviews"][review_id]
            binding = record["binding"]
            git_digest = self._git_digest(state)
            if binding != self._binding(state, source, git_digest):
                record.update(status="stale", ended_at=time.time())
                state.update(review_status="stale", phase="working")
                self._invalidate_receipt(state)
                self._save(state)
                self._event("review_stale", {"review_id": review_id})
                return Decision(
                    kind="continue",
                    feedback="PACT discarded a stale review because code, plan or evidence changed. "
                             "Continue from current state.",
                    reason="review_stale")
            mode = state["reviewer_mode"]
            record.update(status="accepted", ended_at=time.time(), result=copy.deepcopy(result))
            _atomic_json(self.run_dir / "reviews" / review_id / "accepted-review.json", result)
            self._event("review_accepted", {"review_id": review_id, "result": result})
            if is_rlar(mode):
                done, notes = result["done"], result["notes"]
                _atomic_text(self.run_dir / "reviews" / review_id / "worker-instruction.txt", notes)
                record["completion_explanation_missing"] = done and not notes.strip()
                decision = (Decision(kind="finish", reason="independently_reviewed") if done
                            else Decision(kind="continue", feedback=notes, reason="needs_work"))
            elif result["recommendation"] == "pause":
                state["review_status"] = "blocked"
                self._save(state)
                return self._halt(state, "review_blocked", "paused")
            elif result["scopeAssessment"] == "sufficient" and result["recommendation"] == "finish":
                decision = Decision(kind="finish", reason="independently_reviewed")
            else:
                next_action = result.get("nextAction") or DEFAULT_NEXT_ACTION
                reason = (f"PACT overall review: {result['reason']}\nNext action: {next_action}\n"
                          "Worker claims do not approve completion.")
                decision = Decision(kind="continue", feedback=reason[:LEGACY_FEEDBACK_LIMIT],
                                    reason="needs_work")
            receipt: dict[str, Any] | None = None
            if decision.kind == "finish":
                receipt = {**binding, "review_id": review_id, "created_at": time.time(),
                           "reviewer_mode": mode}
                if not is_rlar(mode):
                    receipt.setdefault("plan_revision", state["plan_revision"])
                state.update(phase="finished", stop_reason="independently_reviewed",
                             finish_receipt=receipt, review_status="accepted")
                _atomic_json(self.run_dir / "finish-receipt.json", receipt)
            else:
                state.update(phase="working", review_status="needs_work", finish_receipt=None)
                self._invalidate_receipt(state)
            state["review_cache"][record["cache_key"]] = {
                "review_id": review_id, "kind": decision.kind, "feedback": decision.feedback,
                "reason": decision.reason, "finish_receipt": receipt,
            }
            if len(state["review_cache"]) > REVIEW_CACHE_LIMIT:
                del state["review_cache"][next(iter(state["review_cache"]))]
            self._save(state)
            return decision

    def finalize(self, reason: str) -> dict:
        """Converge a run that ended without a receipt, without inventing one."""
        with self._locked():
            state = self._load()
            if state["phase"] not in REVIEW_TERMINAL_PHASES and state["phase"] != "finished":
                expired = time.time() >= state["deadline_unix"]
                self._halt(state, "worker_timeout" if expired else reason,
                           "timed_out" if expired else "paused")
                state = self._load()
            return state

    def receipt_is_valid(self) -> bool:
        """Re-check the receipt against the live workspace, as the host must."""
        state = self.read_state()
        if state["phase"] != "finished":
            return False
        return self._receipt_valid(state, fingerprint_workspace(self.workspace),
                                   self._git_digest(state))
