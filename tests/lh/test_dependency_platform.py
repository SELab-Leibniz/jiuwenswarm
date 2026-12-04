# Copyright (c) 2026 Chrys. All rights reserved.

"""Platform capability guard tests for hosted dependency cleanup."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from jiuwenswarm.lh import dependency_environment
from jiuwenswarm.lh.dependency_environment import (
    capture_dependency_input,
    descriptor_cleanup_available,
)

_DIR_FD_FUNCTIONS = (os.open, os.stat, os.unlink, os.rmdir)
_BASELINE = descriptor_cleanup_available()
_SKIP_REASON = "descriptor-anchored dependency cleanup is unavailable on this platform"


def _make_arena(tmp_path: Path) -> Path:
    arena = tmp_path / "arena"
    (arena / "node_modules/dep").mkdir(parents=True)
    (arena / "node_modules/dep/index.js").write_text("module.exports = 'dep';\n")
    (arena / "packages/app").mkdir(parents=True)
    (arena / "packages/app/value.js").write_text("module.exports = 'source';\n")
    (arena / "package.json").write_text('{"name":"arena","private":true}\n')
    (arena / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    return arena


def _snapshot(root: Path) -> list[tuple[str, str, object]]:
    rows: list[tuple[str, str, object]] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            rows.append((relative, "link", os.readlink(path)))
        elif path.is_dir():
            rows.append((relative, "dir", None))
        else:
            rows.append((relative, "file", path.read_bytes()))
    return rows


def _assert_skipped_without_mutation(tmp_path: Path, arena: Path) -> None:
    before = _snapshot(arena)
    input_root = tmp_path / "dependency-input"
    result = capture_dependency_input(arena, input_root)
    assert result["status"] == "skipped"
    assert result["reason"] == _SKIP_REASON
    assert result["input_dir"] is None
    assert result["roots"] == []
    assert not input_root.exists()
    assert _snapshot(arena) == before


@pytest.mark.skipif(not _BASELINE, reason="platform lacks the real descriptor contract")
@pytest.mark.parametrize(
    ("support_set", "function_name"),
    [
        pytest.param("supports_dir_fd", "open", id="missing-open-dir-fd"),
        pytest.param("supports_dir_fd", "stat", id="missing-stat-dir-fd"),
        pytest.param("supports_dir_fd", "unlink", id="missing-unlink-dir-fd"),
        pytest.param("supports_dir_fd", "rmdir", id="missing-rmdir-dir-fd"),
        pytest.param("supports_fd", "listdir", id="missing-listdir-fd"),
        pytest.param("supports_follow_symlinks", "stat", id="missing-stat-follow-symlinks"),
    ],
)
def test_marker_present_partial_support_skips_before_arena_mutation(
    tmp_path, monkeypatch, support_set, function_name
):
    # O_DIRECTORY/O_NOFOLLOW remain present; only one advertised capability is gone.
    function = getattr(os, function_name)
    supported = getattr(os, support_set)
    monkeypatch.setattr(os, support_set, {item for item in supported if item is not function})

    assert descriptor_cleanup_available() is False
    _assert_skipped_without_mutation(tmp_path, _make_arena(tmp_path))


@pytest.mark.parametrize(
    ("directory", "nofollow"),
    [
        pytest.param(
            False,
            True,
            id="missing-directory-flag",
            marks=pytest.mark.skipif(
                not getattr(os, "O_DIRECTORY", 0),
                reason="platform has no O_DIRECTORY to preserve",
            ),
        ),
        pytest.param(
            True,
            False,
            id="missing-nofollow-flag",
            marks=pytest.mark.skipif(
                not getattr(os, "O_NOFOLLOW", 0),
                reason="platform has no O_NOFOLLOW to preserve",
            ),
        ),
        pytest.param(False, False, id="missing-both-flags"),
    ],
)
def test_missing_platform_flags_skip_before_arena_mutation(tmp_path, monkeypatch, directory, nofollow):
    monkeypatch.setattr(
        dependency_environment,
        "_O_DIRECTORY",
        getattr(os, "O_DIRECTORY", 0) if directory else 0,
    )
    monkeypatch.setattr(
        dependency_environment,
        "_O_NOFOLLOW",
        getattr(os, "O_NOFOLLOW", 0) if nofollow else 0,
    )

    assert descriptor_cleanup_available() is False
    _assert_skipped_without_mutation(tmp_path, _make_arena(tmp_path))


@pytest.mark.skipif(
    not sys.platform.startswith(("linux", "darwin")),
    reason="ordinary Linux and Darwin are the supported native/hosted platforms",
)
def test_supported_linux_and_darwin_keep_real_function_capabilities():
    assert all(function in os.supports_dir_fd for function in _DIR_FD_FUNCTIONS)
    assert os.listdir in os.supports_fd
    assert os.stat in os.supports_follow_symlinks
    assert descriptor_cleanup_available() is True
