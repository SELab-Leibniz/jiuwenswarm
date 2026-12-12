# Copyright (c) 2026 Chrys. All rights reserved.

"""What a tracked lock says an installed dependency tree must be (P1-P3, rules B and D).

The capture derives, from the tracked lock alone, where every package must be
installed, which link each dependency edge resolves through and which ``.bin``
entry each provider must have; then it compares that with the disk. The result
is a ``Plan``: the normalised expected entries and edges the manifest carries
(C2), and every way the disk or the lock disagrees. The verification wrapper
only checks the expected entries (``check_prerequisites.verify_expected_layout``).

This module reads only the standard library; the pnpm lock and
``.modules.yaml`` are parsed by the caller.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .check_prerequisites import (
    lexical_target,
    read_bounded,
    lookup_directories,
    parse_pnpm_shim,
)


class LayoutProblem(Exception):
    """One way the installed tree or the lock differs from what the layout needs.

    ``code`` is a fixed label (never a path) the decision table maps to a status.
    """

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


# -- the range validator shared by P1 and rule A (fixed syntax) ------------------------------

_NUMBER = r"0|[1-9]\d*"
_IDENTIFIERS = r"[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*"
_VERSION = re.compile(rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER})(?:-({_IDENTIFIERS}))?(?:\+{_IDENTIFIERS})?")
_PART = r"\*|x|X|0|[1-9]\d*"
_PARTIAL = re.compile(
    rf"v?({_PART})(?:\.({_PART})(?:\.({_PART})(?:-({_IDENTIFIERS}))?(?:\+{_IDENTIFIERS})?)?)?"
)
_OPERATOR = re.compile(r"(<=|>=|<|>|=|~>|~|\^)?(.+)")
_WILDCARDS = frozenset({"*", "x", "X"})

Version = tuple  # (major, minor, patch, prerelease identifiers)
_ANY: list[tuple[str, Version]] = [(">=", (0, 0, 0, ()))]
_NOTHING: list[tuple[str, Version]] = [("<", (0, 0, 0, (0,)))]


def _unsupported(spec: object) -> LayoutProblem:
    return LayoutProblem(f"unsupported version range: {str(spec)[:80]!r}", code="range_unsupported")


def _prerelease(text: str | None) -> tuple:
    if not text:
        return ()
    return tuple(int(part) if part.isdigit() else part for part in text.split("."))


def parse_version(text: object) -> Version | None:
    """A full ``MAJOR.MINOR.PATCH[-pre][+build]`` version, or ``None``."""
    if not isinstance(text, str):
        return None
    found = _VERSION.fullmatch(text)
    if found is None:
        return None
    return (int(found[1]), int(found[2]), int(found[3]), _prerelease(found[4]))


def compare_versions(left: Version, right: Version) -> int:
    """Semantic-version precedence: ``-1``, ``0`` or ``1``; build metadata never counts."""
    if left[:3] != right[:3]:
        return -1 if left[:3] < right[:3] else 1
    first, second = left[3], right[3]
    if not first or not second:
        return (not first) - (not second)
    for one, other in zip(first, second):
        if one == other:
            continue
        if isinstance(one, int) and isinstance(other, int):
            return -1 if one < other else 1
        if isinstance(one, int):
            return -1
        if isinstance(other, int):
            return 1
        return -1 if one < other else 1
    return (len(first) > len(second)) - (len(first) < len(second))


def _partial(text: str) -> tuple:
    found = _PARTIAL.fullmatch(text)
    if found is None:
        raise _unsupported(text)
    parts: list[int | None] = []
    wild = False
    for value in found.group(1, 2, 3):
        if value is None or value in _WILDCARDS:
            wild = True
            parts.append(None)
        elif wild:
            raise _unsupported(text)
        else:
            parts.append(int(value))
    pre = _prerelease(found[4])
    if pre and None in parts:
        raise _unsupported(text)
    return parts[0], parts[1], parts[2], pre


def _comparators(token: str) -> list[tuple[str, Version]]:
    found = _OPERATOR.fullmatch(token)
    if found is None:
        raise _unsupported(token)
    operator, (major, minor, patch, pre) = found[1] or "", _partial(found[2])
    if operator in ("", "="):
        if major is None:
            return _ANY
        if minor is None:
            return [(">=", (major, 0, 0, ())), ("<", (major + 1, 0, 0, (0,)))]
        if patch is None:
            return [(">=", (major, minor, 0, ())), ("<", (major, minor + 1, 0, (0,)))]
        return [("=", (major, minor, patch, pre))]
    if operator in ("~", "~>", "^"):
        if major is None:
            return _ANY
        if minor is None:
            return [(">=", (major, 0, 0, ())), ("<", (major + 1, 0, 0, (0,)))]
        lower = (major, minor, patch or 0, pre)
        if operator != "^":
            return [(">=", lower), ("<", (major, minor + 1, 0, (0,)))]
        if major:
            upper = (major + 1, 0, 0, (0,))
        elif minor or patch is None:
            upper = (0, minor + 1, 0, (0,))
        else:
            upper = (0, 0, patch + 1, (0,))
        return [(">=", lower), ("<", upper)]
    if major is None:
        return _NOTHING if operator in (">", "<") else _ANY
    if minor is None or patch is None:
        if operator == ">":
            return [(">=", (major + 1, 0, 0, ()) if minor is None else (major, minor + 1, 0, ()))]
        if operator == "<=":
            return [("<", (major + 1, 0, 0, (0,)) if minor is None else (major, minor + 1, 0, (0,)))]
        if operator == "<":
            return [("<", (major, minor or 0, 0, (0,)))]
        return [(">=", (major, minor or 0, 0, ()))]
    return [(operator, (major, minor, patch, pre))]


def _hyphen(low: str, high: str) -> list[tuple[str, Version]]:
    found: list[tuple[str, Version]] = []
    major, minor, patch, pre = _partial(low)
    if major is not None:
        found.append((">=", (major, minor or 0, patch or 0, pre if patch is not None else ())))
    major, minor, patch, pre = _partial(high)
    if major is not None:
        if minor is None:
            found.append(("<", (major + 1, 0, 0, (0,))))
        elif patch is None:
            found.append(("<", (major, minor + 1, 0, (0,))))
        else:
            found.append(("<=", (major, minor, patch, pre)))
    return found or _ANY


def _comparator_set(text: str) -> list[tuple[str, Version]]:
    if not text:
        return _ANY
    hyphen = re.fullmatch(r"(\S+)\s+-\s+(\S+)", text)
    if hyphen:
        return _hyphen(hyphen[1], hyphen[2])
    text = re.sub(r"(<=|>=|<|>|=|~>|~|\^)\s+", r"\1", text)
    found: list[tuple[str, Version]] = []
    for token in text.split():
        found.extend(_comparators(token))
    return found


def _passes(version: Version, comparators: list[tuple[str, Version]]) -> bool:
    for operator, bound in comparators:
        order = compare_versions(version, bound)
        if not {"=": order == 0, ">=": order >= 0, "<=": order <= 0, ">": order > 0, "<": order < 0}[operator]:
            return False
    if version[3]:
        # A prerelease only satisfies a set that names a prerelease of the same release.
        return any(bound[3] and bound[:3] == version[:3] for _operator, bound in comparators)
    return True


def satisfies(version: object, spec: object) -> bool:
    """Whether ``version`` satisfies the npm range ``spec``, without ``includePrerelease``.

    The syntax is fixed: exact versions, ``^``, ``~``, ``>=``/``<=``/``>``/``<``,
    space-joined intersections, ``||`` unions, ``x``/``*`` wildcards and hyphen
    ranges. Anything else (``file:``, ``git+...``, ``npm:``, ``workspace:``,
    URLs, tags such as ``latest``) raises ``range_unsupported``. Never runs a
    project's own ``semver``.
    """
    parsed = parse_version(version)
    if parsed is None:
        raise LayoutProblem(f"installed version is not a semantic version: {str(version)[:80]!r}", code="range_unsupported")
    if not isinstance(spec, str):
        raise _unsupported(spec)
    # Every branch is parsed before any is tried: an invalid branch refuses the whole
    # range whatever its position, as npm's own validator does.
    sets = [_comparator_set(alternative.strip()) for alternative in spec.split("||")]
    return any(_passes(parsed, comparators) for comparators in sets)


# -- disk helpers -------------------------------------------------------------------------

_PACKAGE_NAME = re.compile(r"(?:@[A-Za-z0-9][\w.~-]*/)?[A-Za-z0-9_][\w.~-]*")
_DEPENDENCY_FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def _kind(workspace: str, relative: str) -> str | None:
    try:
        mode = os.lstat(os.path.join(workspace, relative)).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return "link"
    if stat.S_ISDIR(mode):
        return "dir"
    return "file" if stat.S_ISREG(mode) else "other"


def _listing(workspace: str, relative: str) -> list[str]:
    with os.scandir(os.path.join(workspace, relative)) as iterator:
        return sorted(entry.name for entry in iterator)


def _readlink(workspace: str, relative: str) -> str | None:
    try:
        return os.readlink(os.path.join(workspace, relative))
    except OSError:
        return None


def package_name_of(location: str) -> str:
    """The package name an install location spells (``.../node_modules/[@scope/]name``)."""
    parts = location.split("/")
    last = len(parts) - 1 - parts[::-1].index("node_modules")
    return "/".join(parts[last + 1 :])


def _bins(value: object, name: str) -> dict[str, str] | None:
    """A ``bin`` field normalised to ``command -> path``; ``None`` when it is malformed."""
    if value is None:
        return {}
    if isinstance(value, str):
        value = {name.rsplit("/", 1)[-1]: value}
    if not isinstance(value, dict):
        return None
    found: dict[str, str] = {}
    for key, path in value.items():
        if not isinstance(key, str) or not isinstance(path, str) or not key or "/" in key or key.startswith("."):
            return None
        normal = posixpath.normpath(path)
        if normal.startswith("../") or normal == ".." or posixpath.isabs(normal):
            return None
        found[key] = normal
    return found


def _within(path: str, base: str) -> bool:
    try:
        return os.path.commonpath([path, base]) == base
    except ValueError:
        return False


def _strict(path: str) -> str | None:
    """The real path of an existing ``path``, every component resolved; ``None`` when any is missing.

    A non-strict real path drops a missing component before ``..`` and can name a
    file the original path never reaches.
    """
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


def _provider_file(workspace: str, entry: str, provider: str, file: str) -> bool:
    """Whether ``entry`` really ends at the provider's own ``file``.

    The entry must be reachable as written, end at the same real file as the
    recorded one, and that file must belong to the provider itself: inside its
    real directory and below no ``node_modules`` of it (a nested install is
    another package, another version of the same tool perhaps).
    """
    resolved = _strict(os.path.join(workspace, entry))
    owner = _strict(os.path.join(workspace, provider))
    if resolved is None or owner is None or resolved != _strict(os.path.join(workspace, file)):
        return False
    if not _within(resolved, owner) or not os.path.isfile(os.path.join(workspace, entry)):
        return False
    return "node_modules" not in os.path.relpath(resolved, owner).split(os.sep)


# Bounds of one directories.bin walk: beyond them the map is not derived (refused).
_BIN_WALK_ENTRIES = 10000
_BIN_WALK_DEPTH = 32


def _drops_bin(value: object, *, pnpm: bool = False) -> bool:
    """Whether the package manager ignores a ``bin`` field, so ``directories.bin`` is read instead.

    npm (npm-normalize-package-bin) removes a falsy ``bin`` (absent, ``null``,
    ``""``, ``false``, ``0``), one of no usable type (``true``, a number) and an
    object left without commands (``{}``); a non-empty object with an entry npm
    would skip stays undecided here and is refused by ``_bins``. pnpm
    (``@pnpm/package-bins``) reads ``directories.bin`` only for a falsy ``bin``:
    ``{}`` is no command at all.
    """
    if value is None or value is False or value == "" or (isinstance(value, (int, float)) and value == 0):
        return True
    if pnpm:
        return False
    return value is True or isinstance(value, (int, float)) or (isinstance(value, dict) and not value)


def _declared_bins(
    workspace: str, package: str, manifest: dict, name: str, *, pnpm: bool = False,
) -> dict[str, str] | None:
    """A package's own bin map as npm normalises it; ``None`` when it cannot be derived safely.

    ``bin`` as a string is ``{last segment of the name: path}``. Without a
    ``bin`` the manager keeps (``_drops_bin``; ``pnpm`` selects pnpm's reading),
    npm walks ``directories.bin`` recursively (read-package-json-fast):
    every regular file below it is one command ``{file name: <dir>/.../<file
    name>}``; names starting with a dot, links and other file types are
    skipped. A directory that is not there is no command, as for npm. One that
    is there but is no real directory below real directories of the package
    (a link on the way), one outside the package, two files claiming one
    command (npm's walk order would decide) and a walk beyond its bounds are
    not derived: ``None``. Paths lose a leading ``./`` and are compared after a
    POSIX normpath.
    """
    if not _drops_bin(manifest.get("bin"), pnpm=pnpm):
        return _bins(manifest.get("bin"), name)
    directories = manifest.get("directories")
    folder = directories.get("bin") if isinstance(directories, dict) else None
    if folder is None:
        return {}
    if not isinstance(folder, str):
        return None
    normal = posixpath.normpath(folder)
    if posixpath.isabs(normal) or normal == ".." or normal.startswith("../") or normal == ".":
        return None
    current = package
    for part in normal.split("/"):
        current = f"{current}/{part}"
        kind = _kind(workspace, current)
        if kind is None:
            # Not there: npm reads an empty directory listing.
            return {}
        if kind != "dir":
            # A link or a file on the way: what npm would read is not a directory of the package.
            return None
    found: dict[str, str] = {}
    pending = [normal]
    seen = 0
    while pending:
        directory = pending.pop()
        if directory.count("/") - normal.count("/") > _BIN_WALK_DEPTH:
            return None
        for entry in _listing(workspace, f"{package}/{directory}"):
            if entry.startswith("."):
                continue
            seen += 1
            if seen > _BIN_WALK_ENTRIES:
                return None
            relative = f"{directory}/{entry}"
            kind = _kind(workspace, f"{package}/{relative}")
            if kind == "file":
                if entry in found:
                    return None
                found[entry] = relative
            elif kind == "dir":
                pending.append(relative)
    return found


def _executable(workspace: str, relative: str) -> bool:
    """Whether the path as written reaches a file inside the workspace this user can execute."""
    path = os.path.join(workspace, relative)
    resolved = _strict(path)
    try:
        return (
            resolved is not None
            and _within(resolved, os.path.realpath(workspace))
            and os.path.isfile(path)
            and os.access(path, os.X_OK)
        )
    except OSError:
        return False


def _really_at(workspace: str, link: str, target: str) -> bool:
    """Whether a link is reachable as written and resolves, strictly, to the directory it names lexically."""
    resolved = _strict(os.path.join(workspace, link))
    return (
        resolved is not None
        and os.path.isdir(os.path.join(workspace, link))
        and resolved == _strict(os.path.join(workspace, target))
    )


def _real_chain(workspace: str, relative: str) -> bool:
    """Whether every component of ``relative`` is a real directory (no link anywhere on the way)."""
    current = workspace
    for part in relative.split("/") if relative else []:
        current = os.path.join(current, part)
        try:
            if not stat.S_ISDIR(os.lstat(current).st_mode):
                return False
        except OSError:
            return False
    return True


_MANIFEST_BOUND = 1024 * 1024


def _installed_manifest(workspace: str, location: str, plan: "Plan", *, enforce: Callable[..., None]) -> dict | None:
    """The ``package.json`` of one install location, or ``None`` with the reason recorded.

    A bound and an unreadable or malformed file are their own findings
    (``read_bound``, ``read_failed``), never an install difference: the
    decision table keeps LH for them instead of routing. A missing file is an
    install difference, reported by the caller.
    """
    if not _real_chain(workspace, location):
        # Nothing is read through a link on the way: that would read outside the tree.
        enforce("shadow_entry", f"an install location is not below real directories: {location}")
        return None
    path = os.path.join(workspace, location, "package.json")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        enforce("read_failed", f"cannot inspect an installed package.json: {location}: {exc}")
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size > _MANIFEST_BOUND:
        enforce("read_bound", f"installed package.json exceeds its read bound: {location}")
        return None
    data = read_bounded(path, _MANIFEST_BOUND)
    try:
        value = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        enforce("read_failed", f"installed package.json cannot be read: {location}")
        return None
    return value


def _nested_roots(workspace: str, package: str) -> list[str]:
    """``node_modules`` directories anywhere inside an installed package other than its own.

    Node searches ``<dir>/node_modules`` from every directory a file is in, so one
    below ``lib/`` would answer before the package's locked dependencies.
    """
    found: list[str] = []
    for directory, names, files in os.walk(os.path.join(workspace, package), followlinks=False):
        relative = os.path.relpath(directory, workspace).replace(os.sep, "/")
        for name in list(names):
            if name == "node_modules":
                if relative != package:
                    found.append(f"{relative}/{name}")
                names.remove(name)
        if relative != package and "node_modules" in files and os.path.islink(os.path.join(directory, "node_modules")):
            # A link that leads nowhere yet (os.walk lists it with the files): whatever
            # appears at its target later answers from the files beside it.
            found.append(f"{relative}/node_modules")
    return found


def _entry_targets(manifest: dict, base: str = "", *, pnpm: bool = False) -> list[str]:
    """Package-relative files a manifest's entries name: main, module, browser, bin and exports.

    ``base`` is the package-relative directory of the manifest: Node reads a
    subdirectory's own ``package.json`` when code requires that directory, and
    its entries are relative to it. ``pnpm`` reads ``bin`` as pnpm does
    (``_drops_bin``), so the commands are the ones the install derived.
    """
    found: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str):
            if base:
                normal = posixpath.normpath(posixpath.join(base, value.removeprefix("./")))
            else:
                normal = posixpath.normpath(value) if "*" not in value else value.removeprefix("./")
            if not posixpath.isabs(normal) and normal != ".." and not normal.startswith("../"):
                found.append(normal)
        elif isinstance(value, dict):
            for item in value.values():
                add(item)
        elif isinstance(value, list):
            for item in value:
                add(item)

    for field_name in ("main", "module", "browser", "exports", "imports"):
        add(manifest.get(field_name))
    dropped = _drops_bin(manifest.get("bin"), pnpm=pnpm)
    bins = None if dropped else _bins(manifest.get("bin"), str(manifest.get("name") or ""))
    add(list((bins or {}).values()))
    directories = manifest.get("directories")
    if dropped and isinstance(directories, dict) and isinstance(directories.get("bin"), str):
        # Every file of directories.bin is a command: the whole directory is an entry.
        add(posixpath.normpath(directories["bin"]))
    return found


# The directory names a package publishes its tests and fixtures under.
_TEST_DIRECTORIES = frozenset({"test", "tests", "__tests__", "spec", "specs", "fixtures", "__fixtures__"})
# Only the files Node loads as code are scanned. package.json counts through its entry
# fields alone (``_entry_targets``): its scripts, a changelog or other documents name
# test paths for the package's own development, which a consumer's install never runs.
_SOURCE_SUFFIXES = (".js", ".cjs", ".mjs", ".jsx", ".ts", ".cts", ".mts", ".tsx")
_SCAN_FILES = 4000
_SCAN_BYTES = 32 * 1024 * 1024


def _targets_reach(targets: list[str], inner: str, top: str) -> bool:
    """Whether any entry target names the fixture's subtree or the test directory above it."""
    for target in targets:
        if "*" in target:
            # An exports pattern reaches every file below its prefix.
            prefix = target.split("*", 1)[0]
            if not prefix or (inner + "/").startswith(prefix) or prefix.startswith(top + "/") or prefix == top:
                return True
        elif target == inner or target.startswith(inner + "/") or target == top or target.startswith(top + "/"):
            return True
    return False


def _imports_directory(workspace: str, package: str, top: str, inner: str = "", *, pnpm: bool = False) -> bool:
    """Whether any source file or subdirectory manifest of the package outside ``top`` leads into it.

    A relative specifier with a ``top`` component (``./test/use``,
    ``../test``) in any source file the package ships outside that directory
    counts, statically or not. So does a ``package.json`` below the package
    root whose entries name a path into it (``lib/package.json`` with
    ``main: ../test/use.js`` answers ``require('./lib')``). Beyond the scan
    bounds, or with a subdirectory manifest too large to read, the answer is yes.
    """
    pattern = re.compile(r"""['"`](?:\.{1,2}/)+(?:[^'"`\n]*/)?""" + re.escape(top) + r"""(?:/|['"`])""")
    base = os.path.join(workspace, package)
    files = size = 0
    for directory, names, filenames in os.walk(base, followlinks=False):
        relative = os.path.relpath(directory, base)
        if relative == ".":
            names[:] = [name for name in names if name not in ("node_modules", top)]
        for name in filenames:
            if name == "package.json" and relative != ".":
                path = os.path.join(directory, name)
                files += 1
                try:
                    info = os.lstat(path)
                except OSError:
                    return True
                if not stat.S_ISREG(info.st_mode):
                    # Node reads a linked manifest through its link: where its entries lead
                    # is not told by this tree without following it.
                    return True
                if files > _SCAN_FILES or info.st_size > _MANIFEST_BOUND:
                    return True
                data = read_bounded(path, _MANIFEST_BOUND)
                if data is None:
                    return True
                try:
                    manifest = json.loads(data)
                except (ValueError, RecursionError):
                    # Node refuses to load a directory through a malformed manifest.
                    manifest = None
                where = relative.replace(os.sep, "/")
                if isinstance(manifest, dict) and _targets_reach(
                    _entry_targets(manifest, where, pnpm=pnpm), inner or top, top
                ):
                    return True
                continue
            if not name.endswith(_SOURCE_SUFFIXES):
                continue
            path = os.path.join(directory, name)
            files += 1
            try:
                info = os.lstat(path)
            except OSError:
                return True
            if not stat.S_ISREG(info.st_mode):
                continue
            size += info.st_size
            if files > _SCAN_FILES or size > _SCAN_BYTES:
                return True
            data = read_bounded(path, _SCAN_BYTES)
            if data is None or pattern.search(data.decode("utf-8", "replace")):
                return True
    return False


# A bare ``require(X)`` loads ``node_modules/X`` as a file too: X, X.js, X.json, X.node.
_FILE_FORMS = (".js", ".json", ".node")


def _bare_names(name: str) -> list[str]:
    """The bare specifiers one ``node_modules`` entry answers (``runner.js`` answers ``runner``)."""
    return [name, *(name[: -len(suffix)] for suffix in _FILE_FORMS if name.endswith(suffix) and len(name) > len(suffix))]


def _roots_below(workspace: str, directory: str) -> list[str]:
    """Every ``node_modules`` below ``directory`` (its own included), links and dangling links too.

    The walk follows no link and does not enter a ``node_modules`` it reports.
    """
    found: list[str] = []
    for walked, names, files in os.walk(os.path.join(workspace, directory), followlinks=False):
        relative = os.path.relpath(walked, workspace).replace(os.sep, "/")
        for name in list(names):
            if name == "node_modules":
                found.append(f"{relative}/{name}")
                names.remove(name)
        if "node_modules" in files:
            found.append(f"{relative}/node_modules")
    return found


def _fixture_children(workspace: str, nested: str) -> list[str] | None:
    """The bare names a fixture ``node_modules`` answers, at every depth (``name`` or ``@scope/name``).

    File forms count (``runner.js`` answers ``runner``), and so does every
    deeper ``node_modules`` inside the fixture (a fixture package's own
    dependencies answer from there). ``None`` when what it answers cannot be
    told from its own entries: the fixture directory, a deeper one or a scope
    in either is not a real directory below real directories (a link there
    answers with whatever it leads to).
    """
    if not _real_chain(workspace, nested):
        return None
    found: list[str] = []
    pending = [nested]
    while pending:
        current = pending.pop()
        for name in _listing(workspace, current):
            if name.startswith("."):
                continue
            if name.startswith("@"):
                kind = _kind(workspace, f"{current}/{name}")
                if kind == "dir":
                    for member in _listing(workspace, f"{current}/{name}"):
                        found.extend(f"{name}/{form}" for form in _bare_names(member))
                    continue
                if kind == "link":
                    return None
            found.extend(_bare_names(name))
        for deeper in _roots_below(workspace, current):
            if deeper == current:
                continue
            if _kind(workspace, deeper) != "dir":
                return None
            pending.append(deeper)
    return found


def _reaches_into(workspace: str, package: str, top: str) -> bool:
    """Whether any link of the package outside ``top`` really resolves into it (an entry included)."""
    base = os.path.join(workspace, package)
    inside = _strict(os.path.join(base, top))
    if inside is None:
        return True
    for directory, names, filenames in os.walk(base, followlinks=False):
        if os.path.relpath(directory, base) == ".":
            names[:] = [name for name in names if name not in ("node_modules", top)]
        for name in (*names, *filenames):
            path = os.path.join(directory, name)
            if os.path.islink(path):
                resolved = _strict(path)
                if resolved is None or _within(resolved, inside):
                    return True
    return False


def _fixture_root(
    workspace: str,
    package: str,
    nested: str,
    locations: list[str] | tuple[str, ...],
    names: set[str] | frozenset[str] = frozenset(),
    *,
    pnpm: bool = False,
) -> bool:
    """Whether a ``node_modules`` inside a package below one of its subdirectories is only a fixture.

    Node searches from a file's own directory upwards, so ``D/node_modules``
    (``D`` a subdirectory of the package, not the package itself) answers only
    lookups from files in ``D``'s subtree. It is a fixture when that subtree
    holds no lock install location and no file the package's own entries name
    (main, module, browser, exports targets, bin targets -- every ``.bin`` entry
    starts one of the latter). An unreadable manifest is never a fixture.
    """
    subtree = nested[: -len("/node_modules")]
    if any(location == subtree or location.startswith(subtree + "/") for location in locations):
        return False
    children = _fixture_children(workspace, nested)
    if children is None or any(name in names for name in children):
        # A locked package name inside a fixture would displace the locked version for
        # whatever reaches the fixture's directory, however that code was reached. A
        # built-in name is no exception: ``require('buffer/')`` skips the built-in module.
        return False
    path = os.path.join(workspace, package, "package.json")
    data = read_bounded(path, _MANIFEST_BOUND)
    try:
        manifest = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        manifest = None
    if not isinstance(manifest, dict):
        return False
    inner = subtree[len(package) + 1 :]
    top = inner.split("/", 1)[0]
    if top not in _TEST_DIRECTORIES:
        # Only a published test directory can be told apart from code the package runs.
        return False
    if _targets_reach(_entry_targets(manifest, pnpm=pnpm), inner, top):
        return False
    if _reaches_into(workspace, package, top):
        return False
    return not _imports_directory(workspace, package, top, inner, pnpm=pnpm)


def _ancestor_commands(workspace: str, holder: str, command: str) -> bool:
    """Whether a ``.bin`` above ``holder`` on npm's script PATH offers ``command``."""
    directory = holder[: -len("/node_modules")] if holder.endswith("/node_modules") else ""
    while directory:
        directory = posixpath.dirname(directory)
        if posixpath.basename(directory) == "node_modules":
            continue
        candidate = f"{directory}/node_modules/.bin/{command}" if directory else f"node_modules/.bin/{command}"
        if os.path.lexists(os.path.join(workspace, candidate)):
            return True
    return False


@dataclass
class Plan:
    """The expected entries, edges and bundled packages of one layout, and what differs.

    ``problems`` are enforced in every layout (the contract of the links the
    lock declares); ``resolution`` holds the P1/P3 findings, enforced only in
    a strict layout and otherwise recorded as warnings.
    """

    expected: list[dict] = field(default_factory=list)
    edges: list[dict] = field(default_factory=list)
    bundled: list[dict] = field(default_factory=list)
    problems: list[LayoutProblem] = field(default_factory=list)
    resolution: list[LayoutProblem] = field(default_factory=list)
    # Recorded in every layout, never enforced: what npm itself tolerates (peers).
    warnings: list[LayoutProblem] = field(default_factory=list)

    def fail(self, code: str, message: str) -> None:
        self.problems.append(LayoutProblem(message, code=code))

    def drift(self, code: str, message: str) -> None:
        self.resolution.append(LayoutProblem(message, code=code))

    def warn(self, code: str, message: str) -> None:
        self.warnings.append(LayoutProblem(message, code=code))


# -- npm: the lock's packages map is the expected table ------------------------------------


def npm_workspace_locations(locked: dict[str, dict]) -> bool:
    """Whether the lock installs anything below a workspace package (``<P>/node_modules/...``)."""
    sources = {key for key in locked if key and "node_modules" not in key.split("/")}
    for key in locked:
        head, separator, _rest = key.partition("/node_modules/")
        if separator and head in sources and "node_modules" not in head.split("/"):
            return True
    return False


def _dependency_map(owner: dict, name: str, plan: Plan, where: str) -> dict[str, str]:
    value = owner.get(name) or {}
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not isinstance(spec, str) for key, spec in value.items()
    ):
        plan.drift("lock_invalid", f"malformed {name} of {where or '.'}")
        return {}
    return dict(value)


def _declarations(owner: dict, plan: Plan, where: str) -> dict[str, dict]:
    """The four dependency fields as npm normalises them, plus each peer's optional flag."""
    fields = {name: _dependency_map(owner, name, plan, where) for name in _DEPENDENCY_FIELDS}
    for name in fields["optionalDependencies"]:
        # An optional dependency also named in dependencies is the optional one.
        fields["dependencies"].pop(name, None)
    meta = owner.get("peerDependenciesMeta") or {}
    if not isinstance(meta, dict):
        plan.drift("lock_invalid", f"malformed peerDependenciesMeta of {where or '.'}")
        meta = {}
    fields["peerOptional"] = {
        name: bool(isinstance(meta.get(name), dict) and meta[name].get("optional") is True)
        for name in fields["peerDependencies"]
    }
    return fields


def _edge_specs(declared: dict[str, dict], *, development: bool) -> list[tuple[str, str, str, bool]]:
    """``(name, spec, kind, peer)`` of every dependency edge one source declares.

    Each declaration is its own edge with its own range: a development range
    never stands in for a different range the same source declares as a
    dependency (both must hold). An optional dependency replaces the same name
    in ``dependencies`` (npm's own normalisation, applied in ``_declarations``).
    """
    found: list[tuple[str, str, str, bool]] = []
    for name, spec in declared["dependencies"].items():
        found.append((name, spec, "required", False))
    for name, spec in declared["optionalDependencies"].items():
        found.append((name, spec, "optional", False))
    if development:
        for name, spec in declared["devDependencies"].items():
            found.append((name, spec, "required", False))
    for name, spec in declared["peerDependencies"].items():
        found.append((name, spec, "optional" if declared["peerOptional"].get(name) else "required", True))
    return sorted(found)


def _alias_range(spec: str, real: str) -> str | None:
    """The range of an ``npm:<real>@<range>`` specifier naming ``real``; ``None`` for another name."""
    body = spec[len("npm:") :]
    at = body.rfind("@")
    if at <= 0:
        return None if body != real else ""
    return body[at + 1 :] if body[:at] == real else None


def _walk_npm_root(
    workspace: str,
    root: str,
    plan: Plan,
    is_private: Callable[[str], bool],
    locations: dict[str, str],
    bin_directories: list[str],
    locked: tuple[str, ...] = (),
) -> None:
    """P3, disk to table: every entry below one npm root, by its install location."""
    names = {package_name_of(location) for location in locked if "node_modules" in location.split("/")}

    def modules(directory: str) -> None:
        for name in _listing(workspace, directory):
            if is_private(name):
                continue
            path = f"{directory}/{name}"
            kind = _kind(workspace, path)
            if name == ".bin":
                if kind != "dir":
                    plan.drift("shadow_entry", f"a .bin entry is not a real directory: {path}")
                else:
                    bin_directories.append(path)
            elif name == ".package-lock.json" and directory.rsplit("/", 1)[-1] == "node_modules":
                # The root record is compared below; one below a workspace package is a
                # nested install record, which the root qualification reports.
                continue
            elif name.startswith(".") and kind == "dir":
                # No npm package name starts with a dot, so no dependency resolves to it:
                # a runner's cache. It is copied and guarded like everything else.
                continue
            elif name.startswith("@"):
                if kind != "dir":
                    plan.drift("shadow_entry", f"a scope entry is not a real directory: {path}")
                    continue
                for member in _listing(workspace, path):
                    if not is_private(member):
                        package(f"{path}/{member}")
            elif name.startswith(".") or kind not in ("dir", "link"):
                # x.js or x.json next to x/ would be found first by a CommonJS lookup.
                plan.drift("shadow_entry", f"unexpected entry in a node_modules directory: {path}")
            else:
                package(path)

    def package(location: str) -> None:
        kind = _kind(workspace, location)
        if kind not in ("dir", "link"):
            plan.drift("shadow_entry", f"unexpected entry in a node_modules directory: {location}")
            return
        locations[location] = kind
        if kind != "dir":
            return
        for nested in _nested_roots(workspace, location):
            if _fixture_root(workspace, location, nested, locked, names):
                # A published test fixture: nothing the package or the lock runs is below it.
                plan.warn("nested_fixture_node_modules", f"a fixture node_modules inside a package: {nested}")
                continue
            # Any other node_modules in the package answers a lookup from the files beside it.
            plan.drift("shadow_entry", f"a node_modules no lock location names: {nested}")
        own = location + "/node_modules"
        if _kind(workspace, own) is not None:
            if _kind(workspace, own) != "dir":
                plan.drift("shadow_entry", f"nested node_modules is not a real directory: {own}")
            else:
                modules(own)

    modules(root)


def npm_plan(
    workspace: Path,
    locked: dict[str, dict],
    record: dict[str, dict] | None,
    manifests: dict[str, dict],
    blobs: dict[str, str],
    roots: list[str],
    *,
    strict: bool,
    is_private: Callable[[str], bool],
) -> Plan:
    """The expected tree of an npm project from its tracked lock, compared with the disk.

    ``locked`` is the lock's ``packages`` map, ``record`` npm's own install
    record (``node_modules/.package-lock.json``), ``manifests`` the tracked
    ``package.json`` of the root (``""``) and of every workspace, ``blobs``
    their Git blob ids, and ``roots`` the outer ``node_modules`` found on disk.
    ``strict`` is rule B: every finding then rejects. Otherwise (one root
    ``node_modules``, the layout supported before) the findings are only
    recorded, and only the workspace links the lock declares are enforced.
    """
    base = str(workspace)
    plan = Plan()
    sources = sorted(key for key in locked if key and "node_modules" not in key.split("/"))
    present: dict[str, str] = {}
    bin_directories: list[str] = []
    for root in roots:
        if strict and root != "node_modules":
            parent = root[: -len("/node_modules")] if root.endswith("/node_modules") else ""
            if parent not in sources:
                plan.drift("npm_unrecognised_roots", f"dependency root is not below a workspace package: {root}")
                continue
        if _kind(base, root) == "dir":
            _walk_npm_root(base, root, plan, is_private, present, bin_directories, tuple(locked))

    def real_name(location: str) -> str:
        """The package a location holds: a link's target manifest, an alias entry's ``name``, or the location's."""
        entry = locked.get(location) or {}
        if entry.get("link") is True:
            return str((manifests.get(str(entry.get("resolved"))) or {}).get("name") or "")
        return str(entry.get("name") or package_name_of(location))

    # Fields every entry needs.
    for key, entry in locked.items():
        if not key:
            continue
        if key in sources:
            declared = manifests.get(key)
            if declared is None:
                plan.drift("lock_invalid", f"workspace package has no tracked package.json: {key}")
                continue
            if "name" in entry and entry["name"] != declared.get("name"):
                plan.drift("lock_invalid", f"workspace name differs between the lock and package.json: {key}")
            # The source version is checked on its own, whatever edge reaches the package.
            if "version" in entry and entry["version"] != declared.get("version"):
                plan.drift("lock_declaration_mismatch", f"workspace version differs between the lock and package.json: {key}")
            name = str(declared.get("name") or "")
            locked_bins = _bins(entry.get("bin"), name)
            declared_bins = _declared_bins(base, key, declared, name)
            if locked_bins is None or declared_bins is None or locked_bins != declared_bins:
                # Both are tracked: a declaration error, never one that follows from the install.
                # A map this check cannot normalise proves nothing, two of them included.
                plan.drift("bin_declaration_mismatch", f"the lock and the tracked package.json declare different bins: {key}")
            if strict:
                member = f"node_modules/{declared.get('name')}"
                if (locked.get(member) or {}).get("resolved") != key or (locked.get(member) or {}).get("link") is not True:
                    plan.drift("lock_incomplete", f"workspace package has no root workspace link in the lock: {key}")
            continue
        if not _PACKAGE_NAME.fullmatch(package_name_of(key)):
            plan.drift("lock_invalid", f"lock location does not name a package: {key}")
        elif entry.get("link") is True:
            continue
        elif parse_version(entry.get("version")) is None:
            plan.drift("lock_invalid", f"lock entry has no usable version: {key}")
        elif "name" in entry and not (isinstance(entry["name"], str) and _PACKAGE_NAME.fullmatch(entry["name"])):
            # An npm alias installs ``name`` under another location name; any other value is invalid.
            plan.drift("lock_invalid", f"lock entry names no package: {key}")

    # Declarations of the root and every workspace equal their lock source entries.
    for source in ["", *sources]:
        manifest = manifests.get(source) or {}
        if _declarations(manifest, plan, source) != _declarations(locked.get(source) or {}, plan, source):
            plan.drift("lock_declaration_mismatch", f"package.json declarations differ from the lock: {source or '.'}")

    # Workspace links: the contract every layout enforces for the links the lock declares.
    for key, entry in sorted(locked.items()):
        if not key or entry.get("link") is not True:
            continue
        resolved = entry.get("resolved")
        kind = _kind(base, key)
        if not isinstance(resolved, str) or resolved not in sources:
            plan.fail("workspace_declaration_mismatch", f"workspace link names no workspace package: {key}")
            continue
        manifest = manifests.get(resolved)
        if manifest is None or resolved not in blobs or manifest.get("name") != package_name_of(key):
            # Decided by the lock and the tracked manifests alone, whatever the disk holds.
            plan.fail("workspace_declaration_mismatch", f"workspace link target is not the named tracked package: {key}")
            continue
        if kind is None:
            plan.drift("install_drift", f"workspace link the lock declares is not installed: {key}")
            continue
        literal = _readlink(base, key)
        if (
            kind != "link"
            or literal is None
            or lexical_target(posixpath.dirname(key), literal) != resolved
            or not _really_at(base, key, resolved)
        ):
            plan.fail("workspace_link_mismatch", f"workspace link does not resolve where the lock says: {key}")
            continue
        plan.expected.append(
            {"path": key, "link": "workspace", "readlink": literal, "target": resolved, "manifest_blob": blobs[resolved]}
        )

    def version_of(location: str) -> str | None:
        entry = locked.get(location) or {}
        if entry.get("link") is True:
            version = (manifests.get(str(entry.get("resolved"))) or {}).get("version")
            return version if isinstance(version, str) else None
        return entry.get("version") if isinstance(entry.get("version"), str) else None

    # P1: every edge of every source that is there, resolved inside the expected table.
    edge_sources = ["", *sources, *sorted(location for location, kind in present.items() if kind == "dir")]
    for source in edge_sources:
        owner = locked.get(source) or {}
        declared = _declarations(owner, plan, source)
        where = source or "."
        for name, spec, kind, peer in _edge_specs(declared, development=source == "" or source in sources):
            searched = [f"{directory}/{name}" for directory in lookup_directories(source)]
            target = next((candidate for candidate in searched if candidate in locked), None)
            installed = target is not None and target in present
            edge = {"from": source, "name": name, "to": target, "kind": kind, "present": installed}
            if peer:
                edge["peer"] = True
            plan.edges.append(edge)
            substituted = any(candidate in present for candidate in searched if candidate != target)
            if target is None:
                # Nothing in the lock answers: a peer npm left unresolved is recorded;
                # any copy on the disk is not in the lock and P3 refuses it.
                if peer:
                    plan.warn("lock_incomplete", f"no lock location resolves the peer {name} from {where}")
                elif kind == "required":
                    plan.drift("lock_incomplete", f"no lock location resolves {name} from {where}")
                continue
            if not installed:
                # The locked location is missing. A required edge, peer or not, is refused:
                # Node would go on to an ancestor's other version. An optional one may be
                # absent only when nothing else answers in its place.
                if kind == "required" or substituted:
                    plan.drift("install_drift", f"locked dependency location is not installed: {target} ({name} from {where})")
                elif peer:
                    plan.warn("install_drift", f"optional peer is not installed: {target} ({name} from {where})")
                continue
            real = real_name(target)
            if spec.startswith("npm:"):
                # An explicit alias: the range after the real name, judged on that package.
                aliased = _alias_range(spec, real)
                if aliased is None:
                    plan.drift("lock_declaration_mismatch", f"{target} is not the package {name}@{spec} names")
                    continue
                spec = aliased
            elif real != name:
                # Only an explicit alias may bind a name to another real package.
                plan.drift("lock_declaration_mismatch", f"{target} holds {real}, not {name} ({name} from {where})")
                continue
            version = version_of(target)
            try:
                fits = version is not None and satisfies(version, spec)
            except LayoutProblem as exc:
                plan.drift(exc.code, f"{exc} ({name} from {where})")
                continue
            if not fits:
                # npm installs and locks a tree whose peer ranges it could not meet: recorded.
                (plan.warn if peer else plan.drift)(
                    "lock_declaration_mismatch", f"{target} ({version}) does not satisfy {name}@{spec} from {where}"
                )

    # Three ways by location: disk, install record and lock.
    record = record or {}
    installed_manifests: dict[str, dict] = {}
    for location, kind in sorted(present.items()):
        entry = locked.get(location)
        if entry is None:
            plan.drift("install_drift", f"installed package is not in the tracked lock: {location}")
            continue
        if (kind == "link") != (entry.get("link") is True):
            plan.drift("install_drift", f"installed package and lock disagree about a link: {location}")
            continue
        bundled = entry.get("inBundle") is True
        if kind == "dir":
            findings = len(plan.resolution)
            package = _installed_manifest(base, location, plan, enforce=plan.drift)
            if package is None:
                if len(plan.resolution) == findings:
                    plan.drift("install_drift", f"installed package has no package.json: {location}")
                continue
            if package.get("name") != real_name(location) or package.get("version") != entry.get("version"):
                plan.drift("install_drift", f"installed package differs from the tracked lock: {location}")
                continue
            installed_manifests[location] = package
            plan.expected.append({"path": location, "package": real_name(location), "version": entry["version"]})
            if bundled:
                parent = location.rsplit("/node_modules/", 1)[0]
                plan.bundled.append({"parent": parent, "path": location})
        recorded = record.get(location)
        if recorded is None:
            if not bundled:
                plan.drift("install_drift", f"installed package is not in npm's install record: {location}")
            continue
        # The record's version and type are required, not compared only when present.
        if kind == "link":
            if recorded.get("link") is not True or recorded.get("resolved") != entry.get("resolved"):
                plan.drift("install_drift", f"install record differs from the tracked lock: {location} (link)")
                continue
        elif recorded.get("link") is True or recorded.get("version") != entry.get("version"):
            plan.drift("install_drift", f"install record differs from the tracked lock: {location} (version)")
            continue
        for name in ("resolved", "integrity"):
            if name in recorded and name in entry and recorded[name] != entry[name]:
                plan.drift("install_drift", f"install record differs from the tracked lock: {location} ({name})")
    for location, recorded in sorted(record.items()):
        if location not in locked:
            plan.drift("install_drift", f"install record names a package the lock does not: {location}")
        elif "node_modules" in location.split("/") and location not in present:
            plan.drift("install_drift", f"install record names a package that is not installed: {location}")

    # .bin: the commands every node_modules level's direct children offer, whether or not
    # its .bin directory is there at all.
    holders = {directory[: -len("/.bin")] for directory in bin_directories}
    for location in present:
        holder = location.rsplit("/node_modules/", 1)[0] + "/node_modules" if "/node_modules/" in location else "node_modules"
        holders.add(holder)
    for holder in sorted(holders):
        directory = f"{holder}/.bin"
        providers: dict[str, list[tuple[str, str, bool]]] = {}
        for location in present:
            if not location.startswith(holder + "/") or "/node_modules/" in location[len(holder) :]:
                continue
            entry = locked.get(location) or {}
            linked = entry.get("link") is True and isinstance(entry.get("resolved"), str)
            owner = locked.get(entry["resolved"], {}) if linked else entry
            bins = _bins(owner.get("bin"), real_name(location))
            # The bin map the package itself declares (its installed or tracked package.json)
            # must be the one the lock records: either alone could hide a command.
            declared = manifests.get(str(entry.get("resolved"))) if linked else installed_manifests.get(location)
            own = (
                _declared_bins(base, str(entry.get("resolved")) if linked else location, declared, real_name(location))
                if declared is not None
                else bins
            )
            if bins is None or own is None:
                plan.drift("bin_link_mismatch", f"malformed bin map: {location}")
                continue
            if own != bins:
                if not linked:
                    # The installed package.json against the lock: a difference of the install.
                    plan.drift("bin_link_mismatch", f"the lock and the package declare different bins: {location}")
                bins = {**bins, **own}
            for command, path in bins.items():
                providers.setdefault(command, []).append((location, path, linked))
        names = [name for name in _listing(base, directory) if not is_private(name)] if _kind(
            base, directory
        ) == "dir" else []
        for command, offered in sorted(providers.items()):
            if command in names:
                continue
            # npm makes no entry only for a workspace package whose build has not produced
            # the file; and then nothing of the same name may answer from an ancestor.
            unbuilt = all(
                linked and not os.path.exists(os.path.join(base, location, path))
                for location, path, linked in offered
            )
            if not unbuilt or _ancestor_commands(base, holder, command):
                plan.drift("bin_missing", f"a provider's command has no .bin entry: {directory}/{command}")
        for name in names:
            path = f"{directory}/{name}"
            literal = _readlink(base, path)
            # Several direct children may offer one command (npm links one of them): the
            # link must name exactly one of their files, never a deeper package's.
            chosen = [
                (location, bin_path)
                for location, bin_path, _linked in providers.get(name, [])
                if literal == posixpath.normpath(f"../{location[len(holder) + 1 :]}/{bin_path}")
            ]
            if _kind(base, path) != "link" or not chosen:
                plan.drift("bin_link_mismatch", f".bin entry does not link to a provider's file: {path}")
                continue
            location, bin_path = chosen[0]
            file = f"{location}/{bin_path}"
            if not _provider_file(base, path, location, file):
                plan.drift("bin_link_mismatch", f".bin entry does not end at its provider's own file: {path}")
            elif not _executable(base, path):
                plan.drift("bin_not_executable", f".bin entry is not an executable file: {path}")
            else:
                plan.expected.append(
                    {"path": path, "bin": "link", "target": literal, "file": file, "package": location, "bin_key": name}
                )
    if not strict:
        # The layout supported before: only the links the lock declares carry the new contract.
        plan.expected = [item for item in plan.expected if item.get("link") == "workspace"]
        plan.bundled = []
    return plan


# -- pnpm without a root package.json (rule D) -----------------------------------------------

_PNPM_MANAGER = re.compile(r"pnpm@10\.\d+\.\d+")
_PNPM_STORE_METADATA = frozenset({".modules.yaml", ".pnpm", ".pnpm-workspace-state-v1.json"})
_DEP_PATH = re.compile(r"(?P<name>@?[^@()/]+(?:/[^@()/]+)?)@(?P<version>[^()]+)(?P<peers>(?:\(.+\))?)")
_WORKSPACE_ANY = frozenset({"workspace:", "workspace:*", "workspace:^", "workspace:~"})
_PNPM_FIELDS = ("dependencies", "devDependencies", "optionalDependencies")


def dep_path_to_filename(dep_path: str, max_length: int) -> str | None:
    """pnpm 10's virtual-store directory name of a dependency path, or ``None``.

    The readable form only: a name pnpm shortens with a hash (longer than
    ``max_length``, or not lower case) is not derived here, so it is refused.
    """
    if dep_path.startswith("file:"):
        return None
    path = dep_path[1:] if dep_path.startswith("/") else dep_path
    filename = re.sub(r'[\\/:*?"<>|#]', "+", path)
    if "(" in filename:
        filename = re.sub(r"\)$", "", filename)
        filename = re.sub(r"\)\(|\(|\)", "_", filename)
    if len(filename) > max_length or filename != filename.lower():
        return None
    return filename


def _pnpm_reference(name: str, reference: object) -> tuple[str, str] | None:
    """``(dependency path, real package name)`` of one lock reference, or ``None`` when underivable."""
    if not isinstance(reference, str) or reference.startswith("link:"):
        return None
    if reference[:1].isdigit():
        dep_path, real = f"{name}@{reference}", name
    else:
        found = _DEP_PATH.fullmatch(reference)
        if found is None:
            return None
        dep_path, real = reference, found["name"]
    found = _DEP_PATH.fullmatch(dep_path)
    if found is None or found["name"] != real or parse_version(found["version"]) is None:
        return None
    return dep_path, real


def _normal_importer(key: object) -> str | None:
    if not isinstance(key, str):
        return None
    value = key.strip()
    while value.startswith("./"):
        value = value[2:]
    value = value.rstrip("/")
    return "" if value in ("", ".") else value


def pnpm_no_root_plan(
    workspace: Path,
    lock: dict,
    modules: dict,
    manifests: dict[str, dict],
    blobs: dict[str, str],
    roots: list[str],
    *,
    is_private: Callable[[str], bool],
) -> Plan:
    """Rule D: a pnpm 10 isolated install whose root ``node_modules`` is a pure virtual store.

    Every importer's links, every store package and its dependency links, the
    hoisted links ``.modules.yaml`` records and every ``.bin`` shim are derived
    from the tracked lock (lockfile v9) and compared with the disk. What this
    version's naming cannot derive is refused, never guessed: those findings
    carry ``pnpm_no_root_manifest`` (a layout outside the supported range);
    every disagreement between disk and lock carries its own code.
    """
    base = str(workspace)
    plan = Plan()
    unsupported = "pnpm_no_root_manifest"
    if str(lock.get("lockfileVersion")) not in ("9.0", "9"):
        plan.fail(unsupported, "only pnpm lockfile version 9 is supported")
        return plan
    manager = modules.get("packageManager")
    if not isinstance(manager, str) or not _PNPM_MANAGER.fullmatch(manager):
        plan.fail(unsupported, "only installs made by pnpm 10 are supported")
    if modules.get("nodeLinker") != "isolated":
        plan.fail(unsupported, "only the isolated node linker is supported")
    if modules.get("virtualStoreDir", ".pnpm") not in (".pnpm", os.path.join(base, "node_modules/.pnpm")):
        plan.fail(unsupported, "only the default virtual store directory is supported")
    max_length = modules.get("virtualStoreDirMaxLength", 120)
    if isinstance(max_length, bool) or not isinstance(max_length, int) or max_length < 32:
        plan.fail(unsupported, "the virtual store name length is not usable")
    raw_importers = lock.get("importers")
    snapshots = lock.get("snapshots") or {}
    if not isinstance(raw_importers, dict) or not isinstance(snapshots, dict) or plan.problems:
        if not plan.problems:
            plan.fail("lock_invalid", "pnpm lock has no importers or snapshots map")
        return plan
    importers: dict[str, dict] = {}
    for key, value in raw_importers.items():
        name = _normal_importer(key)
        if name is None or not isinstance(value, dict):
            plan.fail("lock_invalid", f"malformed pnpm importer: {key!r}")
            return plan
        if any(not isinstance(value.get(field_name), (dict, type(None))) for field_name in _PNPM_FIELDS):
            plan.fail("lock_invalid", f"malformed pnpm importer dependencies: {key!r}")
            return plan
        importers[name] = value
    for dep_path, snapshot in snapshots.items():
        if snapshot is not None and (
            not isinstance(snapshot, dict)
            or any(
                not isinstance(snapshot.get(field_name), (dict, type(None)))
                for field_name in ("dependencies", "optionalDependencies")
            )
        ):
            plan.fail("lock_invalid", f"malformed pnpm snapshot: {str(dep_path)[:120]}")
            return plan
    if "" in importers:
        plan.fail("pnpm_root_importer", "the pnpm lock has a root importer but no tracked root package.json")

    store = "node_modules/.pnpm"
    directories: dict[str, str] = {}
    for dep_path in snapshots:
        found = _DEP_PATH.fullmatch(str(dep_path))
        directory = dep_path_to_filename(str(dep_path), max_length)
        if found is None or parse_version(found["version"]) is None or directory is None:
            plan.fail(unsupported, f"virtual store name cannot be derived: {str(dep_path)[:120]}")
            continue
        if directory in directories.values():
            plan.fail(unsupported, f"two dependency paths share a store name: {directory}")
            continue
        directories[str(dep_path)] = directory
    if plan.problems:
        return plan

    # The root node_modules is the virtual store and nothing else.
    if _kind(base, "node_modules") != "dir" or _kind(base, store) != "dir":
        plan.fail("store_not_pure", "the root node_modules is not a pnpm virtual store")
        return plan
    for name in _listing(base, "node_modules"):
        if name not in _PNPM_STORE_METADATA and not is_private(name):
            plan.fail("store_not_pure", f"the root virtual store holds more than its metadata: node_modules/{name}")
    hoisted = modules.get("hoistedDependencies") or {}
    if not isinstance(hoisted, dict):
        plan.fail(unsupported, "malformed hoistedDependencies")
        hoisted = {}
    on_disk = {name for name in _listing(base, store) if not is_private(name)}
    for name in sorted(on_disk - set(directories.values()) - {"lock.yaml", "node_modules"}):
        plan.fail("pnpm_store_mismatch", f"store directory is not in the lock: {store}/{name}")
    locked_names = {str(_DEP_PATH.fullmatch(dep_path)["name"]) for dep_path in directories} | {
        str(name)
        for entry in importers.values()
        for field_name in _PNPM_FIELDS
        for name in (entry.get(field_name) or {})
    } | {
        # An alias only a snapshot spells is a name its package resolves too.
        str(name)
        for snapshot in snapshots.values()
        if isinstance(snapshot, dict)
        for field_name in ("dependencies", "optionalDependencies")
        for name in (snapshot.get(field_name) or {})
    }
    installed = set()
    for dep_path, directory in directories.items():
        if directory not in on_disk:
            continue
        if _kind(base, f"{store}/{directory}") != "dir":
            # Never read through it: a linked store directory leads anywhere.
            plan.fail("store_not_pure", f"a store directory is not a real directory: {store}/{directory}")
            continue
        installed.add(dep_path)

    def package_location(dep_path: str) -> str:
        found = _DEP_PATH.fullmatch(dep_path)
        return f"{store}/{directories[dep_path]}/node_modules/{found['name']}"

    def expect_link(location: str, target: str, kind: str, *, required: bool, blob: str | None = None) -> bool:
        literal = _readlink(base, location)
        if _kind(base, location) is None:
            if required:
                plan.fail("pnpm_store_mismatch", f"a link the lock requires is missing: {location}")
            return False
        if (
            _kind(base, location) != "link"
            or literal is None
            or lexical_target(posixpath.dirname(location), literal) != target
            or not _really_at(base, location, target)
        ):
            plan.fail("pnpm_store_mismatch", f"a link does not resolve where the lock says: {location}")
            return False
        item = {"path": location, "link": kind, "readlink": literal, "target": target}
        if blob is not None:
            item["manifest_blob"] = blob
        plan.expected.append(item)
        return True

    def bin_map(directory: str) -> dict[str, str]:
        package = _installed_manifest(base, directory, plan, enforce=plan.fail) or {}
        bins = _declared_bins(base, directory, package, str(package.get("name") or ""), pnpm=True)
        if bins is None:
            plan.fail("bin_link_mismatch", f"malformed bin map: {directory}")
            return {}
        return bins

    def shims(
        bin_directory: str,
        providers: dict[str, tuple[str, str, bool]],
        owner: tuple[str, str] | None = None,
    ) -> None:
        """Check one ``.bin`` against what ``providers`` offer, whether or not the directory is there.

        ``providers``: dependency name -> (its link location, its real
        directory, whether it is a workspace package). ``owner`` is the package
        that owns this ``node_modules`` (location, real directory): pnpm links
        its own bins here too (esbuild's ``bin/esbuild``), so its commands are
        accepted when present and never required.
        """
        offered: dict[str, list[tuple[str, str, str, bool, bool]]] = {}
        for name, (location, real, workspace) in sorted(providers.items()):
            for command, path in bin_map(real).items():
                offered.setdefault(command, []).append((location, real, path, workspace, True))
        if owner is not None:
            for command, path in bin_map(owner[1]).items():
                offered.setdefault(command, []).append((owner[0], owner[1], path, False, False))
        if _kind(base, bin_directory) not in (None, "dir"):
            # A linked .bin would hand commands no provider was checked for.
            plan.fail("shadow_entry", f"a .bin entry is not a real directory: {bin_directory}")
            return
        names = [name for name in _listing(base, bin_directory) if not is_private(name)] if _kind(
            base, bin_directory
        ) == "dir" else []
        holder = posixpath.dirname(bin_directory)
        for command, candidates in sorted(offered.items()):
            if command in names or not any(required for *_rest, required in candidates):
                continue
            unbuilt = all(
                workspace and not os.path.exists(os.path.join(base, real, path))
                for _location, real, path, workspace, required in candidates
                if required
            )
            if not unbuilt or _ancestor_commands(base, holder, command):
                plan.fail("bin_missing", f"a provider's command has no .bin entry: {bin_directory}/{command}")
        for name in names:
            path = f"{bin_directory}/{name}"
            candidates = offered.get(name, [])
            if not candidates:
                plan.fail("bin_link_mismatch", f".bin entry has no provider: {path}")
                continue
            data = None
            if _kind(base, path) == "file":
                try:
                    oversized = os.lstat(os.path.join(base, path)).st_size > _MANIFEST_BOUND
                except OSError:
                    plan.fail("read_failed", f"cannot inspect a .bin shim: {path}")
                    continue
                if oversized:
                    plan.fail("read_bound", f".bin shim exceeds its read bound: {path}")
                    continue
                data = read_bounded(os.path.join(base, path), _MANIFEST_BOUND)
                if data is None:
                    plan.fail("read_failed", f"cannot read a .bin shim: {path}")
                    continue
            shim = parse_pnpm_shim(data.decode("utf-8", "replace")) if data is not None else None
            if shim is None:
                plan.fail("bin_link_mismatch", f".bin entry is not a pnpm 10 shim: {path}")
                continue
            # Every problem of one shim is recorded, so a safety finding is never hidden
            # behind the layout limit an absolute NODE_PATH is.
            file = lexical_target(bin_directory, shim["exec"])
            # Several direct dependencies may offer one command (pnpm links one of them):
            # the shim must run exactly one of their files.
            chosen = [
                candidate
                for candidate in candidates
                if file in (f"{candidate[0]}/{candidate[2]}", f"{candidate[1]}/{candidate[2]}")
            ]
            location, real, bin_path, _workspace, _required = (chosen or candidates)[0]
            usable = True
            if shim["prog"] != "node":
                plan.fail("bin_link_mismatch", f".bin shim runs its file with another interpreter: {path}")
                usable = False
            if file not in (f"{location}/{bin_path}", f"{real}/{bin_path}") or not _provider_file(
                base, str(file), real, f"{real}/{bin_path}"
            ):
                plan.fail("bin_link_mismatch", f".bin shim does not run its provider's own file: {path}")
                usable = False
            elif not os.access(os.path.join(base, path), os.X_OK) or not os.path.isfile(os.path.join(base, file)):
                plan.fail("bin_not_executable", f".bin shim is not executable or runs no file: {path}")
                usable = False
            node_path = shim["node_path"] or []
            if any(not posixpath.isabs(entry) for entry in node_path):
                # A bare relative entry is read against the process's working directory,
                # not the shim's: where it leads cannot be proved.
                plan.fail("bin_link_mismatch", f".bin shim exports a relative NODE_PATH: {path}")
                usable = False
            elif node_path:
                # What pnpm 10 writes: the install's absolute paths, which name the caller's
                # original tree, outside any checkout the copy lands in and unguarded there.
                plan.fail("pnpm_shim_absolute_node_path", f".bin shim's NODE_PATH is absolute: {path}")
                usable = False
            if usable:
                plan.expected.append(
                    {"path": path, "bin": "shim", "exec": shim["exec"], "file": file, "package": location, "bin_key": name}
                )

    def holder_children(holder: str, allowed: set[str], *, bins: bool = True) -> None:
        """P3: a node_modules directory holds only the expected names, scopes and (where shims go) ``.bin``."""
        if _kind(base, holder) != "dir":
            return
        scopes = {name.split("/", 1)[0] for name in allowed if name.startswith("@") and "/" in name}
        for name in _listing(base, holder):
            if is_private(name) or (bins and name == ".bin") or name in allowed:
                continue
            if name in scopes and _kind(base, f"{holder}/{name}") == "dir":
                for member in _listing(base, f"{holder}/{name}"):
                    if f"{name}/{member}" not in allowed and not is_private(member):
                        plan.fail("shadow_entry", f"unexpected entry in a node_modules directory: {holder}/{name}/{member}")
                continue
            plan.fail("shadow_entry", f"unexpected entry in a node_modules directory: {holder}/{name}")

    # Store packages that the importers' required edges reach must be installed.
    required: set[str] = set()
    pending: list[str] = []
    for importer, entry in importers.items():
        for field_name in ("dependencies", "devDependencies"):
            for name, spec in (entry.get(field_name) or {}).items():
                reference = _pnpm_reference(name, (spec or {}).get("version") if isinstance(spec, dict) else None)
                if reference is not None:
                    pending.append(reference[0])
    while pending:
        dep_path = pending.pop()
        if dep_path in required:
            continue
        required.add(dep_path)
        for name, reference in ((snapshots.get(dep_path) or {}).get("dependencies") or {}).items():
            resolved = _pnpm_reference(name, reference)
            if resolved is not None:
                pending.append(resolved[0])
    for dep_path in sorted(required - installed):
        if dep_path in directories:
            plan.fail("pnpm_store_mismatch", f"a required store package is not installed: {dep_path}")
        else:
            plan.fail("lock_incomplete", f"a required dependency path has no snapshot: {dep_path}")

    for dep_path in sorted(installed):
        location = package_location(dep_path)
        found = _DEP_PATH.fullmatch(dep_path)
        findings = len(plan.problems)
        package = _installed_manifest(base, location, plan, enforce=plan.fail)
        if package is None:
            if len(plan.problems) == findings:
                plan.fail("pnpm_store_mismatch", f"store package has no package.json: {location}")
            continue
        if package.get("name") != found["name"] or package.get("version") != found["version"]:
            plan.fail("pnpm_store_mismatch", f"store package differs from the lock: {location}")
            continue
        plan.expected.append({"path": location, "package": found["name"], "version": found["version"]})
        for nested in _nested_roots(base, location):
            if _fixture_root(base, location, nested, (), locked_names, pnpm=True):
                plan.warn("nested_fixture_node_modules", f"a fixture node_modules inside a package: {nested}")
                continue
            plan.fail("shadow_entry", f"a node_modules no lock entry names: {nested}")
        holder = f"{store}/{directories[dep_path]}/node_modules"
        snapshot = snapshots.get(dep_path) or {}
        providers: dict[str, tuple[str, str, bool]] = {}
        allowed = {found["name"]}
        for field_name, kind in (("dependencies", True), ("optionalDependencies", False)):
            for name, reference in (snapshot.get(field_name) or {}).items():
                resolved = _pnpm_reference(name, reference)
                if resolved is None or resolved[0] not in directories:
                    plan.fail(unsupported, f"store dependency cannot be derived: {name} of {dep_path}")
                    continue
                allowed.add(name)
                link_location = f"{holder}/{name}"
                linked = False
                if resolved[0] not in installed:
                    # Whether the parent was reached through an optional edge or not, an
                    # installed package's required dependency is part of the closure.
                    if kind:
                        plan.fail("pnpm_store_mismatch", f"an installed package misses a required dependency: {link_location}")
                    elif _kind(base, link_location) is not None:
                        plan.fail("pnpm_store_mismatch", f"a link names an absent store package: {link_location}")
                else:
                    linked = expect_link(link_location, package_location(resolved[0]), "store", required=kind)
                    if linked:
                        providers[name] = (link_location, package_location(resolved[0]), False)
                if not linked and not kind and _kind(base, link_location) is None and os.path.lexists(
                    os.path.join(base, store, "node_modules", name)
                ):
                    # The missing optional link would be answered by the hoisted layer's copy.
                    plan.fail("pnpm_store_mismatch", f"an absent optional dependency resolves to another copy: {link_location}")
                plan.edges.append(
                    {
                        "from": location,
                        "name": name,
                        "to": link_location,
                        "kind": "required" if kind else "optional",
                        "present": linked,
                    }
                )
        holder_children(holder, allowed, bins=False)
        inner = f"{location}/node_modules"
        if _kind(base, inner) is not None and (
            _kind(base, inner) != "dir" or [name for name in _listing(base, inner) if not is_private(name)] != [".bin"]
        ):
            plan.fail("shadow_entry", f"a store package's node_modules holds more than .bin: {inner}")
        else:
            shims(f"{inner}/.bin", providers, owner=(location, location))

    # The hoisted layer .modules.yaml records, private only: the root stays a pure store.
    hoist_holder = f"{store}/node_modules"
    if _kind(base, hoist_holder) not in (None, "dir"):
        # Nothing below a linked hoisted layer is looked at: that would read outside the tree.
        plan.fail("store_not_pure", f"the hoisted layer is not a real directory: {hoist_holder}")
        hoisted = {}
    hoist_allowed: set[str] = set()
    hoist_providers: dict[str, tuple[str, str, bool]] = {}
    for dep_path, aliases in sorted(hoisted.items()):
        dep_path = str(dep_path).lstrip("/")
        if dep_path not in installed or not isinstance(aliases, dict):
            plan.fail(unsupported, f"hoisted dependency cannot be derived: {dep_path[:120]}")
            continue
        for alias, visibility in aliases.items():
            if visibility != "private" or not _PACKAGE_NAME.fullmatch(str(alias)):
                plan.fail("store_not_pure", f"a dependency is hoisted outside the virtual store: {alias}")
                continue
            hoist_allowed.add(str(alias))
            if expect_link(f"{hoist_holder}/{alias}", package_location(dep_path), "store", required=True):
                hoist_providers[str(alias)] = (f"{hoist_holder}/{alias}", package_location(dep_path), False)
    if _kind(base, hoist_holder) == "dir":
        holder_children(hoist_holder, hoist_allowed)
        if _kind(base, f"{hoist_holder}/.bin") is not None:
            shims(f"{hoist_holder}/.bin", hoist_providers)

    # Every importer: its declarations, its links and its .bin shims.
    for root in roots:
        parent = root[: -len("/node_modules")] if root.endswith("/node_modules") else ""
        if root != "node_modules" and parent not in importers:
            plan.fail("root_not_importer", f"dependency root is not a pnpm lock importer: {root}")
    for importer, entry in sorted(importers.items()):
        if not importer:
            continue
        manifest = manifests.get(importer)
        if manifest is None:
            plan.fail("root_without_manifest", f"importer has no tracked package.json: {importer}")
            continue
        holder = f"{importer}/node_modules"
        allowed: set[str] = set()
        providers = {}
        for field_name in _PNPM_FIELDS:
            dependencies = entry.get(field_name) or {}
            declared = manifest.get(field_name) or {}
            if not isinstance(dependencies, dict) or not isinstance(declared, dict) or {
                name: (spec or {}).get("specifier") if isinstance(spec, dict) else None
                for name, spec in dependencies.items()
            } != declared:
                plan.fail("lock_declaration_mismatch", f"package.json {field_name} differ from the lock: {importer}")
                continue
            required_edge = field_name != "optionalDependencies"
            for name, spec in sorted(dependencies.items()):
                allowed.add(name)
                location = f"{holder}/{name}"
                reference = spec.get("version")
                specifier = spec.get("specifier")
                if isinstance(reference, str) and reference.startswith("link:"):
                    target = lexical_target(importer, reference[len("link:") :])
                    if target is None or target not in manifests or target not in blobs:
                        plan.fail("workspace_declaration_mismatch", f"workspace link names no tracked package: {location}")
                        continue
                    if manifests[target].get("name") != name:
                        plan.fail("workspace_declaration_mismatch", f"workspace link target is another package: {location}")
                        continue
                    version = manifests[target].get("version")
                    if specifier not in _WORKSPACE_ANY:
                        try:
                            text = specifier[len("workspace:") :] if str(specifier).startswith("workspace:") else specifier
                            if not satisfies(version, text):
                                plan.fail("lock_declaration_mismatch", f"{target} does not satisfy {name}@{specifier}")
                        except LayoutProblem as exc:
                            plan.fail(unsupported, f"{exc} ({name} of {importer})")
                    present = expect_link(location, target, "workspace", required=required_edge, blob=blobs[target])
                    if present:
                        providers[name] = (location, target, True)
                else:
                    resolved = _pnpm_reference(name, reference)
                    if resolved is None or resolved[0] not in directories:
                        plan.fail(unsupported, f"importer dependency cannot be derived: {location}")
                        continue
                    text = specifier
                    if isinstance(specifier, str) and specifier.startswith("npm:"):
                        text = _alias_range(specifier, resolved[1])
                    elif resolved[1] != name:
                        # Only an explicit alias binds a name to another real package.
                        text = None
                    try:
                        if text is None:
                            plan.fail("lock_declaration_mismatch", f"{resolved[0]} is not the package {name}@{specifier}")
                        elif not satisfies(_DEP_PATH.fullmatch(resolved[0])["version"], text):
                            plan.fail("lock_declaration_mismatch", f"{resolved[0]} does not satisfy {name}@{specifier}")
                    except LayoutProblem as exc:
                        plan.fail(unsupported, f"{exc} ({name} of {importer})")
                    present = resolved[0] in installed and expect_link(
                        location, package_location(resolved[0]), "store", required=required_edge
                    )
                    if not present and resolved[0] not in installed and _kind(base, location) is not None:
                        plan.fail("pnpm_store_mismatch", f"a link names an absent store package: {location}")
                    if present:
                        providers[name] = (location, package_location(resolved[0]), False)
                if not present and not required_edge:
                    # An absent optional dependency must not be answered further up the lookup.
                    for directory in lookup_directories(importer):
                        candidate = f"{directory}/{name}"
                        if candidate != location and os.path.lexists(os.path.join(base, candidate)):
                            plan.fail(
                                "pnpm_store_mismatch",
                                f"an absent optional dependency resolves to another copy: {location} -> {candidate}",
                            )
                            break
                plan.edges.append(
                    {
                        "from": importer,
                        "name": name,
                        "to": location,
                        "kind": "required" if required_edge else "optional",
                        "present": bool(present),
                    }
                )
        if _kind(base, holder) is not None:
            if _kind(base, holder) != "dir":
                plan.fail("root_not_directory", f"importer node_modules is not a real directory: {holder}")
                continue
            holder_children(holder, allowed)
            shims(f"{holder}/.bin", providers)
    return plan


def pnpm_declared_links(
    workspace: Path, lock: dict, manifests: dict[str, dict], blobs: dict[str, str]
) -> Plan:
    """The pnpm layout supported before: only the ``link:`` dependencies the lock declares.

    Each installed one must read a target that resolves to the declared
    directory, which tracks a ``package.json`` of the linked name; other links
    keep their existing boundary checks (section 3.4).
    """
    base = str(workspace)
    plan = Plan()
    importers = lock.get("importers") if isinstance(lock.get("importers"), dict) else {}
    for key, entry in sorted(importers.items(), key=lambda item: str(item[0])):
        importer = _normal_importer(key)
        if importer is None or not isinstance(entry, dict):
            continue
        holder = f"{importer}/node_modules" if importer else "node_modules"
        for field_name in _PNPM_FIELDS:
            dependencies = entry.get(field_name) or {}
            for name, spec in sorted(dependencies.items() if isinstance(dependencies, dict) else ()):
                reference = spec.get("version") if isinstance(spec, dict) else None
                if not isinstance(reference, str) or not reference.startswith("link:"):
                    continue
                location = f"{holder}/{name}"
                if _kind(base, location) is None:
                    continue
                target = lexical_target(importer, reference[len("link:") :])
                literal = _readlink(base, location)
                if target is None or (manifests.get(target) or {}).get("name") != name or target not in blobs:
                    plan.fail("workspace_declaration_mismatch", f"declared workspace link is not a tracked package: {location}")
                    continue
                if (
                    literal is None
                    or lexical_target(posixpath.dirname(location), literal) != target
                    or not _really_at(base, location, target)
                ):
                    plan.fail("workspace_link_mismatch", f"declared workspace link does not resolve to its package: {location}")
                    continue
                plan.expected.append(
                    {"path": location, "link": "workspace", "readlink": literal, "target": target, "manifest_blob": blobs[target]}
                )
    return plan
