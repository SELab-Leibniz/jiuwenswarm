# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""End-to-end PACT loop against a fake child: no model is contacted."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.pact.config import ModelProfile, RunConfig
from jiuwenswarm.pact.controller import Controller
from jiuwenswarm.pact.loop import run_pact
from jiuwenswarm.pact.rlar import LEGACY_REVIEWER_MODE, RLAR_UPSTREAM_MODE

FAKE = Path(__file__).resolve().parent / "fake_child.py"


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = T\n\temail = t@e\n[init]\n\tdefaultBranch = main\n"
        "[commit]\n\tgpgsign = false\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_GLOBAL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repo(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    git(workspace, "init", "-q")
    (workspace / "main.py").write_text("value = 0\n")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "base")
    return workspace


@pytest.fixture
def harness(tmp_path, repo, monkeypatch):
    key = tmp_path / "key"
    key.write_text("sk-fake-unit-test-key")
    record = tmp_path / "invocations.json"
    script = tmp_path / "script.json"
    monkeypatch.setenv("PACT_FAKE_RECORD", str(record))
    monkeypatch.setenv("PACT_FAKE_SCRIPT", str(script))
    monkeypatch.setenv("PACT_FAKE_WORKSPACE", str(repo))

    def run(steps, *, mode=LEGACY_REVIEWER_MODE, rounds=6, seconds=600.0):
        script.write_text(json.dumps(steps))
        config = RunConfig(reviewer_mode=mode, duration_seconds=seconds, max_rounds=rounds,
                           profile=ModelProfile(key_file=key))
        outcome = run_pact(task_text="Implement the thing.", workspace=repo,
                           run_dir=tmp_path / "run", config=config,
                           command=[sys.executable, str(FAKE)])
        calls = json.loads(record.read_text()) if record.exists() else []
        return outcome, calls

    return run


def legacy_finish(reason="Verified by reading main.py and running the checks."):
    return json.dumps({"scope": "overall", "scopeAssessment": "sufficient",
                       "recommendation": "finish", "reason": reason,
                       "evidenceRefs": ["main.py"], "nextAction": "",
                       "remainingUncertainty": [], "stateProposals": []})


def legacy_needs_work(reason="main.py still returns a constant."):
    return json.dumps({"scope": "overall", "scopeAssessment": "needs_work",
                       "recommendation": "continue", "reason": reason,
                       "evidenceRefs": ["main.py:1"], "nextAction": "Implement the real behaviour.",
                       "remainingUncertainty": [], "stateProposals": []})


# --------------------------------------------------------------- happy paths

def test_legacy_finish_on_first_review_issues_a_receipt(harness, tmp_path):
    outcome, calls = harness([
        {"role": "worker", "output": "Implemented and tested."},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    assert outcome.status == "independently_reviewed"
    assert outcome.receipt_valid and outcome.rounds == 1 and outcome.reviews == 1
    assert [c["role"] for c in calls] == ["worker", "reviewer"]
    assert json.loads((tmp_path / "run" / "finish-receipt.json").read_text())["reviewer_mode"] == LEGACY_REVIEWER_MODE


def test_legacy_needs_work_feeds_the_reason_into_the_next_turn(harness, repo):
    outcome, calls = harness([
        {"role": "worker", "output": "Done.", "edit_source": {"main.py": "value = 1\n"}},
        {"role": "worker", "output": "Fixed it.", "edit_source": {"main.py": "value = 2\n"}},
        {"role": "reviewer", "output": legacy_needs_work()},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    assert outcome.status == "independently_reviewed" and outcome.reviews == 2
    second_worker = [c for c in calls if c["role"] == "worker"][1]
    text = second_worker["request"]["input"]
    assert text.startswith("PACT overall review: main.py still returns a constant.")
    assert "Next action: Implement the real behaviour." in text
    assert "Worker claims do not approve completion." in text


def test_worker_keeps_one_session_and_each_reviewer_is_fresh(harness):
    """The first turn creates the session by omission; later turns reuse its id.

    The Runtime rejects an id it has never seen (SESSION_NOT_FOUND), so inventing
    one would fail every run.
    """
    _, calls = harness([
        {"role": "worker", "output": "Done.", "edit_source": {"main.py": "value = 1\n"}},
        {"role": "worker", "output": "Again.", "edit_source": {"main.py": "value = 2\n"}},
        {"role": "reviewer", "output": legacy_needs_work()},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    workers = [c["request"] for c in calls if c["role"] == "worker"]
    assert len(workers) == 2
    assert "session_id" not in workers[0]
    assert workers[1]["session_id"]  # the id the first turn's result returned
    for call in (c for c in calls if c["role"] == "reviewer"):
        assert "session_id" not in call["request"]


def test_rlar_relays_notes_verbatim_and_finishes_on_done(harness):
    notes = 'Not done. Fix `main.py:1`.\n"quoted", 中文, and a trailing newline.\n'
    outcome, calls = harness([
        {"role": "worker", "output": "Done.", "edit_source": {"main.py": "value = 1\n"}},
        {"role": "worker", "output": "Fixed.", "edit_source": {"main.py": "value = 2\n"}},
        {"role": "reviewer", "output_json": {"done": False, "notes": notes}},
        {"role": "reviewer", "output_json": {"done": True, "notes": "Built and checked."}},
    ], mode=RLAR_UPSTREAM_MODE)
    assert outcome.status == "independently_reviewed"
    assert outcome.reviewer_completion_notes == "Built and checked."
    second_worker = [c for c in calls if c["role"] == "worker"][1]
    assert second_worker["request"]["input"] == notes  # byte-for-byte, not truncated


def test_upstream_reviewer_gets_plain_text_schema_and_review_notes(harness):
    _, calls = harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output_json": {"done": True, "notes": "ok"}},
    ], mode=RLAR_UPSTREAM_MODE)
    request = next(c["request"] for c in calls if c["role"] == "reviewer")
    text = request["input"]
    assert text.startswith("You are a meticulous reviewer")
    assert "<agent_said>\nDone.\n</agent_said>" in text
    for leaked in ("review_packet", "previous_review", "snapshot_workspace", "review_time_limit"):
        assert leaked not in text
    assert request["output_schema"]["required"] == ["done", "notes"]
    # review-notes travels as the Reviewer's own instructions: a named skill does
    # not resolve from the packaged library, so it would silently vanish.
    instructions = request["agent"]["instructions"]
    assert instructions.startswith("---\nname: review-notes")
    assert "work that only looks done" in instructions
    assert "skills" not in request


def test_reviewer_is_denied_every_edit_tool(harness):
    _, calls = harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    request = next(c["request"] for c in calls if c["role"] == "reviewer")
    tools = request["permissions"]["tools"]
    # jiuwenswarm's own tool names; Claude Code's Edit/Write match nothing here.
    assert tools["write_file"] == "deny" and tools["edit_file"] == "deny"
    assert tools["apply_patch"] == "deny" and tools["delete_file"] == "deny"
    assert set(tools.values()) == {"deny"}
    assert "Write" not in tools


def test_children_get_the_connection_by_environment_only(harness, tmp_path):
    outcome, calls = harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    assert outcome.receipt_valid
    for call in calls:
        assert call["has_key"] is True  # the key arrives in the child env
    # Nothing under the run directory may contain the key or a models config.
    for path in (tmp_path / "run").rglob("*"):
        if path.is_file():
            assert "sk-fake-unit-test-key" not in path.read_text(errors="replace")
    assert not (tmp_path / "run" / "model-config").exists()


# ----------------------------------------------------------------- bad paths

def test_malformed_verdict_retries_once_then_fails_the_review(harness, tmp_path):
    outcome, calls = harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output": "I think it looks fine, no JSON here."},
        {"role": "reviewer", "output": "Still no JSON."},
    ])
    assert not outcome.receipt_valid
    assert outcome.stop_reason == "review_attempts_exhausted"
    assert len([c for c in calls if c["role"] == "reviewer"]) == 2
    state = json.loads((tmp_path / "run" / "state.json").read_text())
    assert state["phase"] == "review_failed"
    record = state["reviews"][state["last_review_id"]]
    assert len(record["attempts"]) == 2 and record["status"] == "failed"


def test_saved_reviewer_output_survives_a_parse_failure(harness, tmp_path):
    harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output": "unparseable"},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    saved = list((tmp_path / "run" / "reviews").glob("*/attempt-01/reviewer-output.txt"))
    assert saved and saved[0].read_text() == "unparseable"


def test_no_progress_halts_after_three_identical_rounds(harness):
    outcome, calls = harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output": legacy_needs_work()},
    ], rounds=8)
    assert outcome.status == "no_progress"
    # The first review runs; later identical rounds reuse its cached decision.
    assert len([c for c in calls if c["role"] == "reviewer"]) == 1


def test_receipt_is_bound_to_the_candidate_and_dies_with_a_later_edit(harness, repo, tmp_path):
    outcome, _ = harness([
        {"role": "worker", "output": "Done."},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    assert outcome.receipt_valid
    controller = Controller(tmp_path / "run", repo)
    assert controller.receipt_is_valid()
    (repo / "main.py").write_text("value = 42\n")
    assert not controller.receipt_is_valid()


def test_worker_failure_is_not_a_reviewable_candidate(harness):
    outcome, calls = harness([
        {"role": "worker", "output": "crashed", "exit_code": 1},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    assert outcome.status == "worker_turn_failed"
    assert not any(c["role"] == "reviewer" for c in calls)


def test_expired_budget_halts_without_calling_a_reviewer(harness):
    outcome, calls = harness([
        {"role": "worker", "output": "Done.", "sleep": 0.3},
        {"role": "reviewer", "output": legacy_finish()},
    ], seconds=0.25)
    assert outcome.status == "worker_timeout" and outcome.rounds == 0
    assert calls == []  # too little budget to start even the worker


def test_tool_events_become_evidence_including_failed_checks(harness, tmp_path):
    def result(call_id, status, command):
        return {"event_type": "chat.tool_result",
                "payload": {"tool": {"call_id": call_id, "name": "Bash",
                                     "arguments": {"command": command},
                                     "status": status, "result": {"stdout": command}}}}

    harness([
        {"role": "worker", "output": "Done.",
         "events": [result("a", "completed", "pytest -q"),
                    result("b", "failed", "pytest -q tests/test_new.py"),
                    result("c", "started", "pytest -q")]},
        {"role": "reviewer", "output": legacy_finish()},
    ])
    state = json.loads((tmp_path / "run" / "state.json").read_text())
    # Two finished calls count; the merely started one does not.
    assert state["worker_evidence_cursor"] == 2
    assert state["review_evidence_cursor"] == 2
