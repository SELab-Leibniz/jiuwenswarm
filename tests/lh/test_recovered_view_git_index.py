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
