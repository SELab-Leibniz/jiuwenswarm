# Copyright (c) 2026 Chrys. All rights reserved.

"""The captured dependency manifest is authenticated once and every hand-over ends in a closed state.

The capture writes the manifest, seals it and records the digest of the exact
bytes it wrote. The controller holds that digest; the writer copy, the
verification wrapper (which reads the manifest once) and the baseline
observation all authenticate against it. A hand-over that cannot be trusted
refuses every check of the observation, supplied commands included.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from jiuwenswarm.pact_core.runtime import check_runner

from jiuwenswarm.lh import baseline_check, check_prerequisites, dependency_environment
from jiuwenswarm.lh.dependency_environment import (
    DependencyBinding,
    DependencySession,
    capture_dependency_input,
    dependency_binding,
    descriptor_cleanup_available,
)
from npm_project_support import TOOL, build_project, git

pytestmark = pytest.mark.skipif(
    not descriptor_cleanup_available(), reason="dependency capture is unavailable on this platform"
)

HAS_TOOL = f"test -L node_modules/.bin/{TOOL} && test -f node_modules/{TOOL}/package.json"
NO_TOOL = "test ! -e node_modules"


def captured(tmp_path: Path) -> tuple[Path, dict]:
    repo = build_project(tmp_path / "repo")
    record = capture_dependency_input(repo, tmp_path / "dependency-input", deadline=time.time() + 60)
    assert record["status"] == "ready", record
    return repo, record


def checkout_of(repo: Path, directory: Path) -> str:
    """A linked, detached checkout of the repository head, as Core creates for verification."""
    candidate = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "worktree", "add", "-q", "--detach", str(directory), candidate)
    return candidate


def run_wrapper(tmp_path: Path, directory: Path, candidate: str, checks: list[dict], handed: list[str]) -> list[dict]:
    """Run the wrapper exactly as ``observed_command`` launches it: ``python -I`` in the checkout."""
    manifest = tmp_path / "sealed.checks.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "pact-runtime/check-run/v1",
                "candidate": candidate,
                "checks": checks,
                "checks_fingerprint": "f" * 64,
                "deadline": None,
            }
        )
    )
    loop = tmp_path / "loop"
    loop.mkdir(exist_ok=True)
    subprocess.run(
        [
            sys.executable,
            "-I",
            check_prerequisites.__file__,
            check_runner.__file__,
            str(manifest),
            hashlib.sha256(manifest.read_bytes()).hexdigest(),
            *handed,
        ],
        cwd=directory,
        env={**os.environ, "PACT_LOOP_DIR": str(loop)},
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
        timeout=120,
    )
    return json.loads((loop / "check-results.json").read_text())["results"]


def derived(name: str, command: str) -> dict:
    return {"name": name, "command": command, "source": "derived", "fingerprint": name}


def supplied(name: str, command: str) -> dict:
    return {"name": name, "command": command, "source": "supplied"}


# -- capture: the digest and the seal ---------------------------------------------------


def test_capture_records_the_digest_of_the_bytes_it_wrote_and_seals_the_manifest(tmp_path):
    _repo, record = captured(tmp_path)

    manifest = Path(record["input_dir"]) / "manifest.json"
    assert record["manifest_sha256"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert record["basis"] == "tracked-lock"
    # G1: the manifest is read-only like every captured file, and the seal says it is complete.
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o400
    assert record["seal"] == {"complete": True, "failures": [], "failure_count": 0}


def test_a_chmod_that_fails_is_recorded_instead_of_ignored(tmp_path, monkeypatch):
    repo = build_project(tmp_path / "repo")
    real_chmod = os.chmod

    def refuse_manifest(path, mode, *args, **kwargs):
        if str(path).endswith("manifest.json"):
            raise PermissionError("simulated chmod failure")
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(dependency_environment.os, "chmod", refuse_manifest)
    record = capture_dependency_input(repo, tmp_path / "dependency-input", deadline=time.time() + 60)

    assert record["status"] == "ready"
    assert record["seal"]["complete"] is False
    assert record["seal"]["failures"] == ["manifest.json"]
    assert record["seal"]["failure_count"] == 1


# -- the writer authenticates the manifest against the capture record -----------------------


def rewrite_manifest(record: dict, text: str) -> None:
    manifest = Path(record["input_dir"]) / "manifest.json"
    os.chmod(manifest.parent, 0o700)
    os.chmod(manifest, 0o600)
    manifest.write_text(text)


@pytest.mark.parametrize("damage", ["changed-bytes", "no-recorded-digest"])
def test_writer_refuses_a_manifest_its_capture_did_not_record(tmp_path, damage):
    repo, record = captured(tmp_path)
    if damage == "changed-bytes":
        # The same JSON, different bytes: only the digest can tell.
        original = (Path(record["input_dir"]) / "manifest.json").read_text()
        rewrite_manifest(record, json.dumps(json.loads(original)) + "\n")
    else:
        record = {key: value for key, value in record.items() if key != "manifest_sha256"}
    writer = tmp_path / "writer"
    git(repo, "worktree", "add", "-q", "--detach", str(writer), "HEAD")

    with DependencySession(record, writer, "P0", deadline=time.time() + 60) as session:
        assert session.report()["status"] == "rejected"
        assert not (writer / "node_modules").exists()


# -- the wrapper reads once and settles one state --------------------------------------------


def test_wrapper_hands_over_an_authenticated_capture_and_watches_it(tmp_path):
    repo, record = captured(tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = run_wrapper(
        tmp_path, checkout, candidate, [derived("tool", HAS_TOOL)], [record["input_dir"], record["manifest_sha256"]]
    )

    (row,) = rows
    assert row["status"] == "passed"
    handoff = row["dependency_handoff"]
    assert (handoff["status"], handoff["state"], handoff["watched"]) == ("materialized", "materialized_watched", True)
    assert "dependency_prerequisite" not in row


@pytest.mark.parametrize("digest", ["0" * 64, "-"], ids=["other-digest", "no-digest"])
def test_an_unauthenticated_capture_refuses_every_check_including_supplied_ones(tmp_path, digest):
    repo, record = captured(tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "supplied-ran"

    rows = run_wrapper(
        tmp_path,
        checkout,
        candidate,
        [supplied("public-1", f"touch {shlex.quote(str(marker))}"), derived("tool", HAS_TOOL)],
        [record["input_dir"], digest],
    )

    # The supplied command never started: the observation was refused as a whole.
    assert not marker.exists()
    assert [row["status"] for row in rows] == ["failed", "failed"]
    for row in rows:
        assert row["dependency_handoff"]["state"] == "capture_invalid"
        assert row["dependency_prerequisite"]["kind"] == "dependency_integrity"
        assert row["dependency_prerequisite"]["value"] == "not run"
        assert "not run" in row["stderr_tail"]
    assert not (checkout / "node_modules").exists()


def test_a_changed_manifest_is_never_read_a_second_time(tmp_path, monkeypatch):
    """The first read decides: a manifest that fails authentication is not re-read and copied."""
    repo, record = captured(tmp_path)
    checkout = tmp_path / "verification"
    checkout_of(repo, checkout)
    original = (Path(record["input_dir"]) / "manifest.json").read_text()
    rewrite_manifest(record, json.dumps(json.loads(original)) + "\n")
    handed_over: list[object] = []
    monkeypatch.setattr(check_prerequisites, "_hand_over", lambda *args: handed_over.append(args) or {})

    handoff, manifest, guard = check_prerequisites._receive_dependencies(
        Path(record["input_dir"]), record["manifest_sha256"], str(checkout), {"sealed": True}
    )

    assert handoff["state"] == "capture_invalid"
    assert (manifest, guard, handed_over) == (None, None, [])


def test_an_unsealed_checkout_gets_no_copy_and_its_checks_still_run(tmp_path):
    _repo, record = captured(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()

    rows = run_wrapper(
        tmp_path, plain, "a" * 40, [derived("bare", NO_TOOL)], [record["input_dir"], record["manifest_sha256"]]
    )

    (row,) = rows
    assert row["status"] == "passed"
    assert (row["dependency_handoff"]["status"], row["dependency_handoff"]["state"]) == ("skipped", "unsealed")
    assert "dependency_prerequisite" not in row


def test_a_candidate_that_changed_its_lock_keeps_running_without_the_copy(tmp_path):
    repo, record = captured(tmp_path)
    lock = json.loads((repo / "package-lock.json").read_text())
    lock["packages"][""]["devDependencies"]["left-pad"] = "1.3.0"
    (repo / "package-lock.json").write_text(json.dumps(lock))
    git(repo, "commit", "-q", "-am", "Change the lock")
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = run_wrapper(
        tmp_path, checkout, candidate, [derived("bare", NO_TOOL)], [record["input_dir"], record["manifest_sha256"]]
    )

    (row,) = rows
    assert row["status"] == "passed"
    assert (row["dependency_handoff"]["status"], row["dependency_handoff"]["state"]) == ("skipped", "identity_changed")


# -- partial copies and unwatched copies, in this process ------------------------------------


def receive(tmp_path: Path, record: dict, checkout: Path):
    sealed = check_prerequisites._sealed_checkout(git(checkout, "rev-parse", "HEAD").strip())
    return check_prerequisites._receive_dependencies(
        Path(record["input_dir"]), record["manifest_sha256"], str(checkout), sealed
    )


@pytest.mark.parametrize("removal", ["confirmed", "unconfirmed"])
def test_a_failed_copy_is_removed_and_the_removal_decides_the_state(tmp_path, monkeypatch, removal):
    repo, record = captured(tmp_path)
    checkout = tmp_path / "verification"
    checkout_of(repo, checkout)
    monkeypatch.chdir(checkout)

    def fail_copy(source, destination, entry):
        raise OSError("simulated copy failure")

    monkeypatch.setattr(check_prerequisites, "_copy_dependency_file", fail_copy)
    if removal == "unconfirmed":
        monkeypatch.setattr(check_prerequisites, "_remove_tree", lambda path: None)

    handoff, manifest, guard = receive(tmp_path, record, checkout)

    assert manifest is not None and guard is None
    if removal == "confirmed":
        assert handoff["state"] == "copy_failed_clean"
        assert not (checkout / "node_modules").exists()
    else:
        assert handoff["state"] == "copy_failed_dirty"
        assert handoff["state"] in check_prerequisites._REFUSING_HANDOFF_STATES
    assert handoff["status"] == "skipped"


def test_a_copy_the_guard_cannot_watch_is_materialized_unwatched_and_refuses(tmp_path, monkeypatch):
    repo, record = captured(tmp_path)
    checkout = tmp_path / "verification"
    checkout_of(repo, checkout)
    monkeypatch.chdir(checkout)

    class Blind:
        def __init__(self, *args):
            raise ValueError("simulated guard failure")

    monkeypatch.setattr(check_prerequisites, "_DependencyGuard", Blind)

    handoff, _manifest, guard = receive(tmp_path, record, checkout)

    assert guard is None
    assert (handoff["status"], handoff["state"], handoff["watched"]) == (
        "materialized", "materialized_unwatched", False,
    )
    assert handoff["state"] in check_prerequisites._REFUSING_HANDOFF_STATES


def run_in_process(tmp_path: Path, monkeypatch, checkout: Path, candidate: str, checks: list[dict], handed):
    """``run_observed`` in this process, so a test can replace one of its parts."""
    manifest = tmp_path / "sealed.checks.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "pact-runtime/check-run/v1",
                "candidate": candidate,
                "checks": checks,
                "checks_fingerprint": "f" * 64,
                "deadline": None,
            }
        )
    )
    loop = tmp_path / "loop"
    loop.mkdir(exist_ok=True)
    monkeypatch.setenv("PACT_LOOP_DIR", str(loop))
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    with pytest.raises(SystemExit):
        check_prerequisites.run_observed(
            Path(check_runner.__file__),
            manifest,
            hashlib.sha256(manifest.read_bytes()).hexdigest(),
            *handed,
        )
    return json.loads((loop / "check-results.json").read_text())["results"]


def test_an_unwatched_copy_refuses_the_first_check_of_every_source(tmp_path, monkeypatch):
    repo, record = captured(tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "supplied-ran"

    class Blind:
        def __init__(self, *args):
            raise ValueError("simulated guard failure")

    monkeypatch.setattr(check_prerequisites, "_DependencyGuard", Blind)
    rows = run_in_process(
        tmp_path,
        monkeypatch,
        checkout,
        candidate,
        [supplied("public-1", f"touch {shlex.quote(str(marker))}"), derived("tool", HAS_TOOL)],
        (Path(record["input_dir"]), record["manifest_sha256"]),
    )

    assert not marker.exists()
    assert [row["status"] for row in rows] == ["failed", "failed"]
    assert all(row["dependency_prerequisite"]["kind"] == "dependency_integrity" for row in rows)
    assert all(row["dependency_handoff"]["state"] == "materialized_unwatched" for row in rows)


# -- the command line and the baseline carry the same digest --------------------------------


def test_the_observed_command_carries_the_capture_digest(tmp_path):
    plan = tmp_path / "round-01.plan.md"
    manifest = plan.with_suffix(".checks.json")
    manifest.write_text("{}")
    runner = tmp_path / "check_runner.py"
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    config = SimpleNamespace(
        plan_file=plan, verify_command=shlex.join([sys.executable, "-I", str(runner), str(manifest), digest])
    )

    bound = shlex.split(check_prerequisites.observed_command(config, runner, DependencyBinding(tmp_path, "b" * 64)))
    unbound = shlex.split(check_prerequisites.observed_command(config, runner, tmp_path))

    assert bound[-2:] == [str(tmp_path), "b" * 64]
    assert unbound[-2:] == [str(tmp_path), "-"]


def test_the_baseline_binds_to_the_recorded_digest_not_to_the_file(tmp_path):
    _repo, record = captured(tmp_path)
    binding = dependency_binding(record)

    bound = baseline_check.dependency_identity(binding)
    assert (bound["status"], bound["manifest_sha256"]) == ("bound", record["manifest_sha256"])
    # Another digest, or a bare directory without one, is never a comparable binding.
    other = DependencyBinding(binding.input_dir, "0" * 64)
    assert baseline_check.dependency_identity(other) == {"status": "unavailable"}
    assert baseline_check.dependency_identity(binding.input_dir) == {"status": "unavailable"}
