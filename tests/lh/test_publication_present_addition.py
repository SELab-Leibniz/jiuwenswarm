"""Publication into a caller that already holds a file the candidate adds.

A machine-local build product - a compiled extension built in place, a
dependency's tool link - is ignored in the caller, so the S0 freeze never
records it and the caller-against-S0 comparison never looks at it. Such a
product sits beside tracked sources, so the controller's own build/cache
exclusions cannot name its directory, and the only remaining ownership signal
the capture has is the candidate's own ignore rules: once a candidate stops
hiding the path, ``git add -A`` takes the copy the role's build left in the
worker worktree into the candidate tree, and the exported patch then creates a
file the caller already has. Git refuses the whole patch over that one path,
and reports the same line whether the present file is the one the candidate
adds or an unrelated file of the same name, so every real source change in the
patch is lost with it.

Publication decides from the bytes on both sides instead: a path whose caller
file already is the candidate's entry is kept as it is, every other path keeps
the patch's own checked write, and the whole published tree is still reviewed
against the candidate tree before a receipt is recorded.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from jiuwenswarm.lh import publication, run_json
from jiuwenswarm.lh.publication import apply_candidate
from jiuwenswarm.pact_core._runtime_serialization import decode
from jiuwenswarm.pact_core.runtime.export import ExportReceipt
from test_publication_submodule_checkout import Export, _export, _git, _run_lh

# What the caller's own build left in its workspace, and what the role's build
# writes again in the worker worktree: the same bytes at the same paths.
_EXTENSION = b"\x7fELF\x02 machine-local stencil extension\n\x00"
_TOOL_TARGET = "../../.deps/stencil-runner/bin/runner.js"
_SOURCE = "def mode(name):\n    return name\n"
_FIXED = "def mode(name):\n    return name or 'constant'\n"
_IGNORED = "*.so\ntools/bin/\n"
_REFUSED = "already exists in working directory"


def _caller(root: Path) -> Path:
    """A committed checkout whose ignored, untracked build products are not in S0."""
    caller = root / "caller"
    (caller / "pkg").mkdir(parents=True)
    (caller / "tools").mkdir()
    _git(caller, "init", "-q")
    (caller / "app.py").write_text("VALUE = 1\n")
    (caller / "pkg/stencil.py").write_text(_SOURCE)
    (caller / "tools/build.sh").write_text("#!/bin/sh\nexit 0\n")
    (caller / ".gitignore").write_text(_IGNORED)
    _git(caller, "add", "-A")
    _git(caller, "commit", "-q", "-m", "base")
    # The build products: ignored, untracked, each one beside tracked sources.
    extension = caller / "pkg/_stencil.so"
    extension.write_bytes(_EXTENSION)
    extension.chmod(0o755)
    (caller / "tools/bin").mkdir()
    (caller / "tools/bin/runner").symlink_to(_TOOL_TARGET)
    return caller


def _source_only(workdir: Path) -> None:
    """The change the task asked for, with nothing of the environment in it."""
    (workdir / "pkg/stencil.py").write_text(_FIXED)


def _source_and_extension(workdir: Path) -> None:
    """The same change, plus the compiled extension a narrowed rule stops hiding."""
    _source_only(workdir)
    (workdir / ".gitignore").write_text("tools/bin/\n")
    built = workdir / "pkg/_stencil.so"
    built.write_bytes(_EXTENSION)
    built.chmod(0o755)


def _source_and_tool_link(workdir: Path) -> None:
    _source_only(workdir)
    (workdir / ".gitignore").write_text("*.so\n")
    (workdir / "tools/bin").mkdir(parents=True)
    (workdir / "tools/bin/runner").symlink_to(_TOOL_TARGET)


def _source_and_new_extension(workdir: Path) -> None:
    """One present path and one the caller does not have at all."""
    _source_and_extension(workdir)
    fresh = workdir / "pkg/_boundary.so"
    fresh.write_bytes(b"\x7fELF\x02 built by the role alone\n\x00")
    fresh.chmod(0o755)


def _source_and_pattern_path(workdir: Path) -> None:
    """A present path whose name reads as a wildmatch pattern, beside a plain one."""
    _source_and_extension(workdir)
    generated = workdir / "pkg/_stencil[1].so"
    generated.write_bytes(_EXTENSION)
    generated.chmod(0o755)


@dataclass(frozen=True)
class Frozen:
    caller: Path
    core: Path
    baseline: str
    source: Export
    extension: Export
    tool_link: Export
    with_new: Export


@pytest.fixture(scope="module")
def frozen(tmp_path_factory: pytest.TempPathFactory) -> Frozen:
    """One freeze of the pristine caller and the sealed candidates built from it."""
    root = tmp_path_factory.mktemp("present-addition")
    caller = _caller(root)
    core = run_json.prepare_arena(caller, root / "arena")
    baseline = _git(core, "rev-parse", "HEAD^{tree}").strip()
    # The build products are ignored, so the freeze holds the source alone.
    assert sorted(_git(core, "ls-tree", "-r", "--name-only", baseline).split()) == [
        ".gitignore",
        "app.py",
        "pkg/stencil.py",
        "tools/build.sh",
    ]
    frozen = Frozen(
        caller,
        core,
        baseline,
        _export(core, root / "source", _source_only),
        _export(core, root / "extension", _source_and_extension),
        _export(core, root / "toollink", _source_and_tool_link),
        _export(core, root / "withnew", _source_and_new_extension),
    )
    assert ("100755", "pkg/_stencil.so") in _entries(frozen, frozen.extension)
    assert ("120000", "tools/bin/runner") in _entries(frozen, frozen.tool_link)
    return frozen


@pytest.fixture(scope="module")
def patterned(tmp_path_factory: pytest.TempPathFactory) -> Frozen:
    """Its own freeze: the caller also holds a build product whose name is a pattern."""
    root = tmp_path_factory.mktemp("pattern-addition")
    caller = _caller(root)
    (caller / "pkg/_stencil[1].so").write_bytes(_EXTENSION)
    (caller / "pkg/_stencil[1].so").chmod(0o755)
    core = run_json.prepare_arena(caller, root / "arena")
    baseline = _git(core, "rev-parse", "HEAD^{tree}").strip()
    assert "pkg/_stencil[1].so" not in _git(core, "ls-tree", "-r", "--name-only", baseline)
    pattern = _export(core, root / "pattern", _source_and_pattern_path)
    frozen = Frozen(caller, core, baseline, pattern, pattern, pattern, pattern)
    assert ("100755", "pkg/_stencil[1].so") in _entries(frozen, pattern)
    return frozen


def _entries(frozen: Frozen, exported: Export) -> list[tuple[str, str]]:
    listed = []
    for line in _git(frozen.core, "ls-tree", "-r", exported.tree).splitlines():
        metadata, name = line.split("\t", 1)
        listed.append((metadata.split()[0], name))
    return sorted(listed, key=lambda row: row[1])


def _target(frozen: Frozen, tmp_path: Path) -> Path:
    target = tmp_path / "caller"
    shutil.copytree(frozen.caller, target, symlinks=True)
    return target


def _apply(frozen: Frozen, exported: Export, target: Path) -> tuple[list[str], str | None]:
    return apply_candidate(
        exported.selection, target, frozen.core, frozen.baseline, work_id=exported.work_id, deadline=None
    )


def _sealed_patch(exported: Export) -> bytes:
    report = json.loads(exported.selection.read_bytes())
    return decode(ExportReceipt, report["export"]).patch.read_bytes()


def _git_refusal(frozen: Frozen, exported: Export, target: Path) -> str:
    """What Git itself says about the sealed patch, run as publication runs it."""
    done = subprocess.run(
        [
            "git",
            f"--git-dir={frozen.core / '.git'}",
            f"--work-tree={target}",
            "apply",
            "--check",
            "--binary",
            "--whitespace=nowarn",
            "-",
        ],
        cwd=target,
        input=_sealed_patch(exported),
        capture_output=True,
        check=False,
    )
    assert done.returncode != 0
    return done.stderr.decode()


def _state(target: Path) -> dict[str, object]:
    """Everything publication must leave alone outside the published source."""
    artifacts: dict[str, object] = {}
    for name in ("pkg/_stencil.so", "pkg/_stencil[1].so", "tools/bin/runner"):
        path = target / name
        if not os.path.lexists(path):
            artifacts[name] = None
        elif path.is_symlink():
            artifacts[name] = ("link", os.readlink(path))
        else:
            artifacts[name] = ("file", path.read_bytes(), stat.S_IMODE(path.lstat().st_mode))
    return {
        "head": _git(target, "rev-parse", "HEAD"),
        "index": (target / ".git/index").read_bytes(),
        "staged": _git(target, "diff", "--cached", "--name-only"),
        "artifacts": artifacts,
    }


_PRESENT = {"compiled-extension": "extension", "dependency-tool-link": "tool_link"}


@pytest.mark.parametrize("present", list(_PRESENT))
def test_a_patch_git_refuses_whole_still_publishes_the_source_change(
    frozen: Frozen, tmp_path: Path, present: str
) -> None:
    candidate = getattr(frozen, _PRESENT[present])
    target = _target(frozen, tmp_path)
    before = _state(target)
    # The caller is S0 to publication: the build products are ignored there.
    assert publication._matches(target, frozen.core, frozen.baseline, lambda: None)
    assert _REFUSED in _git_refusal(frozen, candidate, target)

    changed, verified = _apply(frozen, candidate, target)

    assert verified is None and "pkg/stencil.py" in changed
    assert (target / "pkg/stencil.py").read_text() == _FIXED
    assert (target / "app.py").read_text() == "VALUE = 1\n"
    # The published tree is the candidate tree, including the file kept as it was.
    assert publication._matches(target, frozen.core, candidate.tree, lambda: None)
    assert _state(target)["artifacts"] == before["artifacts"]
    assert _state(target)["head"] == before["head"]
    assert _state(target)["index"] == before["index"]


@pytest.mark.parametrize("present", list(_PRESENT))
def test_publishing_again_rewrites_nothing(frozen: Frozen, tmp_path: Path, present: str) -> None:
    candidate = getattr(frozen, _PRESENT[present])
    target = _target(frozen, tmp_path)
    _apply(frozen, candidate, target)
    before = _state(target)
    stamp = (target / "pkg/stencil.py").lstat()

    assert _apply(frozen, candidate, target) == ([], None)

    after = (target / "pkg/stencil.py").lstat()
    assert os.path.samestat(stamp, after) and stamp.st_mtime_ns == after.st_mtime_ns
    assert _state(target) == before


def test_an_addition_the_caller_does_not_have_is_still_written(frozen: Frozen, tmp_path: Path) -> None:
    target = _target(frozen, tmp_path)
    assert _REFUSED in _git_refusal(frozen, frozen.with_new, target)

    changed, _ = _apply(frozen, frozen.with_new, target)

    assert "pkg/_boundary.so" in changed and "pkg/stencil.py" in changed
    assert (target / "pkg/_boundary.so").read_bytes() == b"\x7fELF\x02 built by the role alone\n\x00"
    assert (target / "pkg/_boundary.so").lstat().st_mode & stat.S_IXUSR
    assert (target / "pkg/_stencil.so").read_bytes() == _EXTENSION
    assert publication._matches(target, frozen.core, frozen.with_new.tree, lambda: None)


def test_a_candidate_without_a_present_addition_is_published_unchanged(
    frozen: Frozen, tmp_path: Path
) -> None:
    target = _target(frozen, tmp_path)
    before = _state(target)

    assert _apply(frozen, frozen.source, target) == (["pkg/stencil.py"], None)

    assert (target / "pkg/stencil.py").read_text() == _FIXED
    assert _state(target) == before | {"artifacts": before["artifacts"]}


def test_an_added_path_that_reads_as_a_pattern_is_left_to_the_patch(
    patterned: Frozen, tmp_path: Path
) -> None:
    """``git apply --exclude`` takes a wildmatch pattern, so such a path is not named."""
    frozen = patterned
    target = _target(frozen, tmp_path)
    before = _state(target)

    with pytest.raises(subprocess.CalledProcessError) as refusal:
        _apply(frozen, frozen.source, target)

    assert _REFUSED in refusal.value.stderr.decode()
    assert (target / "pkg/stencil.py").read_text() == _SOURCE
    assert _state(target) == before


def _replace_with_link(target: Path) -> None:
    (target / "pkg/_stencil.so").unlink()
    (target / "pkg/_stencil.so").symlink_to("stencil.py")


def _replace_link_with_file(target: Path) -> None:
    (target / "tools/bin/runner").unlink()
    (target / "tools/bin/runner").write_text(_TOOL_TARGET)


def _other_link_target(target: Path) -> None:
    (target / "tools/bin/runner").unlink()
    (target / "tools/bin/runner").symlink_to("../../.deps/other-runner/bin/runner.js")


_DRIFTS: dict[str, tuple[str, Callable[[Path], object]]] = {
    "other-bytes": (
        "extension",
        lambda target: (target / "pkg/_stencil.so").write_bytes(_EXTENSION + b"local edit\n"),
    ),
    "shorter-bytes": (
        "extension",
        lambda target: (target / "pkg/_stencil.so").write_bytes(_EXTENSION[:-4]),
    ),
    "other-executable-bit": ("extension", lambda target: (target / "pkg/_stencil.so").chmod(0o644)),
    "link-in-its-place": ("extension", _replace_with_link),
    "other-link-target": ("tool_link", _other_link_target),
    "file-in-the-links-place": ("tool_link", _replace_link_with_file),
}


@pytest.mark.parametrize("drift", list(_DRIFTS))
def test_a_present_file_that_differs_is_protected_and_nothing_is_delivered(
    frozen: Frozen, tmp_path: Path, drift: str
) -> None:
    attribute, damage = _DRIFTS[drift]
    candidate = getattr(frozen, attribute)
    target = _target(frozen, tmp_path)
    damage(target)
    before = _state(target)
    evidence: dict[str, object] = {}

    with pytest.raises(subprocess.CalledProcessError) as refusal:
        apply_candidate(
            candidate.selection,
            target,
            frozen.core,
            frozen.baseline,
            work_id=candidate.work_id,
            deadline=None,
            publication_evidence=evidence,
        )

    assert _REFUSED in refusal.value.stderr.decode()
    # No data of the caller was touched and no delivery was recorded.
    assert evidence == {}
    assert (target / "pkg/stencil.py").read_text() == _SOURCE
    assert (target / ".gitignore").read_text() == _IGNORED
    assert _state(target) == before


def test_the_hosted_entry_publishes_and_records_the_whole_candidate_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = _caller(tmp_path)
    before = _state(caller)

    seen, finished, final = _run_lh(tmp_path, monkeypatch, caller, _source_and_extension)

    assert finished["apply_error"] is None
    assert sorted(finished["applied_files"]) == [".gitignore", "pkg/_stencil.so", "pkg/stencil.py"]
    assert finished["publication"] == {"selected_tree": seen["selected"], "has_task_changes": True}
    assert final["status"] == "completed" and final["exit_code"] == 0
    assert (caller / "pkg/stencil.py").read_text() == _FIXED
    assert _state(caller)["artifacts"] == before["artifacts"]
    assert _state(caller)["head"] == before["head"]
    assert _state(caller)["index"] == before["index"]
    # The published rules no longer hide the build product, and the caller's own
    # index was not touched, so Git now reports it as the untracked file it is.
    assert _git(caller, "status", "--porcelain").split() == [
        "M", ".gitignore", "M", "pkg/stencil.py", "??", "pkg/_stencil.so",
    ]


def test_the_hosted_entry_reports_the_refusal_when_the_present_file_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = _caller(tmp_path)
    (caller / "pkg/_stencil.so").write_bytes(_EXTENSION + b"the caller's own build\n")
    before = _state(caller)

    _seen, finished, final = _run_lh(tmp_path, monkeypatch, caller, _source_and_extension)

    assert _REFUSED in finished["apply_error"]
    assert finished["applied_files"] == [] and "publication" not in finished
    assert finished["verified_workspace_tree"] is None
    assert final["exit_code"] == 5
    assert (caller / "pkg/stencil.py").read_text() == _SOURCE
    assert _state(caller) == before
