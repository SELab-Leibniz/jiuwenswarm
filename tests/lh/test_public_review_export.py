# Copyright (c) 2026 Chrys. All rights reserved.

"""The opt-in public review diagnostics file (``--lh-diagnostics-dir``)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from jiuwenswarm.lh import public_review_export
from jiuwenswarm.lh.public_review_export import DIAGNOSTICS_FILE, bounded, export_public_review

EVIDENCE = "EVIDENCE-MARKER-7c1e: def secret_body(): return 42"
CRITERIA = [
    {"id": "option-depends", "text": "A dependent option is only accepted after its condition holds."},
    {"id": "usage-shows-dependency", "text": "Usage output shows the dependency."},
    {"id": "tests-run-after-change", "text": "After the change, the existing test suite is run and passes."},
]


def _report(tmp_path: Path, **verification) -> Path:
    report = {
        "long_horizon": {
            "suite": {
                "goal_contract": {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": CRITERIA},
                "public_verification": {
                    "status": "unavailable",
                    "requires_complete_review": True,
                    "checks": [],
                    "degradation": {
                        "reason": "public_evidence_unavailable",
                        "detail": "PublicEvidenceUnavailable: public-verification-ac1: no public record shows the "
                                  "suite was run after the edit",
                        "phase": "generation", "stop_class": "evidence_unavailable", "criterion_index": 3,
                        "cause": "evidence_unavailable", "supplement_decision": "unavailable",
                        "supplement_attempts": 1, "supplement_new_files": 3,
                    },
                    **verification,
                },
            },
        },
    }
    path = tmp_path / "selection.json"
    path.write_text(json.dumps(report))
    return path


def _output(tmp_path: Path) -> Path:
    """The native records: two reviewed criteria and the failing criterion's stage receipt."""
    root = tmp_path / "lh-out"
    lane = root / "lanes" / "a"
    lane.mkdir(parents=True)
    for number, (criterion, checks) in enumerate(((CRITERIA[0], 2), (CRITERIA[1], 1)), 1):
        (lane / f"{str(number) * 64}.json").write_text(json.dumps({
            "schema": "jiuwenswarm/reviewed-public-criterion/v1", "status": "reviewed",
            "criterion": {"id": "ac1", "text": criterion["text"]},
            "value": {"status": "ready", "checks": [{"id": f"ac1-check{i}", "command": EVIDENCE} for i in range(checks)]},
        }))
    (lane / "public-stage-public-verification-ac1-0007.json").write_text(json.dumps({
        "schema": "jiuwenswarm/public-verification-stage/v1", "stage": "public-verification-ac1",
        "status": "unavailable", "supplement_attempts": 1, "supplement_new_files": 3,
        "supplement": {"new_files": ["packages/core/src/usage.ts", "/etc/passwd", "../outside.ts"],
                       "delivered": [{"path": "packages/core/src/usage.ts", "content": EVIDENCE}]},
        "steps": [{"phase": "supplement", "new_files": ["packages/core/test/usage.test.ts"]}],
        "tool_calls": [{"name": "read_file", "result": EVIDENCE}],
        "inspected_paths": ["packages/core/src/usage.ts"],
    }))
    return root


def test_without_a_directory_nothing_is_written(tmp_path):
    assert export_public_review(None, _report(tmp_path), _output(tmp_path), None, None) is None
    assert not list(tmp_path.rglob(DIAGNOSTICS_FILE))


def test_the_diagnostics_name_the_failing_criterion_and_why(tmp_path):
    target = tmp_path / "logs"
    target.mkdir()
    closed = {"schema": "jiuwenswarm/public-review-diagnostics/v1", "criterion_index": 3}
    feedback = {"status": "verification_blocked", "unknown": 4}

    result = export_public_review(target, _report(tmp_path), _output(tmp_path), closed, feedback)

    written = target / DIAGNOSTICS_FILE
    assert result == {"written": True, "bytes": written.stat().st_size, "truncated": False}
    assert sorted(os.listdir(target)) == [DIAGNOSTICS_FILE]
    payload = json.loads(written.read_text())
    assert [item["id"] for item in payload["contract"]["criteria"]] == [item["id"] for item in CRITERIA]
    review = payload["public_review"]
    assert review["failing_criterion"] == {"index": 3, "id": "tests-run-after-change"}
    assert "suite was run after the edit" in review["unavailable_reason"]
    assert review["degradation"]["supplement_decision"] == "unavailable"
    assert review["lh_finished"] == closed
    assert payload["criteria"] == [
        {"index": 1, "outcome": "completed", "public_checks": 2},
        {"index": 2, "outcome": "completed", "public_checks": 1},
        {"index": 3, "outcome": "failing", "public_checks": None},
    ]
    assert payload["supplement"]["files"] == ["packages/core/src/usage.ts", "packages/core/test/usage.test.ts"]
    assert payload["partial_review_feedback"] == feedback


def test_no_evidence_command_or_file_content_reaches_the_file(tmp_path):
    target = tmp_path / "logs"
    target.mkdir()

    export_public_review(target, _report(tmp_path), _output(tmp_path), None, None)

    text = (target / DIAGNOSTICS_FILE).read_text()
    assert "EVIDENCE-MARKER-7c1e" not in text
    assert "secret_body" not in text
    assert "/etc/passwd" not in text and "outside.ts" not in text


def test_a_ready_review_counts_its_checks_per_criterion(tmp_path):
    checks = [{"id": "ac1-check1"}, {"id": "ac1-check2"}, {"id": "ac2-check1"}, {"id": "ac3-check1"}]
    report = _report(tmp_path, status="ready", checks=checks, degradation=None)
    target = tmp_path / "logs"
    target.mkdir()

    export_public_review(target, report, None, None, None)

    payload = json.loads((target / DIAGNOSTICS_FILE).read_text())
    assert [row["public_checks"] for row in payload["criteria"]] == [2, 1, 1]
    assert payload["public_review"]["failing_criterion"] is None


def test_an_oversized_payload_is_truncated_to_valid_json(tmp_path, monkeypatch):
    monkeypatch.setattr(public_review_export, "MAX_DIAGNOSTICS_BYTES", 4096)
    target = tmp_path / "logs"
    target.mkdir()
    huge = {"rows": ["x" * 1000 for _ in range(50)]}

    result = export_public_review(target, _report(tmp_path), _output(tmp_path), None, huge)

    data = (target / DIAGNOSTICS_FILE).read_bytes()
    payload = json.loads(data)
    assert result == {"written": True, "bytes": len(data), "truncated": True}
    assert len(data) <= 4096
    assert payload["partial_review_feedback"] is None
    assert "partial_review_feedback" in payload["truncated_sections"]
    # The contract and the reason survive: they are the last to go.
    assert payload["public_review"]["failing_criterion"]["id"] == "tests-run-after-change"


def test_every_section_but_the_schema_can_go_and_the_json_stays_valid():
    payload = {"schema": "s", "truncated_sections": [], "contract": {"criteria": [{"index": 1, "id": "a", "text": "t" * 5000}]},
               "public_review": {"x": "y" * 5000}, "criteria": [], "supplement": {}, "partial_review_feedback": None}

    data, truncated = bounded(payload, 300)

    assert truncated and len(data) <= 300
    assert json.loads(data)["contract"] is None


@pytest.mark.parametrize("failure", ["file-in-the-way", "missing-parent", "unserializable"])
def test_a_failed_write_is_reported_and_never_raised(tmp_path, failure):
    target = tmp_path / "logs"
    feedback = None
    if failure == "file-in-the-way":
        target.write_text("not a directory\n")
    elif failure == "missing-parent":
        target = tmp_path / "no" / "such" / "logs"
    else:
        target.mkdir()
        feedback = {"value": object()}

    result = export_public_review(target, _report(tmp_path), _output(tmp_path), None, feedback)

    assert result == {"written": False, "bytes": None, "truncated": False}
    assert not (tmp_path / "no").exists()
    if failure == "unserializable":
        assert os.listdir(target) == []


def test_a_missing_directory_whose_parent_exists_is_created(tmp_path):
    target = tmp_path / "agent"

    result = export_public_review(target, _report(tmp_path), None, None, None)

    assert result["written"] is True and (target / DIAGNOSTICS_FILE).is_file()


def test_an_incomplete_review_is_read_from_its_recovery_receipt_and_the_recorded_contract(tmp_path):
    """The failing runs never bind the suite: the receipt and the accepted contract record carry the facts."""
    report = tmp_path / "selection.json"
    report.write_text(json.dumps({"long_horizon": {"clarification_attempts": [
        {"status": "budget_exhausted", "recoverable": {
            "schema": "long-horizon/public-review-recovery/v1", "reason": "public_evidence_unavailable",
            "detail": "PublicEvidenceUnavailable: public-verification-ac1: no record of a test run after the edit",
            "completed_criteria": ["option-depends", "usage-shows-dependency"],
            "required_criteria": [item["id"] for item in CRITERIA],
            "completed_count": 2, "required_count": 3, "criterion_index": 3, "criterion_id": "tests-run-after-change",
            "phase": "generation", "stop_class": "evidence_unavailable", "cause": "evidence_unavailable",
            "supplement_decision": "unavailable", "supplement_attempts": 1, "supplement_new_files": 4,
            "degradation": {"reason": "public_evidence_unavailable", "detail": "older"},
        }},
    ]}}))
    root = tmp_path / "lh-out"
    native = root / "native"
    native.mkdir(parents=True)
    stale = {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": [{"id": "stale", "text": "s"}]}
    current = {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": CRITERIA}
    (native / "accepted-pact-goal-contract-0001.json").write_text(json.dumps({"value": stale}))
    (native / "accepted-pact-goal-contract-0004.json").write_text(json.dumps({"value": current}))
    target = tmp_path / "logs"
    target.mkdir()

    export_public_review(target, report, root, None, None)

    payload = json.loads((target / DIAGNOSTICS_FILE).read_text())
    review = payload["public_review"]
    assert review["source"] == "recovery"
    assert review["failing_criterion"] == {"index": 3, "id": "tests-run-after-change"}
    assert "test run after the edit" in review["unavailable_reason"]
    assert review["degradation"]["supplement_new_files"] == 4
    assert [row["outcome"] for row in payload["criteria"]] == ["completed", "completed", "failing"]
