# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RunWorkspace: S0 view, candidates, scratch copies and guarded restore."""

from __future__ import annotations

import os
import subprocess

import pytest

from jiuwenswarm.long_horizon.host.workspace import RunWorkspace, changed_paths


def _project(tmp_path):
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (project / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    (project / "README.md").write_text("readme\n", encoding="utf-8")
    (project / "old.txt").write_text("old\n", encoding="utf-8")
    (project / "node_modules" / "dep").mkdir(parents=True)
    (project / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    return project


@pytest.mark.asyncio
async def test_s0_view_and_candidate_diff(tmp_path):
    project = _project(tmp_path)
    workspace = RunWorkspace(project, tmp_path / "artifacts")
    s0 = await workspace.freeze_s0()
    view = workspace.s0_view()
    assert (view / "src" / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert not (view / "node_modules").exists()
    (project / "src" / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (project / "old.txt").unlink()
    (project / "new.txt").write_text("new\n", encoding="utf-8")
    p0 = await workspace.save("p0")
    assert p0.tree != s0.tree and workspace.latest is p0
    assert changed_paths(s0, p0) == {"added": ["new.txt"], "modified": ["src/app.py"], "deleted": ["old.txt"]}
    with pytest.raises(OSError):
        await workspace.save("p0")


@pytest.mark.asyncio
async def test_scratch_is_a_full_copy_with_linked_dependencies(tmp_path):
    project = _project(tmp_path)
    workspace = RunWorkspace(project, tmp_path / "artifacts")
    await workspace.freeze_s0()
    (project / "new.txt").write_text("new\n", encoding="utf-8")
    (project / "old.txt").unlink()
    candidate = await workspace.save("p0")
    scratch = await workspace.scratch(candidate, "review 1")
    assert (scratch / "new.txt").read_text(encoding="utf-8") == "new\n"
    assert not (scratch / "old.txt").exists()
    assert (scratch / "node_modules").is_symlink()
    (scratch / "build.log").write_text("x", encoding="utf-8")
    assert not (project / "build.log").exists()
    await workspace.discard_scratch(scratch)
    assert not scratch.exists()
    assert (project / "node_modules" / "dep" / "index.js").is_file()


@pytest.mark.asyncio
async def test_restore_only_when_the_project_still_matches_the_latest_candidate(tmp_path):
    project = _project(tmp_path)
    workspace = RunWorkspace(project, tmp_path / "artifacts")
    await workspace.freeze_s0()
    first = await workspace.save("p0")
    (project / "src" / "app.py").write_text("print('regressed')\n", encoding="utf-8")
    await workspace.save("r1")
    assert await workspace.project_matches(workspace.latest)
    outcome = await workspace.restore(first)
    assert outcome.restored
    assert (project / "src" / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert workspace.latest is first

    (project / "src" / "app.py").write_text("print('r2')\n", encoding="utf-8")
    await workspace.save("r2")
    (project / "README.md").write_text("edited by the user\n", encoding="utf-8")
    conflict = await workspace.restore(first)
    assert not conflict.restored and "outside this run" in conflict.reason
    assert (project / "README.md").read_text(encoding="utf-8") == "edited by the user\n"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="git fixture uses POSIX paths")
async def test_s0_of_a_git_project_keeps_uncommitted_changes(tmp_path):
    project = _project(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", "add", "."], cwd=project, check=True)
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "init"],
                   cwd=project, check=True)
    (project / "src" / "app.py").write_text("print('dirty')\n", encoding="utf-8")
    workspace = RunWorkspace(project, tmp_path / "artifacts")
    await workspace.freeze_s0()
    assert (workspace.s0_view() / "src" / "app.py").read_text(encoding="utf-8") == "print('dirty')\n"
    candidate = await workspace.save("p0")
    scratch = await workspace.scratch(candidate, "check")
    assert (scratch / "src" / "app.py").read_text(encoding="utf-8") == "print('dirty')\n"
