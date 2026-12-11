from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from jiuwenswarm.lh.reviewer_execution import (
    RecoveredViewIntegrityError,
    recovered_view_identity,
    register_recovered_view,
    verify_recovered_views,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL)


def _stale_index(repo: Path) -> None:
    # Touch a tracked file without changing its bytes so the next read-only
    # Git status refreshes the stat cache in .git/index.
    target = repo / "src/README.md"
    stat = target.stat()
    os.utime(target, (stat.st_atime + 5, stat.st_mtime + 5))


def test_read_only_git_status_does_not_trip_recovered_guard(git_repo_factory, tmp_path: Path) -> None:
    repo = git_repo_factory(tmp_path / "repo")
    _stale_index(repo)
    register_recovered_view((repo,), recovered_view_identity((repo,)))
    index_before = (repo / ".git/index").read_bytes()
    _git(repo, "status", "--porcelain")
    assert (repo / ".git/index").read_bytes() != index_before
    verify_recovered_views()


def test_source_change_still_trips_recovered_guard(git_repo_factory, tmp_path: Path) -> None:
    repo = git_repo_factory(tmp_path / "repo")
    register_recovered_view((repo,), recovered_view_identity((repo,)))
    (repo / "src/README.md").write_text("tampered\n")
    with pytest.raises(RecoveredViewIntegrityError):
        verify_recovered_views()


def test_git_ref_change_still_trips_recovered_guard(git_repo_factory, tmp_path: Path) -> None:
    repo = git_repo_factory(tmp_path / "repo")
    register_recovered_view((repo,), recovered_view_identity((repo,)))
    _git(repo, "branch", "sneaky")
    with pytest.raises(RecoveredViewIntegrityError):
        verify_recovered_views()


def test_staged_only_change_still_trips_recovered_guard(git_repo_factory, tmp_path: Path) -> None:
    repo = git_repo_factory(tmp_path / "repo")
    register_recovered_view((repo,), recovered_view_identity((repo,)))
    # Stage a different blob, then restore the worktree bytes: HEAD, refs and
    # files are unchanged, only the logical index entry differs.
    original = (repo / "src/README.md").read_text()
    (repo / "src/README.md").write_text("staged\n")
    _git(repo, "add", "src/README.md")
    (repo / "src/README.md").write_text(original)
    with pytest.raises(RecoveredViewIntegrityError):
        verify_recovered_views()


def test_skip_worktree_flag_change_still_trips_recovered_guard(git_repo_factory, tmp_path: Path) -> None:
    repo = git_repo_factory(tmp_path / "repo")
    register_recovered_view((repo,), recovered_view_identity((repo,)))
    _git(repo, "update-index", "--skip-worktree", "src/README.md")
    with pytest.raises(RecoveredViewIntegrityError):
        verify_recovered_views()


def test_guard_persisted_with_the_old_fingerprint_is_verified_then_migrated(
    git_repo_factory, tmp_path: Path
) -> None:
    import json

    from jiuwenswarm.lh import reviewer_execution as module

    repo = git_repo_factory(tmp_path / "repo").absolute()
    old = module._fingerprint_for_version(repo, "v1")
    assert not old.startswith("v2:")
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "schema": module.SIDE_CALL_INTEGRITY_STATE_SCHEMA,
        "work_id": "w",
        "recoveries": 1,
        "guards": [{"roots": [str(repo)], "fingerprints": [{"root": str(repo), "digest": old}]}],
        "events": [],
    }))
    module.configure_side_call_integrity_state(state, work_id="w")
    # Unchanged repository: the old-format guard passes and is re-recorded as v2.
    verify_recovered_views()
    [row] = json.loads(state.read_text())["guards"]
    assert row["fingerprints"][0]["digest"].startswith("v2:")
    # From now on a read-only status no longer trips it.
    _stale_index(repo)
    _git(repo, "status", "--porcelain")
    verify_recovered_views()


def test_old_fingerprint_guard_still_detects_a_real_change(git_repo_factory, tmp_path: Path) -> None:
    import json

    from jiuwenswarm.lh import reviewer_execution as module

    repo = git_repo_factory(tmp_path / "repo").absolute()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "schema": module.SIDE_CALL_INTEGRITY_STATE_SCHEMA,
        "work_id": "w",
        "recoveries": 1,
        "guards": [{"roots": [str(repo)], "fingerprints": [
            {"root": str(repo), "digest": module._fingerprint_for_version(repo, "v1")}]}],
        "events": [],
    }))
    module.configure_side_call_integrity_state(state, work_id="w")
    (repo / "src/README.md").write_text("tampered\n")
    with pytest.raises(RecoveredViewIntegrityError):
        verify_recovered_views()


def test_old_fingerprint_guard_released_at_handback_is_unregistered(git_repo_factory, tmp_path: Path) -> None:
    import json

    from jiuwenswarm.lh import reviewer_execution as module

    repo = git_repo_factory(tmp_path / "repo").absolute()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "schema": module.SIDE_CALL_INTEGRITY_STATE_SCHEMA,
        "work_id": "w",
        "recoveries": 1,
        "guards": [{"roots": [str(repo)], "fingerprints": [
            {"root": str(repo), "digest": module._fingerprint_for_version(repo, "v1")}]}],
        "events": [],
    }))
    module.configure_side_call_integrity_state(state, work_id="w")
    # First use of the old guard is the handback itself.
    module.release_recovered_views((repo,))
    assert json.loads(state.read_text())["guards"] == []
    # The legitimate writer that follows is unconstrained.
    (repo / "src/README.md").write_text("worker edit\n")
    verify_recovered_views()
