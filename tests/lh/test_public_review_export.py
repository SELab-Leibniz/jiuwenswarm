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


def _lane(root: Path, name: str) -> Path:
    """One public criterion's native runner directory, as the planning runner lays it out."""
    lane = root / "session" / "native-attempts" / name
    lane.mkdir(parents=True)
    return lane


def _reviewed(lane: Path, criterion: dict, checks: int) -> None:
    """The lane's generation and review receipts and the reviewed criterion in its own store."""
    for sequence, stage in ((1, "public-verification-ac1"), (2, "public-verification-review-ac1")):
        (lane / f"public-stage-{stage}-{sequence:04d}.json").write_text(json.dumps({
            "schema": "jiuwenswarm/public-verification-stage/v1", "stage": stage, "status": "completed",
            "supplement_attempts": 0, "supplement_new_files": 0, "tool_calls": [{"result": EVIDENCE}],
        }))
    store = lane / "public-verification-checkpoints" / "identity"
    store.mkdir(parents=True)
    (store / (str(len(criterion["id"]) % 10) * 64 + ".json")).write_text(json.dumps({
        "schema": "jiuwenswarm/reviewed-public-criterion/v1", "status": "reviewed",
        "criterion": criterion,
        "value": {"status": "ready", "checks": [{"id": f"ac1-check{i}", "command": EVIDENCE} for i in range(checks)]},
    }))


def _unavailable_lane(lane: Path, *, status: str = "unavailable") -> None:
    (lane / "public-stage-public-verification-ac1-0001.json").write_text(json.dumps({
        "schema": "jiuwenswarm/public-verification-stage/v1", "stage": "public-verification-ac1",
        "status": status, "supplement_attempts": 1, "supplement_new_files": 3,
        "supplement": {"new_files": ["packages/core/src/usage.ts", "/etc/passwd", "../outside.ts"],
                       "delivered": [{"path": "packages/core/src/usage.ts", "content": EVIDENCE}]},
        "steps": [{"phase": "supplement", "new_files": ["packages/core/test/usage.test.ts"]}],
        "tool_calls": [{"name": "read_file", "result": EVIDENCE}],
        "inspected_paths": ["packages/core/src/usage.ts"],
    }))


def _output(tmp_path: Path) -> Path:
    """Two reviewed criteria, each on its own lane, and the failing criterion's lane."""
    root = tmp_path / "lh-out"
    _reviewed(_lane(root, "a"), CRITERIA[0], 2)
    _reviewed(_lane(root, "b"), CRITERIA[1], 1)
    _unavailable_lane(_lane(root, "c"))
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
    # A contract without kinds (every contract before they existed) is all behavior.
    assert payload["criteria"] == [
        {"index": 1, "id": "option-depends", "kind": "behavior", "outcome": "completed", "public_checks": 2},
        {"index": 2, "id": "usage-shows-dependency", "kind": "behavior", "outcome": "completed", "public_checks": 1},
        {"index": 3, "id": "tests-run-after-change", "kind": "behavior", "outcome": "failing", "public_checks": None},
    ]
    assert (review["waived_count"], review["waived_criteria"]) == (0, [])
    # Every stage receipt names its criterion; the one lane left unnamed is the failing criterion's.
    assert sorted({(row["criterion_index"], row["criterion_inferred"]) for row in payload["supplement"]["stages"]}) == [
        (1, False), (2, False), (3, True),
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


# -- the shapes of the first real runs (#49: delegation, jenkins-5316/5317 and 5321) ----------------

PLAN_CONTRACT = {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": [
    {"id": "plan-fulfilled", "text": "Fulfil every requirement and acceptance criterion in the accepted plan."}]}


def _goal(count: int, last: str) -> dict:
    criteria = [{"id": f"behavior-{index}", "text": f"Observable behavior {index}."} for index in range(1, count)]
    criteria.append({"id": last, "text": f"The criterion {last}."})
    return {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": criteria}


def _real_report(tmp_path: Path, goal: dict, *, index: int, completed: int, **receipt) -> Path:
    """No bound suite; the Work's own contract is the outer plan contract; the review's recovery receipt."""
    ids = [item["id"] for item in goal["acceptance_criteria"]]
    report = {
        "budget": {"work_inputs": {"contract": PLAN_CONTRACT}},
        "long_horizon": {"clarification_attempts": [{"status": "budget_exhausted", "recoverable": {
            "schema": "long-horizon/public-review-recovery/v1", "required_criteria": ids,
            "completed_criteria": [value for position, value in enumerate(ids, 1) if position != index][:completed],
            "completed_count": completed, "required_count": len(ids), "criterion_index": index,
            "criterion_id": "ac1", "phase": "generation", **receipt,
        }}]},
    }
    path = tmp_path / "selection.json"
    path.write_text(json.dumps(report))
    return path


def _planning(root: Path, name: str, payload: dict) -> None:
    folder = root / "session" / "completed-planning"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"binding-{name}.json").write_text(json.dumps({
        "schema": "long-horizon/completed-planning-stage/v1", "binding": "binding", "stage": name, "payload": payload,
    }))


def _diagnostics(tmp_path: Path, report: Path, root: Path) -> dict:
    target = tmp_path / "logs"
    target.mkdir()
    assert export_public_review(target, report, root, None, None)["written"] is True
    return json.loads((target / DIAGNOSTICS_FILE).read_text())


def test_a_delivery_criterion_left_unavailable_is_named_from_the_planning_checkpoint(tmp_path):
    """5316/5317: eight criteria; the last, branch-and-commit-delivery, ends unavailable after its supplement."""
    goal = _goal(8, "branch-and-commit-delivery")
    report = _real_report(
        tmp_path, goal, index=8, completed=7, reason="public_evidence_unavailable",
        stop_class="evidence_unavailable", supplement_decision="unavailable", supplement_attempts=1,
        detail="PublicEvidenceUnavailable: public-verification-ac1: a detached checkout cannot show the branch",
    )
    root = tmp_path / "lh-out"
    for position, criterion in enumerate(goal["acceptance_criteria"][:7], 1):
        _reviewed(_lane(root, f"lane-{position}"), criterion, 1)
    failing_lane = _lane(root, "lane-8")
    _unavailable_lane(failing_lane)
    _planning(root, "goal-contract", {"value": goal, "origin": None})
    _planning(root, "unavailable", {
        "schema": "long-horizon/public-criterion-unavailable/v1", "criterion": goal["acceptance_criteria"][7],
        "criterion_index": 8, "origin": {"native_root": str(failing_lane), "references": []},
    })

    payload = _diagnostics(tmp_path, report, root)

    assert [item["id"] for item in payload["contract"]["criteria"]] == [item["id"] for item in goal["acceptance_criteria"]]
    assert "plan-fulfilled" not in json.dumps(payload)
    assert payload["public_review"]["failing_criterion"] == {"index": 8, "id": "branch-and-commit-delivery"}
    assert [row["outcome"] for row in payload["criteria"]] == ["completed"] * 7 + ["failing"]
    assert {(row["criterion_index"], row["criterion_inferred"]) for row in payload["supplement"]["stages"]} == {
        (position, False) for position in range(1, 9)
    }
    failing_rows = [row for row in payload["supplement"]["stages"] if row["criterion_index"] == 8]
    assert [row["criterion_id"] for row in failing_rows] == ["branch-and-commit-delivery"]


@pytest.mark.parametrize("other_lane", [False, True], ids=["one-unnamed-lane", "two-unnamed-lanes"])
def test_a_repair_exhausted_criterion_is_named_from_the_recorded_contract(tmp_path, other_lane):
    """5321: nine criteria, 7 completed, criterion 4 ran out of artifact repairs; nothing durable names its lane."""
    goal = _goal(9, "behavior-final")
    report = _real_report(
        tmp_path, goal, index=4, completed=7, reason="native_repair_exhausted", stop_class="artifact_invalid",
        supplement_decision="not_evaluated", supplement_attempts=1,
        detail="SideCallBudgetExhausted: Public verifier repair budget exhausted",
    )
    root = tmp_path / "lh-out"
    contract_lane = _lane(root, "planner")
    (contract_lane / "accepted-pact-goal-contract-0003.json").write_text(json.dumps({"value": goal}))
    for position, criterion in enumerate(goal["acceptance_criteria"], 1):
        if position not in (4, 9):
            _reviewed(_lane(root, f"lane-{position}"), criterion, 2)
    _unavailable_lane(_lane(root, "lane-4"), status="suspended")
    if other_lane:
        _unavailable_lane(_lane(root, "lane-9"), status="failed")

    payload = _diagnostics(tmp_path, report, root)

    assert len(payload["contract"]["criteria"]) == 9
    assert payload["public_review"]["failing_criterion"] == {"index": 4, "id": "behavior-4"}
    assert payload["public_review"]["degradation"]["stop_class"] == "artifact_invalid"
    unnamed = [row for row in payload["supplement"]["stages"] if row["stage"] == "public-verification-ac1"
               and row["status"] in ("suspended", "failed")]
    if other_lane:
        # Two lanes nothing names: neither is guessed.
        assert {row["criterion_index"] for row in unnamed} == {None}
    else:
        assert [(row["criterion_index"], row["criterion_inferred"]) for row in unnamed] == [(4, True)]


def test_a_runtime_error_carries_the_controllers_failure_and_where_it_happened(tmp_path):
    """5501 (optique, pact_contract): no public review section; the failure text is what was missing."""
    report = tmp_path / "selection.json"
    report.write_text(json.dumps({
        "stop_reason": "runtime_error",
        "internal_failure": {"type": "RuntimeContractError", "reason": "runtime_error",
                             "detail": "check file must be a regular file in the saved candidate"},
        "budget": {"work_inputs": {"contract": PLAN_CONTRACT}, "calls": [
            {"role": "worker", "purpose": "implementation", "status": "completed", "detail": EVIDENCE},
            {"role": "reviewer", "purpose": "review", "status": "failed", "detail": EVIDENCE},
        ]},
        "long_horizon": {"phase": "p1_started"},
    }))
    target = tmp_path / "logs"
    target.mkdir()

    export_public_review(target, report, None, None, None)

    text = (target / DIAGNOSTICS_FILE).read_text()
    payload = json.loads(text)
    assert payload["internal_failure"] == {
        "type": "RuntimeContractError", "reason": "runtime_error",
        "detail": "check file must be a regular file in the saved candidate",
        "stop_reason": "runtime_error", "phase": "p1_started",
        "last_call": {"role": "reviewer", "purpose": "review", "status": "failed"},
    }
    assert payload["public_review"]["failing_criterion"] is None
    assert "plan-fulfilled" not in text and "EVIDENCE-MARKER-7c1e" not in text


def test_a_run_without_an_internal_failure_has_none(tmp_path):
    target = tmp_path / "logs"
    target.mkdir()

    export_public_review(target, _report(tmp_path), _output(tmp_path), None, None)

    assert json.loads((target / DIAGNOSTICS_FILE).read_text())["internal_failure"] is None


# -- delivery-workflow criteria the review waived ---------------------------------------------------

DELIVERY = {"id": "branch-and-commit-delivery", "text": "Work on a new branch from main and commit everything.",
            "kind": "delivery_workflow"}


def test_a_complete_review_shows_each_kind_and_the_waived_delivery_criterion(tmp_path):
    criteria = [*CRITERIA[:2], DELIVERY]
    checks = [{"id": "ac1-check1"}, {"id": "ac2-check1"}]
    report = tmp_path / "selection.json"
    report.write_text(json.dumps({"long_horizon": {"suite": {
        "goal_contract": {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": criteria},
        "public_verification": {
            "status": "ready", "requires_complete_review": True, "checks": checks,
            "waived_criteria": [{"criterion_index": 3, "criterion_id": DELIVERY["id"], "phase": "generation",
                                 "reason": "a detached checkout cannot show the branch"}],
        },
    }}}))

    payload = _diagnostics(tmp_path, report, None)

    assert [item["kind"] for item in payload["contract"]["criteria"]] == ["behavior", "behavior", "delivery_workflow"]
    assert [(row["kind"], row["outcome"], row["public_checks"]) for row in payload["criteria"]] == [
        ("behavior", "completed", 1), ("behavior", "completed", 1), ("delivery_workflow", "waived", None),
    ]
    review = payload["public_review"]
    assert (review["status"], review["waived_count"], review["waived_criteria"]) == ("ready", 1, [3])
    assert review["failing_criterion"] is None


def test_an_incomplete_review_names_its_waived_criterion_from_the_recovery_receipt(tmp_path):
    goal = _goal(4, "branch-and-commit-delivery")
    goal["acceptance_criteria"][3]["kind"] = "delivery_workflow"
    report = _real_report(
        tmp_path, goal, index=2, completed=2, reason="public_evidence_unavailable",
        stop_class="evidence_unavailable", waived_criteria=["branch-and-commit-delivery"], waived_count=1,
    )
    root = tmp_path / "lh-out"
    root.mkdir()
    _planning(root, "goal-contract", {"value": goal, "origin": None})

    payload = _diagnostics(tmp_path, report, root)

    assert [row["outcome"] for row in payload["criteria"]] == ["completed", "failing", "completed", "waived"]
    assert payload["criteria"][3]["kind"] == "delivery_workflow"
    assert (payload["public_review"]["waived_count"], payload["public_review"]["waived_criteria"]) == (1, [4])
    assert payload["public_review"]["failing_criterion"] == {"index": 2, "id": "behavior-2"}


def test_a_waiver_row_naming_no_criterion_of_the_contract_is_ignored(tmp_path):
    report = _report(
        tmp_path, status="ready", degradation=None,
        checks=[{"id": "ac1-check1"}, {"id": "ac2-check1"}, {"id": "ac3-check1"}],
        waived_criteria=[{"criterion_index": 9}, "x", {"criterion_index": True}],
    )

    payload = _diagnostics(tmp_path, report, None)

    assert payload["public_review"]["waived_criteria"] == []
    assert [row["outcome"] for row in payload["criteria"]] == ["completed"] * 3
