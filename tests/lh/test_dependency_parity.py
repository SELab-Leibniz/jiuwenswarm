# Copyright (c) 2026 Chrys. All rights reserved.

"""The image-tree basis (``--dependency-parity verifier``): the checks get the tree the verifier uses.

The verifier runs the delivered patch against the dependencies the task image
installed, in place. This basis hands that tree over byte for byte, whatever
the layout or lock, and requires only what keeps the copy out of the patch and
equal to the image: real, untracked, ignored roots, and links that reach the
same place in a checkout as in the image.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from dependency_layout_support import git, jtext, link, write
from jiuwenswarm.lh.dependency_environment import (
    BASIS_IMAGE_TREE,
    DependencySession,
    capture_dependency_input,
    descriptor_cleanup_available,
    unsupported_dependency_layout,
)
from test_dependency_handoff_integrity import checkout_of, derived, run_wrapper

pytestmark = pytest.mark.skipif(
    not descriptor_cleanup_available(), reason="dependency capture is unavailable on this platform"
)


def _repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    for name, text in files.items():
        write(root / name, text)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "baseline")
    return root


def _install(root: Path, location: str, name: str, version: str = "1.0.0") -> None:
    write(root / location / "package.json", jtext({"name": name, "version": version}))
    write(root / location / "index.js", f"module.exports = {json.dumps(name + '@' + version)};\n")


def _manifest(name: str) -> str:
    return jtext({"name": name, "version": "1.0.0", "devDependencies": {"tiny": "^1.0.0"}})


def _meriyah(root: Path) -> None:
    """The lock exists on disk but is neither tracked nor wanted: .gitignore names it."""
    _repo(root, {".gitignore": "node_modules/\npackage-lock.json\n", "package.json": _manifest("meriyah")})
    write(root / "package-lock.json", jtext({"lockfileVersion": 3, "packages": {}}))
    _install(root, "node_modules/tiny", "tiny")


def _katex(root: Path) -> None:
    """A tracked yarn.lock, with a tree npm installed."""
    _repo(root, {".gitignore": "node_modules/\n", "package.json": _manifest("katex"), "yarn.lock": "# yarn lockfile v1\n"})
    _install(root, "node_modules/tiny", "tiny")
    write(root / "node_modules/.package-lock.json", jtext({"lockfileVersion": 3, "packages": {}}))


def _delegation(root: Path) -> None:
    """Two independent npm projects, each with its own lock and install."""
    lock = jtext({"lockfileVersion": 3, "packages": {}})
    _repo(root, {
        ".gitignore": "node_modules/\n",
        "a/package.json": _manifest("a"), "a/package-lock.json": lock,
        "b/package.json": _manifest("b"), "b/package-lock.json": lock,
    })
    _install(root, "a/node_modules/tiny", "tiny")
    _install(root, "b/node_modules/tiny", "tiny", "2.0.0")


def _contents_only_ignored(root: Path) -> None:
    """`node_modules/**`: everything below the root is ignored, the bare directory is not; git status shows nothing."""
    _repo(root, {".gitignore": "node_modules/**\n", "package.json": _manifest("app")})
    _install(root, "node_modules/tiny", "tiny")


def _only_files_ignored(root: Path) -> None:
    """Every file below the root is ignored, no directory is: git status still shows nothing of the tree."""
    _repo(root, {".gitignore": "*.js\npackage.json\n!/package.json\n", "package.json": _manifest("app")})
    _install(root, "node_modules/tiny", "tiny")


def _image_tree(repo: Path, tmp_path: Path) -> dict:
    return capture_dependency_input(
        repo, tmp_path / "dependency-input", deadline=time.time() + 60, basis=BASIS_IMAGE_TREE,
    )


def _handed(record: dict) -> list[str]:
    return [record["input_dir"], record["manifest_sha256"]]


def _manifest_of(record: dict) -> dict:
    return json.loads((Path(record["input_dir"]) / "manifest.json").read_text())


def _run(tmp_path: Path, repo: Path, record: dict, command: str) -> dict:
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    (row,) = run_wrapper(tmp_path, checkout, candidate, [derived("probe", command)], _handed(record))
    return row


SHAPES = {
    "meriyah-untracked-lock": (_meriyah, ["node_modules"], "node_modules/tiny/index.js"),
    "katex-yarn-lock-npm-tree": (_katex, ["node_modules"], "node_modules/tiny/index.js"),
    "delegation-independent-roots": (_delegation, ["a/node_modules", "b/node_modules"], "b/node_modules/tiny/index.js"),
    "contents-only-ignored": (_contents_only_ignored, ["node_modules"], "node_modules/tiny/index.js"),
    "only-files-ignored": (_only_files_ignored, ["node_modules"], "node_modules/tiny/index.js"),
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
def test_the_image_tree_is_captured_and_handed_over_whatever_the_layout(tmp_path, shape):
    build, roots, probe = SHAPES[shape]
    repo = tmp_path / "repo"
    build(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60, basis=BASIS_IMAGE_TREE)
    record = _image_tree(repo, tmp_path)

    assert (decision.status, decision.layout, decision.routes) == ("supported", "image-tree", False), decision
    assert (record["status"], record["basis"], record["layout"], record["roots"]) == (
        "ready", "image-tree", "image-tree", roots,
    ), record
    manifest = _manifest_of(record)
    assert (manifest["basis"], manifest["identity"], manifest["expected"], manifest["edges"]) == (
        "image-tree", {}, [], [],
    )
    row = _run(tmp_path, repo, record, f"grep -q tiny {probe}")
    assert row["dependency_handoff"]["state"] == "materialized_watched", row["dependency_handoff"]
    assert row["status"] == "passed", row


def test_the_lock_basis_stays_the_default(tmp_path):
    repo = tmp_path / "repo"
    _meriyah(repo)

    record = capture_dependency_input(repo, tmp_path / "dependency-input", deadline=time.time() + 60)

    assert (record["status"], record["reason_code"]) == ("skipped", "untracked_lock"), record
    assert unsupported_dependency_layout(repo, deadline=time.time() + 60).layout != "image-tree"


def _eicrud(root: Path, ignore: str = "node_modules/\n") -> None:
    """The image links cli's @eicrud/shared to the workspace's own shared/ by an absolute path."""
    _repo(root, {
        ".gitignore": ignore,
        "shared/package.json": jtext({"name": "@eicrud/shared", "version": "1.0.0"}),
        "shared/index.js": "module.exports = 'original';\n",
        "cli/package.json": jtext({"name": "cli", "version": "1.0.0"}),
    })
    _install(root, "cli/node_modules/other", "other")
    link(root / "cli/node_modules/@eicrud/shared", str(root.resolve() / "shared"))


def _patch_shared(repo: Path) -> None:
    write(repo / "shared/index.js", "module.exports = 'PATCHED';\n")
    git(repo, "commit", "-q", "-am", "the candidate patches shared/")


def test_an_absolute_link_into_the_workspace_reaches_the_checkout_s_own_source(tmp_path):
    repo = tmp_path / "repo"
    _eicrud(repo)
    record = _image_tree(repo, tmp_path)
    assert record["status"] == "ready", record
    entry = next(item for item in _manifest_of(record)["entries"] if item["path"] == "cli/node_modules/@eicrud/shared")
    assert (entry["target"], entry["original_target"]) == ("../../../shared", str(repo.resolve() / "shared"))
    _patch_shared(repo)

    row = _run(
        tmp_path, repo, record,
        'test "$(readlink cli/node_modules/@eicrud/shared)" = ../../../shared'
        " && grep -q PATCHED cli/node_modules/@eicrud/shared/index.js",
    )

    assert row["dependency_handoff"]["state"] == "materialized_watched", row["dependency_handoff"]
    assert row["status"] == "passed", row


def test_the_writer_gets_the_rewritten_link_and_the_one_kept_outside_too(tmp_path):
    outside = tmp_path / "outside"
    write(outside / "index.js", "module.exports = 'outside';\n")
    repo = tmp_path / "repo"
    _eicrud(repo)
    link(repo / "cli/node_modules/ext", str(outside))
    record = _image_tree(repo, tmp_path)
    _patch_shared(repo)
    worktree = tmp_path / "writer"
    git(repo, "worktree", "add", "-q", "--detach", str(worktree), "HEAD")

    with DependencySession(record, worktree, "Code", deadline=time.time() + 60) as session:
        report = session.report()
        target = os.readlink(worktree / "cli/node_modules/@eicrud/shared")
        source = (worktree / "cli/node_modules/@eicrud/shared/index.js").read_text()
        kept = os.readlink(worktree / "cli/node_modules/ext")

    assert report["status"] == "materialized", report
    assert (target, source) == ("../../../shared", "module.exports = 'PATCHED';\n")
    assert kept == str(outside)
    assert not (worktree / "cli/node_modules").exists()


def test_an_absolute_link_outside_the_workspace_is_kept_and_reported(tmp_path):
    outside = tmp_path / "outside"
    write(outside / "index.js", "module.exports = 'outside';\n")
    repo = tmp_path / "repo"
    _meriyah(repo)
    link(repo / "node_modules/ext", str(outside))

    record = _image_tree(repo, tmp_path)

    assert record["status"] == "ready", record
    assert record["resolution_warnings"]["codes"] == ["absolute_link_outside_workspace"], record
    row = _run(tmp_path, repo, record, f'test "$(readlink node_modules/ext)" = "{outside}"')
    assert row["dependency_handoff"]["state"] == "materialized_watched", row["dependency_handoff"]
    assert row["status"] == "passed", row


def test_a_candidate_s_own_node_modules_does_not_stop_the_hand_over(tmp_path):
    # The verifier sees the candidate's committed node_modules too: it is part of the delivered patch.
    repo = tmp_path / "repo"
    _meriyah(repo)
    record = _image_tree(repo, tmp_path)
    write(repo / "src/node_modules/tiny.js", "module.exports = 'candidate';\n")
    git(repo, "add", "-f", "src/node_modules/tiny.js")
    git(repo, "commit", "-q", "-m", "the candidate's own tiny")

    row = _run(tmp_path, repo, record, "grep -q tiny node_modules/tiny/index.js")

    assert row["dependency_handoff"]["state"] == "materialized_watched", row["dependency_handoff"]
    assert row["status"] == "passed", row


def _partly_ignored(root: Path) -> None:
    # node_modules/other is not ignored: its files would be part of the patch the verifier applies.
    _repo(root, {".gitignore": "node_modules/tiny/\n", "package.json": _manifest("app")})
    _install(root, "node_modules/tiny", "tiny")
    _install(root, "node_modules/other", "other")


def _nothing_ignored(root: Path) -> None:
    _repo(root, {".gitignore": "*.log\n", "package.json": _manifest("app")})
    _install(root, "node_modules/tiny", "tiny")


def _tracked_file_under_the_root(root: Path) -> None:
    _meriyah(root)
    git(root, "add", "-f", "node_modules/tiny/index.js")
    git(root, "commit", "-q", "-m", "a tracked file below the root")


def _root_is_a_link(root: Path) -> None:
    _repo(root, {".gitignore": "node_modules\nvendor/\n", "package.json": _manifest("app")})
    _install(root, "vendor/tiny", "tiny")
    link(root / "node_modules", "vendor")


def _relative_link_leaving_the_workspace(root: Path) -> None:
    _meriyah(root)
    write(root.parent / "outside/index.js", "module.exports = 0;\n")
    link(root / "node_modules/esc", "../../outside")


def _rewritten_link_leaving_the_workspace(root: Path) -> None:
    # Lexically inside the workspace, really outside: rewritten, it would leave the checkout.
    _meriyah(root)
    write(root.parent / "outside/index.js", "module.exports = 0;\n")
    link(root / "gate", "../outside")
    git(root, "add", "gate")
    git(root, "commit", "-q", "-m", "a tracked link out of the workspace")
    link(root / "node_modules/esc", str(root.resolve() / "gate"))


REFUSED = {
    "partly-ignored": (_partly_ignored, "entry_not_ignored"),
    "nothing-ignored": (_nothing_ignored, "entry_not_ignored"),
    "tracked-file-under-the-root": (_tracked_file_under_the_root, "tracked_under_root"),
    "root-is-a-link": (_root_is_a_link, "root_not_directory"),
    "relative-link-leaving-the-workspace": (_relative_link_leaving_the_workspace, "link_escapes"),
    "rewritten-link-leaving-the-workspace": (_rewritten_link_leaving_the_workspace, "link_escapes"),
}


@pytest.mark.parametrize("tree", sorted(REFUSED))
def test_what_the_image_tree_cannot_hand_over_is_refused(tmp_path, tree):
    build, code = REFUSED[tree]
    repo = tmp_path / "repo"
    build(repo)

    # The consistency proof (a tracked file below an ignored root fails it first) is not what is tested here.
    decision = unsupported_dependency_layout(
        repo, deadline=time.time() + 60, basis=BASIS_IMAGE_TREE, consistency=False,
    )
    record = _image_tree(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.reason_code, decision.layout) == (code, "image-tree"), decision
    # Nothing moved: the workspace keeps its tree.
    assert os.path.lexists(repo / ("node_modules" if tree != "root-is-a-link" else "vendor"))


def _eicrud_with_an_outside_link(root: Path, outside: Path) -> None:
    _eicrud(root)
    link(root / "cli/node_modules/ext", str(outside))


@pytest.mark.parametrize(
    "path,expected",
    [("cli/node_modules/@eicrud/shared", "../../../shared"), ("cli/node_modules/ext", None)],
    ids=["rewritten-inside", "kept-outside"],
)
def test_a_link_a_check_changes_is_put_back_before_the_next(tmp_path, path, expected):
    outside = tmp_path / "outside"
    write(outside / "index.js", "module.exports = 'outside';\n")
    repo = tmp_path / "repo"
    _eicrud_with_an_outside_link(repo, outside)
    record = _image_tree(repo, tmp_path)
    assert record["status"] == "ready", record
    wanted = expected or str(outside)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = run_wrapper(
        tmp_path, checkout, candidate,
        [derived("change", f"ln -sfn /nowhere {path}"), derived("after", f'test "$(readlink {path})" = "{wanted}"')],
        _handed(record),
    )

    after = next(row for row in rows if row["name"] == "after")
    assert after["status"] == "passed", after


def _arena_copied_from(original: Path, arena: Path, ignore: str = "node_modules/\n") -> None:
    """The caller's workspace ``original`` and the arena copied from it: the image's links still name ``original``."""
    original.mkdir(parents=True)
    write(original / "shared/index.js", "module.exports = 'original';\n")
    write(original / ".git/HEAD", "ref: refs/heads/main\n")
    _eicrud(arena, ignore)
    (arena / "cli/node_modules/@eicrud/shared").unlink()
    link(arena / "cli/node_modules/@eicrud/shared", str(original.resolve() / "shared"))
    link(arena / "cli/node_modules/head", str(original.resolve() / ".git/HEAD"))


def test_a_link_naming_the_caller_s_workspace_reaches_the_arena_copy_s_own_source(tmp_path):
    original = tmp_path / "caller"
    repo = tmp_path / "repo"
    _arena_copied_from(original, repo)

    record = capture_dependency_input(
        repo, tmp_path / "dependency-input", deadline=time.time() + 60, basis=BASIS_IMAGE_TREE, image_root=original,
    )

    assert record["status"] == "ready", record
    entries = {item["path"]: item for item in _manifest_of(record)["entries"]}
    shared = entries["cli/node_modules/@eicrud/shared"]
    assert (shared["target"], shared["original_target"]) == ("../../../shared", str(original.resolve() / "shared"))
    # .git is not copied into the arena and no patch reaches it: kept as it is, and reported.
    assert entries["cli/node_modules/head"].get("outside") is True
    assert record["resolution_warnings"]["samples"] == ["cli/node_modules/head"], record
    _patch_shared(repo)
    row = _run(tmp_path, repo, record, "grep -q PATCHED cli/node_modules/@eicrud/shared/index.js")
    assert row["dependency_handoff"]["state"] == "materialized_watched", row["dependency_handoff"]
    assert row["status"] == "passed", row


def test_without_the_caller_s_workspace_such_a_link_stays_outside(tmp_path):
    original = tmp_path / "caller"
    repo = tmp_path / "repo"
    _arena_copied_from(original, repo)

    record = _image_tree(repo, tmp_path)

    assert record["status"] == "ready", record
    assert "cli/node_modules/@eicrud/shared" in record["resolution_warnings"]["samples"], record


def test_eicrud_s_own_ignore_rules_and_caller_links_are_handed_over(tmp_path):
    """The real eicrud image: `/node_modules` and `**/node_modules/**`, so `cli/node_modules` itself is not ignored."""
    original = tmp_path / "caller"
    repo = tmp_path / "repo"
    _arena_copied_from(original, repo, ignore="/node_modules\n**/node_modules/**\n")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60, basis=BASIS_IMAGE_TREE)
    record = capture_dependency_input(
        repo, tmp_path / "dependency-input", deadline=time.time() + 60, basis=BASIS_IMAGE_TREE, image_root=original,
    )

    assert (decision.status, decision.routes) == ("supported", False), decision
    assert record["status"] == "ready", record
    _patch_shared(repo)
    row = _run(tmp_path, repo, record, "grep -q PATCHED cli/node_modules/@eicrud/shared/index.js")
    assert row["dependency_handoff"]["state"] == "materialized_watched", row["dependency_handoff"]
    assert row["status"] == "passed", row
