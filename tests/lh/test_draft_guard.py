"""Behavioral comparisons must not convert missing evidence into regressions."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.lh.draft_guard import DraftGuard
from jiuwenswarm.pact_core.runtime.types import CandidateRef, VerificationEvidence


def checked(tmp_path: Path, key: str, codes: tuple[int | None, ...]) -> VerificationEvidence:
    path = tmp_path / key
    path.write_text(key)
    candidate = CandidateRef("work", tmp_path / (key + "-snapshot"), key, "tree-" + key)
    rows = tuple({
        "name": f"suite-c{i}",
        "source": "derived",
        "command": f'python -c "assert answer({i})"',
        "fingerprint": str(i) * 64,
        "status": "passed" if code == 0 else "failed",
        "exit_code": code,
        "stdout_tail": "",
        "stderr_tail": "AssertionError" if code == 1 else "",
    } for i, code in enumerate(codes))
    return VerificationEvidence(path, candidate, "passed" if all(c == 0 for c in codes) else "failed",
                                None, None, "", "", rows)


@pytest.mark.parametrize("codes,keep", [
    ((1, 1), True), ((0, 1), False), ((1, 0), False), ((0, 0), False), ((None, 1), False),
    ((1,), False), ((1, 1, 0), False),
])
def test_only_strict_measured_regression_prefers_draft(tmp_path, codes, keep):
    guard = DraftGuard.capture(checked(tmp_path, "p0", (0, 1)), 1)
    current = checked(tmp_path, "p1", codes)
    assert (guard.compare(current, current.candidate)["reason"] == "strict_regression") is keep


@pytest.mark.parametrize("change", [
    {"command": "false"}, {"fingerprint": "changed"}, {"stderr_tail": "ModuleNotFoundError: missing dependency"},
    {"name": "suite-c1"}, {"status": "passed"}, {"source": "owner"},
])
def test_changed_method_bad_receipt_or_setup_error_cannot_vote(tmp_path, change):
    guard = DraftGuard.capture(checked(tmp_path, "p0", (0, 1)), 1)
    current = checked(tmp_path, "p1", (1, 1))
    current.check_results[0].update(change)
    assert guard.compare(current, current.candidate)["reason"] == "not_comparable"


def test_guard_rejects_wrong_checkpoint_and_altered_artifact(tmp_path):
    first = checked(tmp_path, "p0", (0,))
    guard = DraftGuard.capture(first, 1)
    current = checked(tmp_path, "p1", (1,))
    assert guard.compare(None, current.candidate)["reason"] == "not_comparable"
    assert guard.compare(current, replace(current.candidate, checkpoint="later"))["reason"] == "not_comparable"
    assert guard.compare(current, replace(current.candidate, work_id="elsewhere"))["reason"] == "not_comparable"
    first.artifact.write_text("changed")
    assert guard.compare(current, current.candidate)["reason"] == "not_comparable"


def test_reuse_requires_identical_revision_checkpoint_definition_and_intact_proof(tmp_path):
    guard = DraftGuard.capture(checked(tmp_path, "p0", (0, 1)), 1)
    current = checked(tmp_path, "p1", (1, 1))
    state = SimpleNamespace(
        verification=current, candidate=current.candidate, contract_revision=1,
        checks=[dict(row, disposition="pending") for row in current.check_results],
    )
    guard.observe(state)
    state.verification = None
    state.checks[0]["disposition"] = "admitted"
    assert guard.at_export(state)["reason"] == "strict_regression"
    state.contract_revision = 2
    assert guard.at_export(state)["reason"] == "not_comparable"
    state.contract_revision = 1
    state.checks[0]["disposition"] = "suspended"
    assert guard.at_export(state)["reason"] == "not_comparable"
    state.checks[0]["disposition"] = "pending"
    state.candidate = replace(current.candidate, checkpoint="later")
    assert guard.at_export(state)["reason"] == "not_comparable"
    state.candidate = current.candidate
    current.artifact.write_text("altered")
    assert guard.at_export(state)["reason"] == "not_comparable"
    state.verification = current
    assert guard.at_export(state)["reason"] == "not_comparable"
