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
from dataclasses import dataclass, field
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
_PLANNING_SCHEMA = "long-horizon/completed-planning-stage/v1"
_UNAVAILABLE_SCHEMA = "long-horizon/public-criterion-unavailable/v1"
_GOAL_CONTRACT_SCHEMA = "pact-runtime/goal-contract/v1"
_CHECKPOINT_FILE = re.compile(r"[0-9a-f]{64}\.json\Z")
_CHECK_ID = re.compile(r"ac(\d+)-check\d+\Z")
# The sections, most important first; an oversized file drops them from the end.
_SECTIONS = ("contract", "internal_failure", "public_review", "criteria", "supplement", "partial_review_feedback")
_MAX_FAILURE_DETAIL = 2000
_CRITERION_KINDS = frozenset({"behavior", "delivery_workflow"})


def _kind(value: Any) -> str:
    """A criterion's Goal Contract kind; an omitted or unknown one reads as behavior."""
    return value if type(value) is str and value in _CRITERION_KINDS else "behavior"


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


@dataclass
class _Records:
    """What the run's output tree says about the public review, by native lane directory."""

    # (lane directory, receipt) of every public stage receipt.
    stages: list[tuple[str, dict]] = field(default_factory=list)
    # lane directory -> (criterion id, criterion text, public check count) of its reviewed criterion.
    reviewed: dict[str, tuple[str | None, str | None, int]] = field(default_factory=dict)
    # lane directory -> criterion index of a closed unavailable criterion (the planning checkpoint's row).
    unavailable: dict[str, int] = field(default_factory=dict)
    # Every Goal Contract the run produced: planning checkpoints and accepted native records.
    contracts: list[dict] = field(default_factory=list)


def _lane_of(directory: str, root: str) -> str:
    """The native lane directory a record below it belongs to (``native-attempts/<id>``)."""
    parts = Path(directory).relative_to(root).parts
    if "native-attempts" in parts:
        cut = parts.index("native-attempts") + 2
        return str(Path(root, *parts[:cut]))
    return directory


def _records(output_root: Path | None) -> _Records:
    """The public stage receipts, reviewed and unavailable criteria and Goal Contracts below the run's output.

    Every public criterion runs on its own native runner in its own
    ``native-attempts/<id>`` directory, where its stage receipts are written.
    A reviewed criterion's store below that directory names the original
    criterion; a closed unavailable one is recorded in the Work's planning
    checkpoint with its index and that directory.
    """
    found = _Records()
    if output_root is None:
        return found
    root = os.path.realpath(output_root)
    seen = parsed = 0
    for directory, names, files in os.walk(root, followlinks=False):
        seen += len(names) + len(files)
        if seen > _MAX_SCANNED_ENTRIES:
            break
        for name in sorted(files):
            if parsed >= _MAX_PARSED_RECORDS:
                return found
            kind = (
                "stage" if _STAGE_FILE.fullmatch(name)
                else "contract" if _CONTRACT_FILE.fullmatch(name)
                else "checkpoint" if _CHECKPOINT_FILE.fullmatch(name)
                else "planning" if Path(directory).name == "completed-planning" and name.endswith(".json")
                else None
            )
            if kind is None:
                continue
            record = _read_json(Path(directory) / name, _MAX_RECORD_BYTES)
            parsed += 1
            if not isinstance(record, dict):
                continue
            if kind == "stage" and record.get("schema") == _STAGE_SCHEMA:
                found.stages.append((_lane_of(directory, root), record))
            elif kind == "contract" and isinstance(record.get("value"), dict):
                found.contracts.append(record["value"])
            elif kind == "checkpoint" and record.get("schema") == _CHECKPOINT_SCHEMA:
                criterion = record.get("criterion") if isinstance(record.get("criterion"), dict) else {}
                value = record.get("value") if isinstance(record.get("value"), dict) else {}
                checks = value.get("checks")
                found.reviewed[_lane_of(directory, root)] = (
                    criterion.get("id") if type(criterion.get("id")) is str else None,
                    criterion.get("text") if type(criterion.get("text")) is str else None,
                    len(checks) if isinstance(checks, list) else 0,
                )
            elif kind == "planning" and record.get("schema") == _PLANNING_SCHEMA:
                payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
                value = payload.get("value")
                if isinstance(value, dict) and value.get("schema") == _GOAL_CONTRACT_SCHEMA:
                    found.contracts.append(value)
                elif payload.get("schema") == _UNAVAILABLE_SCHEMA and _count(payload.get("criterion_index")):
                    origin = payload.get("origin") if isinstance(payload.get("origin"), dict) else {}
                    lane = origin.get("native_root")
                    if type(lane) is str and lane:
                        found.unavailable[os.path.realpath(lane)] = payload["criterion_index"]
    return found


def _criteria_of(contract: Any) -> list[dict]:
    criteria = contract.get("acceptance_criteria") if isinstance(contract, dict) else None
    return [item for item in criteria if isinstance(item, dict)] if isinstance(criteria, list) else []


def _contract(report: dict, records: _Records, required: list[str]) -> list[dict[str, Any]]:
    """The Goal Contract criteria the review ran on.

    The bound suite's contract when there is one. An incomplete mandatory
    review never binds the suite: its contract is then the one the model
    produced (a planning checkpoint or an accepted native record) whose ids
    are the review's required criteria, else the last produced. The Work's
    own contract is used only when its ids are the required ones: it is
    otherwise the outer one-criterion plan contract, not the Goal Contract.
    """
    long_horizon = report.get("long_horizon") if isinstance(report.get("long_horizon"), dict) else {}
    suite = long_horizon.get("suite") if isinstance(long_horizon.get("suite"), dict) else {}
    budget = report.get("budget") if isinstance(report.get("budget"), dict) else {}
    inputs = budget.get("work_inputs") if isinstance(budget.get("work_inputs"), dict) else {}

    def ids(contract: Any) -> list:
        return [item.get("id") for item in _criteria_of(contract)]

    chosen = suite.get("goal_contract") if isinstance(suite.get("goal_contract"), dict) else None
    if chosen is None and required:
        chosen = next((item for item in [*records.contracts, inputs.get("contract")] if ids(item) == required), None)
    if chosen is None and records.contracts:
        chosen = records.contracts[-1]
    found: list[dict[str, Any]] = []
    for index, item in enumerate(_criteria_of(chosen), 1):
        if index > _MAX_CRITERIA:
            break
        found.append({
            "index": index,
            "id": item.get("id")[:120] if type(item.get("id")) is str else None,
            "text": item.get("text")[:_MAX_CRITERION_TEXT] if type(item.get("text")) is str else None,
            "kind": _kind(item.get("kind")),
        })
    if not found:
        # No contract text was recorded: the review's own ids still name the criteria.
        found = [{"index": index, "id": value[:120], "text": None, "kind": None}
                 for index, value in enumerate(required, 1) if index <= _MAX_CRITERIA]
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


def _internal_failure(report: dict) -> dict[str, Any] | None:
    """The controller's own failure record, when the run ended on one, and where it was.

    ``detail`` is the controller's exception text (``str(exc)``, already at
    most 2000 characters in the report). The stage is the Work's phase at the
    end and the last role call's role, purpose and status; a call's own detail
    text is not read.
    """
    failure = report.get("internal_failure")
    if not isinstance(failure, dict):
        return None
    long_horizon = report.get("long_horizon") if isinstance(report.get("long_horizon"), dict) else {}
    budget = report.get("budget") if isinstance(report.get("budget"), dict) else {}
    calls = budget.get("calls") if isinstance(budget.get("calls"), list) else []
    last = calls[-1] if calls and isinstance(calls[-1], dict) else None
    detail = failure.get("detail")
    return {
        "type": _label(failure.get("type")),
        "reason": _label(failure.get("reason")),
        "detail": detail[:_MAX_FAILURE_DETAIL] if type(detail) is str and detail else None,
        "stop_reason": _label(report.get("stop_reason")),
        "phase": _label(long_horizon.get("phase")),
        "last_call": (
            {name: _label(last.get(name)) for name in ("role", "purpose", "status")} if last is not None else None
        ),
    }


def _identifiers(value: Any) -> list[str]:
    return [item for item in value if type(item) is str] if isinstance(value, list) else []


def _waived(verification: dict, recovery: dict, criteria: list[dict]) -> list[int]:
    """The ordinals of the criteria the review waived.

    A complete review lists them in the bound suite's public verification; an
    incomplete one names them by id in its recovery receipt. Neither lists
    anything when the run predates waivers or waived nothing.
    """
    indexes = {item["index"] for item in criteria}
    found: set[int] = set()
    rows = verification.get("waived_criteria") if verification.get("status") == "ready" else None
    if isinstance(rows, list):
        for row in rows:
            index = _count(row.get("criterion_index")) if isinstance(row, dict) else None
            if index in indexes:
                found.add(index)
    else:
        by_id = {item["id"]: item["index"] for item in criteria if item["id"] is not None}
        found = {by_id[value] for value in _identifiers(recovery.get("waived_criteria")) if value in by_id}
    return sorted(found)


def _public_review(
    verification: dict, recovery: dict, criteria: list[dict], public_review: dict | None, waived: list[int],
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
        # Delivery-workflow criteria without a public check: not required, not failing.
        "waived_count": len(waived),
        "waived_criteria": waived,
    }


def _lane_indexes(records: _Records, criteria: list[dict], failing: int | None) -> dict[str, tuple[int, bool]]:
    """lane directory -> (criterion index, inferred) for every lane whose criterion is known.

    A reviewed lane names its criterion; a closed unavailable one is in the
    planning checkpoint. One lane left unnamed while the review names its
    failing criterion is that criterion's lane (``inferred``).
    """
    by_id = {item["id"]: item["index"] for item in criteria if item["id"] is not None}
    by_text = {item["text"]: item["index"] for item in criteria if item["text"] is not None}
    lanes: dict[str, tuple[int, bool]] = {}
    for lane, (criterion_id, text, _count_) in records.reviewed.items():
        index = by_id.get(criterion_id) or by_text.get(text[:_MAX_CRITERION_TEXT] if text else None)
        if index is not None:
            lanes[os.path.realpath(lane)] = (index, False)
    for lane, index in records.unavailable.items():
        lanes.setdefault(lane, (index, False))
    unnamed = {os.path.realpath(lane) for lane, _record in records.stages} - set(lanes)
    if failing is not None and len(unnamed) == 1 and failing not in {index for index, _ in lanes.values()}:
        lanes[unnamed.pop()] = (failing, True)
    return lanes


def _criteria(
    verification: dict, recovery: dict, criteria: list[dict], records: _Records, failing: int | None,
    waived: list[int],
) -> list[dict]:
    from_checks: dict[int, int] = {}
    checks = verification.get("checks") if verification.get("status") == "ready" else None
    for check in checks if isinstance(checks, list) else []:
        match = _CHECK_ID.fullmatch(str(check.get("id"))) if isinstance(check, dict) else None
        if match:
            from_checks[int(match.group(1))] = from_checks.get(int(match.group(1)), 0) + 1
    by_id: dict[str, int] = {}
    by_text: dict[str, int] = {}
    for criterion_id, text, count in records.reviewed.values():
        if criterion_id is not None:
            by_id[criterion_id] = count
        if text is not None:
            by_text[text[:_MAX_CRITERION_TEXT]] = count
    completed = _identifiers(recovery.get("completed_criteria"))
    rows = []
    for item in criteria:
        count = from_checks.get(item["index"])
        if count is None and item["id"] is not None:
            count = by_id.get(item["id"])
        if count is None and item["text"] is not None:
            count = by_text.get(item["text"])
        done = count is not None or (item["id"] is not None and item["id"] in completed)
        outcome = (
            "completed" if done
            else "waived" if item["index"] in waived
            else "failing" if item["index"] == failing
            else "incomplete"
        )
        rows.append({
            "index": item["index"], "id": item["id"], "kind": item["kind"], "outcome": outcome,
            "public_checks": count,
        })
    return rows


def _supplement(records: _Records, lanes: dict[str, tuple[int, bool]], criteria: list[dict]) -> dict[str, Any]:
    ids = {item["index"]: item["id"] for item in criteria}
    rows: list[dict[str, Any]] = []
    files: list[str] = []
    for lane, record in records.stages:
        index, inferred = lanes.get(os.path.realpath(lane), (None, False))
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
                "criterion_index": index,
                "criterion_id": ids.get(index) if index is not None else None,
                "criterion_inferred": inferred,
                "stage": _label(record.get("stage")),
                "status": _label(record.get("status")),
                "supplement_attempts": _count(record.get("supplement_attempts")),
                "supplement_new_files": _count(record.get("supplement_new_files")),
            })
    rows.sort(key=lambda row: (row["criterion_index"] is None, row["criterion_index"] or 0))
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
    records = _records(output_root)
    verification = _suite_verification(report)
    recovery = _recovery(report)
    criteria = _contract(report, records, _identifiers(recovery.get("required_criteria")))
    waived = _waived(verification, recovery, criteria)
    review = _public_review(verification, recovery, criteria, public_review, waived)
    failing = review["degradation"]["criterion_index"]
    lanes = _lane_indexes(records, criteria, failing)
    return {
        "schema": DIAGNOSTICS_SCHEMA,
        "truncated_sections": [],
        "contract": {"criteria": criteria},
        "internal_failure": _internal_failure(report),
        "public_review": review,
        "criteria": _criteria(verification, recovery, criteria, records, failing, waived),
        "supplement": _supplement(records, lanes, criteria),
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
