# Copyright (c) 2026 Chrys. All rights reserved.

"""Offline pnpm and npm dependency parity for hosted suite role and check checkouts.

The prepared run-json arena is disposable.  Before Core starts, the installed
dependency roots are discovered from *every* outer ``node_modules`` directory in
that arena, qualified against the tracked lock file and package manifests, and
then moved into a controller-private input that Core never sees.  Each writer
call receives a fresh short-lived copy of that input; the copy is removed again
before Core captures the candidate.  Each public verification of a candidate
whose manifests and lock files are still the captured ones receives its own
copy in Core's disposable verification checkout (see ``check_prerequisites``).

Four layouts are supported.  A pnpm workspace is qualified against the tracked
root ``pnpm-lock.yaml`` importers.  An npm project has one root
``node_modules`` whose installed package versions (npm's own
``node_modules/.package-lock.json``) are the ones the tracked root
``package-lock.json`` or ``npm-shrinkwrap.json`` locks.  Rule B: an npm
workspace whose lock installs below workspace packages keeps those
``<P>/node_modules`` too, and rule D: a pnpm 10 workspace without a tracked root
``package.json`` keeps its pure virtual store and importer roots.  For B and D
the tracked lock alone decides the expected tree (``dependency_layouts``):
every location, dependency edge, link and ``.bin`` entry is derived and
compared with the disk in both directions, and the manifest (v2) carries the
expected entries every consumer checks again after copying.  Ambiguity rejects
the whole set: a partially installed tree could silently resolve a child
importer through an ancestor.  Rejected and skipped captures never modify the arena; a
move that cannot be rolled back raises ``DependencyIntegrityError`` instead of
letting Core start from a partial tree.  The caller's checkout and Git index are
never modified.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import yaml

from jiuwenswarm.pact_core.artifacts import atomic_write_text

from .check_prerequisites import (
    DependencyBinding,
    ignore_findings,
    materialized_paths,
    parse_ignore_verdicts,
    read_bounded,
    verify_expected_layout,
)
from .dependency_layouts import Plan, npm_plan, npm_workspace_locations, pnpm_declared_links, pnpm_no_root_plan

CAPTURE_SCHEMA = "long-horizon/dependency-input/v1"
# v2 adds the expected entries, edges and bundled packages (C2) and records each
# identity file as ``"<mode> <blob>"`` (P4); v1 manifests stay readable.
MANIFEST_SCHEMA = "long-horizon/dependency-manifest/v2"
MANIFEST_SCHEMA_V1 = "long-horizon/dependency-manifest/v1"
# What a capture hands over. ``tracked-lock``: a tree proved to be the one the tracked
# lock describes. ``image-tree`` (``--dependency-parity verifier``): the tree the task
# image installed, byte for byte and in place, as the verifier runs the delivered
# patch against it; no lock is consulted.
BASIS_TRACKED_LOCK = "tracked-lock"
BASIS_IMAGE_TREE = "image-tree"
DEFAULT_MAX_TOTAL_BYTES = 1024 * 1024 * 1024
DEFAULT_MAX_ENTRIES = 200_000
DEFAULT_MAX_LOCK_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_MANIFEST_BYTES = 16 * 1024 * 1024
DEFAULT_GIT_TIMEOUT = 20.0
_FREE_SPACE_MARGIN = 16 * 1024 * 1024
_CHUNK = 1024 * 1024
_MAX_IDENTITY_FILES = 4096
_MAX_TREE_BYTES = 64 * 1024 * 1024

_NPM_LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json")
_OTHER_LOCKFILES = frozenset(
    {
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
    }
)
_IDENTITY_NAMES = _OTHER_LOCKFILES | {"package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml",
                                      "pnpm-workspace.yml"}
_MANAGER_MARKERS = (".package-lock.json", ".yarn-integrity", ".yarn-state.yml")
# Package-manager and environment configuration is excluded by name only.  Its
# contents are never read, hashed, or copied into a role checkout.
_PRIVATE_NAMES = frozenset(
    {
        ".npmrc",
        ".pnpmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".netrc",
        ".git-credentials",
        ".DS_Store",
        ".env",
        "npm-debug.log",
        "pnpm-debug.log",
        "yarn-error.log",
    }
)
_PRIVATE_PREFIXES = (".env.",)
# How many chmod failures of one seal are named in the capture record.
_SEAL_FAILURES_LISTED = 20

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def descriptor_cleanup_available() -> bool:
    """Whether this platform provides the descriptor-anchored deletion contract."""
    if not (_O_DIRECTORY and _O_NOFOLLOW):
        return False
    dir_fd_functions = (os.open, os.stat, os.unlink, os.rmdir)
    if any(function not in os.supports_dir_fd for function in dir_fd_functions):
        return False
    if os.listdir not in os.supports_fd:
        return False
    return os.stat in os.supports_follow_symlinks


class DependencyIntegrityError(RuntimeError):
    """A materialized dependency root could not be safely removed or restored."""


class _Skip(Exception):
    """The common layout is not safely available; keep the ordinary writer flow.

    ``code`` is a fixed label (never derived from a path or Git output) that the
    preflight decision table and the closed observation fields use.
    """

    def __init__(self, message: str = "", *, code: str = "skipped") -> None:
        super().__init__(message)
        self.code = code


class _Reject(Exception):
    """The dependency group is unsafe or ambiguous; never materialize any root."""

    def __init__(self, message: str = "", *, code: str = "rejected") -> None:
        super().__init__(message)
        self.code = code


class _Changed(Exception):
    """A directory component no longer has the identity observed at install."""


@dataclass(frozen=True)
class DependencyReport:
    role: str
    status: str
    reason: str
    roots: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "schema": CAPTURE_SCHEMA,
            "role": self.role,
            "status": self.status,
            "reason": self.reason,
            "roots": list(self.roots),
        }


def _is_private(name: str) -> bool:
    return name in _PRIVATE_NAMES or name.startswith(_PRIVATE_PREFIXES)


def _safe_part(part: str) -> bool:
    return bool(part) and part not in {".", ".."} and "/" not in part and "\0" not in part


def _safe_relative(value: str | Path) -> bool:
    text = str(value).replace("\\", "/")
    if not text or text.startswith("/"):
        return False
    return all(_safe_part(part) for part in text.split("/"))


def _is_within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
    except ValueError:
        return False
    return True


def _git_env() -> dict[str, str]:
    return {
        **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "LC_ALL": "C",
    }


def _git(
    cwd: Path,
    *args: str,
    deadline: float | None = None,
    clock: Callable[[], float] = time.time,
    check: bool = True,
    timeout: float = DEFAULT_GIT_TIMEOUT,
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    remaining = float(timeout)
    if deadline is not None:
        remaining = min(remaining, max(0.0, float(deadline) - clock()))
        if remaining <= 0:
            raise _Skip("dependency Git inspection deadline reached", code="deadline")
    source: dict[str, Any] = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    try:
        process = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=remaining,
            env=_git_env(),
            **source,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _Skip(f"dependency Git inspection failed: {exc}", code="git_failed") from exc
    if check and process.returncode != 0:
        detail = process.stderr.decode("utf-8", errors="replace").strip()
        raise _Skip(f"dependency Git inspection failed: {detail or process.returncode}", code="git_failed")
    return process


def _tracked_files(worktree: Path, *, deadline: float | None, clock: Callable[[], float]) -> tuple[str, ...]:
    output = _git(worktree, "ls-tree", "-r", "-z", "--name-only", "HEAD", deadline=deadline, clock=clock).stdout
    if len(output) > _MAX_TREE_BYTES:
        raise _Skip("tracked tree exceeds the dependency read bound", code="tree_bound")
    return tuple(path for path in output.decode("utf-8", errors="surrogateescape").split("\0") if path)


def _tracked_blob(
    worktree: Path,
    path: str,
    *,
    max_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> bytes:
    size_output = _git(
        worktree, "cat-file", "-s", f"HEAD:{path}", deadline=deadline, clock=clock
    ).stdout.strip()
    try:
        size = int(size_output)
    except ValueError as exc:
        raise _Skip(f"cannot size tracked file {path}", code="git_failed") from exc
    if size > max_bytes:
        raise _Reject(f"tracked file is larger than the dependency read bound: {path}", code="read_bound")
    data = _git(worktree, "cat-file", "blob", f"HEAD:{path}", deadline=deadline, clock=clock).stdout
    if len(data) > max_bytes:
        raise _Reject(f"tracked file is larger than the dependency read bound: {path}", code="read_bound")
    return data


def _tracked_dirs(files: tuple[str, ...]) -> frozenset[str]:
    directories: set[str] = set()
    for path in files:
        parts = path.split("/")
        for index in range(1, len(parts)):
            directories.add("/".join(parts[:index]))
    return frozenset(directories)


def _normalise_importer(key: object) -> str:
    if not isinstance(key, str):
        raise _Reject("pnpm lock importer is not a string", code="lock_invalid")
    value = key.strip()
    if value.startswith("./"):
        value = value[2:]
    value = value.rstrip("/")
    if value in {"", "."}:
        return ""
    if not _safe_relative(value):
        raise _Reject(f"unsupported pnpm lock importer: {key!r}", code="lock_invalid")
    return value


def _lock_importers(
    data: bytes,
    *,
    max_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> frozenset[str]:
    if len(data) > max_bytes:
        raise _Reject("pnpm lock exceeds the dependency read bound", code="read_bound")
    try:
        parsed = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise _Reject(f"pnpm lock is not safe YAML: {exc}", code="lock_invalid") from exc
    if not isinstance(parsed, dict):
        raise _Reject("pnpm lock is not an object", code="lock_invalid")
    importers = parsed.get("importers")
    if not isinstance(importers, dict) or not importers:
        raise _Reject("pnpm lock has no importers", code="lock_invalid")
    if deadline is not None and clock() >= deadline:
        raise _Skip("dependency lock inspection deadline reached", code="deadline")
    return frozenset(_normalise_importer(key) for key in importers)


def _check_time(deadline: float | None, clock: Callable[[], float]) -> None:
    if deadline is not None and clock() >= deadline:
        raise _Skip("dependency deadline reached", code="deadline")


def _scan_roots(
    workspace: Path,
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> list[tuple[str, os.stat_result]]:
    """Find every outer ``node_modules`` without following any symlink."""
    found: list[tuple[str, os.stat_result]] = []
    stack: list[tuple[Path, str]] = [(workspace, "")]
    seen = 0
    while stack:
        directory, prefix = stack.pop()
        _check_time(deadline, clock)
        try:
            with os.scandir(directory) as iterator:
                children = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            raise _Reject(f"cannot scan prepared arena: {exc}", code="scan_failed") from exc
        for child in children:
            seen += 1
            if seen > max_entries:
                raise _Reject("prepared arena exceeds the dependency scan entry bound", code="scan_bound")
            name = child.name
            relative = f"{prefix}/{name}" if prefix else name
            try:
                info = child.stat(follow_symlinks=False)
            except OSError as exc:
                raise _Reject(f"cannot inspect prepared arena entry {relative}: {exc}", code="scan_failed") from exc
            if name == "node_modules":
                # An outer dependency root is never descended into while the
                # arena is being searched; its manifest/copy is handled later.
                found.append((relative, info))
                continue
            if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) and name not in {".git", ".pact"}:
                stack.append((Path(child.path), relative))
            if seen % 256 == 0:
                _check_time(deadline, clock)
    return sorted(found, key=lambda item: item[0])


def _lstat(path: Path) -> os.stat_result:
    return os.lstat(path)


def _regular_file(path: Path, what: str, *, code: str = "install_record_missing") -> None:
    try:
        info = _lstat(path)
    except OSError as exc:
        raise _Reject(f"missing {what}: {exc}", code=code) from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise _Reject(f"{what} is not a regular file", code=code)


def _real_directory(path: Path, what: str) -> None:
    try:
        info = _lstat(path)
    except OSError as exc:
        raise _Reject(f"missing {what}: {exc}", code="entry_unsupported") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise _Reject(f"{what} is not a real directory", code="entry_unsupported")


def _is_real_directory(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _assert_safe_parents(base: Path, relative: str) -> None:
    current = base
    parts = relative.split("/")
    for part in parts[:-1]:
        current = current / part
        try:
            info = _lstat(current)
        except OSError as exc:
            raise _Reject(f"missing dependency ancestor {current}: {exc}", code="root_parent_not_directory") from exc
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise _Reject(f"dependency ancestor is not a real directory: {current}", code="root_parent_not_directory")


def _assert_ignored(
    worktree: Path,
    relative: str,
    *,
    deadline: float | None,
    clock: Callable[[], float],
) -> None:
    """Whether Git ignores one dependency root; a Git failure is not "not ignored"."""
    process = _git(
        worktree,
        "check-ignore",
        "-q",
        "--no-index",
        "--",
        relative,
        deadline=deadline,
        clock=clock,
        check=False,
    )
    if process.returncode == 1:
        raise _Reject(f"dependency root is not ignored by the tracked rules: {relative}", code="root_not_ignored")
    if process.returncode != 0:
        raise _Skip(f"dependency Git inspection failed: check-ignore {relative}", code="git_failed")


def _note(findings: list[Exception] | None, problem: Exception) -> None:
    """Raise ``problem`` (the capture) or record it and go on (the preflight)."""
    if findings is None:
        raise problem
    findings.append(problem)


def _passes(findings: list[Exception] | None, check: Callable[..., Any], *args: Any, **kwargs: Any) -> bool:
    """Run one check; in preflight mode a failure is recorded and ``False`` returned."""
    ok, _result = _value(findings, check, *args, **kwargs)
    return ok


def _value(findings: list[Exception] | None, read: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[bool, Any]:
    """Run one check that produces a value: ``(ok, value)``.

    Without ``findings`` (the capture) a failure is raised unchanged. With a
    list (the preflight) it is recorded and ``(False, None)`` returned, so the
    remaining independent checks still run.
    """
    if findings is None:
        return True, read(*args, **kwargs)
    try:
        return True, read(*args, **kwargs)
    except (_Skip, _Reject) as exc:
        findings.append(exc)
    except OSError as exc:
        findings.append(_Skip(f"cannot read dependency metadata: {exc}", code="read_failed"))
    return False, None


def _same_bytes(path: Path, expected: bytes) -> bool:
    """Whether a regular file holds exactly ``expected``; read only when the sizes agree.

    ``expected`` is a tracked blob already held within its read bound, so the
    read is bounded by it; a file of another size is simply different.
    """
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise _Skip(f"cannot read dependency metadata: {exc}", code="read_failed") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size != len(expected):
        return False
    data = read_bounded(str(path), len(expected))
    if data is None:
        raise _Skip("cannot read dependency metadata", code="read_failed")
    return data == expected


def _validate_roots(
    workspace: Path,
    worktree: Path,
    roots: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    importers: frozenset[str],
    lock_bytes: bytes,
    *,
    max_lock_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception] | None = None,
) -> tuple[str, ...]:
    """Qualify every root of a pnpm workspace against the tracked root lock.

    Without ``findings`` the first problem is raised (the capture). With a
    list, every check runs and each problem is recorded (the preflight).
    """
    tracked_set = set(tracked)
    accepted: list[str] = []
    for relative, info in roots:
        if not _safe_relative(relative):
            _note(findings, _Reject(f"unsupported dependency root: {relative!r}", code="root_path_unsafe"))
            continue
        parent = relative[: -len("/node_modules")] if "/" in relative else ""
        manifest_path = "package.json" if not parent else f"{parent}/package.json"
        if manifest_path not in tracked_set:
            _note(
                findings,
                _Reject(f"dependency root has no tracked package manifest: {relative}", code="root_without_manifest"),
            )
        if parent not in importers:
            _note(findings, _Reject(f"dependency root is not a pnpm lock importer: {relative}", code="root_not_importer"))
        if any(
            tracked_path == relative or tracked_path.startswith(relative + "/")
            for tracked_path in tracked
        ):
            _note(findings, _Reject(f"tracked file exists under dependency root: {relative}", code="tracked_under_root"))
        real_root = stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
        if not real_root:
            _note(findings, _Reject(f"dependency root is not a real directory: {relative}", code="root_not_directory"))
        _passes(findings, _assert_safe_parents, workspace, relative)
        for lock in _OTHER_LOCKFILES:
            if (parent and f"{parent}/{lock}" in tracked_set) or os.path.lexists(
                workspace / (f"{parent}/{lock}" if parent else lock)
            ):
                _note(
                    findings,
                    _Reject(f"independent package-manager lock at {parent or '.'}: {lock}", code="independent_lock"),
                )
        if parent and (
            f"{parent}/pnpm-lock.yaml" in tracked_set
            or os.path.lexists(workspace / parent / "pnpm-lock.yaml")
        ):
            _note(findings, _Reject(f"nested package has an independent pnpm lock: {parent}", code="independent_lock"))
        _passes(findings, _assert_ignored, workspace, relative, deadline=deadline, clock=clock)
        if not real_root:
            # Nothing below a root that is not a real directory is looked at: that would
            # follow the link (review round 13).
            accepted.append(relative)
            continue
        nested_marker = workspace / (f"{parent}/node_modules" if parent else "node_modules")
        for marker in _MANAGER_MARKERS:
            if os.path.lexists(nested_marker / marker):
                _note(
                    findings,
                    _Reject(f"ambiguous package-manager marker under {relative}: {marker}", code="ambiguous_marker"),
                )
        if not parent and not (
            _is_real_directory(workspace / "node_modules") and _is_real_directory(workspace / "node_modules/.pnpm")
        ):
            _note(findings, _Reject("the root pnpm store is not a real directory", code="root_not_directory"))
        elif not parent:
            installed = workspace / "node_modules/.pnpm/lock.yaml"
            if _passes(
                findings, _regular_file, workspace / "node_modules/.modules.yaml", "node_modules/.modules.yaml"
            ) and _passes(findings, _regular_file, installed, "node_modules/.pnpm/lock.yaml"):
                read, same = _value(findings, _same_bytes, installed, lock_bytes)
                if read and not same:
                    _note(
                        findings,
                        _Reject("installed pnpm lock differs from the tracked root lock", code="pnpm_lock_drift"),
                    )
        else:
            nested_lock = workspace / relative / ".pnpm/lock.yaml"
            if os.path.lexists(workspace / relative / ".pnpm") and not _is_real_directory(workspace / relative / ".pnpm"):
                _note(findings, _Reject(f"nested pnpm store is not a real directory: {relative}", code="root_not_directory"))
            elif os.path.lexists(nested_lock) and _passes(
                findings, _regular_file, nested_lock, f"{relative}/.pnpm/lock.yaml"
            ):
                read, same = _value(findings, _same_bytes, nested_lock, lock_bytes)
                if read and not same:
                    _note(
                        findings,
                        _Reject(f"nested package has a different pnpm lock: {relative}", code="pnpm_lock_drift"),
                    )
            nested_marker = workspace / relative / ".modules.yaml"
            if os.path.lexists(nested_marker):
                _passes(findings, _regular_file, nested_marker, f"{relative}/.modules.yaml")
        accepted.append(relative)
    if "node_modules" not in [relative for relative, _info in roots]:
        _note(
            findings,
            _Reject(
                "dependency group has no qualified top-level pnpm installation at the root node_modules",
                code="no_top_level_root",
            ),
        )
    if len(accepted) != len(set(accepted)):
        _note(findings, _Reject("ambiguous dependency root set", code="ambiguous_roots"))
    return tuple(sorted(accepted))


def _npm_packages(
    data: bytes,
    what: str,
    *,
    invalid_code: str = "lock_invalid",
    version_code: str = "npm_lock_v1",
) -> dict[str, dict]:
    """Return the ``packages`` map of an npm lock file (version 2 or 3)."""
    try:
        parsed = json.loads(data)
    except (UnicodeDecodeError, ValueError) as exc:
        raise _Reject(f"{what} is not valid JSON: {exc}", code=invalid_code) from exc
    packages = parsed.get("packages") if isinstance(parsed, dict) else None
    if not isinstance(packages, dict):
        raise _Skip(f"{what} has no packages map (npm lock file version 2 or later is required)", code=version_code)
    if any(not isinstance(key, str) or not isinstance(value, dict) for key, value in packages.items()):
        raise _Reject(f"{what} has a malformed packages map", code=invalid_code)
    return packages


def _compare_install_record(
    installed: dict[str, dict],
    locked: dict[str, dict],
    *,
    prefix: str,
    drift_code: str,
    deadline: float | None,
    clock: Callable[[], float],
) -> None:
    """Every package an install record names is the tracked lock's, at the same version and source.

    ``prefix`` places a nested record's keys (``node_modules/x`` below ``P``) at
    their location in the root lock (``P/node_modules/x``).
    """
    for key, entry in installed.items():
        _check_time(deadline, clock)
        location = f"{prefix}/{key}" if prefix and key else key
        expected = locked.get(location)
        if key == "" or expected is None:
            raise _Reject(f"installed npm package is not in the tracked lock: {location or '.'}", code=drift_code)
        for field in ("version", "resolved", "integrity"):
            if field in entry and field in expected and entry[field] != expected[field]:
                raise _Reject(
                    f"installed npm package differs from the tracked lock: {location} ({field})", code=drift_code
                )
        if entry.get("link") is True and entry.get("resolved") != expected.get("resolved"):
            raise _Reject(f"installed npm workspace link differs from the tracked lock: {location}", code=drift_code)


def _qualify_npm_root(
    workspace: Path,
    info: os.stat_result,
    tracked: tuple[str, ...],
    lock_name: str,
    lock_bytes: bytes,
    *,
    max_lock_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
    drift_code: str = "install_drift",
    findings: list[Exception] | None = None,
) -> None:
    """Qualify the root ``node_modules`` itself against the tracked npm lock.

    npm records what it installed in ``node_modules/.package-lock.json``. Every
    installed package must be one the tracked lock locks, at the same version
    (and the same source, when both record it); a package the lock names but
    the install omitted (an optional or platform package) is simply absent.
    Other package managers make the set ambiguous. Without ``findings`` the
    first problem is raised; with a list every check runs.
    """
    tracked_set = set(tracked)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        # Nothing below it is read: that would follow the link.
        _note(findings, _Reject("dependency root is not a real directory: node_modules", code="root_not_directory"))
        return
    if any(path == "node_modules" or path.startswith("node_modules/") for path in tracked):
        _note(findings, _Reject("tracked file exists under dependency root: node_modules", code="tracked_under_root"))
    for lock in _OTHER_LOCKFILES | {"pnpm-lock.yaml"}:
        if lock != lock_name and (lock in tracked_set or os.path.lexists(workspace / lock)):
            _note(findings, _Reject(f"independent package-manager lock at .: {lock}", code="independent_lock"))
    for marker in (".modules.yaml", ".pnpm", ".yarn-integrity", ".yarn-state.yml"):
        if os.path.lexists(workspace / "node_modules" / marker):
            _note(
                findings,
                _Reject(f"ambiguous package-manager marker under node_modules: {marker}", code="ambiguous_marker"),
            )
    _passes(findings, _assert_ignored, workspace, "node_modules", deadline=deadline, clock=clock)
    hidden = workspace / "node_modules/.package-lock.json"
    if not _passes(findings, _regular_file, hidden, "node_modules/.package-lock.json"):
        return
    if hidden.stat().st_size > max_lock_bytes:
        _note(findings, _Reject("installed npm lock exceeds the dependency read bound", code="read_bound"))
        return
    ok, locked = _value(findings, _npm_packages, lock_bytes, lock_name)
    if not ok:
        return
    ok, installed = _value(
        findings,
        _npm_packages,
        hidden.read_bytes(),
        "node_modules/.package-lock.json",
        invalid_code="install_record_invalid",
        version_code="install_record_invalid",
    )
    if not ok:
        return
    _passes(
        findings,
        _compare_install_record,
        installed,
        locked,
        prefix="",
        drift_code=drift_code,
        deadline=deadline,
        clock=clock,
    )


def _root_package_manager(
    workspace: Path,
    layout: str,
    *,
    max_lock_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> None:
    """The tracked root ``package.json`` is an object whose ``packageManager`` (if any) is ``layout``."""
    try:
        root_package = json.loads(
            _tracked_blob(workspace, "package.json", max_bytes=max_lock_bytes, deadline=deadline, clock=clock)
        )
    except (TypeError, ValueError) as exc:
        raise _Skip(f"root package.json is not valid JSON: {exc}", code="manifest_invalid") from exc
    if not isinstance(root_package, dict):
        raise _Skip("root package.json is not an object", code="manifest_invalid")
    manager = root_package.get("packageManager")
    if manager is not None and (not isinstance(manager, str) or not manager.startswith(layout + "@")):
        raise _Skip(f"root package manager is not {layout}", code="package_manager_mismatch")


def _identity_for_head(
    worktree: Path,
    *,
    max_bytes: int | None = None,
    deadline: float | None,
    clock: Callable[[], float],
    require: tuple[tuple[str, ...], ...] | None = None,
) -> dict[str, str]:
    """Return the tracked manifest/workspace/lock identity at one Git tree.

    Each file is recorded as ``"<mode> <blob>"``: Git blob IDs are content
    identities and the mode says whether the file is executable (P4). The
    expected map comes from the arena's frozen S0 tree and the observed map
    comes from the candidate HEAD; neither is inferred from the other side of
    the comparison. ``require`` lists, per basis, groups of which at least one
    file must be tracked (the capture's precondition); the writer compares the
    whole map instead.
    """
    del max_bytes  # The identity is read from tree metadata, not blob contents.
    output = _git(worktree, "ls-tree", "-r", "-z", "HEAD", deadline=deadline, clock=clock).stdout
    if len(output) > _MAX_TREE_BYTES:
        raise _Reject("candidate Git tree exceeds the dependency identity read bound", code="tree_bound")
    identity: dict[str, str] = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, separator, raw_name = record.partition(b"\t")
        if not separator:
            raise _Skip("dependency Git tree record is malformed", code="git_failed")
        parts = metadata.split()
        if len(parts) != 3:
            raise _Skip("dependency Git tree metadata is malformed", code="git_failed")
        mode, kind, oid = parts
        if kind != b"blob":
            continue
        path = raw_name.decode("utf-8", errors="surrogateescape")
        if path.rsplit("/", 1)[-1] not in _IDENTITY_NAMES:
            continue
        if len(identity) >= _MAX_IDENTITY_FILES:
            raise _Reject("candidate has too many manifest/workspace/lock files", code="identity_bound")
        identity[path] = mode.decode("ascii") + " " + oid.decode("ascii")
        if len(identity) % 256 == 0:
            _check_time(deadline, clock)
    for group in require or ():
        if not any(path in identity for path in group):
            raise _Skip("the files this layout is installed from are not tracked", code="untracked_lock")
    return identity


# What each basis must track: the tracked-lock layouts need a root package.json and
# a lock; rule D needs the workspace file and the pnpm lock instead.
_TRACKED_LOCK_FILES = (("package.json",), ("pnpm-lock.yaml", *_NPM_LOCKFILES))
_NO_ROOT_MANIFEST_FILES = (("pnpm-workspace.yaml", "pnpm-workspace.yml"), ("pnpm-lock.yaml",))


def _restore_roots(workspace: Path, input_root: Path, moved: list[str]) -> None:
    """Move detached roots back and fail closed when the arena is incomplete."""
    failures: list[str] = []
    for relative in reversed(moved):
        destination = input_root / "roots" / relative
        source = workspace / relative
        if not os.path.lexists(destination):
            if not os.path.lexists(source):
                failures.append(f"{relative} is missing")
            continue
        if os.path.lexists(source):
            failures.append(f"{relative} is occupied")
            continue
        try:
            source.parent.mkdir(parents=True, exist_ok=True)
            os.rename(destination, source)
        except OSError as exc:
            failures.append(f"{relative}: {exc}")
            continue
        if os.path.lexists(destination) or not os.path.lexists(source):
            failures.append(f"{relative} was not restored")
    if failures:
        raise DependencyIntegrityError(
            "dependency_integrity: could not restore the prepared arena: "
            + "; ".join(failures)
        )


def _discard_input(input_root: Path) -> None:
    try:
        shutil.rmtree(input_root)
    except OSError:
        pass


def _move_roots(workspace: Path, input_root: Path, roots: tuple[str, ...]) -> list[str]:
    moved: list[str] = []
    try:
        for relative in roots:
            destination = input_root / "roots" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.rename(workspace / relative, destination)
            moved.append(relative)
    except BaseException as exc:
        try:
            _restore_roots(workspace, input_root, moved)
        except DependencyIntegrityError as restore_exc:
            raise restore_exc from exc
        _discard_input(input_root)
        raise
    return moved


def _scan_manifest(
    input_root: Path,
    roots: tuple[str, ...],
    *,
    max_total_bytes: int,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
    image_tree_base: str | None = None,
    image_root: str | None = None,
) -> tuple[dict[str, object], ...]:
    """Every entry of the moved roots: files by size, mode and digest, links by target.

    ``image_tree_base`` (the workspace the roots were moved from) hands links
    over as the image-tree basis does (``_image_tree_link``); without it an
    absolute link is refused. ``image_root`` is the workspace it was copied from.
    """
    entries: list[dict[str, object]] = []
    total = 0
    for relative in roots:
        root = input_root / "roots" / relative
        _real_directory(root, f"private dependency root {relative}")
        entries.append({"path": relative, "kind": "dir", "mode": stat.S_IMODE(_lstat(root).st_mode)})
        stack: list[tuple[Path, str]] = [(root, relative)]
        while stack:
            directory, prefix = stack.pop()
            _check_time(deadline, clock)
            try:
                with os.scandir(directory) as iterator:
                    children = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise _Skip(f"cannot inspect private dependency root {relative}: {exc}", code="read_failed") from exc
            for child in children:
                if _is_private(child.name):
                    continue
                name = f"{prefix}/{child.name}"
                if not _safe_relative(name):
                    raise _Reject(f"unsupported dependency entry: {name!r}", code="entry_unsupported")
                try:
                    info = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise _Skip(f"cannot inspect dependency entry {name}: {exc}", code="read_failed") from exc
                mode = stat.S_IMODE(info.st_mode)
                if stat.S_ISLNK(info.st_mode):
                    target = os.readlink(child.path)
                    if image_tree_base is not None:
                        entries.append({"path": name, "kind": "link", **_image_tree_link(name, target, image_tree_base, image_root)})
                    elif os.path.isabs(target):
                        raise _Reject(f"absolute dependency link: {name}", code="absolute_link")
                    else:
                        entries.append({"path": name, "kind": "link", "target": target})
                elif stat.S_ISDIR(info.st_mode):
                    entries.append({"path": name, "kind": "dir", "mode": mode})
                    stack.append((Path(child.path), name))
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if total > max_total_bytes:
                        raise _Skip("dependency roots exceed the configured byte cap", code="byte_cap")
                    entries.append(
                        {
                            "path": name,
                            "kind": "file",
                            "size": info.st_size,
                            "mode": mode,
                            "sha256": _sha256_file(child.path, deadline=deadline, clock=clock),
                        }
                    )
                else:
                    raise _Reject(f"unsupported dependency entry type: {name}", code="entry_unsupported")
                if len(entries) > max_entries:
                    raise _Skip("dependency roots exceed the configured entry cap", code="entry_cap")
                if len(entries) % 256 == 0:
                    _check_time(deadline, clock)
    return tuple(sorted(entries, key=lambda item: str(item["path"])))


def _bundled_digests(bundled: list[dict], entries: tuple[dict[str, object], ...]) -> list[dict[str, object]]:
    """Each bundled package with one digest over the manifest entries below it."""
    found = []
    for item in bundled:
        path = str(item["path"])
        digest = hashlib.sha256()
        for entry in entries:
            name = str(entry["path"])
            if name == path or name.startswith(path + "/"):
                digest.update(
                    json.dumps(
                        [name, entry["kind"], entry.get("sha256"), entry.get("target"), entry.get("mode")],
                        separators=(",", ":"),
                    ).encode("utf-8", "surrogateescape")
                    + b"\n"
                )
        found.append({"parent": item["parent"], "path": path, "sha256_tree": digest.hexdigest()})
    return found


def _sha256_file(path: Path | str, *, deadline: float | None, clock: Callable[[], float]) -> str:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            while True:
                _check_time(deadline, clock)
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError as exc:
        raise _Skip(f"cannot hash dependency file: {exc}", code="read_failed") from exc
    return digest.hexdigest()


def _seal_input(input_root: Path, entries: tuple[dict[str, object], ...]) -> list[str]:
    """Make the controller-private input read-only to ordinary role writes.

    The manifest is sealed like every captured file. Permission bits are not a
    hard boundary against a candidate that runs arbitrary project code as the
    same user; the digest the capture record carries is what authenticates the
    manifest. Each chmod that fails is returned (input-relative) so the capture
    record can say the seal is incomplete instead of silently ignoring it.
    """
    failures: list[str] = []
    for entry in sorted(entries, key=lambda item: str(item["path"]), reverse=True):
        relative = "roots/" + str(entry["path"])
        try:
            if entry["kind"] == "dir":
                os.chmod(input_root / relative, 0o500)
            elif entry["kind"] == "file":
                os.chmod(input_root / relative, 0o400)
        except OSError:
            failures.append(relative)
    for relative, mode in (("manifest.json", 0o400), ("roots", 0o500), (".", 0o500)):
        try:
            os.chmod(input_root / relative, mode)
        except OSError:
            failures.append(relative)
    return failures


PREFLIGHT_STATUSES = (
    "not_applicable",
    "invalid_arguments",
    "inspection_failed",
    "resource",
    "unsafe",
    "unsupported_layout",
    "supported",
)
# Reason codes whose preflight status is fixed by the decision table.
_INSPECTION_CODES = frozenset({"deadline", "git_failed", "scan_failed", "read_failed", "worktree_diverges"})
_RESOURCE_CODES = frozenset(
    {"scan_bound", "tree_bound", "read_bound", "identity_bound", "consistency_bound", "byte_cap", "entry_cap", "manifest_bound"}
)
# The only unsafe findings that route, in the order that decides between them.
ROUTABLE_UNSAFE_CODES = ("install_drift", "nested_install_record", "root_not_ignored")
_UNSUPPORTED_CODES = frozenset(
    {
        # A tracked lock this capture cannot derive the expected tree from (outside
        # the fixed range syntax, an npm alias, or a pnpm layout or name outside
        # the supported pnpm 10 range): a layout limit, not a finding about safety.
        "range_unsupported",
        "npm_alias_unsupported",
        # pnpm 10 shims export the install's absolute NODE_PATH: the caller's tree.
        "pnpm_shim_absolute_node_path",
        "npm_untracked_lock",
        "foreign_lock",
        "npm_multi_root_independent",
        "npm_workspace_roots",
        "pnpm_no_root_manifest",
        "package_manager_mismatch",
        "npm_lock_v1",
    }
)
# Closed layout labels of the preflight and the observation fields.
LAYOUT_LABELS = frozenset(
    {
        "none",
        "pnpm",
        "pnpm-no-root-manifest",
        "npm-root",
        "npm-workspace",
        "npm-multi-root",
        "npm-untracked-lock",
        "npm-foreign-lock",
        "unrecognised",
        "image-tree",
    }
)
_PNPM_MARKERS = (".modules.yaml", ".pnpm")
_YARN_MARKERS = (".yarn-integrity", ".yarn-state.yml")
_RULE_FILES = frozenset({".gitignore", ".gitattributes"})
# Attributes that make Git store something other than the working bytes.
_TRANSFORM_ATTRIBUTES = frozenset({b"filter", b"text", b"eol", b"crlf", b"ident", b"working-tree-encoding"})
# Configuration that would make the caller's repository and a fresh repository
# match or convert files differently (``core.autocrlf`` is checked by value).
# ``core.excludesFile`` is allowed: what any ignore rule outside the tracked
# ``.gitignore`` files changes is measured directly (``_extra_in_prepared_tree``).
_FORBIDDEN_CONFIG = frozenset({"core.eol", "core.attributesfile", "attr.tree", "init.templatedir"})
# Attributes whose only effect when a file is added is to turn CRLF into LF: a file
# without any CR byte is stored exactly as it is on disk.
_LINE_ENDING_ATTRIBUTES = frozenset({b"text", b"eol", b"crlf"})
# Untracked files a fresh ``git add -A`` may pick up without changing any verdict:
# another package manager's lock only ever makes the capture reject.
_HARMLESS_EXTRA_LOCKS = frozenset({"yarn.lock", "bun.lock", "bun.lockb"})
_FALSE_VALUES = frozenset({"false", "no", "off", "0"})


@dataclass(frozen=True)
class LayoutDecision:
    """The preflight's one verdict about a hosted suite's dependency layout.

    ``status`` is one of ``PREFLIGHT_STATUSES``; ``reason_code`` and ``layout``
    are fixed labels, never paths or Git output. Only ``routes`` decides
    whether the request runs as an ordinary one-shot run.
    """

    status: str
    reason_code: str
    layout: str = "none"
    roots_count: int = 0

    @property
    def routes(self) -> bool:
        return self.status == "unsupported_layout" or (
            self.status == "unsafe" and self.reason_code in ROUTABLE_UNSAFE_CODES
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "reason_code": self.reason_code,
            "layout": self.layout,
            "roots_count": self.roots_count,
        }


def _status_of(code: str) -> str:
    if code in _INSPECTION_CODES:
        return "inspection_failed"
    if code in _RESOURCE_CODES:
        return "resource"
    if code in _UNSUPPORTED_CODES:
        return "unsupported_layout"
    return "unsafe"


def _rank(code: str) -> tuple[int, int]:
    """Lower is decided first: inspection, resource, unsafe, routable unsafe, unsupported."""
    status = _status_of(code)
    if status == "inspection_failed":
        return (2, 0)
    if status == "resource":
        return (3, 0)
    if status == "unsafe" and code in ROUTABLE_UNSAFE_CODES:
        return (5, ROUTABLE_UNSAFE_CODES.index(code))
    if status == "unsafe":
        return (4, 0)
    return (6, 0)


def _decide(findings: list[Exception], layout: str, roots_count: int) -> LayoutDecision:
    """Summarise every finding by the fixed priority of the decision table."""
    if not findings:
        return LayoutDecision("supported", "supported", layout, roots_count)
    codes = [str(getattr(problem, "code", "read_failed")) for problem in findings]
    # ``min`` keeps the first finding of the best rank: checks are recorded in a fixed order.
    code = min(codes, key=_rank)
    return LayoutDecision(_status_of(code), code, layout, roots_count)


def _common_root_checks(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    *,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception],
    root_ignored: bool = True,
) -> None:
    """The safety checks every root of every layout must pass.

    ``root_ignored`` asks Git about the bare root path too; the image-tree basis
    leaves it out (``_assert_materialized_ignored`` with ``files_only``).
    """
    for relative, info in found:
        if not _safe_relative(relative):
            findings.append(_Reject(f"unsupported dependency root: {relative!r}", code="root_path_unsafe"))
            continue
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            findings.append(_Reject(f"dependency root is not a real directory: {relative}", code="root_not_directory"))
        _passes(findings, _assert_safe_parents, workspace, relative)
        if any(path == relative or path.startswith(relative + "/") for path in tracked):
            findings.append(_Reject(f"tracked file exists under dependency root: {relative}", code="tracked_under_root"))
        if root_ignored:
            _passes(findings, _assert_ignored, workspace, relative, deadline=deadline, clock=clock)


def _root_links_contained(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception] | None = None,
) -> None:
    """Every link below every root stays inside the workspace and is relative.

    Run for every layout, the ones that route included: a root that would hand a
    check a path outside the workspace is unsafe whatever the layout.
    """
    base = os.path.realpath(workspace)
    seen = 0
    for relative, info in found:
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            continue
        for directory, dirnames, filenames in os.walk(workspace / relative, followlinks=False):
            _check_time(deadline, clock)
            for name in (*dirnames, *filenames):
                seen += 1
                if seen > max_entries:
                    raise _Skip("dependency roots exceed the scan entry bound", code="scan_bound")
                path = os.path.join(directory, name)
                if not os.path.islink(path):
                    continue
                target = os.readlink(path)
                shown = os.path.relpath(path, workspace)
                if os.path.isabs(target):
                    _note(findings, _Reject(f"absolute dependency link: {shown}", code="absolute_link"))
                elif os.path.commonpath([os.path.realpath(path), base]) != base:
                    _note(findings, _Reject(f"dependency link leaves the workspace: {shown}", code="link_escapes"))


# What the arena copy of the caller's workspace leaves out, at every depth (``prepare_arena``).
_NOT_IN_THE_ARENA = frozenset({".git", ".pact"})


def _image_tree_link(name: str, target: str, base: str, image_root: str | None = None) -> dict[str, object]:
    """How the image-tree basis hands over one link below a root.

    ``name`` is the link's path relative to the workspace ``base``. A relative
    link is kept as it is. An absolute link naming a place inside the workspace
    becomes the relative link to the same place, its original target recorded:
    in a checkout it then reaches the checkout's own (patched) file, as the
    image's link reaches the patched workspace in the verifier.

    ``image_root`` is the workspace ``base`` was copied from (the caller's, for
    the arena): the image's links still name places in it (``/app/shared``), so
    a target inside it is read as the same place in ``base`` and rewritten the
    same way. A place the copy left out (``.git``, ``.pact``) is no part of the
    patched workspace in the verifier either: such a link is kept as it is.

    Any other absolute link is kept and marked ``outside``: the verifier reads
    the same path, which no patch touches.
    """
    if not os.path.isabs(target):
        return {"target": target}
    normal = os.path.normpath(target)
    if os.path.commonpath([normal, base]) == base:
        inside = normal
    elif image_root is not None and os.path.commonpath([normal, image_root]) == image_root:
        relative = os.path.relpath(normal, image_root)
        if any(part in _NOT_IN_THE_ARENA for part in relative.split(os.sep)):
            return {"target": target, "outside": True}
        inside = base if relative == "." else os.path.join(base, relative)
    else:
        return {"target": target, "outside": True}
    rewritten = os.path.relpath(inside, os.path.join(base, os.path.dirname(name)))
    return {"target": rewritten.replace(os.sep, "/"), "original_target": target}


def _image_tree_links(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception],
    image_root: str | None = None,
) -> list[str]:
    """Every link below the roots, as the image-tree basis hands it over; returns the ones kept outside.

    A relative link, and an absolute one rewritten to a relative one, must
    really resolve inside the workspace (``link_escapes`` otherwise): in a
    checkout it would reach another place than in the image.
    """
    base = str(workspace)
    real_base = os.path.realpath(base)
    outside: list[str] = []
    seen = 0
    for relative, info in found:
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            continue
        for directory, dirnames, filenames in os.walk(workspace / relative, followlinks=False):
            _check_time(deadline, clock)
            for name in (*dirnames, *filenames):
                seen += 1
                if seen > max_entries:
                    raise _Skip("dependency roots exceed the scan entry bound", code="scan_bound")
                path = os.path.join(directory, name)
                if not os.path.islink(path):
                    continue
                shown = os.path.relpath(path, workspace).replace(os.sep, "/")
                handed = _image_tree_link(shown, os.readlink(path), base, image_root)
                if handed.get("outside"):
                    outside.append(shown)
                    continue
                resolved = os.path.realpath(os.path.join(os.path.dirname(path), str(handed["target"])))
                if os.path.commonpath([resolved, real_base]) != real_base:
                    findings.append(_Reject(f"dependency link leaves the workspace: {shown}", code="link_escapes"))
    return outside


def _qualify_image_tree(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception],
    image_root: str | None = None,
) -> tuple[tuple[str, ...], list[str], list[str]]:
    """What the image-tree basis requires of every root, whatever the layout or lock.

    Each outer ``node_modules`` is a real directory below real directories,
    holds no tracked file and is ignored by the tracked rules, every path the
    copy materializes included (P6, with the rule sources checked); every link
    stays inside the workspace unless it is an absolute one outside it. Returns
    the roots, the links kept outside the workspace and the queried paths.
    """
    # Only what the roots hold must be ignored: a directory never shows in `git status`.
    _common_root_checks(
        workspace, found, tracked, deadline=deadline, clock=clock, findings=findings, root_ignored=False,
    )
    roots = tuple(
        relative
        for relative, info in found
        if _safe_relative(relative) and stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
    )
    # Both record their own findings; ``_value`` records what they raise (a bound, a read).
    _ok, outside = _value(
        findings,
        lambda: _image_tree_links(
            workspace, found, max_entries=max_entries, deadline=deadline, clock=clock, findings=findings,
            image_root=image_root,
        ),
    )
    _ok, paths = _value(
        findings,
        lambda: _assert_materialized_ignored(
            workspace, roots, tracked, max_entries=max_entries, deadline=deadline, clock=clock, findings=findings,
            files_only=True,
        ),
    )
    return roots, list(outside or []), list(paths or [])


def _independent_npm_roots(
    found: list[tuple[str, os.stat_result]], tracked_set: set[str], root_lock: dict[str, dict] | None
) -> bool:
    """Separate npm projects in subdirectories, none of them claimed by a root lock.

    Every root is ``P/node_modules`` whose ``P`` tracks its own ``package.json``
    and exactly one npm lock, and no pnpm, yarn or bun lock. The repository
    root may track an npm lock of its own (delegation does), but only one that
    names no location, source entry or workspace link inside any ``P``: such a
    lock makes nothing a workspace of the root. ``root_lock`` is that lock's
    ``packages`` map, or ``None`` when the root tracks no npm lock.
    """
    if "pnpm-lock.yaml" in tracked_set:
        return False
    if any(lock in tracked_set for lock in _NPM_LOCKFILES) and root_lock is None:
        return False
    parents: list[str] = []
    for relative, _info in found:
        if "/" not in relative:
            return False
        parent = relative[: -len("/node_modules")]
        locks = [lock for lock in _NPM_LOCKFILES if f"{parent}/{lock}" in tracked_set]
        if f"{parent}/package.json" not in tracked_set or len(locks) != 1:
            return False
        if any(f"{parent}/{lock}" in tracked_set for lock in ("pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")):
            return False
        parents.append(parent)
    for key, entry in (root_lock or {}).items():
        resolved = entry.get("resolved") if entry.get("link") is True else None
        for parent in parents:
            for named in (key, resolved):
                if isinstance(named, str) and (named == parent or named.startswith(parent + "/")):
                    return False
    return True


def _npm_workspace_lock(locked: dict[str, dict]) -> bool:
    """Whether the tracked npm lock describes workspaces (source entries or workspace links)."""
    for key, entry in locked.items():
        if key and "node_modules" not in key.split("/"):
            return True
        if entry.get("link") is True:
            return True
    return False


def _qualify_npm_workspace_roots(
    workspace: Path,
    subroots: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    locked: dict[str, dict],
    *,
    max_lock_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception],
) -> None:
    """What the preflight can say about the roots below an npm workspace's root install.

    Each root passes the common safety checks. A root's own install record or
    lock is a ``nested_install_record``; a record whose packages differ from
    the tracked root lock at their location is ``install_drift``.
    """
    _common_root_checks(workspace, subroots, tracked, deadline=deadline, clock=clock, findings=findings)
    tracked_set = set(tracked)
    for relative, _info in subroots:
        if not _safe_relative(relative) or "/" not in relative:
            continue
        parent = relative[: -len("/node_modules")]
        for lock in sorted(_OTHER_LOCKFILES | {"pnpm-lock.yaml"}):
            if f"{parent}/{lock}" in tracked_set or os.path.lexists(workspace / parent / lock):
                findings.append(
                    _Reject(f"workspace package has its own lock: {parent}/{lock}", code="nested_install_record")
                )
        for marker in (*_PNPM_MARKERS, *_YARN_MARKERS):
            if _is_real_directory(workspace / relative) and os.path.lexists(workspace / relative / marker):
                findings.append(
                    _Reject(f"ambiguous package-manager marker under {relative}: {marker}", code="ambiguous_marker")
                )
        record = workspace / relative / ".package-lock.json"
        if not _is_real_directory(workspace / relative) or not os.path.lexists(record):
            continue
        findings.append(_Reject(f"workspace package has its own install record: {relative}", code="nested_install_record"))
        if not _passes(findings, _regular_file, record, f"{relative}/.package-lock.json"):
            continue
        if record.stat().st_size > max_lock_bytes:
            findings.append(_Reject("installed npm lock exceeds the dependency read bound", code="read_bound"))
            continue
        ok, installed = _value(
            findings,
            _npm_packages,
            record.read_bytes(),
            f"{relative}/.package-lock.json",
            invalid_code="install_record_invalid",
            version_code="install_record_invalid",
        )
        if ok:
            _passes(
                findings,
                _compare_install_record,
                installed,
                locked,
                prefix=parent,
                drift_code="install_drift",
                deadline=deadline,
                clock=clock,
            )


# -- phase 1: the expected tree a tracked lock implies (P1-P3, P6, rules B and D) ----------


def _root_entries(
    workspace: Path,
    roots: list[str] | tuple[str, ...],
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> list[dict[str, object]]:
    """Every entry the copy of ``roots`` would materialize, by name and kind only.

    The same walk as the manifest scan: private names are skipped, no link is
    followed, nothing is read or hashed.
    """
    found: list[dict[str, object]] = []
    for root in roots:
        try:
            info = os.lstat(workspace / root)
        except OSError as exc:
            raise _Skip(f"cannot inspect dependency root {root}: {exc}", code="read_failed") from exc
        if not stat.S_ISDIR(info.st_mode):
            continue
        found.append({"path": root, "kind": "dir"})
        stack = [root]
        while stack:
            relative = stack.pop()
            _check_time(deadline, clock)
            try:
                with os.scandir(workspace / relative) as iterator:
                    children = list(iterator)
            except OSError as exc:
                raise _Skip(f"cannot inspect dependency root {root}: {exc}", code="read_failed") from exc
            for child in children:
                if _is_private(child.name):
                    continue
                path = f"{relative}/{child.name}"
                if child.is_dir(follow_symlinks=False):
                    found.append({"path": path, "kind": "dir"})
                    stack.append(path)
                else:
                    found.append({"path": path, "kind": "link" if child.is_symlink() else "file"})
                if len(found) > max_entries:
                    raise _Skip("dependency roots exceed the configured entry cap", code="entry_cap")
    return found


def _assert_materialized_ignored(
    workspace: Path,
    roots: list[str] | tuple[str, ...],
    tracked: tuple[str, ...],
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception] | None = None,
    files_only: bool = False,
) -> list[str]:
    """P6 at capture: every path the copy materializes is ignored by a tracked ``.gitignore``.

    One batch query of every directory (with a trailing slash), file and link
    below the roots, on the real directories: a path is ignored when its
    deciding rule is not a negation, and that rule must come from a tracked
    ``.gitignore`` (the arena's S0 is committed, so its rule files are the
    tracked ones). Returns the queried paths.
    """
    paths = materialized_paths(
        _root_entries(workspace, roots, max_entries=max_entries, deadline=deadline, clock=clock)
    )
    if not paths:
        return paths
    if any("\0" in path for path in paths):
        _note(findings, _Reject("a dependency path cannot be queried", code="entry_unsupported"))
        return paths
    process = _git(
        workspace,
        "check-ignore", "--no-index", "--stdin", "-z", "-v", "-n",
        deadline=deadline, clock=clock, check=False,
        stdin=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
    )
    verdicts = parse_ignore_verdicts(process.stdout, paths) if process.returncode in (0, 1) else None
    if verdicts is None:
        _note(findings, _Skip("dependency Git inspection failed: check-ignore", code="git_failed"))
        return paths
    sources = {path for path in tracked if path.rsplit("/", 1)[-1] == ".gitignore"}
    problems: list[Exception] = []
    # files_only: the image-tree basis judges files and links alone (``ignore_findings``).
    for path, kind in ignore_findings(verdicts, sources, files_only=files_only):
        if path.rstrip("/") in roots and kind == "not_ignored":
            code = "root_not_ignored"
        else:
            code = "entry_not_ignored" if kind == "not_ignored" else "ignore_source_untracked"
        problems.append(_Reject(f"materialized dependency path is not ignored by a tracked rule: {path}", code=code))
    # Every failing path takes part in the ranking, not only the first one (review round 12).
    _note_all(findings, problems)
    return paths


def _note_all(findings: list[Exception] | None, problems: list[Exception]) -> None:
    """Record every problem (the preflight), or raise the one the decision table ranks first (the capture).

    The capture and the preflight thus give one set of problems the same
    reason: a safety finding is never hidden behind a layout limit that
    happened to be found first.
    """
    if findings is None:
        if problems:
            raise min(problems, key=lambda problem: _rank(str(getattr(problem, "code", "read_failed"))))
        return
    findings.extend(problems)


# Findings derived from the install state itself: its .bin entries, its neighbours and the
# links between its packages. Where a routing finding about the same layout is present
# (the install differs from the lock, or the layout is outside the supported range),
# they are judged as part of it: routing runs the image's install in place, with no copy,
# no hand-over and no guard, so none of what they protect a copy against can happen.
_CONSEQUENCES = frozenset(
    {
        "bin_link_mismatch",
        "bin_missing",
        "bin_not_executable",
        "shadow_entry",
        "workspace_link_mismatch",
        "pnpm_store_mismatch",
    }
)


def _routing_code(code: str) -> bool:
    return code in ROUTABLE_UNSAFE_CODES or _status_of(code) == "unsupported_layout"


def _consequences_judged(problems: list[Exception], prior: list[Exception] | None) -> list[Exception]:
    """Judge a plan's install-derived findings as the layout's own routing finding, when there is one.

    The routing finding the decision table ranks first among the plan's and
    the earlier checks' findings is the one they are folded into. Every
    safety finding outside the plan (links leaving the workspace, tracked
    files below a root, ignore-rule sources, markers), every bound and read
    failure, and every disagreement between the lock and the declarations
    keeps its own rank.
    """
    codes = [str(getattr(problem, "code", "")) for problem in [*problems, *(prior or [])]]
    routing = [code for code in codes if _routing_code(code)]
    if not routing:
        return problems
    target = min(routing, key=_rank)
    return [
        _Reject(f"{problem} (follows from {target})", code=target)
        if getattr(problem, "code", "") in _CONSEQUENCES
        else problem
        for problem in problems
    ]


def _plan_problems(plan: Plan, *, strict: bool) -> list[Exception]:
    """The plan's findings as capture exceptions: resolution findings only in a strict layout."""
    found = [*plan.problems, *(plan.resolution if strict else [])]
    return [_Reject(str(problem), code=problem.code) for problem in found]


def _install_record(workspace: Path, relative: str, *, max_lock_bytes: int) -> dict[str, dict] | None:
    """npm's own install record below one real root, or ``None`` when there is none.

    A record over the bound or one that cannot be read is its own finding
    (``read_bound``, ``read_failed``), never an install difference.
    """
    if not _is_real_directory(workspace / relative):
        return None
    path = workspace / relative / ".package-lock.json"
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _Skip(f"cannot inspect the install record: {exc}", code="read_failed") from exc
    if not stat.S_ISREG(info.st_mode):
        raise _Reject("the install record is not a regular file", code="install_record_invalid")
    if info.st_size > max_lock_bytes:
        raise _Reject("installed npm lock exceeds the dependency read bound", code="read_bound")
    data = read_bounded(str(path), max_lock_bytes)
    if data is None:
        raise _Skip("cannot read the install record", code="read_failed")
    return _npm_packages(
        data, f"{relative}/.package-lock.json", invalid_code="install_record_invalid", version_code="install_record_invalid"
    )


def _tracked_manifests(
    workspace: Path,
    identity: dict[str, str],
    directories: list[str],
    *,
    max_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> tuple[dict[str, dict], dict[str, str]]:
    """The tracked ``package.json`` of each directory, parsed, and its blob id."""
    manifests: dict[str, dict] = {}
    blobs: dict[str, str] = {}
    for directory in directories:
        path = f"{directory}/package.json" if directory else "package.json"
        record = identity.get(path)
        if record is None:
            continue
        try:
            value = json.loads(_tracked_blob(workspace, path, max_bytes=max_bytes, deadline=deadline, clock=clock))
        except ValueError as exc:
            raise _Reject(f"tracked package.json is not valid JSON: {path}", code="manifest_invalid") from exc
        if isinstance(value, dict):
            manifests[directory] = value
            blobs[directory] = record.split()[-1]
    return manifests, blobs


def _qualify_npm_layout(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    lock_name: str,
    lock_bytes: bytes,
    *,
    max_lock_bytes: int,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
    single_drift_code: str = "install_drift",
    findings: list[Exception] | None = None,
) -> tuple[tuple[str, ...], Plan | None, bool]:
    """Qualify an npm project's whole root set: the one root ``node_modules`` or rule B.

    The layout is decided by the tracked lock, not by the roots found: a lock
    that installs anything below a workspace package (``<P>/node_modules/...``),
    or a workspace lock whose install has roots below the root, is rule B, and
    every P1-P3 finding rejects even when those roots are missing on disk.
    Otherwise only the root ``node_modules`` is accepted, qualified as before;
    P1/P3 are then only recorded and only the workspace links the lock declares
    carry the new contract. Returns ``(roots, plan, strict)``.
    """
    paths = [relative for relative, _info in found]
    ok, locked = _value(findings, _npm_packages, lock_bytes, lock_name)
    if not ok:
        return (), None, False
    strict = _npm_workspace_lock(locked) and (npm_workspace_locations(locked) or paths != ["node_modules"])
    root_info = next((info for relative, info in found if relative == "node_modules"), None)
    if root_info is None or (not strict and paths != ["node_modules"]):
        _note(
            findings,
            _Reject("npm dependency roots other than the root node_modules are not supported", code="npm_nested_roots"),
        )
        return (), None, strict
    _qualify_npm_root(
        workspace, root_info, tracked, lock_name, lock_bytes,
        max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock,
        drift_code="install_drift" if strict else single_drift_code, findings=findings,
    )
    if strict:
        nested: list[Exception] = []
        _qualify_npm_workspace_roots(
            workspace, [item for item in found if item[0] != "node_modules"], tracked, locked,
            max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock, findings=nested,
        )
        _note_all(findings, nested)
    ok, identity = _value(findings, _identity_for_head, workspace, deadline=deadline, clock=clock)
    if not ok:
        return tuple(sorted(paths)), None, strict
    sources = sorted(key for key in locked if key and "node_modules" not in key.split("/"))
    ok, read = _value(
        findings, _tracked_manifests, workspace, identity, ["", *sources],
        max_bytes=max_lock_bytes, deadline=deadline, clock=clock,
    )
    if not ok:
        return tuple(sorted(paths)), None, strict
    manifests, blobs = read
    ok, record = _value(findings, _install_record, workspace, "node_modules", max_lock_bytes=max_lock_bytes)
    if not ok:
        return tuple(sorted(paths)), None, strict
    try:
        plan = npm_plan(
            workspace, locked, record, manifests, blobs, paths, strict=strict, is_private=_is_private,
        )
    except (OSError, TypeError, AttributeError, KeyError, ValueError, RecursionError) as exc:
        # A lock or manifest of an unexpected shape keeps LH: never an exception out of the check.
        _note(findings, _Skip(f"cannot inspect the installed npm tree: {exc}", code="read_failed"))
        return tuple(sorted(paths)), None, strict
    # The root and nested install records were compared already: their drift counts too.
    _note_all(findings, _consequences_judged(_plan_problems(plan, strict=strict), findings))
    return tuple(sorted(paths)), plan, strict


def _pnpm_link_contract(
    workspace: Path,
    lock_bytes: bytes,
    identity: dict[str, str],
    *,
    max_lock_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception] | None = None,
) -> Plan | None:
    """The pnpm layout supported before: P2 for the ``link:`` dependencies its lock declares."""
    try:
        lock = yaml.safe_load(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        _note(findings, _Reject(f"pnpm lock is not safe YAML: {exc}", code="lock_invalid"))
        return None
    if not isinstance(lock, dict):
        return None
    directories = sorted({path.rsplit("/", 1)[0] if "/" in path else "" for path in identity if path.endswith("package.json")})
    ok, read = _value(
        findings, _tracked_manifests, workspace, identity, directories,
        max_bytes=max_lock_bytes, deadline=deadline, clock=clock,
    )
    if not ok:
        return None
    manifests, blobs = read
    plan = pnpm_declared_links(workspace, lock, manifests, blobs)
    _note_all(findings, _plan_problems(plan, strict=False))
    return plan


def _pnpm_modules_metadata(workspace: Path, *, max_bytes: int) -> bytes:
    """``node_modules/.modules.yaml`` of a real root store, with its own reason when it cannot be read."""
    path = workspace / "node_modules/.modules.yaml"
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise _Reject("the pnpm store has no node_modules/.modules.yaml", code="pnpm_store_mismatch") from exc
    except OSError as exc:
        raise _Skip(f"cannot inspect node_modules/.modules.yaml: {exc}", code="read_failed") from exc
    if not stat.S_ISREG(info.st_mode):
        raise _Reject("node_modules/.modules.yaml is not a regular file", code="pnpm_store_mismatch")
    if info.st_size > max_bytes:
        raise _Reject("node_modules/.modules.yaml exceeds its read bound", code="read_bound")
    data = read_bounded(str(path), max_bytes)
    if data is None:
        raise _Skip("cannot read node_modules/.modules.yaml", code="read_failed")
    return data


def _qualify_pnpm_no_root(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    *,
    max_lock_bytes: int,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception] | None = None,
) -> tuple[tuple[str, ...], Plan | None]:
    """Rule D: a pnpm workspace whose root tracks no ``package.json``.

    Requires the tracked ``pnpm-workspace.yaml`` and ``pnpm-lock.yaml``; the root
    ``node_modules`` is a pure virtual store whose ``.pnpm/lock.yaml`` is the
    tracked lock byte for byte; every other root is an importer. The expected
    tree comes from ``pnpm_no_root_plan``. Returns ``(roots, plan)``.
    """
    paths = [relative for relative, _info in found]
    tracked_set = set(tracked)
    common: list[Exception] = []
    _common_root_checks(workspace, found, tracked, deadline=deadline, clock=clock, findings=common)
    _note_all(findings, common)
    if not any(name in tracked_set for name in ("pnpm-workspace.yaml", "pnpm-workspace.yml")):
        _note(findings, _Skip("pnpm workspace file is not tracked", code="pnpm_no_root_manifest"))
    if "node_modules" not in paths:
        _note(findings, _Reject("no virtual store at the root node_modules", code="no_top_level_root"))
        return tuple(sorted(paths)), None
    for relative in paths:
        parent = relative[: -len("/node_modules")] if relative != "node_modules" else ""
        for lock in sorted(_OTHER_LOCKFILES | {"pnpm-lock.yaml"}):
            if parent and (f"{parent}/{lock}" in tracked_set or os.path.lexists(workspace / parent / lock)):
                _note(findings, _Reject(f"independent package-manager lock at {parent}: {lock}", code="independent_lock"))
        for marker in _MANAGER_MARKERS:
            if _is_real_directory(workspace / relative) and os.path.lexists(workspace / relative / marker):
                _note(findings, _Reject(f"ambiguous package-manager marker under {relative}: {marker}", code="ambiguous_marker"))
    for lock in _OTHER_LOCKFILES:
        if lock in tracked_set or os.path.lexists(workspace / lock):
            _note(findings, _Reject(f"independent package-manager lock at .: {lock}", code="independent_lock"))
    read, lock_bytes = _value(
        findings, _tracked_blob, workspace, "pnpm-lock.yaml", max_bytes=max_lock_bytes, deadline=deadline, clock=clock
    )
    if not read:
        return tuple(sorted(paths)), None
    if not (_is_real_directory(workspace / "node_modules") and _is_real_directory(workspace / "node_modules/.pnpm")):
        # Nothing below a linked store is read: that would follow the link.
        _note(findings, _Reject("the root virtual store is not a real directory", code="store_not_pure"))
        return tuple(sorted(paths)), None
    installed = workspace / "node_modules/.pnpm/lock.yaml"
    if _passes(findings, _regular_file, installed, "node_modules/.pnpm/lock.yaml", code="pnpm_store_mismatch"):
        same_read, same = _value(findings, _same_bytes, installed, lock_bytes)
        if same_read and not same:
            _note(findings, _Reject("installed pnpm lock differs from the tracked lock", code="pnpm_lock_drift"))
    ok, modules_bytes = _value(findings, _pnpm_modules_metadata, workspace, max_bytes=max_lock_bytes)
    if not ok:
        return tuple(sorted(paths)), None
    try:
        lock = yaml.safe_load(lock_bytes.decode("utf-8"))
        modules = yaml.safe_load(modules_bytes.decode("utf-8")) if modules_bytes is not None else None
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        _note(findings, _Reject(f"pnpm metadata is not safe YAML: {exc}", code="lock_invalid"))
        return tuple(sorted(paths)), None
    if not isinstance(lock, dict):
        _note(findings, _Reject("the tracked pnpm lock is not a map", code="lock_invalid"))
        return tuple(sorted(paths)), None
    if not isinstance(modules, dict):
        _note(findings, _Reject("node_modules/.modules.yaml is not a map", code="pnpm_store_mismatch"))
        return tuple(sorted(paths)), None
    ok, identity = _value(findings, _identity_for_head, workspace, deadline=deadline, clock=clock)
    if not ok:
        return tuple(sorted(paths)), None
    importers = lock.get("importers") if isinstance(lock.get("importers"), dict) else {}
    for importer, entry in importers.items():
        fields = ("dependencies", "devDependencies", "optionalDependencies")
        if isinstance(entry, dict) and any(not isinstance(entry.get(name), (dict, type(None))) for name in fields):
            # Checked before anything reads them: a field of another type is a malformed lock.
            _note(findings, _Reject(f"malformed pnpm importer dependencies: {str(importer)[:120]}", code="lock_invalid"))
            return tuple(sorted(paths)), None
    directories = sorted(
        {str(key).strip().removeprefix("./").rstrip("/") for key in importers} - {"", "."}
    )
    linked = sorted(
        {
            str(target)
            for importer, entry in importers.items()
            if isinstance(entry, dict)
            for field_name in ("dependencies", "devDependencies", "optionalDependencies")
            for spec in (entry.get(field_name) or {}).values()
            if isinstance(spec, dict) and str(spec.get("version", "")).startswith("link:")
            for target in [os.path.normpath(os.path.join(str(importer), str(spec["version"])[5:])).replace(os.sep, "/")]
            if not target.startswith("..")
        }
    )
    ok, read_manifests = _value(
        findings, _tracked_manifests, workspace, identity, sorted({*directories, *linked} - {"."}),
        max_bytes=max_lock_bytes, deadline=deadline, clock=clock,
    )
    if not ok:
        return tuple(sorted(paths)), None
    manifests, blobs = read_manifests
    try:
        plan = pnpm_no_root_plan(workspace, lock, modules, manifests, blobs, paths, is_private=_is_private)
    except (OSError, TypeError, AttributeError, KeyError, ValueError, RecursionError) as exc:
        # A lock or manifest of an unexpected shape keeps LH: never an exception out of the check.
        _note(findings, _Skip(f"cannot inspect the installed pnpm tree: {exc}", code="read_failed"))
        return tuple(sorted(paths)), None
    _note_all(findings, _consequences_judged(_plan_problems(plan, strict=True), findings))
    return tuple(sorted(paths)), plan


def _assess_layout(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    tracked: tuple[str, ...],
    *,
    max_lock_bytes: int,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    deadline: float | None,
    clock: Callable[[], float],
    findings: list[Exception],
) -> str:
    """Run every layout check the capture would apply and record each problem.

    Returns the layout label. Unlike the capture, no check stops the others:
    the decision is taken over all findings by the fixed priority.
    """
    tracked_set = set(tracked)
    paths = [relative for relative, _info in found]
    root_install = "node_modules" in paths
    _passes(findings, _root_links_contained, workspace, found, max_entries=max_entries, deadline=deadline, clock=clock)
    root_manifest = "package.json" in tracked_set
    npm_locks = [lock for lock in _NPM_LOCKFILES if lock in tracked_set]
    foreign = [lock for lock in ("yarn.lock", "bun.lock", "bun.lockb") if lock in tracked_set]
    common = {"deadline": deadline, "clock": clock, "findings": findings}
    ignored = {"max_entries": max_entries, "deadline": deadline, "clock": clock}
    if "pnpm-lock.yaml" in tracked_set:
        if not root_manifest:
            roots, _plan = _qualify_pnpm_no_root(
                workspace, found, tracked, max_lock_bytes=max_lock_bytes, **common
            )
            _passes(findings, _assert_materialized_ignored, workspace, roots, tracked, **ignored)
            return "pnpm-no-root-manifest"
        read, lock_bytes = _value(
            findings, _tracked_blob, workspace, "pnpm-lock.yaml", max_bytes=max_lock_bytes, deadline=deadline, clock=clock
        )
        _passes(findings, _root_package_manager, workspace, "pnpm", max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock)
        if not read:
            return "pnpm"
        parsed, importers = _value(
            findings, _lock_importers, lock_bytes, max_bytes=max_lock_bytes, deadline=deadline, clock=clock
        )
        if parsed:
            roots = _validate_roots(
                workspace, workspace, found, tracked, importers, lock_bytes,
                max_lock_bytes=max_lock_bytes, **common,
            )
            read_identity, identity = _value(findings, _identity_for_head, workspace, deadline=deadline, clock=clock)
            if read_identity:
                _pnpm_link_contract(workspace, lock_bytes, identity, max_lock_bytes=max_lock_bytes, **common)
            _passes(findings, _assert_materialized_ignored, workspace, roots, tracked, **ignored)
        return "pnpm"
    root_lock: dict[str, dict] | None = None
    if not root_install and len(npm_locks) == 1:
        # A root lock beside separate projects: read only to see that it claims none of them.
        read_root, raw_root = _value(
            [], _tracked_blob, workspace, npm_locks[0], max_bytes=max_lock_bytes, deadline=deadline, clock=clock
        )
        if read_root:
            parsed_root, packages = _value([], _npm_packages, raw_root, npm_locks[0])
            root_lock = packages if parsed_root else None
    if not root_install and _independent_npm_roots(found, tracked_set, root_lock):
        _common_root_checks(workspace, found, tracked, **common)
        for relative, _info in found:
            for marker in _PNPM_MARKERS:
                if _is_real_directory(workspace / relative) and os.path.lexists(workspace / relative / marker):
                    findings.append(
                        _Reject(f"ambiguous package-manager marker under {relative}: {marker}", code="ambiguous_marker")
                    )
        findings.append(_Skip("independent npm projects in subdirectories", code="npm_multi_root_independent"))
        return "npm-multi-root"
    if npm_locks and root_manifest:
        if len(npm_locks) != 1:
            findings.append(_Reject("both package-lock.json and npm-shrinkwrap.json are tracked", code="ambiguous_lock"))
            return "npm-root"
        lock_name = npm_locks[0]
        read, lock_bytes = _value(
            findings, _tracked_blob, workspace, lock_name, max_bytes=max_lock_bytes, deadline=deadline, clock=clock
        )
        _passes(findings, _root_package_manager, workspace, "npm", max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock)
        if not read:
            return "npm-root"
        parsed, locked = _value(findings, _npm_packages, lock_bytes, lock_name)
        workspace_lock = parsed and _npm_workspace_lock(locked)
        if paths == ["node_modules"] or (root_install and workspace_lock):
            # The single root (a drifted install is unsafe, not a layout to route) or
            # rule B, decided by the lock: both are layouts the capture supports.
            roots, _plan, strict = _qualify_npm_layout(
                workspace, found, tracked, lock_name, lock_bytes,
                max_lock_bytes=max_lock_bytes, max_entries=max_entries,
                single_drift_code="install_record_mismatch", **common,
            )
            if roots:
                _passes(findings, _assert_materialized_ignored, workspace, roots, tracked, **ignored)
            return "npm-workspace" if strict else "npm-root"
        _common_root_checks(workspace, found, tracked, **common)
        findings.append(
            _Reject("npm dependency roots other than the root node_modules are not supported", code="npm_unrecognised_roots")
        )
        return "npm-multi-root"
    if root_manifest and root_install:
        _common_root_checks(workspace, found, tracked, **common)
        markers = _PNPM_MARKERS if foreign == ["yarn.lock"] else (*_PNPM_MARKERS, *_YARN_MARKERS)
        for marker in markers:
            if os.path.lexists(workspace / "node_modules" / marker):
                findings.append(
                    _Reject(f"ambiguous package-manager marker under node_modules: {marker}", code="ambiguous_marker")
                )
        if paths != ["node_modules"]:
            findings.append(
                _Reject("npm dependency roots other than the root node_modules are not supported", code="npm_unrecognised_roots")
            )
        if foreign:
            findings.append(_Skip(f"the tracked lock is not an npm or pnpm lock: {foreign[0]}", code="foreign_lock"))
            return "npm-foreign-lock"
        findings.append(_Skip("root package.json is tracked but no lock file is", code="npm_untracked_lock"))
        return "npm-untracked-lock"
    _common_root_checks(workspace, found, tracked, **common)
    findings.append(_Reject("the installed dependency layout is not recognised", code="unrecognised_layout"))
    return "unrecognised"


# -- the workspace and the run's S0 tree say the same about every relevant file --------


def _diverges(message: str) -> _Skip:
    return _Skip(f"the workspace may differ from the run's prepared tree: {message}", code="worktree_diverges")


def _effective_rules(path: Path) -> bool:
    """Whether a Git rule file has any rule left after blank lines and ``#`` comments."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _Skip(f"cannot read a Git rule file: {exc}", code="read_failed") from exc
    if not stat.S_ISREG(info.st_mode):
        return True
    if info.st_size > _MAX_TREE_BYTES:
        raise _Skip("a Git rule file exceeds its read bound", code="consistency_bound")
    try:
        lines = path.read_bytes().splitlines()
    except OSError as exc:
        raise _Skip(f"cannot read a Git rule file: {exc}", code="read_failed") from exc
    return any(line.strip() and not line.strip().startswith(b"#") for line in lines)


def _negates(path: Path) -> bool:
    """Whether a Git rule file holds a negation (``!pattern``) among its effective rules."""
    if not _effective_rules(path):
        return False
    try:
        data = path.read_bytes()[: _MAX_TREE_BYTES]
    except OSError as exc:
        raise _Skip(f"cannot read a Git rule file: {exc}", code="read_failed") from exc
    # Git drops a UTF-8 byte order mark at the start of a rule file (review round 13).
    lines = data.removeprefix(b"\xef\xbb\xbf").splitlines()
    return any(line.strip().startswith(b"!") for line in lines)


def _config_problem(workspace: Path, *, deadline: float | None, clock: Callable[[], float]) -> str | None:
    """Configuration that could make the caller and a fresh repository disagree.

    Every record of every scope is read once and checked one by one, never as
    an effective value: a global value the fresh repository inherits counts
    even when the caller overrides it locally.
    """
    output = _git(
        workspace, "config", "--list", "--null", "--show-scope", "--show-origin", "--no-includes",
        deadline=deadline, clock=clock,
    ).stdout
    if len(output) > _MAX_TREE_BYTES:
        raise _Skip("Git configuration exceeds its read bound", code="consistency_bound")
    fields = output.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 3:
        raise _Skip("Git configuration listing is malformed", code="git_failed")
    for index in range(0, len(fields), 3):
        key, _separator, value = fields[index + 2].partition(b"\n")
        name = key.decode("utf-8", errors="replace").lower()
        if name.startswith(("include.", "includeif.")):
            return "a configuration file includes another one"
        if name in _FORBIDDEN_CONFIG:
            return f"{name} is configured"
        if name == "core.autocrlf" and value.decode("utf-8", errors="replace").strip().lower() not in _FALSE_VALUES:
            return "core.autocrlf is not false"
    home = os.environ.get("HOME", "")
    xdg = os.environ.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
    if xdg and _effective_rules(Path(xdg) / "git" / "attributes"):
        return "a user-level Git attributes file has rules"
    common = _git(workspace, "rev-parse", "--git-common-dir", deadline=deadline, clock=clock).stdout.strip()
    common_dir = Path(os.fsdecode(common))
    if not common_dir.is_absolute():
        common_dir = workspace / common_dir
    if _effective_rules(common_dir / "info" / "attributes"):
        return "the repository's info/attributes has rules"
    return None


def _tree_records(output: bytes, *, staged: bool) -> dict[str, tuple[str, str]]:
    """``path -> (mode, oid)`` of ``ls-tree -r -z`` or ``ls-files --stage -z`` output."""
    records: dict[str, tuple[str, str]] = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, separator, raw_name = record.partition(b"\t")
        parts = metadata.split()
        if not separator or len(parts) != 3:
            raise _Skip("Git listing is malformed", code="git_failed")
        name = raw_name.decode("utf-8", errors="surrogateescape")
        if staged:
            mode, oid, stage_number = parts
            if stage_number != b"0":
                # An unresolved merge: the fresh tree cannot be predicted.
                raise _diverges("the caller's index has unmerged entries")
        else:
            mode, kind, oid = parts
            if kind != b"blob":
                continue
        records[name] = (mode.decode("ascii"), oid.decode("ascii"))
    return records


def _relevant(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in _IDENTITY_NAMES or name in _RULE_FILES


def _relevant_on_disk(
    workspace: Path, *, max_entries: int, deadline: float | None, clock: Callable[[], float]
) -> dict[str, os.stat_result]:
    """Every identity and rule file in the workspace, walked as the arena copy walks it.

    ``node_modules``, ``.git`` and ``.pact`` are not entered; no link is followed.
    """
    found: dict[str, os.stat_result] = {}
    stack: list[tuple[Path, str]] = [(workspace, "")]
    seen = 0
    while stack:
        directory, prefix = stack.pop()
        _check_time(deadline, clock)
        try:
            with os.scandir(directory) as iterator:
                children = list(iterator)
        except OSError as exc:
            raise _Skip(f"cannot scan the workspace: {exc}", code="read_failed") from exc
        for child in children:
            seen += 1
            if seen > max_entries:
                raise _Skip("the workspace exceeds the consistency scan bound", code="consistency_bound")
            relative = f"{prefix}/{child.name}" if prefix else child.name
            info = child.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if child.name not in {"node_modules", ".git", ".pact"}:
                    stack.append((Path(child.path), relative))
                continue
            if _relevant(relative):
                found[relative] = info
    return found


def _files_below_roots(
    workspace: Path, roots: list[str], *, max_entries: int, deadline: float | None, clock: Callable[[], float]
) -> list[str]:
    """Every non-directory entry below the dependency roots, by name only."""
    files: list[str] = []
    for root in roots:
        try:
            if not stat.S_ISDIR(os.lstat(workspace / root).st_mode):
                # A root that is not a real directory is the layout checks' finding; never follow it.
                continue
        except OSError as exc:
            raise _Skip(f"cannot scan a dependency root: {exc}", code="read_failed") from exc
        stack = [root]
        while stack:
            relative = stack.pop()
            _check_time(deadline, clock)
            try:
                with os.scandir(workspace / relative) as iterator:
                    children = list(iterator)
            except OSError as exc:
                raise _Skip(f"cannot scan a dependency root: {exc}", code="read_failed") from exc
            for child in children:
                path = f"{relative}/{child.name}"
                if child.is_dir(follow_symlinks=False):
                    stack.append(path)
                else:
                    files.append(path)
                if len(files) > max_entries:
                    raise _Skip("dependency roots exceed the consistency scan bound", code="consistency_bound")
    return files


def _ignore_matches(
    workspace: Path,
    paths: list[str],
    *,
    ignore_case: bool,
    deadline: float | None,
    clock: Callable[[], float],
    excludes_file: str | None = None,
) -> dict[str, tuple[str, str]]:
    """``path -> (source, pattern)`` of the rule that decides each path; ``("", "")`` for none.

    ``excludes_file`` replaces the caller's own ``core.excludesFile`` (for the
    configuration a fresh repository inherits).
    """
    if not paths:
        return {}
    if any("\0" in path for path in paths):
        raise _diverges("a path cannot be queried")
    excludes = ["-c", "core.excludesFile=" + excludes_file] if excludes_file is not None else []
    process = _git(
        workspace,
        *excludes,
        "-c", f"core.ignoreCase={'true' if ignore_case else 'false'}",
        "check-ignore", "--no-index", "--stdin", "-z", "-v", "-n",
        deadline=deadline, clock=clock, check=False,
        stdin=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
    )
    if process.returncode not in (0, 1):
        raise _Skip("dependency Git inspection failed: check-ignore", code="git_failed")
    fields = process.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 4:
        raise _Skip("check-ignore output is malformed", code="git_failed")
    matches: dict[str, tuple[str, str]] = {}
    for index in range(0, len(fields), 4):
        source, _line, pattern, name = fields[index : index + 4]
        matches[os.fsdecode(name)] = (os.fsdecode(source), os.fsdecode(pattern))
    if set(matches) != set(paths):
        raise _Skip("check-ignore did not answer every path", code="git_failed")
    return matches


def _attributes(
    workspace: Path,
    paths: list[str],
    *,
    ignore_case: bool,
    deadline: float | None,
    clock: Callable[[], float],
) -> dict[str, frozenset[tuple[bytes, bytes]]]:
    """The attributes Git lists as specified for each path (unlisted means unset)."""
    if not paths:
        return {}
    process = _git(
        workspace,
        "-c", f"core.ignoreCase={'true' if ignore_case else 'false'}",
        "check-attr", "--all", "--stdin", "-z",
        deadline=deadline, clock=clock,
        stdin=b"\0".join(os.fsencode(path) for path in paths) + b"\0",
    )
    fields = process.stdout.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 3:
        raise _Skip("check-attr output is malformed", code="git_failed")
    listed: dict[str, set[tuple[bytes, bytes]]] = {path: set() for path in paths}
    for index in range(0, len(fields), 3):
        name, attribute, value = fields[index : index + 3]
        listed.setdefault(os.fsdecode(name), set()).add((attribute, value))
    return {path: frozenset(values) for path, values in listed.items()}


def _hashes_without_filters(
    workspace: Path, paths: list[str], *, deadline: float | None, clock: Callable[[], float]
) -> list[str]:
    """Blob ids of the working bytes, without running any clean filter."""
    if not paths:
        return []
    if any("\n" in path for path in paths):
        raise _diverges("a path cannot be hashed")
    output = _git(
        workspace, "hash-object", "--no-filters", "--stdin-paths",
        deadline=deadline, clock=clock,
        stdin=b"".join(os.fsencode(path) + b"\n" for path in paths),
    ).stdout
    hashes = output.decode("ascii", errors="replace").split()
    if len(hashes) != len(paths):
        raise _Skip("hash-object did not answer every path", code="git_failed")
    return hashes


def _disk_mode(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode):
        return "120000"
    return "100755" if info.st_mode & stat.S_IXUSR else "100644"


def _check_workspace_consistency(
    workspace: Path,
    found: list[tuple[str, os.stat_result]],
    *,
    max_entries: int,
    deadline: float | None,
    clock: Callable[[], float],
) -> None:
    """Prove the preflight's reading of HEAD also holds in the run's prepared S0 tree.

    S0 is a fresh repository made from a copy of the workspace (``git add -A``
    plus the caller's force-added ignored files). The preflight reads HEAD, so
    every manifest, lock and rule file it relies on must be the same in the
    working tree, the caller's index and HEAD; the rules that decide what S0
    captures must come only from tracked, unmodified ``.gitignore`` and
    ``.gitattributes``; both case semantics must agree; and nothing below a
    dependency root may be captured. Raises ``worktree_diverges`` (or the
    inspection/resource code) on the first problem.
    """
    prefix = _git(workspace, "rev-parse", "--show-prefix", deadline=deadline, clock=clock).stdout.strip()
    if prefix:
        raise _diverges("the workspace is a subdirectory of its repository")
    problem = _config_problem(workspace, deadline=deadline, clock=clock)
    if problem is not None:
        raise _diverges(problem)
    head_output = _git(workspace, "ls-tree", "-r", "-z", "HEAD", deadline=deadline, clock=clock).stdout
    index_output = _git(workspace, "ls-files", "--cached", "--stage", "-z", deadline=deadline, clock=clock).stdout
    if len(head_output) > _MAX_TREE_BYTES or len(index_output) > _MAX_TREE_BYTES:
        raise _Skip("the caller's tree exceeds the consistency read bound", code="consistency_bound")
    head = _tree_records(head_output, staged=False)
    index = _tree_records(index_output, staged=True)
    relevant_head = {path: record for path, record in head.items() if _relevant(path)}
    relevant_index = {path: record for path, record in index.items() if _relevant(path)}
    if relevant_index != relevant_head:
        raise _diverges("the caller's index differs from HEAD for a manifest, lock or rule file")
    roots = [relative for relative, _info in found]
    if any(path == root or path.startswith(root + "/") for path in index for root in roots):
        raise _diverges("the caller's index tracks a path below a dependency root")
    ignored_output = _git(
        workspace, "ls-files", "--cached", "--ignored", "--exclude-standard", "-z",
        deadline=deadline, clock=clock,
    ).stdout
    force_added = {os.fsdecode(name) for name in ignored_output.split(b"\0") if name}
    if any(index.get(path) != head.get(path) for path in force_added):
        raise _diverges("an ignored file the caller tracks differs between its index and HEAD")
    on_disk = _relevant_on_disk(workspace, max_entries=max_entries, deadline=deadline, clock=clock)
    regular = []
    for path, (mode, _oid) in relevant_head.items():
        info = on_disk.get(path)
        if info is None or not stat.S_ISREG(info.st_mode) or _disk_mode(info) != mode:
            raise _diverges("a tracked manifest, lock or rule file is missing or changed on disk")
        regular.append(path)
    if [relevant_head[path][1] for path in regular] != _hashes_without_filters(
        workspace, regular, deadline=deadline, clock=clock
    ):
        raise _diverges("a tracked manifest, lock or rule file differs from HEAD on disk")
    untracked = [path for path in on_disk if path not in relevant_head]
    if any(path.rsplit("/", 1)[-1] in _RULE_FILES for path in untracked):
        raise _diverges("an untracked .gitignore or .gitattributes is on disk")
    root_files = _files_below_roots(workspace, roots, max_entries=max_entries, deadline=deadline, clock=clock)
    queried = [*relevant_head, *untracked, *root_files]
    sensitive = _ignore_matches(workspace, queried, ignore_case=False, deadline=deadline, clock=clock)
    insensitive = _ignore_matches(workspace, queried, ignore_case=True, deadline=deadline, clock=clock)
    if sensitive != insensitive:
        raise _diverges("the ignore rules decide differently with and without case sensitivity")
    rule_sources = {path for path in relevant_head if path.rsplit("/", 1)[-1] == ".gitignore"}

    def ignored(path: str) -> bool:
        _source, pattern = sensitive[path]
        return bool(pattern) and not pattern.startswith("!")

    for path in relevant_head:
        if ignored(path) and path not in force_added:
            raise _diverges("a tracked manifest, lock or rule file would not be in the prepared tree")
    # The other direction: a tracked file the fresh repository would leave out because a
    # user-level rule the caller overrides locally applies there again (rev 11, review 1).
    # The caller's info/exclude outranks core.excludesFile, and a negation there can
    # re-include a file the inherited rules ignore; the fresh repository has neither.
    common = _git(workspace, "rev-parse", "--git-common-dir", deadline=deadline, clock=clock).stdout.strip()
    common_dir = Path(os.fsdecode(common))
    if not common_dir.is_absolute():
        common_dir = workspace / common_dir
    if _negates(common_dir / "info" / "exclude"):
        raise _diverges("the repository's info/exclude re-includes paths")
    inherited = _inherited_excludes_file(workspace, deadline=deadline, clock=clock)
    for flag in (False, True):
        fresh = _ignore_matches(
            workspace, list(relevant_head), ignore_case=flag, deadline=deadline, clock=clock, excludes_file=inherited
        )
        for path, (_source, pattern) in fresh.items():
            if pattern and not pattern.startswith("!") and path not in force_added:
                raise _diverges("a tracked manifest, lock or rule file would be ignored in the prepared repository")
    for path in (*untracked, *root_files):
        if not ignored(path):
            raise _diverges("an untracked file is not ignored by a tracked .gitignore")
    # What only info/exclude or a user-level excludes file keeps out of the caller's
    # view, the fresh repository's ``git add -A`` takes in (rev 11, feedback 2).
    for path in _extra_in_prepared_tree(workspace, deadline=deadline, clock=clock):
        name = path.rsplit("/", 1)[-1]
        if any(path == root or path.startswith(root + "/") for root in roots):
            raise _diverges("a file below a dependency root is ignored only outside the tracked .gitignore files")
        if (name in _IDENTITY_NAMES or name in _RULE_FILES) and name not in _HARMLESS_EXTRA_LOCKS:
            raise _diverges("a manifest, lock or rule file is ignored only outside the tracked .gitignore files")
    attributes = [
        _attributes(workspace, list(relevant_head), ignore_case=flag, deadline=deadline, clock=clock)
        for flag in (False, True)
    ]
    if attributes[0] != attributes[1]:
        raise _diverges("the attributes differ with and without case sensitivity")
    for path, values in attributes[0].items():
        names = {attribute for attribute, _value in values}
        if names & (_TRANSFORM_ATTRIBUTES - _LINE_ENDING_ATTRIBUTES):
            raise _diverges("a tracked manifest, lock or rule file has a conversion attribute")
        if names & _LINE_ENDING_ATTRIBUTES and _holds_carriage_return(workspace / path):
            # Adding a file only turns CRLF into LF: without a CR byte the stored
            # blob is the working bytes, so the raw comparison above still holds.
            raise _diverges("a tracked manifest, lock or rule file with a line-ending attribute holds a CR byte")


def _inherited_excludes_file(workspace: Path, *, deadline: float | None, clock: Callable[[], float]) -> str:
    """The user-level excludes file a fresh repository reads: system and global scopes only.

    The caller's local or worktree ``core.excludesFile`` does not travel to the
    run's prepared repository, which falls back to the inherited value or to
    ``$XDG_CONFIG_HOME/git/ignore``.
    """
    output = _git(
        workspace, "config", "--list", "--null", "--show-scope", "--show-origin", "--no-includes",
        deadline=deadline, clock=clock,
    ).stdout
    fields = output.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 3:
        raise _Skip("Git configuration listing is malformed", code="git_failed")
    value: str | None = None
    for index in range(0, len(fields), 3):
        key, _separator, raw = fields[index + 2].partition(b"\n")
        if key.decode("utf-8", "replace").lower() == "core.excludesfile" and fields[index] in (b"system", b"global"):
            value = os.fsdecode(raw)
    home = os.environ.get("HOME", "")
    if value is None:
        xdg = os.environ.get("XDG_CONFIG_HOME") or (os.path.join(home, ".config") if home else "")
        return os.path.join(xdg, "git", "ignore") if xdg else os.devnull
    if value.startswith("~/") and home:
        value = os.path.join(home, value[2:])
    if not os.path.isabs(value):
        raise _diverges("the inherited excludes file is named relative to a directory")
    return value


def _holds_carriage_return(path: Path) -> bool:
    data = read_bounded(str(path), _MAX_TREE_BYTES)
    if data is None:
        raise _Skip("a tracked manifest, lock or rule file cannot be read within its bound", code="consistency_bound")
    return b"\r" in data


def _extra_in_prepared_tree(workspace: Path, *, deadline: float | None, clock: Callable[[], float]) -> list[str]:
    """Untracked files a fresh repository's ``git add -A`` takes in that the caller ignores.

    The fresh repository sees only the tracked per-directory ``.gitignore``
    rules (no ``info/exclude``; a user-level excludes file is left out too,
    which can only add files); the caller also sees the standard excludes.
    """
    prepared = _git(
        workspace, "-c", "core.excludesFile=" + os.devnull, "ls-files", "-z", "--others",
        "--exclude-per-directory=.gitignore", deadline=deadline, clock=clock,
    ).stdout
    caller = _git(
        workspace, "ls-files", "-z", "--others", "--exclude-standard", deadline=deadline, clock=clock
    ).stdout
    if len(prepared) > _MAX_TREE_BYTES or len(caller) > _MAX_TREE_BYTES:
        raise _Skip("the untracked files exceed the consistency read bound", code="consistency_bound")
    listed = {os.fsdecode(name) for name in caller.split(b"\0") if name}
    return sorted({os.fsdecode(name) for name in prepared.split(b"\0") if name} - listed)


def unsupported_dependency_layout(
    workspace: Path,
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_lock_bytes: int = DEFAULT_MAX_LOCK_BYTES,
    deadline: float | None = None,
    clock: Callable[[], float] = time.time,
    consistency: bool = True,
    basis: str = BASIS_TRACKED_LOCK,
) -> LayoutDecision:
    """Decide, read-only, whether a hosted suite can hand this project's dependencies to its checks.

    A preflight on the caller's workspace, before any arena exists: it runs
    every check the capture applies (``_assess_layout``) without stopping at
    the first problem, proves that the workspace and the run's prepared tree
    agree about every file the decision reads (``consistency``), and returns
    one ``LayoutDecision`` taken over all findings by a fixed priority:
    inspection failure, resource bound, unsafe, routable unsafe, unsupported
    layout, supported. Nothing is moved, copied or written.

    ``basis`` ``image-tree`` (``--dependency-parity verifier``) decides with
    the image-tree requirements alone (``_qualify_image_tree``): any layout
    the capture can hand over is ``supported``.
    """
    try:
        workspace = Path(workspace).expanduser().resolve()
        if not workspace.is_dir() or workspace.is_symlink():
            return LayoutDecision("not_applicable", "no_workspace")
    except OSError:
        return LayoutDecision("inspection_failed", "read_failed")
    findings: list[Exception] = []
    layout = "none"
    roots_count = 0
    try:
        found = _scan_roots(workspace, max_entries=max_entries, deadline=deadline, clock=clock)
        roots_count = len(found)
        if not found:
            return LayoutDecision("not_applicable", "no_node_modules")
        tracked = _tracked_files(workspace, deadline=deadline, clock=clock)
        if basis == BASIS_IMAGE_TREE:
            layout = "image-tree"
            _qualify_image_tree(
                workspace, found, tracked, max_entries=max_entries, deadline=deadline, clock=clock, findings=findings,
            )
        else:
            layout = _assess_layout(
                workspace, found, tracked, max_lock_bytes=max_lock_bytes, max_entries=max_entries,
                deadline=deadline, clock=clock, findings=findings,
            )
        if consistency:
            _passes(
                findings,
                _check_workspace_consistency,
                workspace,
                found,
                max_entries=max_entries,
                deadline=deadline,
                clock=clock,
            )
    except (_Skip, _Reject) as exc:
        findings.append(exc)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        findings.append(_Skip(f"dependency preflight failed: {exc}", code="read_failed"))
    return _decide(findings, layout, roots_count)


def capture_dependency_input(
    workspace: Path,
    input_root: Path,
    *,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_lock_bytes: int = DEFAULT_MAX_LOCK_BYTES,
    deadline: float | None = None,
    clock: Callable[[], float] = time.time,
    basis: str = BASIS_TRACKED_LOCK,
    image_root: Path | None = None,
) -> dict[str, object]:
    """Qualify and detach the arena's pnpm roots before Core runs.

    Returns a serialisable capture record.  A non-``ready`` record never
    authorises any role-side materialization. ``basis`` ``image-tree``
    qualifies the roots by the image-tree requirements alone
    (``_qualify_image_tree``) and records no lock identity, expected entries or
    edges; links are handed over as ``_image_tree_link`` says, ``image_root``
    being the workspace the arena was copied from (its absolute links name it).
    """
    workspace = Path(workspace).expanduser().resolve()
    input_root = Path(input_root).expanduser().resolve()
    origin = str(Path(image_root).expanduser().resolve()) if image_root is not None else None
    result: dict[str, object] = {
        "schema": CAPTURE_SCHEMA,
        "status": "skipped",
        "reason": "",
        "input_dir": None,
        "roots": [],
        "identity": {},
        "reason_code": None,
    }
    if not descriptor_cleanup_available():
        result["reason"] = "descriptor-anchored dependency cleanup is unavailable on this platform"
        result["reason_code"] = "descriptor_cleanup_unavailable"
        return result
    if _is_within(input_root, workspace):
        result["reason"] = "controller-private dependency input is inside the prepared arena"
        result["reason_code"] = "input_inside_arena"
        return result
    try:
        if not workspace.is_dir() or workspace.is_symlink():
            raise _Skip("prepared arena is not a real directory", code="arena_invalid")
        if (
            isinstance(max_total_bytes, bool)
            or not isinstance(max_total_bytes, int)
            or max_total_bytes <= 0
        ):
            raise _Skip("dependency byte cap is not positive", code="cap_invalid")
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise _Skip("dependency entry cap is not positive", code="cap_invalid")
        if basis not in (BASIS_TRACKED_LOCK, BASIS_IMAGE_TREE):
            raise _Skip("unknown dependency capture basis", code="cap_invalid")
        # Discovery is read-only.  Nothing is moved out of the prepared arena
        # until every root has been qualified; a rejected or skipped capture
        # therefore leaves the original working tree exactly as it was.
        found = _scan_roots(
            workspace, max_entries=max_entries, deadline=deadline, clock=clock
        )
        result["roots"] = [relative for relative, _info in found]
        if not found:
            result["status"] = "empty"
            return result
        tracked = _tracked_files(workspace, deadline=deadline, clock=clock)
        plan: Plan | None = None
        strict = False
        # Every qualification finding is collected, then the one the decision table ranks
        # first is the capture's reason: the same reason the preflight gives (section 4.2).
        findings: list[Exception] = []
        image_tree = basis == BASIS_IMAGE_TREE
        if image_tree:
            layout = label = "image-tree"
            identity: dict[str, str] = {}
            roots, outside, paths = _qualify_image_tree(
                workspace, found, tracked, max_entries=max_entries, deadline=deadline, clock=clock, findings=findings,
                image_root=origin,
            )
            if outside:
                # Kept as they are: the verifier reads the same paths outside the workspace.
                result["resolution_warnings"] = {
                    "count": len(outside),
                    "codes": ["absolute_link_outside_workspace"],
                    "samples": [path[:300] for path in outside[:_SEAL_FAILURES_LISTED]],
                }
        else:
            npm_locks = [lock for lock in _NPM_LOCKFILES if lock in tracked]
            _passes(findings, _root_links_contained, workspace, found, max_entries=max_entries, deadline=deadline, clock=clock)
            if "pnpm-lock.yaml" in tracked and "package.json" not in tracked:
                # Rule D: the workspace file and the pnpm lock stand in for the root manifest.
                layout, label = "pnpm-no-root-manifest", "pnpm-no-root-manifest"
                identity = _identity_for_head(
                    workspace, max_bytes=max_lock_bytes, deadline=deadline, clock=clock, require=_NO_ROOT_MANIFEST_FILES
                )
                result["identity"] = dict(sorted(identity.items()))
                roots, plan = _qualify_pnpm_no_root(
                    workspace, found, tracked, max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock,
                    findings=findings,
                )
                strict = True
            else:
                if "package.json" not in tracked or ("pnpm-lock.yaml" not in tracked and not npm_locks):
                    raise _Skip("root package.json and a supported lock file are not tracked", code="untracked_lock")
                layout = "pnpm" if "pnpm-lock.yaml" in tracked else "npm"
                if layout == "npm" and len(npm_locks) != 1:
                    raise _Reject("both package-lock.json and npm-shrinkwrap.json are tracked", code="ambiguous_lock")
                lock_name = "pnpm-lock.yaml" if layout == "pnpm" else npm_locks[0]
                lock_bytes = _tracked_blob(
                    workspace, lock_name, max_bytes=max_lock_bytes, deadline=deadline, clock=clock
                )
                importers = (
                    _lock_importers(lock_bytes, max_bytes=max_lock_bytes, deadline=deadline, clock=clock)
                    if layout == "pnpm"
                    else frozenset()
                )
                _root_package_manager(workspace, layout, max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock)
                identity = _identity_for_head(
                    workspace, max_bytes=max_lock_bytes, deadline=deadline, clock=clock, require=_TRACKED_LOCK_FILES
                )
                result["identity"] = dict(sorted(identity.items()))
                if layout == "pnpm":
                    label = "pnpm"
                    roots = _validate_roots(
                        workspace,
                        workspace,
                        found,
                        tracked,
                        importers,
                        lock_bytes,
                        max_lock_bytes=max_lock_bytes,
                        deadline=deadline,
                        clock=clock,
                        findings=findings,
                    )
                    plan = _pnpm_link_contract(
                        workspace, lock_bytes, identity, max_lock_bytes=max_lock_bytes, deadline=deadline, clock=clock,
                        findings=findings,
                    )
                else:
                    roots, plan, strict = _qualify_npm_layout(
                        workspace,
                        found,
                        tracked,
                        lock_name,
                        lock_bytes,
                        max_lock_bytes=max_lock_bytes,
                        max_entries=max_entries,
                        deadline=deadline,
                        clock=clock,
                        findings=findings,
                    )
                    layout = label = "npm-workspace" if strict else "npm"
                    if label == "npm":
                        label = "npm-root"
            recorded = [] if plan is None else [*plan.warnings, *([] if strict else plan.resolution)]
            if recorded:
                # Recorded, not enforced: peer edges npm itself tolerates in every layout, and
                # P1/P3 in the layout supported before (section 3.4).
                result["resolution_warnings"] = {
                    "count": len(recorded),
                    "codes": sorted({problem.code for problem in recorded}),
                    # Each names the source, the declared range and the location it resolved to.
                    "samples": [str(problem)[:300] for problem in recorded[:_SEAL_FAILURES_LISTED]],
                }
        if not image_tree:
            # P6 on the real directories, before anything moves.
            ok, paths = _value(
                findings, _assert_materialized_ignored, workspace, roots, tracked,
                max_entries=max_entries, deadline=deadline, clock=clock,
            )
        if findings:
            raise min(findings, key=lambda problem: _rank(str(getattr(problem, "code", "read_failed"))))
        queried = set(paths)
        input_root.mkdir(parents=True, exist_ok=False)
        moved = _move_roots(workspace, input_root, roots)
        try:
            entries = _scan_manifest(
                input_root,
                roots,
                max_total_bytes=max_total_bytes,
                max_entries=max_entries,
                deadline=deadline,
                clock=clock,
                image_tree_base=str(workspace) if image_tree else None,
                image_root=origin,
            )
            if set(materialized_paths(list(entries))) != queried:
                raise _Reject("the dependency roots changed while they were captured", code="capture_changed")
            manifest = {
                "schema": MANIFEST_SCHEMA,
                "basis": basis,
                "layout": label,
                "roots": list(roots),
                "identity": dict(sorted(identity.items())),
                "entries": list(entries),
                "expected": sorted(plan.expected, key=lambda item: str(item["path"])) if plan else [],
                "edges": plan.edges if plan else [],
                # Only a complete, enforced or warning-free edge set may clear an initial root (P5);
                # the pnpm layout supported before derives no edges at all.
                "edges_complete": bool(plan is not None and layout != "pnpm" and (strict or not plan.resolution)),
                "bundled": _bundled_digests(plan.bundled if plan else [], entries),
                "attestation_sha256": None,
            }
            # The writer and every reader agree on the bytes actually written:
            # compact JSON, checked against the one read bound before sealing.
            encoded = json.dumps(manifest, separators=(",", ":"), ensure_ascii=True) + "\n"
            written = encoded.encode("ascii")
            if len(written) > DEFAULT_MAX_MANIFEST_BYTES:
                raise _Skip("dependency manifest exceeds its read bound", code="manifest_bound")
            atomic_write_text(input_root / "manifest.json", encoded)
            # The one source of the manifest digest: the exact bytes just
            # written. Every consumer authenticates against this value.
            manifest_digest = hashlib.sha256(written).hexdigest()
            seal_failures = _seal_input(input_root, entries)
        except BaseException as exc:
            try:
                _restore_roots(workspace, input_root, moved)
            except DependencyIntegrityError as restore_exc:
                raise restore_exc from exc
            _discard_input(input_root)
            raise
        result.update(
            status="ready",
            input_dir=str(input_root),
            roots=list(roots),
            layout=layout,
            basis=basis,
            manifest_sha256=manifest_digest,
            seal={
                "complete": not seal_failures,
                "failures": seal_failures[:_SEAL_FAILURES_LISTED],
                "failure_count": len(seal_failures),
            },
        )
        return result
    except _Reject as exc:
        result.update(status="rejected", reason=str(exc), reason_code=exc.code)
        return result
    except _Skip as exc:
        result.update(status="skipped", reason=str(exc), reason_code=exc.code)
        return result
    except OSError as exc:
        result.update(status="skipped", reason=f"dependency capture failed: {exc}", reason_code="capture_failed")
        return result


def _open_chain(base: Path, parts: list[str], expected: tuple[tuple[int, int], ...] | None = None) -> int:
    if not _O_DIRECTORY:
        raise DependencyIntegrityError("this platform cannot open directories safely")
    fd = os.open(base, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    try:
        for index, part in enumerate(parts):
            if not _safe_part(part):
                raise DependencyIntegrityError(f"unsafe dependency path component: {part!r}")
            flags = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
            next_fd = os.open(part, flags, dir_fd=fd)
            info = os.fstat(next_fd)
            if expected is not None and index < len(expected):
                if (info.st_dev, info.st_ino) != expected[index]:
                    os.close(next_fd)
                    raise _Changed(f"dependency ancestor identity changed: {part}")
            if not stat.S_ISDIR(info.st_mode):
                os.close(next_fd)
                raise DependencyIntegrityError(f"dependency ancestor is not a directory: {part}")
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _record_chain(worktree: Path, parts: list[str]) -> tuple[tuple[int, int], ...]:
    if not _O_DIRECTORY:
        raise DependencyIntegrityError("this platform cannot open directories safely")
    fd = os.open(worktree, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    tokens: list[tuple[int, int]] = []
    try:
        for part in parts:
            if not _safe_part(part):
                raise DependencyIntegrityError(f"unsafe dependency path component: {part!r}")
            next_fd = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=fd)
            info = os.fstat(next_fd)
            tokens.append((info.st_dev, info.st_ino))
            os.close(fd)
            fd = next_fd
        return tuple(tokens)
    finally:
        os.close(fd)


def _remove_tree_at(parent_fd: int, name: str) -> None:
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        try:
            os.unlink(name, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        return
    child_fd = os.open(
        name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW, dir_fd=parent_fd
    )
    try:
        try:
            os.fchmod(child_fd, 0o700)
        except OSError:
            pass
        for child in os.listdir(child_fd):
            _remove_tree_at(child_fd, child)
    finally:
        os.close(child_fd)
    os.rmdir(name, dir_fd=parent_fd)


def _remove_tree_at_fd(directory_fd: int) -> None:
    """Remove every entry below one already-open directory descriptor."""
    try:
        os.fchmod(directory_fd, 0o700)
    except OSError:
        pass
    for child in os.listdir(directory_fd):
        _remove_tree_at(directory_fd, child)


def _directory_unlinked_and_empty(directory_fd: int) -> bool:
    """Whether an owned directory has no remaining name and no entries.

    Linux reports an unlinked directory with ``st_nlink == 0``.  APFS keeps the
    link count while the descriptor is open, so Darwin's tracked path is used to
    decide whether any name still resolves to this exact directory.
    """
    info = os.fstat(directory_fd)
    if not stat.S_ISDIR(info.st_mode):
        return False
    unlinked = info.st_nlink == 0
    if not unlinked:
        try:
            import fcntl
        except ImportError:
            return False
        getpath = getattr(fcntl, "F_GETPATH", None)
        if getpath is None:
            return False
        try:
            raw = fcntl.fcntl(directory_fd, getpath, b"\0" * 1024)
        except OSError:
            return False
        path = raw.split(b"\0", 1)[0]
        if not path:
            return False
        try:
            current = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            unlinked = True
        except OSError:
            return False
        else:
            unlinked = (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
    if not unlinked:
        return False
    try:
        return not os.listdir(directory_fd)
    except OSError:
        return False


class DependencySession:
    """One fresh private dependency copy around one actual writer call."""

    def __init__(
        self,
        capture: dict[str, object] | None,
        worktree: Path,
        role: str,
        *,
        deadline: float | None = None,
        clock: Callable[[], float] = time.time,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        enabled: bool = True,
    ) -> None:
        self.capture = capture
        self.worktree = Path(worktree).expanduser().resolve()
        self.role = role
        self.deadline = deadline
        self.clock = clock
        self.max_total_bytes = max_total_bytes
        self.max_entries = max_entries
        self.enabled = bool(enabled)
        self._status = "disabled" if not enabled else "skipped"
        self._reason = "" if enabled else "dependency materialization is not enabled for this run"
        self._roots: tuple[str, ...] = ()
        self._entries: tuple[dict[str, object], ...] = ()
        self._installed: list[str] = []
        self._tokens: dict[str, tuple[tuple[int, int], ...]] = {}
        self._root_identities: dict[str, tuple[int, int]] = {}
        self._root_fds: dict[str, int] = {}
        self._identity: dict[str, str] = {}
        self._input_dir: Path | None = None

    def __enter__(self) -> "DependencySession":
        if not self.enabled:
            return self
        if not descriptor_cleanup_available():
            self._status = "skipped"
            self._reason = "descriptor-anchored dependency cleanup is unavailable on this platform"
            return self
        capture = self.capture
        if not isinstance(capture, dict) or capture.get("schema") != CAPTURE_SCHEMA:
            self._status = "skipped"
            self._reason = "no authenticated dependency input was captured"
            return self
        status = capture.get("status")
        if status != "ready":
            self._status = str(status or "skipped")
            self._reason = str(capture.get("reason") or "dependency input is unavailable")
            return self
        try:
            self._install(capture)
        except DependencyIntegrityError:
            raise
        except _Skip as exc:
            self._rollback()
            self._roots = ()
            self._status = "skipped"
            self._reason = str(exc)
        except _Reject as exc:
            self._rollback()
            self._roots = ()
            self._status = "rejected"
            self._reason = str(exc)
        except OSError as exc:
            self._rollback()
            self._roots = ()
            self._status = "skipped"
            self._reason = f"dependency materialization failed: {exc}"
        return self

    def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> bool:
        if not self._installed:
            return False
        try:
            self._remove_installed()
        except BaseException as cleanup_exc:
            self._status = "dirty"
            self._reason = f"dependency cleanup was not confirmed: {cleanup_exc}"
            error = DependencyIntegrityError(
                f"dependency_integrity: {self.role} dependency roots were not removed: {cleanup_exc}"
            )
            if exc is not None:
                raise error from exc
            raise error from cleanup_exc
        self._status = "clean"
        self._reason = ""
        return False

    def report(self) -> dict[str, object] | None:
        if not self.enabled:
            return None
        return DependencyReport(self.role, self._status, self._reason, self._roots).as_dict()

    def _install(self, capture: dict[str, object]) -> None:
        if not self.worktree.is_dir() or self.worktree.is_symlink():
            raise _Skip("role checkout is not a real directory")
        input_dir = Path(str(capture.get("input_dir") or ""))
        if not input_dir.is_dir() or input_dir.is_symlink():
            raise _Skip("controller-private dependency input is not available")
        if _is_within(input_dir, self.worktree) or _is_within(self.worktree, input_dir):
            raise _Skip("role checkout overlaps the controller-private dependency input")
        roots = capture.get("roots")
        if not isinstance(roots, list) or not roots or any(
            not isinstance(root, str) or not _safe_relative(root) for root in roots
        ):
            raise _Skip("dependency capture has an invalid root set")
        self._input_dir = input_dir
        self._identity = dict(capture.get("identity") or {}) if isinstance(capture.get("identity"), dict) else {}
        manifest = self._read_manifest(input_dir, capture.get("manifest_sha256"))
        image_tree = manifest.get("basis") == BASIS_IMAGE_TREE
        if image_tree != (capture.get("basis") == BASIS_IMAGE_TREE):
            raise _Reject("dependency manifest basis disagrees with its capture")
        if not image_tree:
            # The image-tree basis hands over the image's tree whatever the candidate's
            # manifests and locks say, as the verifier does; the lock basis requires them unchanged.
            observed = _identity_for_head(
                self.worktree, max_bytes=DEFAULT_MAX_LOCK_BYTES, deadline=self.deadline, clock=self.clock
            )
            if observed != self._identity:
                raise _Skip("candidate manifest/workspace/lock identity changed since capture")
        if tuple(manifest.get("roots", ())) != tuple(roots):
            raise _Reject("dependency manifest root set disagrees with its capture")
        entries = manifest.get("entries")
        if not isinstance(entries, list):
            raise _Reject("dependency manifest has no entries")
        self._entries = tuple(self._validate_entries(entries, roots, image_tree=image_tree))
        total = sum(int(entry.get("size", 0)) for entry in self._entries if entry["kind"] == "file")
        if total > self.max_total_bytes:
            raise _Skip("dependency roots exceed the configured byte cap")
        try:
            free = shutil.disk_usage(self.worktree).free
        except OSError as exc:
            raise _Skip(f"cannot determine free space for dependency copy: {exc}") from exc
        if free < total + _FREE_SPACE_MARGIN:
            raise _Skip("insufficient free space for the dependency copy")
        for root in roots:
            _assert_safe_parents(self.worktree, root)
            if os.path.lexists(self.worktree / root):
                raise _Skip(f"occupied dependency destination: {root}")
        self._roots = tuple(sorted(roots))
        try:
            self._copy_entries(input_dir, self._entries)
            self._validate_links(roots, image_tree=image_tree)
            # P2: the same full-tree check the verification hand-over and the guard make.
            unexpected = verify_expected_layout(str(self.worktree), manifest)
            if unexpected is not None:
                raise _Reject(f"materialized dependencies are not the expected tree: {unexpected}")
        except BaseException:
            self._rollback()
            raise
        self._status = "materialized"
        self._reason = ""

    def _read_manifest(self, input_dir: Path, digest: object) -> dict[str, object]:
        """Read the manifest once and authenticate it against the capture's digest."""
        if not isinstance(digest, str) or len(digest) != 64:
            raise _Reject("dependency capture recorded no manifest digest")
        path = input_dir / "manifest.json"
        try:
            info = _lstat(path)
        except OSError as exc:
            raise _Reject(f"dependency manifest is unavailable: {exc}") from exc
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise _Reject("dependency manifest is not a regular file")
        if info.st_size > DEFAULT_MAX_MANIFEST_BYTES:
            raise _Reject("dependency manifest exceeds its read bound")
        try:
            descriptor = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                raw = stream.read(DEFAULT_MAX_MANIFEST_BYTES + 1)
        except OSError as exc:
            raise _Reject(f"dependency manifest is unavailable: {exc}") from exc
        if len(raw) > DEFAULT_MAX_MANIFEST_BYTES:
            raise _Reject("dependency manifest exceeds its read bound")
        if hashlib.sha256(raw).hexdigest() != digest:
            raise _Reject("dependency manifest differs from the one its capture recorded")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise _Reject(f"dependency manifest is invalid: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("schema") not in (MANIFEST_SCHEMA, MANIFEST_SCHEMA_V1):
            raise _Reject("dependency manifest schema is unsupported")
        return payload

    def _validate_entries(
        self, entries: list[object], roots: list[str], *, image_tree: bool = False
    ) -> list[dict[str, object]]:
        validated: list[dict[str, object]] = []
        seen: set[str] = set()
        for raw in entries:
            if not isinstance(raw, dict):
                raise _Reject("dependency manifest entry is not an object")
            path = raw.get("path")
            kind = raw.get("kind")
            if not isinstance(path, str) or not _safe_relative(path):
                raise _Reject("dependency manifest path is unsafe")
            if path in seen:
                raise _Reject("dependency manifest path is duplicated")
            if not any(path == root or path.startswith(root + "/") for root in roots):
                raise _Reject("dependency manifest path escapes its root")
            seen.add(path)
            entry: dict[str, object] = {"path": path, "kind": kind}
            if kind == "dir":
                mode = raw.get("mode", 0o755)
                if isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 0o7777:
                    raise _Reject("dependency manifest directory mode is invalid")
                entry["mode"] = mode
            elif kind == "file":
                size = raw.get("size")
                mode = raw.get("mode", 0o644)
                digest = raw.get("sha256")
                if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                    raise _Reject("dependency manifest file size is invalid")
                if isinstance(mode, bool) or not isinstance(mode, int) or not 0 <= mode <= 0o7777:
                    raise _Reject("dependency manifest file mode is invalid")
                if not isinstance(digest, str) or len(digest) != 64:
                    raise _Reject("dependency manifest file digest is invalid")
                entry.update(size=size, mode=mode, sha256=digest)
            elif kind == "link":
                target = raw.get("target")
                outside = raw.get("outside") is True
                if outside and not image_tree:
                    raise _Reject("dependency manifest link outside the workspace without the image-tree basis")
                if not isinstance(target, str) or not target or os.path.isabs(target) != outside:
                    raise _Reject("dependency manifest link target is invalid")
                entry["target"] = target
                if outside:
                    entry["outside"] = True
            else:
                raise _Reject("dependency manifest entry kind is invalid")
            validated.append(entry)
        return validated

    def _copy_entries(self, input_dir: Path, entries: tuple[dict[str, object], ...]) -> None:
        for index, entry in enumerate(entries):
            _check_time(self.deadline, self.clock)
            path = str(entry["path"])
            source = input_dir / "roots" / path
            destination = self.worktree / path
            kind = entry["kind"]
            if index >= self.max_entries:
                raise _Skip("dependency roots exceed the configured entry cap")
            if kind == "dir":
                try:
                    source_info = _lstat(source)
                except OSError as exc:
                    raise _Reject(f"private dependency directory is missing: {path}") from exc
                if not stat.S_ISDIR(source_info.st_mode) or stat.S_ISLNK(source_info.st_mode):
                    raise _Reject(f"private dependency directory is invalid: {path}")
                if os.path.lexists(destination):
                    raise _Skip(f"occupied dependency destination: {path}")
                tokens = (
                    _record_chain(self.worktree, path.split("/")[:-1])
                    if path in self._roots
                    else ()
                )
                os.mkdir(destination, 0o700)
                if path in self._roots:
                    root_fd: int | None = None
                    try:
                        root_fd = os.open(
                            destination, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW
                        )
                        info = os.fstat(root_fd)
                        if not stat.S_ISDIR(info.st_mode):
                            raise _Skip(f"dependency root is not a directory: {path}")
                    except BaseException:
                        if root_fd is not None:
                            os.close(root_fd)
                        try:
                            os.rmdir(destination)
                        except OSError:
                            pass
                        raise
                    self._installed.append(path)
                    self._tokens[path] = tokens
                    self._root_identities[path] = (info.st_dev, info.st_ino)
                    self._root_fds[path] = root_fd
            elif kind == "file":
                self._copy_file(source, destination, entry)
            elif kind == "link":
                if os.path.lexists(destination):
                    raise _Skip(f"occupied dependency destination: {path}")
                os.symlink(str(entry["target"]), destination)
        for entry in sorted(entries, key=lambda item: str(item["path"]), reverse=True):
            path = self.worktree / str(entry["path"])
            if entry["kind"] == "file":
                os.chmod(path, int(entry["mode"]))
            elif entry["kind"] == "dir":
                os.chmod(path, int(entry["mode"]))

    def _copy_file(self, source: Path, destination: Path, entry: dict[str, object]) -> None:
        try:
            info = _lstat(source)
        except OSError as exc:
            raise _Reject(f"private dependency file is missing: {entry['path']}") from exc
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise _Reject(f"private dependency file is not regular: {entry['path']}")
        if info.st_size != entry["size"]:
            raise _Reject(f"private dependency file size changed: {entry['path']}")
        if os.path.lexists(destination):
            raise _Skip(f"occupied dependency destination: {entry['path']}")
        digest = hashlib.sha256()
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW
        fd: int | None = None
        try:
            fd = os.open(destination, flags, 0o600)
            with source.open("rb") as reader, os.fdopen(fd, "wb") as writer:
                fd = None
                while True:
                    _check_time(self.deadline, self.clock)
                    chunk = reader.read(_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    writer.write(chunk)
        except OSError as exc:
            if fd is not None:
                os.close(fd)
            try:
                destination.unlink()
            except OSError:
                pass
            raise _Skip(f"cannot copy dependency file {entry['path']}: {exc}") from exc
        if digest.hexdigest() != entry["sha256"]:
            raise _Reject(f"private dependency file digest changed: {entry['path']}")

    def _validate_links(self, roots: list[str], *, image_tree: bool = False) -> None:
        """Every materialized link: relative, inside the checkout, and resolving where the basis allows.

        The lock basis requires a link leaving the roots to reach a tracked
        directory. The image-tree basis keeps the image's links: any place
        inside the checkout, and an absolute link the manifest marks
        ``outside`` exactly as it was recorded.
        """
        outside = {str(entry["path"]): entry["target"] for entry in self._entries if entry.get("outside")}
        tracked = _tracked_files(self.worktree, deadline=self.deadline, clock=self.clock)
        tracked_dirs = _tracked_dirs(tracked)
        resolved_roots = tuple((self.worktree / root).resolve() for root in roots)
        for root in roots:
            base = self.worktree / root
            for directory, dirnames, filenames in os.walk(base, followlinks=False):
                _check_time(self.deadline, self.clock)
                for name in (*dirnames, *filenames):
                    path = Path(directory) / name
                    if not path.is_symlink():
                        continue
                    target = os.readlink(path)
                    relative_path = path.relative_to(self.worktree).as_posix()
                    if image_tree and relative_path in outside:
                        if target != outside[relative_path]:
                            raise _Reject(f"dependency link is not the recorded one: {path}")
                        continue
                    if os.path.isabs(target):
                        raise _Reject(f"absolute dependency link: {path}")
                    resolved = (path.parent / target).resolve(strict=False)
                    if not _is_within(resolved, self.worktree):
                        raise _Reject(f"dependency link escapes the role checkout: {path}")
                    if image_tree:
                        continue
                    if any(_is_within(resolved, candidate) for candidate in resolved_roots):
                        if not resolved.exists():
                            raise _Reject(f"broken dependency link: {path}")
                        continue
                    if resolved == self.worktree:
                        continue
                    try:
                        relative = resolved.relative_to(self.worktree).as_posix()
                    except ValueError as exc:
                        raise _Reject(f"dependency link escapes the role checkout: {path}") from exc
                    if relative not in tracked_dirs or not resolved.is_dir():
                        raise _Reject(
                            f"dependency link does not resolve to a tracked workspace directory: {path}"
                        )

    def _rollback(self) -> None:
        try:
            self._remove_installed()
        except BaseException as exc:
            self._status = "dirty"
            self._reason = f"dependency rollback was not confirmed: {exc}"
            raise DependencyIntegrityError(
                f"dependency_integrity: rollback could not remove dependency roots: {exc}"
            ) from exc

    def _remove_installed(self) -> None:
        try:
            for root in sorted(self._installed, key=lambda value: value.count("/"), reverse=True):
                self._remove_root(root)
        finally:
            for relative in tuple(self._root_fds):
                self._close_root_descriptor(relative)
            self._installed.clear()

    def _forget_root(self, relative: str) -> None:
        self._tokens.pop(relative, None)
        self._root_identities.pop(relative, None)
        self._close_root_descriptor(relative)

    def _close_root_descriptor(self, relative: str) -> None:
        fd = self._root_fds.pop(relative, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _remove_root(self, relative: str) -> None:
        parts = relative.split("/")
        expected = self._tokens.get(relative, ())
        root_fd = self._root_fds.get(relative)
        if root_fd is None:
            raise DependencyIntegrityError(
                f"managed dependency root has no owned descriptor: {relative}"
            )
        parent_fd: int | None = None
        try:
            try:
                parent_fd = _open_chain(self.worktree, parts[:-1], expected)
            except FileNotFoundError:
                if _directory_unlinked_and_empty(root_fd):
                    self._forget_root(relative)
                    return
                raise DependencyIntegrityError(
                    f"managed dependency ancestor is missing or renamed: {relative}"
                ) from None
            except _Changed as exc:
                raise DependencyIntegrityError(f"managed dependency ancestor changed: {relative}: {exc}") from exc
            except OSError as exc:
                raise DependencyIntegrityError(
                    f"cannot open dependency ancestor safely: {relative}: {exc}"
                ) from exc
            try:
                child_fd = os.open(
                    parts[-1],
                    os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW,
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                if _directory_unlinked_and_empty(root_fd):
                    self._forget_root(relative)
                    return
                raise DependencyIntegrityError(
                    f"managed dependency root is missing or renamed: {relative}"
                ) from None
            except OSError as exc:
                raise DependencyIntegrityError(
                    f"managed dependency root was replaced or cannot be opened: {relative}: {exc}"
                ) from exc
            try:
                opened = os.fstat(child_fd)
                owned = os.fstat(root_fd)
                if not stat.S_ISDIR(opened.st_mode):
                    raise DependencyIntegrityError(
                        f"managed dependency root was replaced by a non-directory: {relative}"
                    )
                if (opened.st_dev, opened.st_ino) != (owned.st_dev, owned.st_ino):
                    raise DependencyIntegrityError(
                        f"managed dependency root identity changed: {relative}"
                    )
                try:
                    _remove_tree_at_fd(child_fd)
                except OSError as exc:
                    raise DependencyIntegrityError(
                        f"managed dependency root could not be removed: {relative}: {exc}"
                    ) from exc
            finally:
                os.close(child_fd)
            try:
                current = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                if _directory_unlinked_and_empty(root_fd):
                    self._forget_root(relative)
                    return
                raise DependencyIntegrityError(
                    f"managed dependency root disappeared during cleanup: {relative}"
                ) from None
            if (current.st_dev, current.st_ino) != (owned.st_dev, owned.st_ino):
                raise DependencyIntegrityError(
                    f"managed dependency root identity changed during cleanup: {relative}"
                )
            try:
                os.rmdir(parts[-1], dir_fd=parent_fd)
            except OSError as exc:
                raise DependencyIntegrityError(
                    f"managed dependency root could not be removed: {relative}: {exc}"
                ) from exc
            self._forget_root(relative)
        finally:
            if parent_fd is not None:
                os.close(parent_fd)
            self._close_root_descriptor(relative)


def dependency_scope_for(
    controller: Any,
    runtime: Any,
    handle: Any,
    *,
    role: str,
    deadline: float | None,
    clock: Callable[[], float],
) -> DependencySession:
    """Build the one scope used by real P0 and both P1 writer paths."""
    del runtime
    args = getattr(controller, "_args", None)
    capture = getattr(args, "dependency_capture", None) if args is not None else None
    enabled = bool(
        args is not None
        and getattr(args, "dependency_materialization", True)
        and getattr(args, "hosted_run_json", False)
        and getattr(args, "workflow", "") == "suite"
        and isinstance(capture, dict)
    )
    cap = getattr(args, "snapshot_max_total_bytes", DEFAULT_MAX_TOTAL_BYTES)
    return DependencySession(
        capture,
        handle.workdir,
        role,
        deadline=deadline,
        clock=clock,
        max_total_bytes=cap,
        enabled=enabled,
    )


def dependency_binding(capture: object) -> DependencyBinding | None:
    """The input directory of a ready capture and the manifest digest it recorded.

    The digest is taken from the capture record the controller holds, never
    recomputed from disk. A ready record without a digest yields an empty one,
    which every consumer refuses as an unauthenticated capture.
    """
    if not (
        isinstance(capture, dict)
        and capture.get("schema") == CAPTURE_SCHEMA
        and capture.get("status") == "ready"
        and isinstance(capture.get("input_dir"), str)
        and capture.get("input_dir")
    ):
        return None
    digest = capture.get("manifest_sha256")
    return DependencyBinding(Path(str(capture["input_dir"])), digest if isinstance(digest, str) else "")


def verification_dependency_input(args: Any) -> DependencyBinding | None:
    """The captured input that public verification checkouts copy, when this run uses one.

    The same opt-in as the writer scope: a hosted suite run whose capture is
    ready and whose dependency materialization was not switched off. The
    binding carries the capture's manifest digest, which the verification
    wrapper and the baseline observation authenticate against.
    """
    if not (
        getattr(args, "dependency_materialization", True)
        and getattr(args, "hosted_run_json", False)
        and getattr(args, "workflow", "") == "suite"
    ):
        return None
    return dependency_binding(getattr(args, "dependency_capture", None))


# Backwards-compatible name for callers that used the prototype's class.
DependencyScope = DependencySession

__all__ = [
    "BASIS_IMAGE_TREE",
    "BASIS_TRACKED_LOCK",
    "CAPTURE_SCHEMA",
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_MAX_LOCK_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DependencyBinding",
    "DependencyIntegrityError",
    "DependencyReport",
    "DependencyScope",
    "DependencySession",
    "LAYOUT_LABELS",
    "LayoutDecision",
    "MANIFEST_SCHEMA",
    "PREFLIGHT_STATUSES",
    "ROUTABLE_UNSAFE_CODES",
    "capture_dependency_input",
    "dependency_binding",
    "dependency_scope_for",
    "descriptor_cleanup_available",
    "unsupported_dependency_layout",
    "verification_dependency_input",
]
