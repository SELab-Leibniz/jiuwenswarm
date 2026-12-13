# Copyright (c) 2026 Chrys. All rights reserved.
"""Observe prerequisites in Core's isolated check runner before its shell starts.

The runner still owns all command execution, output, timeouts and verdicts.
Core persists the observations in its ordinary candidate-bound check results.

The runner starts every check in the one disposable checkout Core made for the
verification. A derived check is written for the committed candidate, so before
one starts the checkout is returned to that commit and what the previous check
left in it is recorded on that check's result.

A Git checkout of the candidate carries none of the project's installed,
ignored dependencies. When the controller captured them for this Work and the
candidate still has the manifests and lock files they were installed for, the
checkout receives its own copy before the first check (``_hand_over``). The
captured manifest is read once, authenticated against the digest the
controller recorded at capture and passed on the command line, and the parsed
object is what the copy and the guard use. The hand-over ends in one state of
a closed table (``dependency_handoff.state``); a capture that cannot be
authenticated, a partial copy whose removal is not confirmed, or a complete
copy that cannot be watched refuses every check of the observation, supplied
commands included. A
failed derived check that names a project tool the checkout does not have is
recorded as a missing dependency, not as candidate behavior: a tool named by
its ``.bin`` name, or a file named by its path inside the install location of
a package the project declares, where only an install could have put it. The
same file reached under a directory the shell supplies (``"$PWD/..."``) counts
when the run's own output names the checkout's copy as the one it looked for;
when that output names no copy at all, the witness records the launch as
unconfirmed, and the failure is no evidence about the candidate either.

That copy stays what was captured for every derived check (``_DependencyGuard``):
what one check changed, removed or added under the copied roots is recorded on
its result and put back from the capture before the next derived check starts.
A derived check that cannot get the captured dependencies is not run, and its
result says why. One that failed after changing what an install put in place (a
declared package's files, a ``.bin`` entry) is no evidence about the candidate;
results a tool keeps under the copied roots are put back too, but rewriting them
leaves the check's failure to the candidate.

Before a derived check starts, the shell that runs its command reads the same text
without running it (``-n``). When it refuses the text and the check then fails with
that status and that diagnostic, the result records the refusal as a method
prerequisite (``shell_syntax``): the run stopped before anything it was written to
assert, the same way on every candidate. Whatever the command starts later, and
how that process ends, stays the check's own result.

Every derived check of every observation is launched from this one entry, so
two runs of the same registered command are launched the same way: the
configuration the verifier supplied, less the variables whose names say they
are credentials and the ones that would point a check's Git at another
repository. Only names are matched; no value is read, recorded or hashed, and
the restricted configuration is handed to the check's subprocess alone -- this
process never changes its own environment, which another worker would share.
What that launch did is recorded on each derived check's result (``launch``):
the start directory, the witness that it is a clean checkout detached at the
commit the manifest names, a digest of the delivered variable *names* and how
many were withheld. That receipt, not an assumed policy, is what lets a caller
say whether two observations of one command are comparable.

This file runs as ``python -I`` from Core's verification command: it imports
nothing but the standard library.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import runpy
import shlex
import shutil
import subprocess
import stat
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

# Only execution tools supplied by the runtime. A missing candidate executable
# is implementation evidence and must remain eligible for a Worker.
_TOOLS = {"cargo", "rustc", "python3", "node", "npm", "make", "cmake", "chromium", "bash"}
_STRICT = r"(?:set[ \t]+-(?P<flags>[eu]+)[ \t]*;[ \t]*)?"
_FIRST_TOOL = re.compile(_STRICT + r"(?P<tool>[a-z0-9]+)(?=[ \t\n]|$)")
_PIPEFAIL = re.compile(r"set[ \t]+-(?P<flags>[eu]*)o[ \t]+pipefail[ \t]*(?:;|\n|$)")
_TMP = re.compile(r"(?:^|[;\n])[ \t]*(?:env[ \t]+)?TMPDIR=(/tmp/[A-Za-z0-9_./-]+)(?=[ \t])")
# Variables that point Git at another repository, index or work tree.
_GIT_REDIRECTS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
    }
)
_RESIDUE_ENTRIES = 20
# How many of the project's own tool names one restoration record attests. The
# names come from the candidate's declared dependencies, never from a value.
_RESTORED_TOOLS = 40
# Kept equal to verification_diagnosis (a test compares them): variables whose
# names say they carry a credential. Only names are matched here; no value is
# read, recorded or hashed.
_SECRET_NAME = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|PRIVATE)(?:_|$)", re.IGNORECASE
)
# Git reads this family as one unit: ``GIT_CONFIG_COUNT`` entries and the
# ``KEY``/``VALUE`` pair of each. Withholding a part of it by name (a key is
# spelled ``GIT_CONFIG_KEY_0``) makes Git refuse the rest, so a caller's
# configuration is delivered whole or not at all.
_GIT_CONFIG_ENTRY = re.compile(r"\AGIT_CONFIG_(?:COUNT|KEY_\d+|VALUE_\d+)\Z")
# The receipt this entry writes about the launch it performed, on each derived
# check whose program it actually started. It carries no credential value and no
# digest of the environment as a whole.
_LAUNCH_SCHEMA = "long-horizon/check-launch/v1"
_LAUNCH_SCOPE = "delivered names, listed configuration fields, per-run roles checked here"
# Configuration whose value decides how a check starts and which is non-secret
# by what it is: search paths, locations, locale and toolchain roots. These are
# the fields two launches of one command are compared on, so a changed value of
# any of them is a difference even when the names are the same. Nothing outside
# this list has its value read for the receipt.
_CONFIGURATION_FIELDS = (
    "CI",
    "CARGO_HOME",
    "CONDA_PREFIX",
    "COREPACK_HOME",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GOCACHE",
    "GOMODCACHE",
    "GOPATH",
    "GOROOT",
    "HOME",
    "JAVA_HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "NODE_OPTIONS",
    "NODE_PATH",
    "NPM_CONFIG_CACHE",
    "PATH",
    "PNPM_HOME",
    "PYTHONHOME",
    "PYTHONPATH",
    "RUSTUP_HOME",
    "SHELL",
    "TEMP",
    "TMP",
    "TMPDIR",
    "TZ",
    "VIRTUAL_ENV",
)
# What the verifier supplies for one run: that run's own private artifacts. The
# values are per-run paths, so they are recorded by role, and only after this
# run has checked that what it was given is the artifact it is using.
_ROLE_CHECKS = (
    ("PACT_LOOP_DIR", "loop_directory", os.path.isdir),
    ("PACT_PATCH_PATH", "patch_file", os.path.isfile),
    ("PACT_ROUND", "round_number", str.isdigit),
)
# What the shell that starts a check sets from where it starts it. Each run has
# its own disposable checkout, so these values differ between two runs of one
# command by construction; the start directory is compared by its own witness
# (``cwd``, ``cwd_sealed``) instead of by its value.
_SHELL_SUPPLIED = frozenset({"PWD", "OLDPWD", "SHLVL", "_"})
# Kept equal to dependency_environment (a test compares them): the files whose
# Git blob ids identify what the captured dependencies were installed for, and
# the one read bound of the dependency manifest.
_DEPENDENCY_IDENTITY_NAMES = frozenset(
    {
        "package.json",
        "pnpm-lock.yaml",
        "pnpm-workspace.yaml",
        "pnpm-workspace.yml",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
    }
)
_DEPENDENCY_MANIFEST_SCHEMA = "long-horizon/dependency-manifest/v2"
# A manifest written before the expected entries existed stays readable; it
# carries bare blob ids as its identity and no expected entries or edges.
_DEPENDENCY_MANIFEST_SCHEMA_V1 = "long-horizon/dependency-manifest/v1"
# The image-tree basis (``--dependency-parity verifier``): the image's tree handed over as
# the verifier uses it, whatever the candidate's manifests and locks (see the capture).
_IMAGE_TREE_BASIS = "image-tree"
_DEPENDENCY_MANIFEST_BYTES = 16 * 1024 * 1024
# ``_receive_dependencies`` takes the initial outer-root state itself unless given one.
_OBSERVE_OUTER = object()
# One package.json read while checking an expected install location.
_PACKAGE_JSON_BYTES = 1024 * 1024
# How many entries the outer dependency roots of one checkout may hold (P5).
_OUTER_ROOT_ENTRIES = 50_000
_HANDOFF_SCHEMA = "long-horizon/dependency-handoff/v1"
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
# The hand-over states after which no check of the observation may start: the
# capture cannot be authenticated, a partial copy could not be confirmed
# removed, or a complete copy cannot be vouched for between checks.
_REFUSING_HANDOFF_STATES = frozenset({"capture_invalid", "copy_failed_dirty", "materialized_unwatched"})
_NPM_LOCKS = ("package-lock.json", "npm-shrinkwrap.json")
_PACKAGE_RUNNERS = frozenset({"npm", "pnpm", "yarn"})
_TOKEN = re.compile(r"[A-Za-z0-9@._:+/-]+")
# An npm package name as an install location spells it: ``name`` or ``@scope/name``.
_PACKAGE_NAME = re.compile(r"(?:@[A-Za-z0-9][\w.~-]*/)?[A-Za-z0-9][\w.~-]*")
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class DependencyBinding:
    """The controller-private dependency input of one Work and the digest its capture recorded.

    The digest is the sha256 of the exact ``manifest.json`` bytes the capture
    wrote. The controller holds it in memory; every consumer (writer copies,
    each verification wrapper, the baseline observation) authenticates the
    manifest it reads against this one value instead of trusting the file.
    """

    input_dir: Path
    manifest_sha256: str


def _git(arguments: list[str], root: str) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_REDIRECTS}
    return subprocess.run(
        ["git", *arguments],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )


def _checkout_git(checkout: dict, *arguments: str) -> subprocess.CompletedProcess:
    """Run Git on the identified checkout only: never rediscovered, never hooked."""
    fixed = ["--git-dir=" + checkout["git_dir"], "--work-tree=" + checkout["root"]]
    return _git([*fixed, "-c", "core.hooksPath=" + os.devnull, *arguments], checkout["root"])


def _checkout_state(checkout: dict) -> tuple[list[str] | None, bool]:
    """Return Git's status lines and whether HEAD is detached at the sealed candidate."""
    status = _checkout_git(checkout, "status", "--porcelain")
    head = _checkout_git(checkout, "rev-parse", "--verify", "HEAD")
    branch = _checkout_git(checkout, "symbolic-ref", "-q", "HEAD")
    detached = head.returncode == 0 and head.stdout.strip() == checkout["candidate"] and branch.returncode == 1
    return (status.stdout.splitlines() if status.returncode == 0 else None), detached


def _link_intact(checkout: dict) -> bool:
    link = os.path.join(checkout["root"], ".git")
    return not os.path.islink(link) and os.path.isfile(link) and Path(link).read_bytes() == checkout["link"]


def _sealed_checkout(candidate: object) -> dict | None:
    """Identify Core's disposable verification checkout; None leaves the directory alone."""
    if not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", candidate):
        return None
    root = os.path.realpath(os.getcwd())
    link = os.path.join(root, ".git")
    # Core adds the checkout as a linked worktree: its .git is a file naming a private directory.
    if os.path.islink(link) or not os.path.isfile(link):
        return None
    found = _git(["rev-parse", "--absolute-git-dir", "--show-toplevel"], root)
    paths = found.stdout.splitlines()
    if found.returncode != 0 or len(paths) != 2 or os.path.realpath(paths[1]) != root:
        return None
    checkout = {"root": root, "git_dir": paths[0], "candidate": candidate, "link": Path(link).read_bytes()}
    # Only a clean, detached checkout of the sealed candidate is ever put back. Whatever
    # appears in it afterwards was written by the commands the runner started there.
    return checkout if _checkout_state(checkout) == ([], True) else None


def _put_back(checkout: dict) -> dict | None:
    """Return the checkout to the committed candidate; describe what a check left in it.

    Tracked files, the index and HEAD go back to the candidate, and untracked files that Git
    does not ignore are removed. Ignored files stay, and no ref is moved.
    """
    intact = _link_intact(checkout)
    entries, detached = _checkout_state(checkout)
    if intact and entries == [] and detached:
        return None
    restored = False
    if intact:
        _checkout_git(checkout, "checkout", "--quiet", "--force", "--detach", checkout["candidate"])
        _checkout_git(checkout, "clean", "-ffd", "--quiet")
        restored = _link_intact(checkout) and _checkout_state(checkout) == ([], True)
    entries = entries or []
    return {
        "entries": [line[:300] for line in entries[:_RESIDUE_ENTRIES]],
        "omitted": max(0, len(entries) - _RESIDUE_ENTRIES),
        "head_moved": not detached,
        "restored": restored,
    }


def _safe_relative(value: object) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def _checkout_identity(root: str, *, with_mode: bool = True) -> dict[str, str] | None:
    """The candidate's tracked manifests and lock files, as the capture records them.

    A current manifest records ``"<mode> <blob>"`` for each file, so a file
    whose content is unchanged but whose Git mode changed is a different
    identity (P4). ``with_mode=False`` reproduces the bare blob ids of a v1
    manifest.
    """
    listed = _git(["ls-tree", "-r", "-z", "HEAD"], root)
    if listed.returncode != 0:
        return None
    identity: dict[str, str] = {}
    for record in listed.stdout.split("\0"):
        if not record:
            continue
        metadata, separator, name = record.partition("\t")
        parts = metadata.split()
        if not separator or len(parts) != 3:
            return None
        if parts[1] == "blob" and name.rsplit("/", 1)[-1] in _DEPENDENCY_IDENTITY_NAMES:
            identity[name] = f"{parts[0]} {parts[2]}" if with_mode else parts[2]
    return identity


def _load_dependency_manifest(input_dir: Path, digest: object) -> dict:
    """Read the captured manifest once, authenticate its bytes, then parse them.

    ``digest`` is the value the controller holds from the capture record. The
    bytes are read exactly once: the same bytes are hashed and parsed, so no
    later reader can be handed a different manifest than the one that was
    authenticated. Any failure is a ``ValueError`` (``capture_invalid``).
    """
    if not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest):
        raise ValueError("the capture recorded no usable manifest digest")
    path = input_dir / "manifest.json"
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_size > _DEPENDENCY_MANIFEST_BYTES:
        raise ValueError("dependency manifest is not a regular file within its read bound")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        raw = stream.read(_DEPENDENCY_MANIFEST_BYTES + 1)
    if len(raw) > _DEPENDENCY_MANIFEST_BYTES:
        raise ValueError("dependency manifest exceeds its read bound")
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("dependency manifest differs from the one the capture recorded")
    manifest = json.loads(raw)
    if not isinstance(manifest, dict):
        raise ValueError("dependency manifest is malformed")
    roots, entries, identity = manifest.get("roots"), manifest.get("entries"), manifest.get("identity")
    if (
        manifest.get("schema") not in (_DEPENDENCY_MANIFEST_SCHEMA, _DEPENDENCY_MANIFEST_SCHEMA_V1)
        or not isinstance(roots, list)
        or not roots
        or not all(_safe_relative(root) for root in roots)
        or not isinstance(entries, list)
        or not isinstance(identity, dict)
    ):
        raise ValueError("dependency manifest is malformed")
    for entry in entries:
        path_value = entry.get("path") if isinstance(entry, dict) else None
        if not _safe_relative(path_value) or not any(
            path_value == root or path_value.startswith(root + "/") for root in roots
        ):
            raise ValueError("dependency manifest entry is outside its roots")
        if entry.get("kind") not in ("dir", "file", "link"):
            raise ValueError("dependency manifest entry kind is invalid")
        if entry.get("outside") is not None and (
            entry.get("outside") is not True or entry.get("kind") != "link" or manifest.get("basis") != _IMAGE_TREE_BASIS
        ):
            raise ValueError("dependency manifest link outside the workspace without the image-tree basis")
    if manifest["schema"] == _DEPENDENCY_MANIFEST_SCHEMA:
        for field in ("expected", "bundled"):
            items = manifest.get(field)
            if not isinstance(items, list) or not all(
                isinstance(item, dict) and _safe_relative(item.get("path")) for item in items
            ):
                raise ValueError(f"dependency manifest {field} is malformed")
        edges = manifest.get("edges")
        if not isinstance(edges, list) or not all(
            isinstance(edge, dict)
            and (edge.get("from") == "" or _safe_relative(edge.get("from")))
            and isinstance(edge.get("name"), str)
            and (edge.get("to") is None or _safe_relative(edge.get("to")))
            and edge.get("kind") in ("required", "optional")
            for edge in edges
        ):
            raise ValueError("dependency manifest edges are malformed")
        if not isinstance(manifest.get("edges_complete"), bool):
            raise ValueError("dependency manifest edges_complete is malformed")
    return manifest


def _manifest_is_v2(manifest: dict | None) -> bool:
    return isinstance(manifest, dict) and manifest.get("schema") == _DEPENDENCY_MANIFEST_SCHEMA


def _git_bytes(arguments: list[str], root: str, data: bytes = b"") -> subprocess.CompletedProcess:
    """Run Git in ``root`` with binary standard input and binary output."""
    env = {key: value for key, value in os.environ.items() if key not in _GIT_REDIRECTS}
    return subprocess.run(["git", *arguments], cwd=root, env=env, input=data, capture_output=True, check=False)


# -- shared with the capture: which materialized paths the tracked rules ignore (P6) ------


def parse_ignore_verdicts(output: bytes, paths: list[str]) -> dict[str, tuple[str, str]] | None:
    """``path -> (source, pattern)`` from ``check-ignore --stdin -z -v -n``; ``("", "")`` for no rule.

    ``None`` when the output is malformed or does not answer exactly the queried paths.
    """
    fields = output.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 4:
        return None
    verdicts: dict[str, tuple[str, str]] = {}
    for index in range(0, len(fields), 4):
        source, _line, pattern, name = fields[index : index + 4]
        verdicts[os.fsdecode(name)] = (os.fsdecode(source), os.fsdecode(pattern))
    if set(verdicts) != set(paths):
        return None
    return verdicts


def ignore_findings(
    verdicts: dict[str, tuple[str, str]],
    sources: set[str] | frozenset[str],
    *,
    files_only: bool = False,
) -> list[tuple[str, str]]:
    """Each queried path that is not ignored, or whose deciding rule has no legitimate source.

    A path is ignored exactly when a rule decides it and that rule is not a
    negation: ``-v`` reports a deciding negation too, so the process status
    says nothing. The deciding rule must come from one of ``sources`` (tracked
    ``.gitignore`` files whose working copy is the committed one), never from
    ``info/exclude``, a user-level excludes file or a ``.gitignore`` shipped
    inside a dependency. Returns ``(path, "not_ignored" | "rule_source")``.

    ``files_only`` (the image-tree basis) judges files and links alone: a
    directory, the root included, never appears in ``git status`` and so never
    in a delivered patch; only what it holds can (``**/node_modules/**``
    ignores everything below ``cli/node_modules`` but not the bare directory).
    """
    found: list[tuple[str, str]] = []
    for path, (source, pattern) in verdicts.items():
        if files_only and path.endswith("/"):
            continue
        if not pattern or pattern.startswith("!"):
            found.append((path, "not_ignored"))
        elif source not in sources:
            found.append((path, "rule_source"))
    return found


def materialized_paths(entries: list) -> list[str]:
    """The query form of every materialized entry: a directory carries a trailing slash."""
    return [
        str(entry["path"]) + "/" if entry.get("kind") == "dir" else str(entry["path"])
        for entry in entries
        if isinstance(entry, dict)
    ]


def _tracked_rule_files(root: str) -> set[str] | None:
    """The tracked ``.gitignore`` files of a clean checkout, or ``None`` when Git cannot say."""
    listed = _git_bytes(["ls-files", "-z"], root)
    if listed.returncode != 0:
        return None
    names = (os.fsdecode(name) for name in listed.stdout.split(b"\0") if name)
    return {name for name in names if name.rsplit("/", 1)[-1] == ".gitignore"}


def _candidate_ignore_problem(root: str, entries: list, *, files_only: bool = False) -> str | None:
    """P6 after the copy: every materialized path is ignored by the candidate's tracked rules.

    Asked once, on the real copied directories, so a ``.gitignore`` that came
    with a dependency is read where Git would read it -- and refused as a rule
    source. ``None`` when every path is ignored by a legitimate rule;
    ``files_only`` as in ``ignore_findings``.
    """
    paths = materialized_paths(entries)
    if not paths:
        return None
    if any("\0" in path for path in paths):
        return "not_ignored_by_candidate: a dependency path cannot be queried"
    process = _git_bytes(
        ["check-ignore", "--no-index", "--stdin", "-z", "-v", "-n"],
        root,
        b"\0".join(os.fsencode(path) for path in paths) + b"\0",
    )
    verdicts = parse_ignore_verdicts(process.stdout, paths) if process.returncode in (0, 1) else None
    sources = _tracked_rule_files(root)
    if verdicts is None or sources is None:
        return "not_ignored_by_candidate: the candidate's ignore rules could not be read"
    found = ignore_findings(verdicts, sources, files_only=files_only)
    if found:
        path, kind = found[0]
        return f"not_ignored_by_candidate: {path} ({kind})"
    return None


# -- shared with the capture and the writer: the expected entries of a copy (P2) ----------


def git_blob_id(data: bytes, length: int) -> str:
    """The Git blob id of ``data`` in a SHA-1 (40 hex digits) or SHA-256 (64) repository."""
    header = b"blob " + str(len(data)).encode("ascii") + b"\0"
    algorithm = hashlib.sha256 if length == 64 else hashlib.sha1
    return algorithm(header + data).hexdigest()


def _real_directories(root: str, relative: str, *, include_last: bool) -> bool:
    """Whether every component of ``relative`` (the last one too when asked) is a real directory."""
    parts = relative.split("/") if relative else []
    if not include_last:
        parts = parts[:-1]
    current = root
    for part in parts:
        current = os.path.join(current, part)
        try:
            if not stat.S_ISDIR(os.lstat(current).st_mode):
                return False
        except OSError:
            return False
    return True


def read_bounded(path: str, bound: int) -> bytes | None:
    """One regular file's bytes, read without following a link, or ``None`` beyond ``bound``."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > bound:
            return None
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            data = stream.read(bound + 1)
    except OSError:
        return None
    return data if len(data) <= bound else None


def read_package_json(root: str, location: str) -> dict | None:
    """The ``package.json`` of one install location below real directories, or ``None``."""
    if not _real_directories(root, location, include_last=True):
        return None
    data = read_bounded(os.path.join(root, location, "package.json"), _PACKAGE_JSON_BYTES)
    try:
        value = json.loads(data) if data is not None else None
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def lexical_target(base: str, target: str) -> str | None:
    """The checkout-relative path a relative link ``target`` in directory ``base`` names, lexically.

    ``""`` is the checkout root; ``None`` when the target is absolute or leaves the checkout.
    """
    if not target or posixpath.isabs(target) or "\\" in target or "\0" in target:
        return None
    joined = posixpath.normpath(posixpath.join(base, target) if base else target)
    if joined == ".":
        return ""
    if joined == ".." or joined.startswith("../"):
        return None
    return joined


def within_roots(relative: str, roots: list[str] | tuple[str, ...]) -> bool:
    return any(relative == item or relative.startswith(item + "/") for item in roots)


# What pnpm 10 (``@zkochan/cmd-shim``, as pnpm 10.26.1 writes it) puts in a ``.bin``
# entry on a POSIX system, byte for byte outside the program, target and NODE_PATH.
_SHIM_HEAD = (
    "#!/bin/sh\n"
    'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")\n'
    "\n"
    "case `uname` in\n"
    "    *CYGWIN*|*MINGW*|*MSYS*)\n"
    "        if command -v cygpath > /dev/null 2>&1; then\n"
    '            basedir=`cygpath -w "$basedir"`\n'
    "        fi\n"
    "    ;;\n"
    "esac\n"
    "\n"
)
_SHIM_NODE_PATH = re.compile(
    r'if \[ -z "\$NODE_PATH" \]; then\n'
    r'  export NODE_PATH="(?P<first>[^"\n$`\\]*)"\n'
    r"else\n"
    r'  export NODE_PATH="(?P<second>[^"\n$`\\]*):\$NODE_PATH"\n'
    r"fi\n"
)
_SHIM_EXEC = re.compile(
    r'if \[ -x "\$basedir/(?P<prog>[A-Za-z0-9._+-]+)" \]; then\n'
    r'  exec "\$basedir/(?P=prog)"  "\$basedir/(?P<target>[^"\n$`\\]+)" "\$@"\n'
    r"else\n"
    r'  exec (?P=prog)  "\$basedir/(?P=target)" "\$@"\n'
    r"fi\n"
)
_SHIM_DIRECT = re.compile(r'"\$basedir/(?P<target>[^"\n$`\\]+)"   "\$@"\nexit \$\?\n')


def parse_pnpm_shim(text: str) -> dict | None:
    """The executed path and ``NODE_PATH`` of a pnpm shell shim, or ``None`` for any other text.

    Only the fixed template is accepted, byte for byte outside its three
    values: the program (``node`` or the shim's own), the ``$basedir``-relative
    file it runs, and the optional ``NODE_PATH`` entries (both copies equal).
    """
    if not text.startswith(_SHIM_HEAD):
        return None
    rest = text[len(_SHIM_HEAD) :]
    node_path: list[str] | None = None
    found = _SHIM_NODE_PATH.match(rest)
    if found:
        if found["first"] != found["second"]:
            return None
        node_path = found["first"].split(":")
        rest = rest[found.end() :]
    body = _SHIM_EXEC.fullmatch(rest) or _SHIM_DIRECT.fullmatch(rest)
    if body is None:
        return None
    return {"exec": body["target"], "prog": body.groupdict().get("prog"), "node_path": node_path}


def shim_node_path_problem(shim_path: str, node_path: list[str] | None, roots: list[str]) -> str | None:
    """A shim's ``NODE_PATH`` must not name anything this copy cannot vouch for.

    An absolute entry names a directory outside the checkout the copy lives in
    (pnpm 10 writes the install's own paths); a bare relative entry is read
    against the process's working directory, not the shim's, so where it leads
    cannot be proved either. Any entry is therefore a problem.
    """
    del roots  # No entry can be proved inside them; kept for the callers' signature.
    if node_path:
        return "pnpm shim exports a NODE_PATH this copy cannot vouch for: " + shim_path
    return None


def _usable_file(path: str, *, executable: bool) -> bool:
    try:
        return os.path.isfile(path) and (not executable or os.access(path, os.X_OK))
    except OSError:
        return False


def _strict_path(path: str) -> str | None:
    """The real path of an existing ``path`` with every component resolved, or ``None``."""
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


def _owned_by(root: str, resolved: str, item: dict) -> bool:
    """Whether a ``.bin`` entry's final file is the recorded file and belongs to the recorded provider.

    Inside the provider's real directory and below none of its ``node_modules``:
    a nested install there is another package.
    """
    provider = _strict_path(os.path.join(root, str(item.get("package"))))
    if provider is None or resolved != _strict_path(os.path.join(root, str(item.get("file")))):
        return False
    try:
        inside = os.path.commonpath([resolved, provider]) == provider
    except ValueError:
        return False
    return inside and "node_modules" not in os.path.relpath(resolved, provider).split(os.sep)


def _expected_problem(root: str, item: dict, roots: list[str]) -> str | None:
    """The first way one expected entry differs from what the copy holds."""
    path = item.get("path")
    if not _safe_relative(path):
        return "expected dependency entry is malformed"
    full = os.path.join(root, path)
    if not _real_directories(root, path, include_last=False):
        return "dependency location is not below real directories: " + path
    if "link" in item:
        try:
            literal = os.readlink(full)
        except OSError:
            return "expected dependency link is missing: " + path
        target = lexical_target(posixpath.dirname(path), literal)
        if literal != item.get("readlink") or target is None or target != item.get("target"):
            return "dependency link does not name its expected target: " + path
        if not _real_directories(root, target, include_last=True):
            return "dependency link does not resolve to a real directory: " + path
        real = _strict_path(full)
        if real is None or not os.path.isdir(full) or real != _strict_path(os.path.join(root, target)):
            # The literal and its lexical reading are right, the real resolution is not.
            return "dependency link resolves elsewhere on the file system: " + path
        if item["link"] == "workspace":
            blob = item.get("manifest_blob")
            data = read_bounded(os.path.join(root, target, "package.json"), _DEPENDENCY_MANIFEST_BYTES)
            if not isinstance(blob, str) or data is None or git_blob_id(data, len(blob)) != blob:
                return "workspace link target is not the tracked package: " + path
        elif not within_roots(target, roots):
            return "dependency link leaves the captured roots: " + path
        return None
    kind = item.get("bin")
    if kind is None:
        package = read_package_json(root, path)
        if package is None or package.get("name") != item.get("package") or package.get("version") != item.get(
            "version"
        ):
            return "installed package is not the expected one: " + path
        return None
    real_root = os.path.realpath(root)
    if kind == "link":
        try:
            literal = os.readlink(full)
        except OSError:
            return "expected .bin link is missing: " + path
        if literal != item.get("target") or lexical_target(posixpath.dirname(path), literal) != item.get("file"):
            return ".bin link does not name its provider's file: " + path
        resolved = _strict_path(full)
        if resolved is None:
            return ".bin link does not reach an existing file: " + path
        if os.path.commonpath([resolved, real_root]) != real_root:
            return ".bin link leaves the checkout: " + path
        if not _owned_by(root, resolved, item):
            return ".bin link does not end at its provider's own file: " + path
        if not _usable_file(full, executable=True):
            return ".bin entry is not an executable file: " + path
        return None
    if kind == "shim":
        data = read_bounded(full, _PACKAGE_JSON_BYTES)
        shim = parse_pnpm_shim(data.decode("utf-8", "replace")) if data is not None else None
        if shim is None or shim["exec"] != item.get("exec") or shim["prog"] != "node":
            return ".bin shim is not the expected pnpm shim: " + path
        if shim_node_path_problem(path, shim["node_path"], roots) is not None:
            return ".bin shim NODE_PATH leaves the captured roots: " + path
        if lexical_target(posixpath.dirname(path), shim["exec"]) != item.get("file"):
            return ".bin shim does not run its provider's file: " + path
        resolved = _strict_path(os.path.join(root, str(item.get("file"))))
        if resolved is None or os.path.commonpath([resolved, real_root]) != real_root or not _owned_by(
            root, resolved, item
        ):
            return ".bin shim target is not its provider's own file: " + path
        if not _usable_file(full, executable=True) or not _usable_file(
            os.path.join(root, str(item.get("file"))), executable=False
        ):
            return ".bin shim is not executable or runs no file: " + path
        return None
    return "expected dependency entry is malformed: " + path


def workspace_commands(root: str, manifest: dict | None) -> dict[str, tuple[str, str, str | None] | None]:
    """The identity of every handed command whose file lives in the candidate's own tree.

    A ``.bin`` entry may start a workspace package's file: tracked source, not
    part of the copy, so the guard does not watch it. Its identity is the
    provider, the file's strict real path relative to the checkout and its
    content digest: the same bytes at another place (a link in the package
    pointed at a twin file) resolve their own dependencies from another
    importer. Taken once after the hand-over (the sealed candidate, its own
    changes included) and compared at every boundary, it keeps a tool moved or
    rewritten behind Git's back from serving the next check.
    """
    if not _manifest_is_v2(manifest):
        return {}
    real_root = os.path.realpath(root)
    real_roots = [_strict_path(os.path.join(root, str(item))) for item in manifest.get("roots", ())]
    found: dict[str, tuple[str, str, str | None] | None] = {}
    for item in manifest.get("expected", ()):
        if item.get("bin") not in ("link", "shim"):
            continue
        resolved = _strict_path(os.path.join(root, str(item.get("file"))))
        if resolved is None:
            found[str(item.get("file"))] = None
            continue
        if any(base is not None and os.path.commonpath([resolved, base]) == base for base in real_roots):
            continue
        found[str(item.get("file"))] = (
            str(item.get("package")),
            os.path.relpath(resolved, real_root).replace(os.sep, "/"),
            _file_digest(resolved),
        )
    return found


def verify_expected_layout(root: str, manifest: dict | None) -> str | None:
    """Check a complete copy against the manifest's expected entries (P2); the first problem or ``None``.

    The writer, the verification hand-over and the guard after each restore
    all call this one function. Each expected install location is a real
    directory whose ``package.json`` names the expected package and version;
    each declared link reads exactly the recorded target and resolves where the
    lock says (a workspace link to the tracked ``package.json``, a store link
    inside the captured roots); each ``.bin`` entry starts its provider's file,
    which this user can execute. A v1 manifest has no expected entries.
    """
    if not _manifest_is_v2(manifest):
        return None
    roots = [str(item) for item in manifest.get("roots", ())]
    for item in manifest.get("expected", ()):
        problem = _expected_problem(root, item, roots)
        if problem is not None:
            return problem[:300]
    for item in manifest.get("bundled", ()):
        if not _real_directories(root, str(item.get("path")), include_last=True):
            return ("bundled dependency is missing: " + str(item.get("path")))[:300]
    return None


# -- P5: the outer node_modules the hand-over does not own --------------------------------


def lookup_directories(source: str) -> list[str]:
    """The ``node_modules`` directories Node searches from a package directory, nearest first."""
    parts = source.split("/") if source else []
    found: list[str] = []
    for index in range(len(parts), -1, -1):
        if index and parts[index - 1] == "node_modules":
            continue
        base = "/".join(parts[:index])
        found.append(base + "/node_modules" if base else "node_modules")
    return found


def resolution_roots(manifest: dict | None) -> set[str] | None:
    """Outer ``node_modules`` directories a captured edge searches before it reaches its target.

    ``None`` when the manifest carries no complete edge set: every initial root
    then counts as one that could change a resolution.
    """
    if not _manifest_is_v2(manifest) or manifest.get("edges_complete") is not True:
        return None
    found: set[str] = set()
    for edge in manifest.get("edges", ()):
        target = edge.get("to")
        name = str(edge.get("name"))
        holder = None
        if isinstance(target, str) and edge.get("present", True) and target.endswith("/" + name):
            holder = target[: -len(name) - 1]
        for directory in lookup_directories(str(edge.get("from"))):
            if directory == holder:
                break
            if "node_modules" not in directory.split("/")[:-1]:
                found.add(directory)
    return found


# The links one path may follow: Linux's MAXSYMLINKS (macOS stops at 32). Past it a
# command's resolution is not decided here, and P5 treats it as unknown.
_LINK_HOPS = 40


class _Undecided(Exception):
    """A command path whose resolution this check does not settle (too many links)."""


def _resolved_before_copy(
    root: str,
    path: str,
    entries: dict[str, tuple[str, str | None]],
    roots: list[str],
    *,
    lexical: bool = False,
) -> str | None:
    """Where ``path`` will really lead once the copy is placed, relative to the checkout; ``None`` if nowhere.

    Components are resolved one at a time: an entry inside a captured root is
    read from the manifest's own entries (the copy is not there yet; a link by
    its recorded target), anything else from the candidate's checkout (its
    links followed). So a path may leave the copy through a workspace link,
    come back through a link of the candidate and leave again. A path outside
    the checkout is ``None``; more than ``_LINK_HOPS`` links raise
    ``_Undecided``.

    ``lexical`` reads the path as Node's ``fs.realpathSync`` does (the
    resolution of every CommonJS main module): the path is normalised first and
    every link target is joined to what is left and normalised again, so
    ``current/..`` folds before ``current`` is looked at. Without it, ``..``
    follows the link first, as the system does.
    """
    real_root = os.path.realpath(root)

    def parts(text: str) -> list[str] | None:
        if lexical:
            text = posixpath.normpath(text)
            if text == ".." or text.startswith("../") or posixpath.isabs(text):
                return None
        return [part for part in text.split("/") if part not in ("", ".")]

    pending = parts(path)
    if pending is None:
        return None
    done: list[str] = []
    hops = 0
    while pending:
        part = pending.pop(0)
        if part == "..":
            if not done:
                return None
            done.pop()
            continue
        current = "/".join([*done, part])
        literal: str | None = None
        if any(current == item or current.startswith(item + "/") for item in roots):
            entry = entries.get(current)
            if entry is None:
                return None
            if entry[0] == "link":
                literal = entry[1]
                if not isinstance(literal, str) or os.path.isabs(literal):
                    return None
        else:
            full = os.path.join(root, current)
            try:
                info = os.lstat(full)
            except OSError:
                return None
            if stat.S_ISLNK(info.st_mode):
                try:
                    literal = os.readlink(full)
                except OSError:
                    return None
                if os.path.isabs(literal):
                    inside = os.path.normpath(literal)
                    if os.path.commonpath([inside, real_root]) != real_root:
                        return None
                    # Relative to the checkout from here on.
                    done = []
                    literal = os.path.relpath(inside, real_root).replace(os.sep, "/")
        if literal is not None:
            hops += 1
            if hops > _LINK_HOPS:
                raise _Undecided(path)
            if lexical:
                joined = parts(posixpath.join("/".join(done), literal, *pending))
                if joined is None:
                    return None
                pending, done = joined, []
            else:
                pending = [p for p in literal.split("/") if p not in ("", ".")] + pending
            continue
        done.append(part)
    return "/".join(done)


def command_resolution_roots(root: str, manifest: dict | None) -> set[str] | None:
    """Outer ``node_modules`` a handed workspace command searches before its own package's.

    A command file below its package (``tools/bin/sub/cli``) looks up from its
    own directory: ``tools/bin/sub/node_modules``, ``tools/bin/node_modules``
    and ``tools/node_modules`` answer before the package's ``node_modules``,
    where the captured edges of that importer start. Taken before the copy is
    placed, with every path resolved as it will be once it is
    (``_resolved_before_copy``): the copy's entries from the manifest, the
    candidate's own links from the checkout, in whatever order a path meets them.

    ``None`` when a command's lookups are not decided here: its path follows
    more links than one path may, or Node and the system resolve it to
    different files (``_resolved_before_copy`` with and without ``lexical``).
    The hand-over then treats every candidate root as one it searches.
    """
    if not _manifest_is_v2(manifest):
        return set()
    roots = [str(item) for item in manifest.get("roots", ())]
    entries = {
        str(item["path"]): (str(item.get("kind")), item.get("target"))
        for item in manifest.get("entries", ())
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    found: set[str] = set()
    for item in manifest.get("expected", ()):
        if item.get("bin") not in ("link", "shim"):
            continue
        try:
            readings = [
                (
                    _resolved_before_copy(root, str(item.get("file")), entries, roots, lexical=lexical),
                    _resolved_before_copy(root, str(item.get("package")), entries, roots, lexical=lexical),
                )
                for lexical in (False, True)
            ]
        except _Undecided:
            return None
        if readings[0] != readings[1]:
            # Node would load another file than the system shows: which lookups apply is unknown.
            return None
        resolved, provider = readings[0]
        if resolved is None or provider is None:
            continue
        if any(resolved == base or resolved.startswith(base + "/") for base in roots):
            # A file of the copy: its lookups are the captured edges'.
            continue
        if not (provider == "" or resolved.startswith(provider + "/")):
            # Not the provider's own file: the expected-layout check refuses it.
            continue
        own = provider + "/node_modules" if provider else "node_modules"
        directory = posixpath.dirname(resolved)
        for searched in lookup_directories(directory):
            if searched == own:
                break
            if "node_modules" not in searched.split("/")[:-1]:
                found.add(searched)
    return found


def _outer_state(info: os.stat_result, path: str) -> tuple:
    """The identity of one entry below an outer root.

    Directories by inode and mode only (their times say only that entries
    changed, which the listing settles); files by size, mode, inode, mtime and
    ctime, so a same-length rewrite is seen; links by target and inode.
    """
    if stat.S_ISLNK(info.st_mode):
        try:
            return ("link", os.readlink(path), info.st_ino)
        except OSError:
            return ("link", None, info.st_ino)
    if stat.S_ISDIR(info.st_mode):
        return ("dir", info.st_ino, stat.S_IMODE(info.st_mode))
    if stat.S_ISREG(info.st_mode):
        return ("file", info.st_size, stat.S_IMODE(info.st_mode), info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    return ("other", stat.S_IFMT(info.st_mode))


def _scan_outer_roots(root: str, skip: set[str]) -> tuple[dict[str, tuple], set[str]]:
    """Every outer ``node_modules`` of the checkout except ``skip``, with everything below it.

    Returns ``(entries, roots)``. No link is followed and the checkout's ``.git``
    is not entered. Raises ``ValueError`` beyond the entry bound.
    """
    entries: dict[str, tuple] = {}
    roots: set[str] = set()
    stack: list[str] = [""]
    seen = 0
    while stack:
        prefix = stack.pop()
        inside = prefix in roots or any(prefix.startswith(item + "/") for item in roots)
        with os.scandir(os.path.join(root, prefix) if prefix else root) as iterator:
            children = list(iterator)
        for child in children:
            seen += 1
            if seen > _OUTER_ROOT_ENTRIES * 20 or len(entries) > _OUTER_ROOT_ENTRIES:
                raise ValueError("the checkout exceeds the outer dependency root scan bound")
            relative = f"{prefix}/{child.name}" if prefix else child.name
            if not prefix and child.name == ".git":
                continue
            info = child.stat(follow_symlinks=False)
            if not inside and child.name == "node_modules":
                if relative in skip:
                    continue
                roots.add(relative)
                entries[relative] = _outer_state(info, child.path)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(relative)
                continue
            if inside:
                entries[relative] = _outer_state(info, child.path)
            if stat.S_ISDIR(info.st_mode):
                stack.append(relative)
    return entries, roots


def _file_digest(path: str) -> str | None:
    """The sha256 of one regular file, read without following a link; ``None`` when it cannot be read."""
    digest = hashlib.sha256()
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _observe_outer_roots(root: str) -> "_OuterRoots | None":
    """The initial outer-root state of a sealed checkout, or ``None`` when it cannot be taken."""
    try:
        return _OuterRoots(root)
    except (OSError, ValueError):
        return None


class _OuterRoots:
    """P5: keep the outer ``node_modules`` the hand-over does not own at their initial state.

    Taken once, after the checkout is sealed and before the hand-over: the
    initial roots (what the candidate committed, such as
    ``fixtures/node_modules/mock.js``) and everything below them. A root that
    appears later and is neither initial nor handed over is a new root. Between
    derived checks, after the checkout was put back, whatever is below an
    initial or new root and was not there initially is removed when Git does
    not track it and ignores it, and the result must equal the initial state:
    the same entries, directories by inode and mode, files by size and mode,
    links by target. Nothing tracked is ever removed and no link is followed.
    """

    def __init__(self, root: str) -> None:
        self.root = root
        self.skip: set[str] = set()
        self.initial, self.initial_roots = _scan_outer_roots(root, self.skip)
        # What each initial file holds: the only proof that a rewritten one has its bytes again.
        self.digests = {
            path: _file_digest(os.path.join(root, path)) for path, state in self.initial.items() if state[0] == "file"
        }
        self.trusted = True
        self.reason = ""

    def changes(self) -> dict[str, list[str]] | None:
        current, _roots = _scan_outer_roots(self.root, self.skip)
        added = sorted(path for path in current if path not in self.initial)
        removed = sorted(path for path in self.initial if path not in current)
        changed = sorted(path for path in current if path in self.initial and current[path] != self.initial[path])
        if not (added or removed or changed):
            return None
        return {"changed": changed, "removed": removed, "added": added}

    def restore(self, *, clean: bool) -> bool:
        """Put the outer roots back; ``clean`` says Git confirmed the checkout is the candidate."""
        try:
            problem = self._restore(clean=clean)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            problem = f"cannot restore the outer dependency roots: {exc}"
        if problem is not None:
            self.trusted = False
            self.reason = problem[:300]
            return False
        return True

    def _restore(self, *, clean: bool) -> str | None:
        del clean  # A clean Git status is no content proof; see below.
        current, _roots = _scan_outer_roots(self.root, self.skip)
        added = sorted(path for path in current if path not in self.initial)
        added_set = set(added)
        tops = [path for path in added if posixpath.dirname(path) not in added_set]
        listed = _git_bytes(["ls-files", "-z"], self.root)
        if listed.returncode != 0:
            return "cannot list the checkout's tracked files"
        tracked = {os.fsdecode(name) for name in listed.stdout.split(b"\0") if name}
        if tops:
            for path in tops:
                if any(name == path or name.startswith(path + "/") for name in tracked):
                    return "a tracked file is below an added dependency entry: " + path
            queries = [path + "/" if current[path][0] == "dir" else path for path in tops]
            process = _git_bytes(
                ["check-ignore", "--no-index", "--stdin", "-z", "-v", "-n"],
                self.root,
                b"\0".join(os.fsencode(query) for query in queries) + b"\0",
            )
            verdicts = parse_ignore_verdicts(process.stdout, queries) if process.returncode in (0, 1) else None
            if verdicts is None:
                return "cannot read the ignore rules of the checkout"
            for query, path in zip(queries, tops):
                if not verdicts[query][1] or verdicts[query][1].startswith("!"):
                    return "an entry a check added below a dependency root is not ignored: " + path
            for path in reversed(tops):
                full = os.path.join(self.root, path)
                if current[path][0] == "dir":
                    _remove_tree(full)
                else:
                    os.unlink(full)
        now, _roots = _scan_outer_roots(self.root, self.skip)
        if set(now) != set(self.initial):
            return "the outer dependency roots differ from their initial state"
        settled = dict(self.initial)
        for path, state in now.items():
            before = self.initial[path]
            if state == before:
                continue
            # A file or link the put-back rewrote has a new identity. It is accepted only
            # with proof of its content: the same kind, size and mode and the same sha256
            # as initially (a link: the same target). A clean Git status proves nothing
            # (``assume-unchanged`` hides a rewrite).
            if state[0] == "file" and before[0] == "file" and state[1:3] == before[1:3]:
                initial = self.digests.get(path)
                rewritten = initial is not None and _file_digest(os.path.join(self.root, path)) == initial
            else:
                rewritten = state[0] == "link" and before[0] == "link" and state[1] == before[1]
            if not rewritten:
                return "the outer dependency roots differ from their initial state: " + path
            settled[path] = state
        self.initial = settled
        return None

    def refusal(self) -> str:
        message = (
            "dependency_integrity: the outer dependency roots of this verification could not be put back ("
            + self.reason
            + "); this check was not run"
        )
        return "printf '%s\\n' " + shlex.quote(message) + " >&2; exit 1"


# -- the acceptance eligibility of one derived check's result (section 8) ------------------

# Test-runner summaries that say how many tests ran. Anything else proves nothing.
# Only passed and failed tests executed an assertion; skipped, todo and pending did not.
_SUMMARY_LINES = (
    re.compile(r"^Tests:\s+([^\n]*\d+ total)\s*$", re.M),  # Jest
    re.compile(r"^\s*Tests\s+([^\n]*\(\d+\))\s*$", re.M),  # Vitest
)
_EXECUTED = re.compile(r"(\d+) (passed|failed)\b")
_COUNTERS = (
    re.compile(r"^#\s*(pass|fail)\s+(\d+)\s*$", re.M),  # TAP, node:test
    re.compile("^\\s*\u2139 (pass|fail) (\\d+)\\s*$", re.M),  # node:test spec reporter
)
_MOCHA = re.compile(r"^\s*(\d+) (passing|failing)\b", re.M)


def _executed_tests(row: dict) -> int | None:
    """How many tests the run's own output says executed (passed or failed); ``None`` without a summary."""
    text = "\n".join(str(row.get(stream) or "") for stream in ("stdout_tail", "stderr_tail"))
    for pattern in _SUMMARY_LINES:
        found = pattern.findall(text)
        if found:
            return sum(int(number) for number, _kind in _EXECUTED.findall(found[-1]))
    for pattern in _COUNTERS:
        found = pattern.findall(text)
        if found:
            return sum(int(number) for _kind, number in found)
    counted = _MOCHA.findall(text)
    if counted:
        return sum(int(number) for number, _kind in counted)
    return None


def _acceptance(
    row: dict,
    *,
    launched: bool,
    watched: bool,
    guard_trusted: bool,
    installed: list[str],
    outer_clean: bool,
) -> tuple[bool, str]:
    """Whether one derived check's result can show that handed dependencies reached a real assertion.

    Decided here, before the residue lists are cut to their bound: the check
    started its own program from a watched copy whose guard stayed trusted, it
    changed nothing an install put in place (added, changed or removed; a
    runner's cache elsewhere below the roots is allowed), the outer roots
    neither moved while it ran nor failed to be put back, and its own output
    names a test summary with at least one test. Returns ``(eligible, reason)``
    with a fixed reason label.
    """
    if not launched:
        return False, "not_run"
    if not watched:
        return False, "not_watched"
    if "dependency_prerequisite" in row:
        return False, "dependency_prerequisite"
    if not guard_trusted:
        return False, "guard_untrusted"
    if installed:
        return False, "dependencies_changed"
    if not outer_clean:
        return False, "outer_roots_changed"
    executed = _executed_tests(row)
    if executed is None:
        return False, "no_test_summary"
    if executed <= 0:
        return False, "no_tests_executed"
    return True, "eligible"


def _copy_dependency_file(source: Path, destination: Path, entry: dict) -> None:
    info = os.lstat(source)
    if not stat.S_ISREG(info.st_mode) or info.st_size != entry.get("size"):
        raise ValueError("captured dependency file changed: " + entry["path"])
    digest = hashlib.sha256()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(destination, flags, 0o600)
    with open(source, "rb") as reader, os.fdopen(descriptor, "wb") as writer:
        while True:
            chunk = reader.read(_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            writer.write(chunk)
    if digest.hexdigest() != entry.get("sha256"):
        raise ValueError("captured dependency file changed: " + entry["path"])


def _remove_copied(root: str, roots: list[str]) -> bool:
    """Remove the roots this hand-over created and confirm each one is gone.

    Every root is removed on its own and confirmed absent afterwards; no error
    is ignored. A root that is no longer the real directory the copy created
    (a link or a file put in its place) is not followed and counts as not
    removed. ``False`` means the checkout may still hold part of the copy.
    """
    clean = True
    for relative in roots:
        target = os.path.join(root, relative)
        try:
            if os.path.lexists(target):
                if os.path.islink(target) or not os.path.isdir(target):
                    clean = False
                    continue
                _remove_tree(target)
        except OSError:
            clean = False
        if os.path.lexists(target):
            clean = False
    return clean


def _handoff_status(state: str) -> str:
    """The compatible two-valued ``status`` of a hand-over state."""
    return "materialized" if state in ("materialized", "materialized_watched", "materialized_unwatched") else "skipped"


def _place_link(root: str, destination: str, entry: dict) -> None:
    """Create one captured link, after checking where it leads.

    A link is relative and resolves inside the checkout; only the image-tree
    basis carries links marked ``outside``, absolute ones kept exactly as the
    image had them (the verifier reads the same unpatched path).
    """
    target = entry.get("target")
    relative = entry.get("path")
    if entry.get("outside") is True:
        if not isinstance(target, str) or not os.path.isabs(target):
            raise ValueError("captured dependency link is invalid: " + str(relative))
        os.symlink(target, destination)
        return
    if not isinstance(target, str) or not target or os.path.isabs(target):
        raise ValueError("captured dependency link is invalid: " + str(relative))
    resolved = os.path.realpath(os.path.join(os.path.dirname(destination), target))
    if os.path.commonpath([resolved, root]) != root:
        raise ValueError("captured dependency link leaves the checkout: " + str(relative))
    os.symlink(target, destination)


def _hand_over(input_dir: Path, root: str, manifest: dict, *, blocked: str | None = None) -> dict:
    """Give this checkout its own copy of the dependencies captured for the Work.

    ``manifest`` is the one the wrapper read and authenticated; it is never read
    again here. Only for a candidate whose tracked manifests and lock files are,
    blob for blob and mode for mode, the ones the dependencies were installed
    for: a candidate that changed them gets nothing, because the installed tools
    would not be the locked ones. Destinations must be free, ignored by the
    candidate's own rules and below real directories. ``blocked`` names an
    initial root of the candidate that a captured resolution would search
    first (P5); then nothing is copied. Every file is checked against the
    manifest's size and digest while it is copied; afterwards every
    materialized path must be ignored by a tracked ``.gitignore`` of the
    candidate, asked on the real copied directories (P6). A failure removes
    what was copied and confirms the removal. Nothing outside this checkout is
    written.

    The returned ``state`` is one of ``identity_changed``, ``occupied``,
    ``candidate_resolution_root``, ``copy_failed_clean``, ``copy_failed_dirty``
    or ``materialized``; the caller settles ``materialized`` as watched or
    unwatched.
    """
    started = time.monotonic()
    summary: dict = {"schema": _HANDOFF_SCHEMA, "status": "skipped", "state": "", "reason": "", "roots": []}

    def done(state: str, reason: str = "") -> dict:
        summary.update(
            status=_handoff_status(state),
            state=state,
            reason=reason[:300],
            seconds=round(time.monotonic() - started, 3),
        )
        return summary

    roots = list(manifest["roots"])
    summary["roots"] = roots
    if manifest.get("basis") != _IMAGE_TREE_BASIS and _checkout_identity(
        root, with_mode=_manifest_is_v2(manifest)
    ) != manifest["identity"]:
        return done(
            "identity_changed",
            "the candidate's package manifests or lock files are not the ones the dependencies were installed for",
        )
    for relative in roots:
        parent = root
        for part in relative.split("/")[:-1]:
            parent = os.path.join(parent, part)
            if os.path.islink(parent) or not os.path.isdir(parent):
                return done("occupied", f"dependency destination parent is not a real directory: {relative}")
        if os.path.lexists(os.path.join(root, relative)):
            return done("occupied", f"occupied dependency destination: {relative}")
    if blocked is not None:
        return done(
            "candidate_resolution_root",
            f"the candidate's own dependency root would change a captured resolution: {blocked}",
        )
    # The image-tree basis asks only about what the roots hold, after the copy (P6 below):
    # a directory never shows in `git status`, so it need not be ignored itself.
    for relative in roots if manifest.get("basis") != _IMAGE_TREE_BASIS else ():
        # The root does not exist yet: the trailing slash lets a directory-only rule match it.
        ignored = _git(["check-ignore", "-q", "--no-index", "--", relative + "/"], root).returncode
        if ignored != 0:
            # Nothing has been copied: the destination is confirmed absent above.
            reason = (
                f"dependency root is not ignored by the candidate's rules: {relative}"
                if ignored == 1
                else f"the candidate's ignore rules could not be read: {relative}"
            )
            return done("copy_failed_clean", reason)
    source = input_dir / "roots"
    created: list[str] = []
    files = size = 0
    try:
        for entry in sorted(manifest["entries"], key=lambda item: item["path"]):
            relative = entry["path"]
            destination = os.path.join(root, relative)
            if entry["kind"] == "dir":
                os.mkdir(destination, 0o700)
                if relative in roots:
                    created.append(relative)
            elif entry["kind"] == "file":
                _copy_dependency_file(source / relative, Path(destination), entry)
                files += 1
                size += int(entry["size"])
            else:
                _place_link(root, destination, entry)
        for entry in sorted(manifest["entries"], key=lambda item: item["path"], reverse=True):
            mode = entry.get("mode")
            if entry["kind"] == "link" or isinstance(mode, bool) or not isinstance(mode, int):
                continue
            # Directories stay owner-writable so that Core can remove the checkout.
            os.chmod(os.path.join(root, entry["path"]), (mode | 0o700) if entry["kind"] == "dir" else mode)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if _remove_copied(root, created):
            return done("copy_failed_clean", f"dependency copy failed: {exc}")
        return done("copy_failed_dirty", f"dependency copy failed and its removal was not confirmed: {exc}")
    # P6, now that the copied directories exist: Git reads the rule files inside them too.
    try:
        problem = _candidate_ignore_problem(
            root, manifest["entries"], files_only=manifest.get("basis") == _IMAGE_TREE_BASIS
        )
    except (OSError, subprocess.SubprocessError) as exc:
        problem = f"not_ignored_by_candidate: the candidate's ignore rules could not be read: {exc}"
    if problem is not None:
        if _remove_copied(root, created):
            return done("copy_failed_clean", problem)
        return done("copy_failed_dirty", problem + "; the copy's removal was not confirmed")
    summary.update(files=files, bytes=size)
    return done("materialized")


def _handed_roots_intact(root: str, roots: list[str]) -> str | None:
    """The v1 check after a hand-over: every copied root is a real directory below real directories."""
    for relative in roots:
        current = root
        for part in relative.split("/"):
            current = os.path.join(current, part)
            try:
                info = os.lstat(current)
            except OSError:
                return f"copied dependency root is missing: {relative}"
            if not stat.S_ISDIR(info.st_mode):
                return f"copied dependency root or its parent is not a real directory: {relative}"
    return None


def _receive_dependencies(
    dependency_input: Path,
    digest: object,
    root: str,
    checkout: dict | None,
    outer: "_OuterRoots | None | object" = _OBSERVE_OUTER,
) -> tuple[dict, dict | None, "_DependencyGuard | None"]:
    """Authenticate the captured input, hand it over and settle the hand-over state.

    Returns the ``dependency_handoff`` record, the authenticated manifest (or
    ``None`` when it could not be authenticated) and the guard watching the
    copy. The manifest is read once, here; ``_hand_over`` and the guard get the
    parsed object. States in ``_REFUSING_HANDOFF_STATES`` mean no check of this
    observation may start. ``outer`` is the initial state of the checkout's own
    outer ``node_modules`` (P5), taken after it was sealed and before anything
    is copied (observed here when not given); ``None`` means it could not be
    taken, and then there is no trusted starting state either.
    """
    started = time.monotonic()

    def record(state: str, reason: str, roots: list | None = None, **extra) -> dict:
        return {
            "schema": _HANDOFF_SCHEMA,
            "status": _handoff_status(state),
            "state": state,
            "reason": reason[:300],
            "roots": list(roots or []),
            **extra,
            "seconds": round(time.monotonic() - started, 3),
        }

    try:
        manifest = _load_dependency_manifest(dependency_input, digest)
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return record("capture_invalid", f"captured dependency manifest cannot be authenticated: {exc}"), None, None
    roots = list(manifest["roots"])
    if outer is _OBSERVE_OUTER:
        outer = _observe_outer_roots(root) if checkout is not None else None
    if checkout is None or outer is None:
        # Without a sealed checkout there is no trusted starting state to hand over into.
        reason = (
            "the verification checkout is not a sealed checkout of the candidate"
            if checkout is None
            else "the initial state of the checkout's own dependency roots could not be recorded"
        )
        return record("unsealed", reason, roots), manifest, None
    # P5, first class: a root the candidate committed. One the copy would occupy is
    # ``occupied`` below; one a captured resolution searches first blocks the copy.
    blocked = None
    others = sorted(item for item in outer.initial_roots if item not in roots)
    # The image-tree basis hands over what the verifier runs with: the candidate's own
    # node_modules is part of the delivered patch there as here, so none blocks the copy.
    if others and manifest.get("basis") != _IMAGE_TREE_BASIS:
        searched = resolution_roots(manifest)
        commands = command_resolution_roots(root, manifest) if searched is not None else None
        # Undecided command lookups: every candidate root counts as searched.
        searched = None if commands is None else searched | commands
        blocked = next((item for item in others if searched is None or item in searched), None)
    try:
        handoff = _hand_over(dependency_input, root, manifest, blocked=blocked)
    except (OSError, subprocess.SubprocessError) as exc:
        # Raised before or around the copy: whether anything is left decides the state.
        left = [relative for relative in roots if os.path.lexists(os.path.join(root, relative))]
        state = "copy_failed_dirty" if left else "copy_failed_clean"
        return record(state, f"dependency hand-over failed: {exc}", roots), manifest, None
    if handoff.get("state") != "materialized":
        return handoff, manifest, None
    problem = _handed_roots_intact(root, roots)
    if problem is None:
        # P2: the complete copy is what the manifest expects, wherever it is consumed.
        problem = verify_expected_layout(root, manifest)
    guard = None
    if problem is None:
        try:
            guard = _DependencyGuard(dependency_input, root, manifest)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Without its identity the copy cannot be vouched for between checks.
            problem = f"copied dependencies cannot be watched: {exc}"
    if problem is not None:
        handoff.update(status="materialized", state="materialized_unwatched", watched=False, reason=problem[:300])
        return handoff, manifest, None
    handoff.update(state="materialized_watched", watched=True)
    return handoff, manifest, guard


def _collection_refusal(handoff: dict) -> str:
    """The command every check of a refused observation runs instead of its own."""
    message = (
        "dependency_integrity: the captured project dependencies could not be handed to this verification ("
        + str(handoff.get("state"))
        + ": "
        + str(handoff.get("reason") or "")
        + "); this check was not run"
    )
    return "printf '%s\\n' " + shlex.quote(message) + " >&2; exit 1"


def _project_json(root: str, name: str) -> dict:
    """One of the candidate's own JSON files at the checkout root, within the manifest read bound."""
    path = os.path.join(root, name)
    try:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > _DEPENDENCY_MANIFEST_BYTES:
            return {}
        value = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _entry_state(path: str) -> tuple | None:
    """The lstat identity of one copied entry; None when nothing is there."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("unreadable", exc.errno)
    if stat.S_ISLNK(info.st_mode):
        try:
            target = os.readlink(path)
        except OSError:
            target = None
        return ("link", info.st_ino, info.st_ctime_ns, target)
    if stat.S_ISDIR(info.st_mode):
        return ("dir", info.st_ino, stat.S_IMODE(info.st_mode), info.st_mtime_ns, info.st_ctime_ns)
    kind = "file" if stat.S_ISREG(info.st_mode) else "other"
    return (kind, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, stat.S_IMODE(info.st_mode))


def _same_entry(before: tuple | None, now: tuple | None) -> bool:
    if before is None or now is None or before[0] != now[0]:
        return before == now
    # A directory is the same directory while its inode and mode are; its times say
    # only that its entries changed, which the listing settles.
    return before[:3] == now[:3] if before[0] == "dir" else before == now


def _remove_tree(path: str) -> None:
    """Remove a real directory inside the checkout; links in it are removed, never followed."""
    os.chmod(path, 0o700)
    for directory, names, _files in os.walk(path):
        for name in names:
            child = os.path.join(directory, name)
            if not os.path.islink(child):
                os.chmod(child, 0o700)
    shutil.rmtree(path)


class _DependencyGuard:
    """Keep one verification's copied dependencies at what the controller captured.

    The identity of every copied entry is taken once, right after ``_hand_over``.
    Changing a file's content or metadata gives it a new ctime, which no ordinary
    write can set back; replacing an entry gives it a new inode; adding or removing
    an entry gives its directory a new mtime. So between checks one lstat per copied
    entry finds what a check changed, and only directories whose times moved are
    listed. Changed and removed entries are copied again from the capture with the
    manifest's size and digest, entries a check added are removed. Nothing is
    followed through a link and nothing outside the copied roots is written. When the
    copy cannot be put back, the guard stops vouching for it and later derived
    checks are not run.
    """

    def __init__(self, input_dir: Path, root: str, manifest: dict) -> None:
        self.source = input_dir / "roots"
        self.root = root
        self.manifest = manifest
        self.entries = {str(entry["path"]): entry for entry in manifest["entries"]}
        self.children: dict[str, set[str]] = {
            path: set() for path, entry in self.entries.items() if entry["kind"] == "dir"
        }
        for path in self.entries:
            parent, _separator, name = path.rpartition("/")
            if parent in self.children:
                self.children[parent].add(name)
        self.trusted = True
        self.reason = ""
        self.baseline = self._snapshot()
        if any(_entry_state(self._path(path)) is None for path in manifest["roots"]):
            raise ValueError("a copied dependency root is missing")

    def _path(self, relative: str) -> str:
        return os.path.join(self.root, relative)

    def _real_parents(self, relative: str) -> bool:
        """Whether every directory between the checkout and ``relative`` is a real directory."""
        parts = relative.split("/")[:-1]
        current = self.root
        for part in parts:
            current = os.path.join(current, part)
            try:
                if not stat.S_ISDIR(os.lstat(current).st_mode):
                    return False
            except OSError:
                return False
        return True

    def _snapshot(self) -> dict[str, tuple | None]:
        states: dict[str, tuple | None] = {}
        gone: set[str] = set()
        # Sorted: a directory is seen before what is below it, and nothing below a
        # directory that is no longer a real directory is looked up through it.
        for path in sorted(self.entries):
            if path.rpartition("/")[0] in gone:
                states[path] = None
                gone.add(path)
                continue
            state = _entry_state(self._path(path))
            states[path] = state
            if self.entries[path]["kind"] == "dir" and (state is None or state[0] != "dir"):
                gone.add(path)
        return states

    def changes(self) -> dict[str, list[str]] | None:
        """What differs from the captured copy now: changed, removed and added entries."""
        current = self._snapshot()
        changed: list[str] = []
        removed: list[str] = []
        added: list[str] = []
        for path, before in self.baseline.items():
            now = current[path]
            if now is None:
                removed.append(path)
                continue
            if not _same_entry(before, now):
                changed.append(path)
            if self.entries[path]["kind"] == "dir" and now[0] == "dir" and (
                before is None or before[3:] != now[3:] or not _same_entry(before, now)
            ):
                try:
                    names = set(os.listdir(self._path(path)))
                except OSError:
                    if path not in changed:
                        changed.append(path)
                    continue
                added.extend(path + "/" + name for name in sorted(names - self.children[path]))
        if not (changed or removed or added):
            return None
        return {"changed": sorted(changed), "removed": sorted(removed), "added": sorted(added)}

    def restore(self, found: dict[str, list[str]]) -> bool:
        """Put the copy back to the capture; False (and no further checks) when it cannot be."""
        try:
            self._restore(found)
            left = self.changes()
            if left is None:
                # P2 again on what was put back: the same check as right after the hand-over.
                unexpected = verify_expected_layout(self.root, self.manifest)
                if unexpected is not None:
                    left = {"unexpected": [unexpected]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            left, error = {"unrestored": ["?"]}, exc
        else:
            error = None
        if left is not None:
            self.trusted = False
            first = next((paths[0] for paths in left.values() if paths), "?")
            self.reason = f"could not restore {first}" + (f": {error}" if error is not None else "")
            self.reason = self.reason[:300]
            return False
        return True

    def _restore(self, found: dict[str, list[str]]) -> None:
        # A directory a check made inaccessible is opened again first, top-down.
        for path in sorted(self.entries):
            if self.entries[path]["kind"] == "dir" and self._real_parents(path):
                info = os.lstat(self._path(path)) if os.path.lexists(self._path(path)) else None
                if info is not None and stat.S_ISDIR(info.st_mode) and (info.st_mode & 0o700) != 0o700:
                    os.chmod(self._path(path), stat.S_IMODE(info.st_mode) | 0o700)
        found = self.changes() or {"changed": [], "removed": [], "added": []}
        replace = set(found["removed"])
        modes: set[str] = set()
        for path in found["changed"]:
            if self.entries[path]["kind"] != "dir":
                replace.add(path)
                continue
            state = _entry_state(self._path(path))
            if state is not None and state[0] == "dir" and self._real_parents(path):
                modes.add(path)
                continue
            # Not a directory any more: it goes, with everything the capture has below it.
            replace.add(path)
            replace.update(entry for entry in self.entries if entry.startswith(path + "/"))
        for path in sorted(replace | set(found["added"])):
            if not self._real_parents(path):
                continue  # it goes with the ancestor that replaced its directory
            full = self._path(path)
            try:
                info = os.lstat(full)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                _remove_tree(full)
            else:
                os.unlink(full)
        for path in sorted(replace):
            entry = self.entries[path]
            full = self._path(path)
            if not self._real_parents(path):
                raise ValueError("dependency destination parent is not a real directory: " + path)
            if entry["kind"] == "dir":
                os.mkdir(full, 0o700)
            elif entry["kind"] == "file":
                _copy_dependency_file(self.source / path, Path(full), entry)
            else:
                _place_link(self.root, full, entry)
        for path in sorted(replace | modes, reverse=True):
            entry = self.entries[path]
            mode = entry.get("mode")
            if entry["kind"] == "link" or isinstance(mode, bool) or not isinstance(mode, int):
                continue
            os.chmod(self._path(path), (mode | 0o700) if entry["kind"] == "dir" else mode)
        # What was put back is the new identity of the copy.
        self.baseline = self._snapshot()
        for path, entry in self.entries.items():
            state = self.baseline[path]
            if state is None or state[0] != entry["kind"]:
                raise ValueError("dependency entry was not restored: " + path)
            if entry["kind"] == "file" and state[2] != entry.get("size"):
                raise ValueError("dependency file was not restored: " + path)
            if entry["kind"] == "link" and state[3] != entry.get("target"):
                raise ValueError("dependency link was not restored: " + path)
        touched = {path.rpartition("/")[0] for path in replace | set(found["added"])} | replace
        for path in sorted(touched & set(self.children)):
            if set(os.listdir(self._path(path))) != self.children[path]:
                raise ValueError("dependency directory was not restored: " + path)

    def refusal(self) -> str:
        """The command a derived check runs instead when the copy is no longer the capture."""
        message = (
            "dependency_integrity: the copied project dependencies of this verification are no longer the "
            "captured ones (" + self.reason + "); this check was not run"
        )
        return "printf '%s\\n' " + shlex.quote(message) + " >&2; exit 1"


def _residue_paths(paths: list[str]) -> list[str]:
    return [path[:300] for path in paths[:_RESIDUE_ENTRIES]]


def _sealed_now(checkout: dict | None) -> bool:
    """Whether this directory is, at this moment, a clean checkout of the sealed candidate."""
    if checkout is None:
        return False
    try:
        return _link_intact(checkout) and _checkout_state(checkout) == ([], True)
    except (OSError, subprocess.SubprocessError):
        return False


def _field_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogateescape")).hexdigest()


def _check_environment() -> tuple[dict[str, str], dict]:
    """The configuration every derived check is launched with, and its receipt.

    This one entry point builds it for whichever observation is running, so the
    same command on a candidate and on the frozen baseline is launched the same
    way: what the verifier supplied (including its per-run ``PACT_*``
    artifacts), less the variables whose names say they are credentials and the
    ones that would point a check's Git at another repository or index. Git
    reads its ``GIT_CONFIG_*`` entries as one unit, so that family is delivered
    whole rather than split by a name rule.

    The receipt is what makes two launches comparable, and it is bounded to what
    is safe to keep: a digest of the names delivered, how many were withheld,
    the digest of each *listed* configuration field (non-secret by what it is,
    and decisive for how a command starts), the configuration keys Git was given
    by name, and the per-run roles after this run checked each value is the
    artifact it is using. No credential value is read, no value outside the
    listed fields is read, and the environment as a whole is never digested.
    This process does not change its own environment, which other workers of the
    same controller share: the restricted configuration is handed to the check's
    subprocess alone.
    """
    delivered: dict[str, str] = {}
    withheld = {"credential_named": 0, "git_redirect": 0}
    for name, value in os.environ.items():
        if _GIT_CONFIG_ENTRY.match(name):
            delivered[name] = value
        elif _SECRET_NAME.search(name):
            withheld["credential_named"] += 1
        elif name in _GIT_REDIRECTS:
            withheld["git_redirect"] += 1
        else:
            delivered[name] = value
    configuration = {
        name: _field_digest(delivered[name]) for name in _CONFIGURATION_FIELDS if name in delivered
    }
    role_of: dict[str, str] = {}
    bound = True
    for name, role, predicate in _ROLE_CHECKS:
        value = delivered.get(name)
        if isinstance(value, str) and value and predicate(value):
            role_of[name] = role
        else:
            # A required per-run artifact this run cannot bind to what it uses.
            role_of[name] = "unknown"
            bound = False
    count = delivered.get("GIT_CONFIG_COUNT")
    keys = [
        delivered[f"GIT_CONFIG_KEY_{number}"]
        for number in range(int(count) if isinstance(count, str) and count.isdigit() else 0)
        if f"GIT_CONFIG_KEY_{number}" in delivered
    ]
    own = {name for name, _role, _predicate in _ROLE_CHECKS} | _SHELL_SUPPLIED
    receipt = {
        "schema": _LAUNCH_SCHEMA,
        "entry": "jiuwenswarm.lh.check_prerequisites",
        "runner": "pact-core/check-runner",
        "scope": _LAUNCH_SCOPE,
        "environment_sha256": hashlib.sha256(
            json.dumps(sorted(delivered), separators=(",", ":"), ensure_ascii=True).encode()
        ).hexdigest(),
        # One digest of the configuration actually delivered, so that a changed
        # value of a variable this file does not list -- a project's own service
        # address, a flag -- is a difference too. The variables whose names say
        # they are credentials were withheld above and are not in it; the
        # verifier's per-run artifacts and what the shell sets from the start
        # directory are not either, because their values are that run's own and
        # are compared by role and by the start-directory witness instead. No
        # value is recorded, here or anywhere else in the receipt.
        "delivered_sha256": hashlib.sha256(
            json.dumps(
                sorted((name, value) for name, value in delivered.items() if name not in own),
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode()
        ).hexdigest(),
        "environment_count": len(delivered),
        "withheld": withheld,
        "configuration": configuration,
        "configuration_absent": [name for name in _CONFIGURATION_FIELDS if name not in delivered],
        "git_config_keys": keys,
        "roles": role_of,
        "roles_bound": bound,
        "unlisted_count": sum(
            1
            for name in delivered
            if name not in _CONFIGURATION_FIELDS
            and not _GIT_CONFIG_ENTRY.match(name)
            and name not in {role for role, _kind, _predicate in _ROLE_CHECKS}
        ),
    }
    return delivered, receipt


def _launch_receipt(receipt: dict, root: str, sealed: bool, candidate: object, supplied_ahead: int) -> dict:
    """The receipt of one check's own launch, taken where that check starts.

    ``sealed`` is this check's own witness, not the state the run began in: a
    checkout a previous check left changed, and that could not be put back, is
    not sealed for the next one.
    """
    return {
        **receipt,
        "cwd": root,
        "cwd_sealed": bool(sealed),
        "checkout_commit": candidate if isinstance(candidate, str) else None,
        "supplied_ahead": supplied_ahead,
        # Recorded only where the check's own program was started.
        "process_started": True,
    }


def _declared_tools(root: str, manifest: dict | None) -> frozenset[str]:
    """Executables the project's dependencies provide: captured ``.bin`` entries and npm lock bins."""
    names: set[str] = set()
    for entry in (manifest or {}).get("entries", ()):
        path = entry.get("path", "") if isinstance(entry, dict) else ""
        parent, _separator, name = path.rpartition("/")
        if parent.endswith("node_modules/.bin") and name:
            names.add(name)
    for lock in _NPM_LOCKS:
        packages = _project_json(root, lock).get("packages", {})
        for key, value in packages.items() if isinstance(packages, dict) else ():
            # The project's own executables are what its author has to write.
            bins = value.get("bin") if key and isinstance(value, dict) else None
            if isinstance(bins, dict):
                names.update(name for name in bins if isinstance(name, str))
    return frozenset(names)


def _install_location(path: object) -> bool:
    """A checkout-relative directory where an npm install puts one package (``.../node_modules/[@scope/]name``)."""
    if not _safe_relative(path):
        return False
    parts = path.split("/")
    if "node_modules" not in parts:
        return False
    last = len(parts) - 1 - parts[::-1].index("node_modules")
    return _PACKAGE_NAME.fullmatch("/".join(parts[last + 1 :])) is not None


def _declared_packages(root: str, manifest: dict | None) -> frozenset[str]:
    """Where an install puts the packages the project declares, relative to the checkout.

    The candidate's npm lock files name every install location; its root
    ``package.json`` names the direct dependencies of a project without one; the
    captured manifest names what the original workspace had installed.
    """
    locations: set[str] = set()
    for lock in _NPM_LOCKS:
        document = _project_json(root, lock)
        packages, dependencies = document.get("packages"), document.get("dependencies")
        if isinstance(packages, dict):
            locations.update(key for key in packages if _install_location(key))
        elif isinstance(dependencies, dict):
            # lockfileVersion 1 lists the top level by package name.
            locations.update("node_modules/" + name for name in dependencies if isinstance(name, str))
    package = _project_json(root, "package.json")
    for field in ("dependencies", "devDependencies", "optionalDependencies"):
        names = package.get(field)
        if isinstance(names, dict):
            locations.update("node_modules/" + name for name in names if isinstance(name, str))
    roots = [
        item for item in (manifest or {}).get("roots", ()) if isinstance(item, str) and item.endswith("node_modules")
    ]
    for entry in (manifest or {}).get("entries", ()):
        path = entry.get("path") if isinstance(entry, dict) else None
        if isinstance(path, str) and any(path.startswith(item + "/") for item in roots):
            locations.add(path)
    return frozenset(location for location in locations if _install_location(location))


def _tool_directories(manifest: dict | None) -> tuple[str, ...]:
    """Checkout-relative ``.bin`` directories that can provide a declared tool."""
    directories = {"node_modules/.bin"}
    for relative in (manifest or {}).get("roots", ()):
        if isinstance(relative, str) and relative.rsplit("/", 1)[-1] == "node_modules":
            directories.add(relative + "/.bin")
    return tuple(sorted(directories))


def _installed_entries(paths: list[str], packages: frozenset[str], directories: tuple[str, ...]) -> list[str]:
    """The copied entries among ``paths`` that an install of the project's dependencies put in place.

    A check runs the project's tools from what an install put in place: the files inside
    the install location of a declared package and the ``.bin`` entries that start them.
    Anything else under the copied roots, such as the results a test runner keeps there
    between runs or a package manager's own records, is state the tools write while they
    run. Without a declared package the two cannot be told apart, and every entry counts.
    """
    if not packages:
        return list(paths)
    installed = []
    for path in paths:
        if path in directories or path.rpartition("/")[0] in directories:
            installed.append(path)
            continue
        parts = path.split("/")
        last = len(parts) - 1 - parts[::-1].index("node_modules") if "node_modules" in parts else -1
        if 0 <= last < len(parts) - 1:
            child = parts[last + 1]
            if child.startswith(".") and child != ".bin":
                # A dot-entry at any node_modules level: a runner's cache, not an install.
                continue
            if last + 2 == len(parts) and not child.startswith("@"):
                # A file or link directly in node_modules (x.js beside x/) can shadow a package.
                installed.append(path)
                continue
        # The entry itself or one of its directories is an install location.
        location = path
        while location and location not in packages:
            location = location.rpartition("/")[0]
        if location:
            installed.append(path)
    return installed


def _missing_tools(root: str, names: list[str], directories: tuple[str, ...]) -> list[str]:
    """The names no ``.bin`` directory of the checkout provides; a dangling link provides nothing."""
    return [
        name
        for name in names
        if not any(os.path.exists(os.path.join(root, directory, name)) for directory in directories)
    ]


def _usable_tools(root: str, names: list[str], directories: tuple[str, ...]) -> list[str]:
    """The declared tools this checkout can start right now, resolved as a shell resolves them.

    The entry of a tool directory is followed through whatever it links to, and
    what it ends at has to be a file this user can execute: a dangling link, a
    directory and a file without its mode back provide nothing. Measured in the
    checkout itself, because no path of a restored entry can say it -- another
    package's file of the same name is not the program a name starts, and a
    restored link whose target is still gone starts nothing either.
    """
    usable = []
    for name in names:
        for directory in directories:
            path = os.path.join(root, directory, name)
            try:
                if os.path.isfile(path) and os.access(path, os.X_OK):
                    usable.append(name)
                    break
            except OSError:
                continue
    return usable[:_RESTORED_TOOLS]


def _command_texts(command: str, root: str) -> list[str]:
    """A command and the text of each package script it runs through a package runner."""
    tokens = _TOKEN.findall(command)
    texts = [command]
    if any(token.rsplit("/", 1)[-1] in _PACKAGE_RUNNERS for token in tokens):
        try:
            scripts = json.loads(Path(root, "package.json").read_bytes()).get("scripts", {})
        except (OSError, ValueError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict):
            texts.extend(scripts[token] for token in tokens if isinstance(scripts.get(token), str))
    return texts


def _named_project_tools(command: str, root: str, declared: frozenset[str]) -> list[str]:
    """Declared tools a command names, directly or through the package script it runs."""
    if not declared:
        return []
    named = {token.rsplit("/", 1)[-1] for text in _command_texts(command, root) for token in _TOKEN.findall(text)}
    return sorted(named & declared)


def _named_dependency_paths(command: str, root: str, packages: frozenset[str]) -> list[str]:
    """Files inside a declared package's install location that a command names by their path.

    Only a path relative to the directory the check starts in counts: one
    written from another directory or through a variable is not resolved.
    """
    found: list[str] = []
    if not packages:
        return found
    for text in _command_texts(command, root):
        for token in _TOKEN.findall(text):
            path = token
            while path.startswith("./"):
                path = path[2:]
            if (
                _safe_relative(path)
                and path not in found
                and any(path == location or path.startswith(location + "/") for location in packages)
            ):
                found.append(path)
    return found


def _respelled_dependency_paths(command: str, root: str, packages: frozenset[str]) -> list[str]:
    """Files inside a declared package's install location that a command reaches after a prefix.

    ``"$PWD/node_modules/pkg/bin/x.js"``, ``"$(pwd)/..."`` or ``"$dir/..."`` name such a
    file under a directory the shell supplies, which the wrapper does not resolve. Each is
    returned relative to the checkout; whether the run looked for it there is read from the
    run's own record (``_launch_record``). A word that names an existing file as it is
    written runs that file and is not returned.
    """
    found: list[str] = []
    if not packages:
        return found
    for text in _command_texts(command, root):
        for token in _TOKEN.findall(text):
            word = token
            while word.startswith("./"):
                word = word[2:]
            if _safe_relative(word) and any(word == item or word.startswith(item + "/") for item in packages):
                # A path from the start directory: ``_named_dependency_paths`` decides it.
                continue
            for start in range(1, len(word)):
                path = word[start:]
                if word[start - 1] != "/" or not _safe_relative(path):
                    continue
                if any(path == item or path.startswith(item + "/") for item in packages):
                    literal = word if word.startswith("/") else os.path.join(root, word)
                    if path not in found and not os.path.exists(literal):
                        found.append(path)
                    break
    return found


# An absolute path a process printed, up to the next blank, quote or bracket; the
# ``:line:column`` of a stack frame and a closing colon are not part of it.
_PRINTED_PATH = re.compile(r"(?<![\w.~@+%-])/[^\s'\"`<>|;,()\[\]{}]+")
_PRINTED_POSITION = re.compile(r"(?::\d+)*:?\Z")


def _launch_record(root: str, path: str, row: dict) -> str | None:
    """What a failed run printed about the checkout-relative dependency file ``path``.

    ``"missing"`` when it names the checkout's own copy, which is not there, and no copy
    that is: the run looked for the program where only an install could have put it.
    ``None`` when it names a copy that exists: the program was there, and it ran.
    ``"unconfirmed"`` when it names no copy, or only copies elsewhere that are not there.
    """
    printed = []
    for stream in ("stdout_tail", "stderr_tail"):
        text = row.get(stream)
        for match in _PRINTED_PATH.finditer(text if isinstance(text, str) else ""):
            copy = os.path.normpath(_PRINTED_POSITION.sub("", match.group(0)))
            if copy.endswith("/" + path):
                printed.append(copy)
    if any(os.path.exists(copy) for copy in printed):
        return None
    own = os.path.realpath(os.path.join(root, path))
    if any(os.path.realpath(copy) == own for copy in printed):
        return "missing"
    return "unconfirmed"


def _uninstalled_programs(root: str, paths: list[str]) -> list[str]:
    """Named dependency files the checkout lacks where only an install could have put them.

    A file the check put in place itself is there now. A path that resolves, through
    an installed link, into the project's own files, or a location the candidate's
    ignore rules do not keep out of its commits, is something the candidate could
    have to deliver: neither is counted.
    """
    missing = []
    for path in paths:
        target = os.path.join(root, path)
        if os.path.exists(target):
            continue
        resolved = os.path.relpath(os.path.realpath(target), root)
        if not _safe_relative(resolved):
            continue
        if _git(["check-ignore", "-q", "--no-index", "--", resolved], root).returncode == 0:
            missing.append(path)
    return missing


def _leading_tool(script, errexit):
    first = _FIRST_TOOL.match(script)
    if not first or first["tool"] not in _TOOLS:
        return None
    # A fallback, pipeline or command substitution may run the product
    # despite a missing tool. Require simple literal arguments and, for a
    # sequence, an unconditional leading errexit prologue.
    tail = re.split(r"([;\n])", script[first.end() :].rstrip(), maxsplit=1)
    if len(tail) > 1 and not errexit and "e" not in (first["flags"] or ""):
        return None
    if not re.fullmatch(r"(?:[ \t]+[-a-zA-Z0-9_./+:=]+)*(?:[ \t]*>/dev/null)?[ \t]*", tail[0]):
        return None
    return first["tool"]


def _observed_shell(command, opened):
    script = command.lstrip()
    # Only literal shell invocations are eligible for an inner-shell probe.
    nested = re.fullmatch(r"(?:exec )?(/bin/bash|bash) (-l?c) '([^']*)'\s*", script, re.S)
    if nested:
        binary, mode, script = nested.groups()
        if binary == "bash" and os.path.realpath(shutil.which(binary) or "") != os.path.realpath("/bin/bash"):
            return command, ()

    probes = []
    strict = _PIPEFAIL.match(script)
    if strict:
        probes.append(("shell_option", "pipefail", "(set -o pipefail) 2>/dev/null"))
    tool = _leading_tool(script[strict.end() :].lstrip() if strict else script, strict and "e" in strict["flags"])
    if tool:
        probes.append(("tool_lookup", tool, "command -v " + tool + " >/dev/null 2>&1"))
    temp = _TMP.search(script.split("<<", 1)[0])
    if temp and ".." not in Path(temp[1]).parts:
        probes.append(("temp_directory", temp[1], "test -d " + shlex.quote(temp[1])))
    if not probes:
        return command, ()
    marker = tempfile.TemporaryFile()
    fd = marker.fileno()
    if fd > 9 and nested is None:
        # Plain POSIX sh guarantees redirection only through descriptor 9.
        # No lookup evidence is preferable to changing the shell semantics.
        marker.close()
        return command, ()
    # The original shell (including its login files) starts exactly once.
    # Only the trusted prologue can write this private descriptor. Close it
    # before the registered command or any candidate code starts.
    # Evaluate reachable prerequisites in execution order, so an unsupported
    # prologue wins over a missing directory used by a later command.
    clauses = [f"! {predicate}; then printf {i} >&{fd};" for i, (_, _, predicate) in enumerate(probes)]
    prefix = "if " + " elif ".join(clauses) + f" fi; exec {fd}>&-; "
    if nested:
        binary, mode, _script = nested.groups()
        wrapped = shlex.join(["exec", binary, mode, prefix + script])
    else:
        wrapped = prefix + script
    opened.append((probes, marker))
    return wrapped, (fd,)


# Reading a command without running it takes the shell no time; this only bounds a stuck process.
_READ_SECONDS = 10


def _read_by(command):
    """The shell that reads ``command`` when the runner starts it, and the text that shell reads.

    Core's runner hands every command to ``/bin/sh -c``. The suite registers a script that
    declares Bash as exactly ``exec <bash> [options] -c <script>``: that line always reads,
    and the script is what Bash reads.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        return "/bin/sh", command
    if (
        len(words) in (4, 5)
        and words[0] == "exec"
        and os.path.isabs(words[1])
        and os.path.basename(words[1]) == "bash"
        and words[-2] == "-c"
        and shlex.join(words) == command
    ):
        return words[1], words[-1]
    return "/bin/sh", command


def _unreadable(command, popen):
    """What the shell that runs ``command`` reports when it only reads it (``-n``) and refuses it.

    Reading executes nothing. ``None`` when the shell reads the text, or when its reading
    could not be observed.
    """
    shell, text = _read_by(command)
    try:
        process = popen(
            [shell, "-n", "-c", text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
    except OSError:
        return None
    try:
        _, stderr = process.communicate(timeout=_READ_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return None
    lines = stderr.decode("utf-8", "replace").strip().splitlines()
    if process.returncode == 0 or not lines:
        return None
    return {"shell": shell, "exit_code": process.returncode, "diagnostic": lines[0].strip()}


def _shell_syntax(row, refused):
    """The witness that a failed derived check ended where its shell stopped reading the command.

    It holds when the run ended with the status the same shell gave the same text when it
    only read it, and printed the same diagnostic: the run never reached what the command
    was written to assert, and nothing in the candidate changes that text.
    """
    stderr = row.get("stderr_tail")
    if (
        refused is None
        or row.get("source") != "derived"
        or row.get("status") != "failed"
        or type(row.get("exit_code")) is not int
        or row["exit_code"] != refused["exit_code"]
        or not isinstance(stderr, str)
        or refused["diagnostic"] not in stderr
    ):
        return None
    return {"kind": "shell_syntax", "value": refused["shell"], "diagnostic": refused["diagnostic"][:300]}


def _record_completed_check(payload, manifest, index, observation):
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != "pact-runtime/check-results/v1"
        or payload.get("candidate") != manifest["candidate"]
        or payload.get("checks_fingerprint") != manifest["checks_fingerprint"]
    ):
        return index
    rows = payload.get("results")
    if not isinstance(rows, list) or len(rows) != index + 1 or index >= len(manifest["checks"]):
        return index
    row = rows[index]
    registered = manifest["checks"][index]
    identity = ("name", "source", "command", "fingerprint")
    if not isinstance(row, dict) or any(row.get(k) != registered.get(k) for k in identity):
        return index
    code, stderr = row.get("exit_code"), row.get("stderr_tail")
    if (
        observation
        and isinstance(observation[0], dict)
        and row.get("status") == "failed"
        and row["source"] == "derived"
        and type(code) is int
        and isinstance(stderr, str)
    ):
        proof = observation[0]
        kind, value = proof["kind"], proof["value"]
        if (
            (kind == "shell_option" and code == 2 and value in stderr)
            or (kind == "tool_lookup" and code == 127 and value in stderr)
            or (kind == "temp_directory" and "ENOENT" in stderr and "mkdtemp" in stderr and value + "/" in stderr)
        ):
            row["method_prerequisite"] = proof
    # Core may publish a null exit code without launching a child (e.g. a
    # changed definition). Always advance this *slot*, even on duplicate commands.
    return index + 1


def run_observed(
    runner: Path,
    manifest_path: Path,
    manifest_digest: str,
    dependency_input: Path | None = None,
    dependency_digest: str | None = None,
):
    raw = manifest_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest_digest:
        raise SystemExit("check_manifest_changed")
    manifest = json.loads(raw)
    checks = manifest["checks"]
    index = 0
    observation = []
    checkout = None
    if any(check.get("source") == "derived" for check in checks):
        # Also the witness that the checks of this run start in a clean
        # disposable checkout of the commit the manifest names, which is what
        # makes two observations of one command comparable.
        try:
            checkout = _sealed_checkout(manifest.get("candidate"))
        except (OSError, subprocess.SubprocessError):
            checkout = None
    root = os.path.realpath(os.getcwd())
    check_environment, launch_receipt = _check_environment()
    supplied_ahead = [
        sum(1 for check in checks[:position] if check.get("source") != "derived")
        for position in range(len(checks))
    ]
    # The launch receipt of each check whose own program this entry started.
    launched: dict[int, dict] = {}
    handoff = None
    dependencies = None
    derived = any(check.get("source") == "derived" for check in checks)
    guard = None
    # Set when the hand-over ended in a state no check may run after: every check
    # of this observation, supplied or derived, then runs the refusal instead.
    collection_refusal: str | None = None
    # P5: the checkout's own outer node_modules, recorded after it was sealed and
    # before anything is copied. Set when they cannot be put back: every later
    # command of the observation then runs this refusal instead.
    outer: _OuterRoots | None = None
    # One irreversible state for the whole observation: once any scan, removal,
    # restore or confirmation fails, every later command -- supplied or derived --
    # runs this refusal instead of its own.
    integrity_refusal: str | None = None
    integrity_reason = ""
    if derived and dependency_input is not None:
        if checkout is not None:
            outer = _observe_outer_roots(root)
        # The one read of the captured manifest: authenticated against the digest
        # the controller holds, then handed to the copy and the guard as an object.
        handoff, dependencies, guard = _receive_dependencies(
            dependency_input, dependency_digest, root, checkout, outer
        )
        if handoff.get("state") in _REFUSING_HANDOFF_STATES:
            collection_refusal = _collection_refusal(handoff)
    if outer is not None and (handoff or {}).get("state") == "materialized_watched":
        # Only a watched copy has resolutions to protect; its own roots are the guard's.
        outer.skip = set((handoff or {}).get("roots") or [])
    else:
        outer = None
    # The handed workspace commands' bytes, as the sealed candidate has them now.
    commands = workspace_commands(root, dependencies) if guard is not None else {}
    try:
        declared = _declared_tools(root, dependencies) if derived else frozenset()
        packages = _declared_packages(root, dependencies) if derived else frozenset()
    except (OSError, ValueError):
        declared = packages = frozenset()
    tool_directories = _tool_directories(dependencies)
    # What a derived check names of the project's dependencies that its checkout does not
    # have when it starts: tools by their ``.bin`` name, files by their path from the start
    # directory, and files reached through a directory the shell supplies.
    absent: dict[int, tuple[list[str], list[str], list[str]]] = {}
    # Derived checks that were not run because the copied dependencies were not the capture,
    # and what was put back right before a derived check started.
    refused: dict[int, str] = {}
    at_start: dict[int, dict] = {}
    # Derived checks whose command the shell that runs it refused to read.
    unreadable: dict[int, dict] = {}
    # For the acceptance eligibility of each derived check: entries an install put in
    # place that it changed, and whether the outer roots moved while it ran.
    installed_changed: dict[int, list[str]] = {}
    outer_moved: set[int] = set()
    outer_at_start: dict[int, dict] = {}
    outer_pending = False
    # The copy's changes observed since it was last put back, and which of them a
    # row already recorded (each command records only what it changed itself).
    guard_pending: dict[str, list[str]] | None = None
    guard_recorded: set[tuple[str, str]] = set()

    def fail_integrity(reason: str) -> None:
        nonlocal integrity_refusal, integrity_reason
        if integrity_refusal is None:
            integrity_reason = reason[:300]
            message = (
                "dependency_integrity: the dependencies of this verification could not be kept at what was "
                "captured (" + integrity_reason + "); this check was not run"
            )
            integrity_refusal = "printf '%s\\n' " + shlex.quote(message) + " >&2; exit 1"

    def outer_record(found: dict[str, list[str]] | None, restored: bool | None) -> dict:
        found = found or {"changed": [], "removed": [], "added": []}
        listed = [path for paths in found.values() for path in paths]
        return {
            "changed": _residue_paths(found["changed"]),
            "removed": _residue_paths(found["removed"]),
            "added": _residue_paths(found["added"]),
            "omitted": max(0, len(listed) - sum(min(len(paths), _RESIDUE_ENTRIES) for paths in found.values())),
            "restored": restored,
        }

    def outer_changes() -> dict[str, list[str]] | None:
        try:
            return outer.changes()
        except (OSError, ValueError) as exc:
            outer.trusted, outer.reason = False, f"cannot inspect the outer dependency roots: {exc}"[:300]
            fail_integrity(outer.reason)
            return None

    def guard_changes() -> dict[str, list[str]] | None:
        try:
            return guard.changes()
        except OSError as exc:
            guard.trusted, guard.reason = False, f"cannot inspect the copy: {exc}"[:300]
            fail_integrity(guard.reason)
            return None

    def observed(found: dict[str, list[str]]) -> dict:
        """What one command changed in the copy, recorded before anything is put back."""
        own = {kind: [path for path in paths if (kind, path) not in guard_recorded] for kind, paths in found.items()}
        guard_recorded.update((kind, path) for kind, paths in found.items() for path in paths)
        listed = [path for paths in own.values() for path in paths]
        return {
            "changed": _residue_paths(own["changed"]),
            "removed": _residue_paths(own["removed"]),
            "added": _residue_paths(own["added"]),
            "omitted": max(0, len(listed) - sum(min(len(paths), _RESIDUE_ENTRIES) for paths in own.values())),
            "restored": None,
            "tools": [],
            "seconds": 0.0,
        }

    def guarded(found: dict[str, list[str]]) -> dict:
        started = time.monotonic()
        restored = guard.restore(found)
        listed = [path for paths in found.values() for path in paths]
        return {
            "changed": _residue_paths(found["changed"]),
            "removed": _residue_paths(found["removed"]),
            "added": _residue_paths(found["added"]),
            "omitted": max(0, len(listed) - sum(min(len(paths), _RESIDUE_ENTRIES) for paths in found.values())),
            "restored": restored,
            # Which of the project's own declared tools this checkout can start
            # now that the copy was put back. Measured here, after the restore
            # and in the checkout itself, by the same lookup that says a tool is
            # missing at all: only that answers whether a condition a check
            # lacked is there now.
            "tools": _usable_tools(root, sorted(declared), tool_directories) if restored else [],
            "seconds": round(time.monotonic() - started, 3),
        }
    original_dumps = json.dumps
    original_popen = subprocess.Popen

    def finish_occurrence(occurrence):
        if occurrence and isinstance(occurrence[0], tuple):
            probes, marker = occurrence.pop()
            with marker:
                try:
                    marker.seek(0)
                    observed = marker.read(2)
                except OSError:
                    return
                for i, (kind, value, _) in enumerate(probes):
                    if observed == str(i).encode("ascii"):
                        occurrence.append({"kind": kind, "value": value})
                        break

    class ObservedPopen(original_popen):
        def __init__(self, args, *extra, **kwargs):
            nonlocal observation
            self._prerequisite_observation = []
            started = None
            if (
                (collection_refusal is not None or integrity_refusal is not None)
                and isinstance(args, str)
                and index < len(checks)
                and checks[index]["command"] == args
                and kwargs.get("shell") is True
            ):
                # The hand-over refused the whole observation, or the outer roots
                # could not be put back: neither a supplied command nor a derived
                # check starts in this checkout any more.
                if collection_refusal is not None:
                    refused[index] = str(handoff.get("reason") or handoff.get("state"))[:300]
                    args = collection_refusal
                else:
                    refused[index] = integrity_reason
                    args = integrity_refusal
            elif (
                isinstance(args, str)
                and index < len(checks)
                and checks[index]["source"] == "derived"
                and checks[index]["command"] == args
                and kwargs.get("shell") is True
                and not extra
                and not any(kwargs.get(k) is not None for k in ("cwd", "env", "executable"))
                and not kwargs.get("pass_fds")
                and os.name == "posix"
            ):
                observation = self._prerequisite_observation
                if outer is not None and integrity_refusal is None:
                    # P5, right before the start: what changed the outer roots since they
                    # were last confirmed (a process left running) is put back first.
                    moved = outer_changes()
                    if moved is not None:
                        restored = outer.restore(clean=_sealed_now(checkout))
                        outer_at_start[index] = outer_record(moved, restored)
                        if not restored:
                            fail_integrity(outer.reason)
                if guard is not None and integrity_refusal is None:
                    # Whatever changed the copy since the last check ended (a process
                    # left running) is put back before this one.
                    found = guard_changes()
                    if found is not None:
                        at_start[index] = guarded(found)
                        if not at_start[index]["restored"]:
                            fail_integrity(guard.reason)
                if guard is not None and not guard.trusted:
                    fail_integrity(guard.reason or "the copied dependencies are no longer the captured ones")
                if commands and integrity_refusal is None and workspace_commands(root, dependencies) != commands:
                    fail_integrity("a handed workspace command is no longer the one this verification began with")
                if integrity_refusal is not None:
                    refused[index] = integrity_reason
                    args, descriptors = integrity_refusal, ()
                else:
                    # This check's own start, witnessed where it starts: a
                    # checkout a previous check changed and that could not be put
                    # back is not sealed for this one.
                    started = _launch_receipt(
                        launch_receipt, root, _sealed_now(checkout), manifest.get("candidate"),
                        supplied_ahead[index],
                    )
                    try:
                        absent[index] = (
                            _missing_tools(root, _named_project_tools(args, root, declared), tool_directories),
                            [
                                path
                                for path in _named_dependency_paths(args, root, packages)
                                if not os.path.exists(os.path.join(root, path))
                            ],
                            [
                                path
                                for path in _respelled_dependency_paths(args, root, packages)
                                if not os.path.exists(os.path.join(root, path))
                            ],
                        )
                    except OSError:
                        absent[index] = ([], [], [])
                    found = _unreadable(args, original_popen)
                    if found is not None:
                        unreadable[index] = found
                    try:
                        args, descriptors = _observed_shell(args, observation)
                    except OSError:
                        descriptors = ()
                if descriptors:
                    kwargs["pass_fds"] = descriptors
                # The one configuration both observations of this command are
                # launched with. The runner passes none of its own, so this
                # replaces nothing it decided.
                kwargs["env"] = dict(check_environment)
            super().__init__(args, *extra, **kwargs)
            if started is not None:
                # Only now did this check's own program start.
                launched[index] = started

        def wait(self, *args, **kwargs):
            result = super().wait(*args, **kwargs)
            finish_occurrence(self._prerequisite_observation)
            return result

    def append_observation(payload, *args, **kwargs):
        # Both pinned runners publish the completed row before starting the
        # next one. Preserve their streamed output and their atomic write,
        # including when the collection subsequently times out.
        nonlocal index, observation, checkout, outer_pending, guard_pending
        following = _record_completed_check(payload, manifest, index, observation)
        if following != index:
            row = payload["results"][index]
            if row.get("source") == "derived":
                if index in launched:
                    # What this check's own launch was: its start directory, its
                    # own sealed-checkout witness and the delivered
                    # configuration. A check whose program never started gets
                    # none, and is no evidence about where it would have run.
                    row["launch"] = launched[index]
                if "method_prerequisite" not in row:
                    # A command its shell cannot read fails the same way on every candidate.
                    unread = _shell_syntax(row, unreadable.get(index))
                    if unread is not None:
                        row["method_prerequisite"] = unread
                if handoff is not None:
                    row["dependency_handoff"] = handoff
                missing: list[str] = []
                unconfirmed: list[str] = []
                names, paths, respelled = absent.get(index) or ([], [], [])
                if (
                    row.get("status") == "failed"
                    and type(row.get("exit_code")) is int
                    and (names or paths or respelled)
                ):
                    # Only a tool still missing now that the check ended: one the
                    # check put in place itself was there for it to run.
                    try:
                        missing = _missing_tools(root, names, tool_directories) + _uninstalled_programs(root, paths)
                        for path in _uninstalled_programs(root, [item for item in respelled if item not in missing]):
                            # Where the shell sent the run is what the run printed.
                            launch = _launch_record(root, path, row)
                            if launch == "missing":
                                missing.append(path)
                            elif launch == "unconfirmed":
                                unconfirmed.append(path)
                    except (OSError, subprocess.SubprocessError):
                        missing, unconfirmed = [], []
                if missing:
                    # The check names a tool the project's dependencies provide and
                    # this checkout lacks: what failed is the environment.
                    row["dependency_prerequisite"] = {
                        "kind": "project_tool",
                        "value": missing[0],
                        "tools": missing,
                        "handoff": (handoff or {}).get("status", "not_captured"),
                    }
                elif unconfirmed:
                    # The check names such a program, the checkout lacks it, and the run's
                    # record names neither the checkout's copy nor a copy that ran: whether
                    # the tool started is undecided, so the failure is no evidence about the
                    # candidate either.
                    row["dependency_prerequisite"] = {
                        "kind": "project_tool",
                        "value": unconfirmed[0],
                        "tools": unconfirmed,
                        "handoff": (handoff or {}).get("status", "not_captured"),
                        "launch": "unconfirmed",
                    }
                if index in at_start:
                    row["dependency_restored_before_start"] = at_start[index]
                if index in refused:
                    row["dependency_prerequisite"] = {
                        "kind": "dependency_integrity",
                        "value": "not run",
                        "reason": refused[index],
                        "restored": False,
                    }
            elif index in refused:
                # A supplied command of a refused observation did not run either.
                row["dependency_handoff"] = handoff
                row["dependency_prerequisite"] = {
                    "kind": "dependency_integrity",
                    "value": "not run",
                    "reason": refused[index],
                    "restored": False,
                }
            # 1. Every command, supplied or derived: observe and record what it changed
            #    in the copy and in the outer roots. Nothing is put back yet.
            if guard is not None and integrity_refusal is None:
                found = guard_changes()
                if found is not None:
                    guard_pending = found
                    row["dependency_residue"] = observed(found)
                    # What the run changed of an install (a package's files, a .bin entry)
                    # can have changed the tools it ran; results a tool rewrote elsewhere
                    # under the copied roots are put back like any entry but do not decide
                    # the row.
                    own = row["dependency_residue"]
                    installed = _installed_entries(own["changed"] + own["removed"], packages, tool_directories)
                    if row.get("source") == "derived":
                        installed_changed[index] = _installed_entries(
                            found["changed"] + found["removed"] + found["added"], packages, tool_directories
                        )
                    if (
                        row.get("source") == "derived"
                        and row.get("status") == "failed"
                        and type(row.get("exit_code")) is int
                        and "dependency_prerequisite" not in row
                        and installed
                    ):
                        # It failed on dependencies it had changed itself: that says
                        # nothing about the candidate.
                        row["dependency_prerequisite"] = {
                            "kind": "dependency_integrity",
                            "value": installed[0][:300],
                            "reason": "the check changed the captured dependencies while it ran",
                            "restored": None,
                        }
            if outer is not None and integrity_refusal is None:
                moved = outer_changes()
                if moved is not None:
                    outer_pending = True
                    outer_moved.add(index)
                    row["outer_root_residue"] = outer_record(moved, None)
            boundary = following < len(checks) and checks[following].get("source") == "derived"
            last = following >= len(checks)
            # 2. Before the next derived check and after the last command: put the
            #    checkout back, then the outer roots, then the copy, and confirm each.
            #    Supplied commands keep sharing the checkout among themselves.
            watched = (handoff or {}).get("state") == "materialized_watched" and guard is not None
            if (boundary or last) and watched and integrity_refusal is None:
                # Before anything is put back: is the copy, as the expected entries see it
                # (links to tracked workspace packages included), still what was captured?
                touched = verify_expected_layout(root, dependencies)
                if touched is None and commands and workspace_commands(root, dependencies) != commands:
                    touched = "a handed workspace command changed"
                if touched is not None and row.get("source") == "derived":
                    installed_changed[index] = [*installed_changed.get(index, []), touched]
            if checkout is not None and (boundary or (last and (watched or (outer is not None and outer_pending)))):
                try:
                    left = _put_back(checkout)
                except (OSError, subprocess.SubprocessError):
                    left = {"entries": [], "omitted": 0, "head_moved": False, "restored": False}
                if left is not None:
                    if boundary:
                        payload["results"][index]["checkout_residue"] = left
                    if not left["restored"]:
                        # The checkout is no longer one this wrapper can vouch for.
                        checkout = None
            if (boundary or last) and integrity_refusal is None:
                if outer is not None and outer_pending:
                    if checkout is None:
                        outer.trusted, outer.reason = False, "the checkout could not be put back to the candidate"
                        restored = False
                    else:
                        restored = outer.restore(clean=True)
                    outer_pending = False
                    row.setdefault("outer_root_residue", outer_record(None, None))["restored"] = restored
                    if not restored:
                        fail_integrity(outer.reason)
                elif outer is not None and checkout is None:
                    fail_integrity("the checkout could not be put back to the candidate")
                if guard is not None and guard_pending is not None and integrity_refusal is None:
                    restoration = guarded(guard_pending)
                    guard_pending = None
                    guard_recorded.clear()
                    residue = row.setdefault("dependency_residue", observed({"changed": [], "removed": [], "added": []}))
                    residue.update(
                        restored=restoration["restored"], tools=restoration["tools"], seconds=restoration["seconds"]
                    )
                    prerequisite = row.get("dependency_prerequisite")
                    if isinstance(prerequisite, dict) and prerequisite.get("restored", False) is None:
                        prerequisite["restored"] = restoration["restored"]
                    if not restoration["restored"]:
                        fail_integrity(guard.reason or "the copied dependencies could not be put back")
                if watched and integrity_refusal is None:
                    # The final confirmation of every boundary, the last one included.
                    if checkout is None:
                        fail_integrity("the checkout could not be put back to the candidate")
                    else:
                        confirmed = verify_expected_layout(root, dependencies)
                        if confirmed is None and workspace_commands(root, dependencies) != commands:
                            confirmed = "a handed workspace command was not put back to its bytes"
                        if confirmed is not None:
                            fail_integrity(confirmed)
            if row.get("source") == "derived" and handoff is not None:
                eligible, reason = _acceptance(
                    row,
                    launched=index in launched,
                    watched=handoff.get("state") == "materialized_watched",
                    guard_trusted=(
                        guard is not None
                        and integrity_refusal is None
                        and at_start.get(index, {}).get("restored", True)
                    ),
                    installed=installed_changed.get(index, []),
                    outer_clean=(
                        outer is not None
                        and integrity_refusal is None
                        and index not in outer_moved
                        and outer_at_start.get(index, {}).get("restored", True)
                    ),
                )
                row["acceptance_eligible"] = eligible
                row["acceptance_reason"] = reason
                if index in outer_at_start:
                    row["outer_root_restored_before_start"] = outer_at_start[index]
            observation = []
            index = following
        return original_dumps(payload, *args, **kwargs)

    sys.argv = [str(runner), str(manifest_path), manifest_digest]
    try:
        subprocess.Popen = ObservedPopen
        json.dumps = append_observation
        runpy.run_path(str(runner), run_name="__main__")
    finally:
        subprocess.Popen = original_popen
        json.dumps = original_dumps
        finish_occurrence(observation)


def observed_command(config, installed_runner, dependency_input: DependencyBinding | None = None):
    """Wrap only the exact Core-generated manifest invocation.

    ``dependency_input`` is the controller-private dependency input captured
    for this Work together with the manifest digest its capture recorded; the
    wrapper authenticates the manifest against that digest and hands a copy of
    the input to the verification checkout. An input given without a digest is
    passed with ``-`` in its place, which the wrapper refuses as an
    unauthenticated capture.
    """
    manifest_path = config.plan_file.with_suffix(".checks.json")
    if os.name != "posix" or not config.verify_command or not manifest_path.is_file():
        return config.verify_command
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    expected = [sys.executable, "-I", str(installed_runner), str(manifest_path), digest]
    if config.verify_command != shlex.join(expected):
        return config.verify_command
    handed: list[str] = []
    if dependency_input is not None:
        directory = getattr(dependency_input, "input_dir", dependency_input)
        recorded = getattr(dependency_input, "manifest_sha256", None)
        handed = [str(Path(directory)), recorded if isinstance(recorded, str) and recorded else "-"]
    return shlex.join([*expected[:2], str(Path(__file__).resolve()), *expected[2:], *handed])


if __name__ == "__main__":
    run_observed(
        Path(sys.argv[1]),
        Path(sys.argv[2]),
        sys.argv[3],
        Path(sys.argv[4]) if len(sys.argv) > 4 else None,
        sys.argv[5] if len(sys.argv) > 5 else None,
    )
