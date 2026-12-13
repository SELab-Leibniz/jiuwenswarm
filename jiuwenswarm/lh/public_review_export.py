# Copyright (c) 2026 Chrys. All rights reserved.

"""Opt-in export of the mandatory public review's diagnostics (``--lh-diagnostics-dir``).

One bounded JSON file, ``lh-public-review.json``, for the reader of a hosted
run's archived logs: the Goal Contract criteria, how the public review ended
and why the model reported a criterion unavailable, the outcome and public
check count of every criterion, the files a supplement read, and the closed
projection of the feedback stage. It carries only what the agent itself had:
the task-derived contract, model-authored reasons and repository-relative
paths. Prompts, evidence, file contents, check commands and their output,
and patches are never read into it.

Writing never affects the run: every failure is swallowed and reported as
``written: false`` in ``lh.finished.diagnostics``.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

DIAGNOSTICS_FILE = "lh-public-review.json"
DIAGNOSTICS_SCHEMA = "long-horizon/public-review-diagnostics/v1"
MAX_DIAGNOSTICS_BYTES = 1024 * 1024
_MAX_CRITERIA = 100
_MAX_CRITERION_TEXT = 2000
_SHORT_CRITERION_TEXT = 200
_MAX_REASON = 1000
_MAX_SUPPLEMENT_FILES = 20
_MAX_STAGE_ROWS = 50
_MAX_PATH = 300
_MAX_LABEL = 64
_MAX_SELECTION_BYTES = 64 * 1024 * 1024
_MAX_RECORD_BYTES = 8 * 1024 * 1024
_MAX_SCANNED_ENTRIES = 50_000
_MAX_PARSED_RECORDS = 2_000
_STAGE_SCHEMA = "jiuwenswarm/public-verification-stage/v1"
_CHECKPOINT_SCHEMA = "jiuwenswarm/reviewed-public-criterion/v1"
_STAGE_FILE = re.compile(r"public-stage-.+\.json\Z")
_CONTRACT_FILE = re.compile(r"accepted-pact-goal-contract-(\d+)\.json\Z")
_RECOVERY_SCHEMA = "long-horizon/public-review-recovery/v1"
_CHECKPOINT_FILE = re.compile(r"[0-9a-f]{64}\.json\Z")
_CHECK_ID = re.compile(r"ac(\d+)-check\d+\Z")
# The sections, most important first; an oversized file drops them from the end.
_SECTIONS = ("contract", "public_review", "criteria", "supplement", "partial_review_feedback")


def _label(value: Any) -> str | None:
    """A short closed-looking label, or nothing."""
    return value if type(value) is str and 0 < len(value) <= _MAX_LABEL and value.isprintable() else None


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 1_000_000 else None


def _relative_path(value: Any) -> str | None:
    if type(value) is not str or not value or len(value) > _MAX_PATH or "\0" in value:
        return None
    if value.startswith("/") or "\\" in value or any(part == ".." for part in value.split("/")):
        return None
    return value


def _read_json(path: Path, bound: int) -> Any:
    """A regular file's JSON, read without following a link; ``None`` when it cannot be."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > bound:
            return None
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            return json.loads(stream.read(bound + 1))
    except (OSError, ValueError, RecursionError):
        return None


def _contract(report: dict, recorded: dict | None) -> list[dict[str, Any]]:
    """The Goal Contract criteria: the bound suite's, the Work's, else the last one the model produced.

    An incomplete mandatory review never binds the suite, so the contract
    then exists only as the accepted native record of its generation.
    """
    long_horizon = report.get("long_horizon") if isinstance(report.get("long_horizon"), dict) else {}
    suite = long_horizon.get("suite") if isinstance(long_horizon.get("suite"), dict) else {}
    contract = suite.get("goal_contract")
    if not isinstance(contract, dict):
        budget = report.get("budget") if isinstance(report.get("budget"), dict) else {}
        inputs = budget.get("work_inputs") if isinstance(budget.get("work_inputs"), dict) else {}
        contract = inputs.get("contract")
    if not isinstance(contract, dict):
        contract = recorded
    criteria = contract.get("acceptance_criteria") if isinstance(contract, dict) else None
    found: list[dict[str, Any]] = []
    for index, item in enumerate(criteria if isinstance(criteria, list) else [], 1):
        if index > _MAX_CRITERIA:
            break
        item = item if isinstance(item, dict) else {}
        found.append({
            "index": index,
            "id": item.get("id")[:120] if type(item.get("id")) is str else None,
            "text": item.get("text")[:_MAX_CRITERION_TEXT] if type(item.get("text")) is str else None,
        })
    return found


def _suite_verification(report: dict) -> dict:
    long_horizon = report.get("long_horizon") if isinstance(report.get("long_horizon"), dict) else {}
    suite = long_horizon.get("suite") if isinstance(long_horizon.get("suite"), dict) else {}
    verification = suite.get("public_verification")
    return verification if isinstance(verification, dict) else {}


def _recovery(report: dict) -> dict:
    """The last recoverable public review receipt the controller recorded (an incomplete review's)."""
    long_horizon = report.get("long_horizon") if isinstance(report.get("long_horizon"), dict) else {}
    attempts = long_horizon.get("clarification_attempts")
    for attempt in reversed(attempts if isinstance(attempts, list) else []):
        receipt = attempt.get("recoverable") if isinstance(attempt, dict) else None
        if isinstance(receipt, dict) and receipt.get("schema") == _RECOVERY_SCHEMA:
            return receipt
    return {}


def _records(output_root: Path | None) -> tuple[list[dict], list[dict], dict | None]:
    """The public stage receipts, reviewed criterion checkpoints and last Goal Contract below the run's output."""
    stages: list[dict] = []
    checkpoints: list[dict] = []
    contract: tuple[int, dict] | None = None
    if output_root is None:
        return stages, checkpoints, None
    seen = parsed = 0
    for directory, names, files in os.walk(output_root, followlinks=False):
        seen += len(names) + len(files)
        if seen > _MAX_SCANNED_ENTRIES:
            break
        for name in sorted(files):
            if parsed >= _MAX_PARSED_RECORDS:
                return stages, checkpoints, contract[1] if contract else None
            accepted = _CONTRACT_FILE.fullmatch(name)
            if accepted:
                record = _read_json(Path(directory) / name, _MAX_RECORD_BYTES)
                parsed += 1
                value = record.get("value") if isinstance(record, dict) else None
                if isinstance(value, dict) and (contract is None or int(accepted.group(1)) > contract[0]):
                    contract = (int(accepted.group(1)), value)
            elif _STAGE_FILE.fullmatch(name):
                record = _read_json(Path(directory) / name, _MAX_RECORD_BYTES)
                parsed += 1
                if isinstance(record, dict) and record.get("schema") == _STAGE_SCHEMA:
                    stages.append(record)
            elif _CHECKPOINT_FILE.fullmatch(name):
                record = _read_json(Path(directory) / name, _MAX_RECORD_BYTES)
                parsed += 1
                if isinstance(record, dict) and record.get("schema") == _CHECKPOINT_SCHEMA:
                    checkpoints.append(record)
    return stages, checkpoints, contract[1] if contract else None


def _public_review(
    verification: dict, recovery: dict, criteria: list[dict], public_review: dict | None,
) -> dict[str, Any]:
    """How the review ended: the bound suite's degradation, else the incomplete review's receipt."""
    degradation = verification.get("degradation") if isinstance(verification.get("degradation"), dict) else {}
    if not degradation and recovery:
        nested = recovery.get("degradation") if isinstance(recovery.get("degradation"), dict) else {}
        degradation = {**nested, **{key: value for key, value in recovery.items() if value is not None}}
    closed = {
        name: _label(degradation.get(name))
        for name in ("reason", "phase", "stop_class", "cause", "supplement_decision")
    }
    counts = {
        name: _count(degradation.get(name))
        for name in ("criterion_index", "supplement_attempts", "supplement_new_files", "completed_count",
                     "required_count")
    }
    index = counts["criterion_index"]
    failing = next((dict(index=item["index"], id=item["id"]) for item in criteria if item["index"] == index), None)
    detail = degradation.get("detail")
    return {
        "source": "suite" if verification.get("degradation") else "recovery" if recovery else None,
        "status": _label(verification.get("status")),
        "requires_complete_review": verification.get("requires_complete_review") is True,
        "lh_finished": public_review if isinstance(public_review, dict) else None,
        "degradation": {**closed, **counts},
        "failing_criterion": failing,
        # The model's own reason for reporting the criterion unavailable.
        "unavailable_reason": detail[:_MAX_REASON] if type(detail) is str and detail else None,
    }


def _criteria(
    verification: dict, recovery: dict, criteria: list[dict], checkpoints: list[dict], failing: int | None,
) -> list[dict]:
    from_checks: dict[int, int] = {}
    checks = verification.get("checks") if verification.get("status") == "ready" else None
    for check in checks if isinstance(checks, list) else []:
        match = _CHECK_ID.fullmatch(str(check.get("id"))) if isinstance(check, dict) else None
        if match:
            from_checks[int(match.group(1))] = from_checks.get(int(match.group(1)), 0) + 1
    by_text: dict[str, int] = {}
    for record in checkpoints:
        criterion = record.get("criterion") if isinstance(record.get("criterion"), dict) else {}
        value = record.get("value") if isinstance(record.get("value"), dict) else {}
        reviewed = value.get("checks")
        if type(criterion.get("text")) is str and isinstance(reviewed, list):
            by_text[criterion["text"][:_MAX_CRITERION_TEXT]] = len(reviewed)
    completed = recovery.get("completed_criteria") if isinstance(recovery.get("completed_criteria"), list) else []
    rows = []
    for item in criteria:
        count = from_checks.get(item["index"])
        if count is None:
            count = by_text.get(item["text"]) if item["text"] is not None else None
        done = count is not None or (item["id"] is not None and item["id"] in completed)
        outcome = "completed" if done else "failing" if item["index"] == failing else "incomplete"
        rows.append({"index": item["index"], "outcome": outcome, "public_checks": count})
    return rows


def _supplement(stages: list[dict]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    files: list[str] = []
    for record in stages:
        supplement = record.get("supplement") if isinstance(record.get("supplement"), dict) else {}
        read = [supplement.get("new_files")] + [
            step.get("new_files") for step in record.get("steps") or [] if isinstance(step, dict)
        ]
        for values in read:
            for value in values if isinstance(values, list) else []:
                path = _relative_path(value)
                if path is not None and path not in files and len(files) < _MAX_SUPPLEMENT_FILES:
                    files.append(path)
        if len(rows) < _MAX_STAGE_ROWS:
            rows.append({
                "stage": _label(record.get("stage")),
                "status": _label(record.get("status")),
                "supplement_attempts": _count(record.get("supplement_attempts")),
                "supplement_new_files": _count(record.get("supplement_new_files")),
            })
    return {"stages": rows, "files": files}


def build_public_review_diagnostics(
    selection: Path | None,
    output_root: Path | None,
    public_review: dict | None,
    partial_review_feedback: dict | None,
) -> dict[str, Any]:
    """The diagnostics of one run, from its selection report, its output tree and the closed projections."""
    report = _read_json(selection, _MAX_SELECTION_BYTES) if selection is not None else None
    report = report if isinstance(report, dict) else {}
    stages, checkpoints, recorded = _records(output_root)
    criteria = _contract(report, recorded)
    verification = _suite_verification(report)
    recovery = _recovery(report)
    review = _public_review(verification, recovery, criteria, public_review)
    failing = review["degradation"]["criterion_index"]
    return {
        "schema": DIAGNOSTICS_SCHEMA,
        "truncated_sections": [],
        "contract": {"criteria": criteria},
        "public_review": review,
        "criteria": _criteria(verification, recovery, criteria, checkpoints, failing),
        "supplement": _supplement(stages),
        "partial_review_feedback": partial_review_feedback if isinstance(partial_review_feedback, dict) else None,
    }


def _encoded(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def bounded(payload: dict[str, Any], limit: int | None = None) -> tuple[bytes, bool]:
    """The encoded payload within ``limit`` (default ``MAX_DIAGNOSTICS_BYTES``).

    Later sections are dropped first, then criterion texts shortened, then the
    contract itself; what remains is always one valid JSON object.
    """
    limit = MAX_DIAGNOSTICS_BYTES if limit is None else limit
    data = _encoded(payload)
    if len(data) <= limit:
        return data, False
    payload = dict(payload, truncated_sections=list(payload.get("truncated_sections") or []))
    for section in reversed(_SECTIONS[1:]):
        payload[section] = None
        payload["truncated_sections"].append(section)
        data = _encoded(payload)
        if len(data) <= limit:
            return data, True
    contract = payload.get("contract") if isinstance(payload.get("contract"), dict) else {}
    payload["contract"] = {"criteria": [
        dict(item, text=item.get("text")[:_SHORT_CRITERION_TEXT] if type(item.get("text")) is str else None)
        for item in contract.get("criteria") or []
    ]}
    data = _encoded(payload)
    if len(data) <= limit:
        return data, True
    payload["contract"] = None
    payload["truncated_sections"].append("contract")
    return _encoded(payload), True


def export_public_review(
    directory: Path | str | None,
    selection: Path | str | None,
    output_root: Path | str | None,
    public_review: dict | None,
    partial_review_feedback: dict | None,
) -> dict[str, Any] | None:
    """Write ``lh-public-review.json`` into ``directory``; the closed ``lh.finished.diagnostics`` value.

    ``None`` when no directory was given (nothing is written and the event
    keeps its prior shape). A missing directory is created when its parent
    exists, nothing else. The file is written to a temporary file in the same
    directory and renamed into place. Any failure is swallowed:
    ``{"written": false, "bytes": null, "truncated": false}``.
    """
    if directory is None:
        return None
    failed = {"written": False, "bytes": None, "truncated": False}
    temporary: str | None = None
    try:
        target = Path(directory)
        if not target.is_dir():
            os.mkdir(target)
        payload = build_public_review_diagnostics(
            Path(selection) if selection is not None else None,
            Path(output_root) if output_root is not None else None,
            public_review,
            partial_review_feedback,
        )
        data, truncated = bounded(payload)
        descriptor, temporary = tempfile.mkstemp(prefix=".lh-public-review.", suffix=".tmp", dir=target)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target / DIAGNOSTICS_FILE)
        temporary = None
        return {"written": True, "bytes": len(data), "truncated": truncated}
    except Exception:  # noqa: BLE001 - a diagnostic never affects the run
        return failed
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


__all__ = [
    "DIAGNOSTICS_FILE",
    "DIAGNOSTICS_SCHEMA",
    "MAX_DIAGNOSTICS_BYTES",
    "bounded",
    "build_public_review_diagnostics",
    "export_public_review",
]
