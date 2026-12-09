# Copyright (c) 2026 Chrys. All rights reserved.

"""Focused controls for what a public check's own run proves, and for its baseline.

These tests build no Work and call no model. They run the frozen diagnosis
module against real unittest/pytest/Node output where the runner is available,
and they drive the production baseline entry through Core's ``run_verification``
on real sealed commits in real Git worktrees.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.lh import baseline_check
from jiuwenswarm.lh import verification_diagnosis as diagnosis


def _git(*args: str, cwd: Path) -> str:
    environment = os.environ.copy()
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _repository(root: Path, name: str, files: dict[str, str]) -> tuple[Path, str, str]:
    """A real repository with one commit: its path, that commit and its tree."""
    workspace = root / name
    workspace.mkdir(parents=True)
    _git("init", "--quiet", "-b", "main", cwd=workspace)
    for relative, text in files.items():
        path = workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git("add", "--all", "--force", cwd=workspace)
    _git(
        "-c", "user.name=test", "-c", "user.email=test@example.invalid",
        "commit", "--quiet", "--no-gpg-sign", "-m", "frozen", cwd=workspace,
    )
    commit = _git("rev-parse", "HEAD", cwd=workspace)
    return workspace, commit, _git("rev-parse", "HEAD^{tree}", cwd=workspace)


def _definition(command: str, name: str = "suite-check1", **extra: object) -> dict[str, object]:
    return {"name": name, "source": "derived", "command": command, "fingerprint": "f" * 64, **extra}


def _wrapped_argv() -> list[str]:
    """The words Core launches for a wrapped check run, as the wrapper builds them."""
    from jiuwenswarm.pact_core.runtime import check_runner

    runner = Path(check_runner.__file__)
    wrapper = Path(baseline_check.__file__).with_name("check_prerequisites.py")
    return [sys.executable, "-I", str(wrapper), str(runner), "<manifest>", "<digest>"]


def _observation(definitions: list[dict[str, object]], **extra: object) -> dict[str, object]:
    """One run's identity in the shape ``candidate_observation`` returns."""
    return {
        "argv": _wrapped_argv(),
        "manifest_slot": 4,
        "checks": definitions,
        "checks_fingerprint": "c" * 64,
        "rows": {str(row["name"]): {} for row in definitions},
        **extra,
    }


def _run_side(
    root: Path,
    workspace: Path,
    commit: str,
    tree: str,
    definitions: list[dict[str, object]],
    *,
    name: str,
    deadline: float | None = None,
    dependency: Path | None = None,
):
    """One real run of these definitions on one sealed commit, through Core's verifier."""
    return baseline_check.run(
        workspace=workspace,
        worktree_root=root / "worktrees",
        baseline_commit=commit,
        expected_tree=tree,
        candidate=_observation(definitions),
        dependency_input=dependency,
        destination=root / f"side-{name}-{time.monotonic_ns()}",
        deadline=deadline,
    )


def _row(command: str, output: str, code: int, *, stderr: bool = False) -> dict[str, object]:
    return {
        "name": "suite-check1",
        "source": "derived",
        "command": command,
        "fingerprint": "f" * 64,
        "status": "passed" if code == 0 else "failed",
        "exit_code": code,
        "stdout_tail": "" if stderr else output,
        "stderr_tail": output if stderr else "",
    }


def _assertion(exit_code: int = 1, text: str = "AssertionError: 1 != 2") -> dict[str, object]:
    return {
        "stage": "assertions",
        "exit_code": exit_code,
        "framework_started": True,
        "collection": "completed",
        "tests_executed": 1,
        "assertion_executed": True,
        "test_evidence": True,
        "empty": False,
        "first_cause": text,
        "final_summary": text,
    }


def _startup() -> dict[str, object]:
    return {
        "stage": "collection",
        "exit_code": 1,
        "framework_started": False,
        "collection": "failed",
        "tests_executed": 0,
        "assertion_executed": False,
        "test_evidence": False,
        "empty": True,
        "first_cause": "ModuleNotFoundError: No module named 'missing'",
        "final_summary": "ModuleNotFoundError: No module named 'missing'",
    }


# -- native runner phases ---------------------------------------------------


def test_pytest_collection_error_is_not_an_assertion(tmp_path):
    (tmp_path / "test_bad.py").write_text("import missing_module_xyz\n\ndef test_ok():\n    assert True\n")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_bad.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode != 0
    row = _row("python3 -m pytest -q", result.stdout + result.stderr, result.returncode)
    parked = diagnosis.evidence(row, "python3 -m pytest -q")
    assert parked["collection"] == "failed"
    assert parked["stage"] == "collection"
    assert parked["test_evidence"] is False
    assert diagnosis.result_for(row, "python3 -m pytest -q") == "unknown"


def test_pytest_partial_skip_and_pass_is_a_pass(tmp_path):
    (tmp_path / "test_mix.py").write_text(
        "import pytest\n\ndef test_pass():\n    assert True\n\n@pytest.mark.skip(reason='later')\ndef test_skip():\n    assert False\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_mix.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    row = _row("python3 -m pytest -q", result.stdout + result.stderr, 0)
    parked = diagnosis.evidence(row, "python3 -m pytest -q")
    assert parked["tests_passed"] == 1
    assert parked["tests_skipped"] == 1
    # The skipped test was reported but never executed.
    assert (parked["tests_reported"], parked["tests_executed"]) == (2, 1)
    assert parked["assertion_executed"] is False
    assert diagnosis.result_for(row, "python3 -m pytest -q") == "passed"


def test_pytest_all_skipped_is_unknown_not_passed(tmp_path):
    (tmp_path / "test_skip.py").write_text(
        "import pytest\n\n@pytest.mark.skip(reason='later')\ndef test_skip():\n    assert True\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_skip.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    row = _row("python3 -m pytest -q", result.stdout + result.stderr, 0)
    parked = diagnosis.evidence(row, "python3 -m pytest -q")
    assert parked["empty"] is True
    assert (parked["tests_reported"], parked["tests_executed"]) == (1, 0)
    assert diagnosis.result_for(row, "python3 -m pytest -q") == "unknown"


def test_pytest_real_assertion_is_attributed(tmp_path):
    (tmp_path / "test_fail.py").write_text("def test_fail():\n    assert 1 == 2\n")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_fail.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 1
    row = _row("python3 -m pytest -q", result.stdout + result.stderr, 1)
    parked = diagnosis.evidence(row, "python3 -m pytest -q")
    assert parked["stage"] == "assertions"
    assert parked["tests_failed"] == 1
    assert diagnosis.result_for(row, "python3 -m pytest -q") == "failed"


def test_unittest_import_loader_is_not_a_test(tmp_path):
    (tmp_path / "test_bad.py").write_text("import missing_module_xyz\n")
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tmp_path), "-p", "test_*.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode != 0
    row = _row("python3 -m unittest discover", result.stdout + result.stderr, result.returncode)
    parked = diagnosis.evidence(row, "python3 -m unittest discover")
    assert parked["collection"] == "failed"
    assert parked["loader_error"] is True
    assert parked["tests_executed"] == 0
    assert diagnosis.result_for(row, "python3 -m unittest discover") == "unknown"


def test_unittest_real_failure_is_an_assertion(tmp_path):
    (tmp_path / "test_fail.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n    def test_fail(self):\n        self.assertEqual(1, 2)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tmp_path), "-p", "test_*.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 1
    row = _row("python3 -m unittest discover", result.stdout + result.stderr, 1)
    parked = diagnosis.evidence(row, "python3 -m unittest discover")
    assert parked["stage"] == "assertions"
    assert parked["test_failed"] is True
    assert diagnosis.result_for(row, "python3 -m unittest discover") == "failed"


def test_unittest_setup_error_is_not_an_assertion(tmp_path):
    (tmp_path / "test_error.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n"
        "    def setUp(self):\n        raise RuntimeError('no fixture')\n"
        "    def test_never(self):\n        self.assertEqual(1, 2)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tmp_path), "-p", "test_*.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 1
    row = _row("python3 -m unittest discover", result.stdout + result.stderr, 1)
    parked = diagnosis.evidence(row, "python3 -m unittest discover")
    assert parked["assertion_executed"] is False
    assert parked["empty"] is True
    assert diagnosis.result_for(row, "python3 -m unittest discover") == "unknown"


def test_unittest_all_skipped_executes_no_test(tmp_path):
    (tmp_path / "test_skip.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n"
        "    @unittest.skip('later')\n    def test_skip(self):\n        self.assertEqual(1, 2)\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tmp_path), "-p", "test_*.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    row = _row("python3 -m unittest discover", result.stdout + result.stderr, 0)
    parked = diagnosis.evidence(row, "python3 -m unittest discover")
    assert (parked["tests_reported"], parked["tests_executed"], parked["tests_skipped"]) == (1, 0, 1)
    assert diagnosis.result_for(row, "python3 -m unittest discover") == "unknown"


def test_node_test_counts_parse_and_fail(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    (tmp_path / "a.test.js").write_text(
        "const test = require('node:test');\n"
        "const assert = require('node:assert');\n"
        "test('passes', () => assert.equal(1, 1));\n"
        "test('skips', { skip: true }, () => assert.equal(1, 2));\n"
        "test('fails', () => assert.equal(1, 2));\n"
    )
    result = subprocess.run([node, "--test"], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0
    row = _row("node --test", result.stdout + result.stderr, result.returncode)
    parked = diagnosis.evidence(row, "node --test")
    # Three tests reported, one of them skipped: two executed.
    assert parked["tests_reported"] == 3
    assert parked["tests_executed"] == 2
    assert parked["tests_passed"] == 1
    assert parked["tests_failed"] == 1
    assert parked["tests_skipped"] == 1
    assert parked["stage"] == "assertions"
    assert diagnosis.result_for(row, "node --test") == "failed"


def test_jest_suite_failure_and_zero_tests_are_not_assertions():
    suite = "FAIL tests/x.test.js\n  Test suite failed to run\n\n  Cannot find module 'x'\n"
    suite_row = _row("jest", suite, 1, stderr=True)
    parked = diagnosis.evidence(suite_row, "jest")
    assert parked["collection"] == "failed"
    assert parked["stage"] == "collection"
    assert diagnosis.result_for(suite_row, "jest") == "unknown"

    zero = "Tests:       0 total\nSnapshots:   0 total\nTime:        0.1 s\n"
    zero_row = _row("jest", zero, 1)
    parked = diagnosis.evidence(zero_row, "jest")
    assert parked["tests_executed"] == 0
    assert parked["empty"] is True
    assert diagnosis.result_for(zero_row, "jest") == "unknown"


def test_log_words_do_not_fake_an_execution():
    command = "python3 diagnose.py"
    output = "FAILED to connect\nskip this line\nassertion helper unavailable\n"
    row = _row(command, output, 1, stderr=True)
    parked = diagnosis.evidence(row, command)
    assert parked["stage"] == "shell"
    assert parked["test_evidence"] is False
    assert diagnosis.result_for(row, command) == "unknown"


# -- comparison ordering and provenance -------------------------------------


def _compare(
    candidate_state: dict[str, object],
    baseline_state: dict[str, object],
    *,
    provenance: str | None = None,
    candidate_row: dict[str, object] | None = None,
    baseline_row: dict[str, object] | None = None,
):
    candidate_row = candidate_row or {"exit_code": 1, "stdout_tail": "same", "stderr_tail": ""}
    baseline_row = baseline_row or {"exit_code": 1, "stdout_tail": "same", "stderr_tail": ""}
    return diagnosis.compare(
        candidate_row,
        candidate_state,
        baseline_row,
        baseline_state,
        command="python3 -m pytest",
        command_equal=True,
        cwd_equal=True,
        environment_equal=True,
        runner_equal=True,
        provenance=provenance,
    )


def test_same_baseline_assertion_is_preexisting_for_existing_public_check():
    record = _compare(_assertion(), _assertion(), provenance="existing_public")
    assert record["comparable"] is True
    assert record["attribution"] == "preexisting"


def test_same_baseline_assertion_is_a_requirement_failure_for_a_new_check():
    record = _compare(_assertion(), _assertion(), provenance="new_requirement")
    assert record["attribution"] == "candidate_assertion"
    assert record["reason"] == "new_requirement_assertion_failed"


def test_same_baseline_assertion_without_provenance_is_unknown():
    record = _compare(_assertion(), _assertion())
    assert record["attribution"] == "unknown"
    assert record["reason"] == "same_assertion_but_check_provenance_unknown"


def test_baseline_reached_tests_candidate_did_not_is_startup():
    record = _compare(_startup(), _assertion())
    assert record["attribution"] == "candidate_startup"


def test_both_stopped_before_tests_at_the_same_symptom_is_not_candidate():
    record = _compare(
        _startup(),
        _startup(),
        candidate_row={"exit_code": 1, "stdout_tail": "", "stderr_tail": "No module named 'missing'"},
        baseline_row={"exit_code": 1, "stdout_tail": "", "stderr_tail": "No module named 'missing'"},
    )
    assert record["attribution"] in ("environment", "method")


def test_both_stopped_before_tests_differently_is_unknown():
    record = _compare(
        _startup(),
        _startup(),
        candidate_row={"exit_code": 1, "stdout_tail": "", "stderr_tail": "No module named 'a'"},
        baseline_row={"exit_code": 1, "stdout_tail": "", "stderr_tail": "No module named 'b'"},
    )
    assert record["attribution"] == "unknown"


def test_different_assertion_symptom_is_candidate_assertion():
    record = _compare(
        _assertion(),
        _assertion(),
        provenance="existing_public",
        candidate_row={"exit_code": 1, "stdout_tail": "assert 1 == 3", "stderr_tail": ""},
        baseline_row={"exit_code": 1, "stdout_tail": "assert 1 == 2", "stderr_tail": ""},
    )
    assert record["attribution"] == "candidate_assertion"


def test_dependency_binding_mismatch_blocks_comparison():
    record = diagnosis.compare(
        {"exit_code": 1, "stdout_tail": "same", "stderr_tail": ""},
        _assertion(),
        {"exit_code": 1, "stdout_tail": "same", "stderr_tail": ""},
        _assertion(),
        command="python3 -m pytest",
        command_equal=True,
        cwd_equal=True,
        environment_equal=True,
        runner_equal=True,
        dependency_equal=False,
        provenance="existing_public",
    )
    assert record["comparable"] is False
    assert record["attribution"] == "unknown"


# -- the production baseline, on real sealed commits ------------------------


CHECK = "python3 check.py"


def test_baseline_runs_the_sealed_commit_in_a_real_worktree_and_leaves_nothing(tmp_path):
    workspace, commit, tree = _repository(
        tmp_path,
        "workspace",
        {"check.py": "from pathlib import Path\nPath('written-by-check').write_text('ran')\nprint('ok')\n"},
    )
    record = _run_side(tmp_path, workspace, commit, tree, [_definition(CHECK)], name="only")

    assert record["status"] == "completed", record.get("reason")
    assert record["rows"]["suite-check1"]["status"] == "passed"
    # The original workspace is untouched and the private checkout is gone.
    assert (workspace / "written-by-check").exists() is False
    assert Path(record["workspace"]).exists() is False
    assert Path(record["workspace_root"]).exists() is False
    assert Path(record["result"]).is_file() and Path(record["verification"]).is_file()
    identity = record["identity"]
    assert identity["checkpoint"] == commit and identity["tree"] == tree
    launch = record["launches"]["suite-check1"]
    # The check ran in a clean checkout detached at the commit the manifest named.
    assert launch["cwd_sealed"] is True and launch["process_started"] is True
    assert launch["checkout_commit"] == commit
    assert launch["roles_bound"] is True
    assert sorted(launch["roles"]) == ["PACT_LOOP_DIR", "PACT_PATCH_PATH", "PACT_ROUND"]
    assert "PATH" in launch["configuration"]
    # No value of the environment is in the receipt.
    assert os.environ["PATH"] not in json.dumps(launch)


def test_two_runs_of_the_same_command_are_comparable_by_their_own_receipts(tmp_path):
    workspace, commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    definitions = [_definition(CHECK)]
    left = _run_side(tmp_path, workspace, commit, tree, definitions, name="left")
    right = _run_side(tmp_path, workspace, commit, tree, definitions, name="right")

    assert left["status"] == right["status"] == "completed"
    facts = diagnosis.comparison_inputs_equal(
        baseline_check.check_identity(left["identity"], "suite-check1"),
        baseline_check.check_identity(right["identity"], "suite-check1"),
    )
    assert all(facts.values()), facts
    # Two private runs, two start directories, one launch contract.
    assert left["launches"]["suite-check1"]["cwd"] != right["launches"]["suite-check1"]["cwd"]


def test_a_changed_configuration_value_of_the_same_name_is_not_comparable(tmp_path, monkeypatch):
    workspace, commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    definitions = [_definition(CHECK)]
    left = _run_side(tmp_path, workspace, commit, tree, definitions, name="left")
    # The same variable names, one non-secret value changed: the two runs did
    # not look for their tools in the same places.
    extra = tmp_path / "extra-bin"
    extra.mkdir()
    monkeypatch.setenv("PATH", f"{os.environ['PATH']}:{extra}")
    right = _run_side(tmp_path, workspace, commit, tree, definitions, name="right")

    assert left["status"] == right["status"] == "completed"
    mine = baseline_check.check_identity(left["identity"], "suite-check1")
    theirs = baseline_check.check_identity(right["identity"], "suite-check1")
    facts = diagnosis.comparison_inputs_equal(mine, theirs)
    assert facts["environment"] is False
    assert mine["launch"]["environment_sha256"] == theirs["launch"]["environment_sha256"]
    assert mine["launch"]["configuration"]["PATH"] != theirs["launch"]["configuration"]["PATH"]
    comparison = diagnosis.compare(
        left["rows"]["suite-check1"],
        _assertion(),
        right["rows"]["suite-check1"],
        _assertion(),
        command=CHECK,
        command_equal=facts["command"],
        cwd_equal=facts["cwd"],
        environment_equal=facts["environment"],
        runner_equal=facts["runner"],
        dependency_equal=facts["dependency"],
    )
    assert (comparison["comparable"], comparison["attribution"]) == (False, "unknown")


def test_a_check_that_never_started_has_no_launch_and_no_comparison(tmp_path):
    # The runner stops before a command whose own definition file is not the one
    # it was registered for. Nothing started, so no other check's receipt and no
    # earlier state of the checkout says where this one would have run.
    workspace, commit, tree = _repository(
        tmp_path, "workspace", {"check.py": "print('ok')\n", "pinned.py": "print('pinned')\n"},
    )
    pinned = _definition(CHECK, files={"pinned.py": "0" * 64})
    record = _run_side(tmp_path, workspace, commit, tree, [pinned], name="pinned")

    assert record["status"] == "completed", record.get("reason")
    row = record["rows"]["suite-check1"]
    assert row["exit_code"] is None and "definition_changed" in row["stderr_tail"]
    assert baseline_check.launch_of(row) is None
    assert record["launches"]["suite-check1"] is None
    facts = diagnosis.comparison_inputs_equal(
        baseline_check.check_identity(record["identity"], "suite-check1"),
        baseline_check.check_identity(record["identity"], "suite-check1"),
    )
    assert facts["cwd"] is False and facts["environment"] is False


def test_a_supplied_check_ahead_of_the_compared_one_must_match_on_both_sides(tmp_path):
    workspace, commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    supplied = {"name": "public-1", "source": "supplied", "command": "python3 -c 'pass'", "fingerprint": None}
    alone = [_definition(CHECK)]
    after = [supplied, _definition(CHECK)]
    left = _run_side(tmp_path, workspace, commit, tree, alone, name="alone")
    right = _run_side(tmp_path, workspace, commit, tree, after, name="after")

    assert left["status"] == right["status"] == "completed"
    assert left["launches"]["suite-check1"]["supplied_ahead"] == 0
    assert right["launches"]["suite-check1"]["supplied_ahead"] == 1
    facts = diagnosis.comparison_inputs_equal(
        baseline_check.check_identity(left["identity"], "suite-check1"),
        baseline_check.check_identity(right["identity"], "suite-check1"),
    )
    assert facts["environment"] is False


def test_two_unreadable_dependency_captures_are_not_equivalent(tmp_path):
    missing = tmp_path / "no-capture"
    identity = baseline_check.dependency_identity(missing)
    assert identity == {"status": "unavailable"}
    left = {"dependency": identity, "handoff": None, "launch": {}, "definitions_sha256": "a"}
    assert diagnosis.comparison_inputs_equal(left, dict(left))["dependency"] is False
    # No capture at all on either side is the same condition.
    none = {"dependency": None, "handoff": None, "launch": {}, "definitions_sha256": "a"}
    assert diagnosis.comparison_inputs_equal(none, dict(none))["dependency"] is True
    # The same capture handed over on one side only is not the same condition.
    bound = {"dependency": {"status": "bound", "manifest_sha256": "b"}, "launch": {}, "definitions_sha256": "a"}
    assert diagnosis.comparison_inputs_equal(
        {**bound, "handoff": "materialized"}, {**bound, "handoff": "skipped"}
    )["dependency"] is False
    assert diagnosis.comparison_inputs_equal(
        {**bound, "handoff": "materialized"}, {**bound, "handoff": "materialized"}
    )["dependency"] is True


def test_a_frozen_record_that_does_not_match_the_repository_runs_nothing(tmp_path):
    workspace, commit, _tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    record = _run_side(tmp_path, workspace, commit, "f" * 40, [_definition(CHECK)], name="unbound")
    assert record["status"] == "unavailable"
    assert record["reason"] == "baseline_tree_not_bound"
    assert record["rows"] == {}


def test_an_unknown_commit_runs_nothing(tmp_path):
    workspace, _commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    record = _run_side(tmp_path, workspace, "0" * 40, tree, [_definition(CHECK)], name="absent")
    assert record["status"] == "unavailable"
    assert record["reason"] == "baseline_checkpoint_unreadable"


def test_expired_budget_starts_no_baseline_work(tmp_path):
    workspace, commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    record = _run_side(
        tmp_path, workspace, commit, tree, [_definition(CHECK)], name="late", deadline=time.time() - 1,
    )
    assert record["status"] == "timeout"
    assert record["reason"] == "baseline_deadline_reached"
    assert record["rows"] == {}


def test_candidate_only_startup_failure_is_attributed_to_the_candidate(tmp_path):
    passing, good, good_tree = _repository(tmp_path, "passing", {"check.py": "print('ok')\n"})
    broken, bad, bad_tree = _repository(tmp_path, "broken", {"check.py": "import missing_module_xyz\n"})
    definitions = [_definition(CHECK)]
    baseline = _run_side(tmp_path, passing, good, good_tree, definitions, name="baseline")
    candidate = _run_side(tmp_path, broken, bad, bad_tree, definitions, name="candidate")

    assert baseline["rows"]["suite-check1"]["status"] == "passed"
    assert candidate["rows"]["suite-check1"]["status"] == "failed"
    facts = diagnosis.comparison_inputs_equal(
        baseline_check.check_identity(candidate["identity"], "suite-check1"),
        baseline_check.check_identity(baseline["identity"], "suite-check1"),
    )
    comparison = diagnosis.compare(
        candidate["rows"]["suite-check1"],
        diagnosis.evidence(candidate["rows"]["suite-check1"], CHECK),
        baseline["rows"]["suite-check1"],
        diagnosis.evidence(baseline["rows"]["suite-check1"], CHECK),
        command=CHECK,
        command_equal=facts["command"],
        cwd_equal=facts["cwd"],
        environment_equal=facts["environment"],
        runner_equal=facts["runner"],
        dependency_equal=facts["dependency"],
    )
    assert comparison["attribution"] == "candidate_startup"


def test_both_startup_failures_are_not_the_candidate(tmp_path):
    first, left_commit, left_tree = _repository(tmp_path, "first", {"check.py": "import missing_module_xyz\n"})
    second, right_commit, right_tree = _repository(tmp_path, "second", {"check.py": "import missing_module_xyz\n"})
    definitions = [_definition(CHECK)]
    left = _run_side(tmp_path, first, left_commit, left_tree, definitions, name="left")
    right = _run_side(tmp_path, second, right_commit, right_tree, definitions, name="right")

    left_row, right_row = left["rows"]["suite-check1"], right["rows"]["suite-check1"]
    comparison = diagnosis.compare(
        {**left_row, "stderr_tail": left_row["stderr_tail"].replace(left["workspace"], "<workspace>")},
        diagnosis.evidence(left_row, CHECK),
        {**right_row, "stderr_tail": right_row["stderr_tail"].replace(right["workspace"], "<workspace>")},
        diagnosis.evidence(right_row, CHECK),
        command=CHECK,
        command_equal=True,
        cwd_equal=True,
        environment_equal=True,
        runner_equal=True,
        dependency_equal=True,
    )
    assert comparison["attribution"] in ("environment", "method")
    assert comparison["attribution"] != "candidate_startup"


def test_the_observed_command_is_reused_with_only_the_private_manifest_replaced(tmp_path):
    workspace, commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    definitions = [_definition(CHECK)]
    record = _run_side(tmp_path, workspace, commit, tree, definitions, name="argv")
    argv = _wrapped_argv()
    # The same interpreter, wrapper and runner words; only the sealed manifest
    # and its digest are this run's own.
    assert record["command_sha256"] == baseline_check.command_identity(argv, 4)
    assert record["identity"]["runner_sha256"] == baseline_check.runner_identity(argv)


def test_candidate_observation_reads_the_command_and_results_of_a_real_run(tmp_path):
    workspace, commit, tree = _repository(tmp_path, "workspace", {"check.py": "print('ok')\n"})
    definitions = [_definition(CHECK)]
    record = _run_side(tmp_path, workspace, commit, tree, definitions, name="receipt")
    loop = Path(record["result"]).parent
    # A verification receipt of the shape Core writes, over this real run.
    artifact = loop / "round-01-verification.json"
    artifact.write_text(
        json.dumps(
            {
                "schema": "pact-core/verification/v1",
                "status": "passed",
                "command": " ".join(
                    __import__("shlex").quote(word)
                    for word in _wrapped_argv()[:4] + [str(loop.parent / "checks.json")]
                    + [__import__("hashlib").sha256((loop.parent / "checks.json").read_bytes()).hexdigest()]
                ),
            }
        )
    )
    verification = SimpleNamespace(
        artifact=artifact, candidate=SimpleNamespace(checkpoint=commit, tree=tree), check_results=[],
    )
    observed = baseline_check.candidate_observation(verification, definitions)
    assert observed["checkpoint"] == commit
    assert observed["checks"] == definitions
    assert observed["launches"]["suite-check1"]["cwd_sealed"] is True
    assert observed["logs"]["suite-check1"]["stdout"]["path"].endswith("check-001-stdout.log")
    facts = diagnosis.comparison_inputs_equal(
        baseline_check.check_identity(observed, "suite-check1"),
        baseline_check.check_identity(record["identity"], "suite-check1"),
    )
    assert all(facts.values()), facts


def test_a_verification_that_is_not_cores_runner_is_refused(tmp_path):
    artifact = tmp_path / "round-01-verification.json"
    artifact.write_text(json.dumps({"schema": "pact-core/verification/v1", "command": "make test"}))
    verification = SimpleNamespace(artifact=artifact, candidate=SimpleNamespace(checkpoint="a" * 40, tree="b" * 40))
    with pytest.raises(ValueError, match="candidate_command_not_core"):
        baseline_check.candidate_observation(verification, [_definition(CHECK)])


def test_the_execution_key_is_not_a_digest_of_the_environment(tmp_path, monkeypatch):
    before = baseline_check.execution_key(None)
    monkeypatch.setenv("SOME_PROJECT_SETTING", "changed")
    assert baseline_check.execution_key(None) == before
    assert baseline_check.execution_key(tmp_path) != before
