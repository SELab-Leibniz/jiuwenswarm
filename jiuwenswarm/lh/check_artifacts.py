# Copyright (c) 2026 Chrys. All rights reserved.

"""Keep the controller's own regression checks out of the published patch.

Every writing Worker turn of a run bound to a frozen source is told to put a
new regression check in a new ``lh_checks/`` directory in the owning package
and to give every test target, script or package name it adds for it the
``lh_`` prefix (``_PUBLIC_REGRESSION_CHECK_GUIDANCE`` in
``jiuwenswarm.long_horizon.worker``). Core runs such a check only while its
files sit in the candidate tree, so the candidate keeps them. Publishing them
hands the controller's own test harness to whatever builds or tests the
caller's repository next: a Go package whose ``TestMain`` builds the program
writes into a build cache the project's tests observe, and a Cargo
``[[test]]`` table can replace the target Cargo would infer from
``tests/<name>.rs``.

``lh_checks`` is a name only this controller's guidance gives a directory, so
it is the ownership mark: every ``lh_checks`` directory the candidate adds
that holds no baseline path is withheld, all of them at once. A Core
registration of their files is extra evidence and recorded; its absence does
not keep them. Everything else is published as it is, with the reason:

* the original task names ``lh_checks``, or the base name of a file in it
  (a test the task asked to deliver is a deliverable wherever it was put);
* a baseline file was moved into such a directory;
* such a directory holds its own module or package manifest (``go.mod``,
  ``Cargo.toml``, ``package.json``, ``pyproject.toml``, ``setup.py``,
  ``setup.cfg``), which something else may import by name;
* a build manifest registers one and cannot be returned byte for byte to the
  baseline by removing only the controller's own entries: an ``lh_``-named
  Cargo ``[[test]]``/``[[bench]]``/``[[example]]`` table whose ``path`` is a
  withheld file, or an ``lh_``-named top-level ``package.json`` script, each
  inserted by the candidate;
* a command that is not the controller's own -- a supplied check, the
  caller's ``--verify`` or a policy command -- contains any ``lh_`` text;
* any file of the tree that would be published (changed or not, documentation
  included) still refers to what would be withheld by path, directory name,
  Go import path (from the nearest ``go.mod``, subpackages included), Cargo
  target name or package script name, or a symbolic link passes through it;
* nothing of the task would be left to publish.
"""

from __future__ import annotations

import difflib
import json
import os
import posixpath
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CHECKS_DIRECTORY = "lh_checks"
# Names the guidance reserves for what it adds for these checks.
LH_PREFIX = "lh_"
_CARGO_CHECK_TABLES = ("test", "bench", "example")
_CARGO_TARGET_HEADER = re.compile(r"^\s*\[\[\s*(test|bench|example)\s*\]\]\s*(?:#.*)?$")
# ``lh_checks`` as a word of its own: an ASCII letter, digit, underscore or
# hyphen on either side makes it part of another name. Any other neighbour,
# including ``/``, ``\``, ``.`` or a CJK character, leaves it a possible path.
_CHECKS_WORD = re.compile(r"(?<![A-Za-z0-9_-])lh_checks(?![A-Za-z0-9_-])")
_PATH_CHARACTER = re.compile(r"[A-Za-z0-9_.@~/\\-]")
# A bare ``lh_checks`` is a module or directory in these contexts. Each pairs
# what precedes it with what must follow, so prose such as "we use checks"
# is not taken for code.
_BARE_REFERENCES = (
    (re.compile(r"\b(?:pub(?:\([^)]*\))?\s+)?mod\s+$"), re.compile(r"^\s*[;{]")),  # Rust module
    (re.compile(r"\bimport(?:\s+[\w.]+\s*,)*\s+\.*$"), re.compile(r"")),  # Python/Go import
    (re.compile(r"\bfrom\s+\.*$"), re.compile(r"^(?:\.|\s+import\b)")),  # from [.]checks import
    (re.compile(r"\b(?:from|import)\s+[\w.]*\.$"), re.compile(r"")),  # pkg.checks in an import
    (re.compile(r"\buse\s+$"), re.compile(r"^(?:::|\s*[;{])")),  # Rust use
    (re.compile(r"::$"), re.compile(r"")),  # Rust path
    (re.compile(r"\b(?:add_subdirectory|subdirs?)\s*\(\s*$"), re.compile(r"")),  # CMake, Meson
    (re.compile(r"-C\s*$"), re.compile(r"")),  # make -C checks
    (re.compile(r"\(\s*$"), re.compile(r"^\s*\)")),  # (checks)
    (re.compile(r">\s*$"), re.compile(r"^\s*<")),  # Maven <module>checks</module>
)
_SUBDIRS_LINE = re.compile(r"^\s*SUBDIRS\b")
# On a line that runs a tool, a bare ``lh_checks`` is an argument: ``pytest
# lh_checks``. Applied to command texts and to non-source files, never to prose
# in source comments.
_RUNNER_LINE = re.compile(
    r"\b(?:pytest|py\.test|go\s+(?:test|vet|build|run|generate)|cargo|npm|npx|pnpm|yarn|bun|node|deno|make"
    r"|cmake|ctest|sh|bash|python3?|tox|nox|jest|vitest|mocha|ruby|rspec|mvn|gradle|bazel)\b"
)
_SOURCE_SUFFIXES = frozenset({
    ".go", ".rs", ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".java", ".kt", ".c", ".h",
    ".cc", ".cpp", ".hpp", ".cs", ".rb", ".swift", ".scala", ".php", ".m", ".mm", ".lua", ".wast", ".wat",
})
# Independent module or package manifests. A withheld directory holding one
# is a module something else may import under its own name; it is kept.
_MODULE_MANIFESTS = frozenset({"go.mod", "Cargo.toml", "package.json", "pyproject.toml", "setup.py", "setup.cfg"})
# Any ``lh_`` identifier in a command that is not the controller's own: the
# guidance reserves the prefix for what it adds, so the command may use it.
_LH_IDENTIFIER = re.compile(r"(?<![A-Za-z0-9])lh_")
_SYMLINK = "120000"
_MAX_TEXT_BYTES = 2 * 1024 * 1024
_MAX_LINK_HOPS = 40
_READ_TIMEOUT = 30.0
# What names the command texts in a ``kept_check_reference``.
COMMAND_REFERENCE = "<check command>"


@dataclass(frozen=True)
class Registration:
    """What this Work's own record says about its checks.

    Attributes:
        files: Definition files of the checks this Work registered itself.
        commands: Command texts that are not the controller's own: supplied
            checks and the caller's verification commands.
    """

    files: frozenset[str]
    commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeliveredTree:
    """The tree to publish for one candidate tree.

    Attributes:
        tree: Tree id to publish; the candidate tree when nothing is withheld.
        withheld: Candidate paths the published tree does not hold.
        restored: Manifests returned to their baseline bytes.
        directories: The new ``lh_checks`` directories the candidate adds.
        kept_reason: Why those directories are published, when they are.
        kept_reference: The path or command that kept them, when one did.
        registered: Withheld files Core also records as check definitions.
    """

    tree: str
    withheld: tuple[str, ...] = ()
    restored: tuple[str, ...] = ()
    directories: tuple[str, ...] = ()
    kept_reason: str | None = None
    kept_reference: str | None = None
    registered: tuple[str, ...] = ()


class _Kept(Exception):
    """Publish the candidate as it is, for one closed reason."""

    def __init__(self, reason: str, reference: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.reference = reference


@dataclass
class _Targets:
    """What would be withheld, in every form something else can name it."""

    directories: set[str]
    files: set[str]
    imports: set[str] = field(default_factory=set)
    cargo_targets: set[str] = field(default_factory=set)
    scripts: set[str] = field(default_factory=set)


def registration_of(core: Path, work_id: str, external_commands: Iterable[str] = ()) -> Registration:
    """Read this Work's checks from Core's own record.

    Args:
        core: The Core workspace (the private arena).
        work_id: The Work whose candidate is published.
        external_commands: The caller's own verification commands.

    Returns:
        The definition files of derived checks, and every command text that
        is not the controller's: supplied checks and the given commands.
    """
    from jiuwenswarm.pact_core.runtime import WorkRuntime

    snapshot = WorkRuntime(core).read_work(work_id)
    files: set[str] = set()
    commands: list[str] = [command for command in external_commands if isinstance(command, str) and command.strip()]
    for check in snapshot.checks:
        names = check.get("files")
        if check.get("source") == "derived":
            if isinstance(names, dict):
                files.update(str(name) for name in names)
        elif isinstance(check.get("command"), str):
            commands.append(str(check["command"]))
    policy = snapshot.policy
    for name in ("verify_command", "closeout_verify_command", "final_verify_command"):
        command = getattr(policy, name, None)
        if isinstance(command, str) and command.strip():
            commands.append(command)
    return Registration(frozenset(files), tuple(dict.fromkeys(commands)))


def _env(index: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"})
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return env


def _git(
    core: Path,
    *args: str,
    remaining: Callable[[], float | None],
    data: bytes | None = None,
    index: Path | None = None,
    allowed: tuple[int, ...] = (0,),
) -> bytes:
    completed = subprocess.run(
        ["git", f"--git-dir={core / '.git'}", *args],
        cwd=core,
        env=_env(index),
        input=data,
        stdin=subprocess.DEVNULL if data is None else None,
        capture_output=True,
        check=False,
        timeout=remaining(),
    )
    if completed.returncode not in allowed:
        raise subprocess.CalledProcessError(completed.returncode, args, completed.stdout, completed.stderr)
    return completed.stdout


def _entries(core: Path, tree: str, remaining: Callable[[], float | None]) -> dict[str, tuple[str, str, str]]:
    """Map each path of ``tree`` to its ``(mode, type, object id)``."""
    entries: dict[str, tuple[str, str, str]] = {}
    for entry in _git(core, "ls-tree", "-rz", tree, remaining=remaining).split(b"\0")[:-1]:
        metadata, name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split()
        entries[os.fsdecode(name)] = (mode, kind, oid)
    return entries


def _inside(path: str, directories: Iterable[str]) -> bool:
    return any(path == directory or path.startswith(directory + "/") for directory in directories)


def _prefixes(paths: Iterable[str]) -> set[str]:
    """Every path and every directory above it."""
    found: set[str] = set()
    for path in paths:
        parts = path.split("/")
        found.update("/".join(parts[: index + 1]) for index in range(len(parts)))
    return found


def task_names_checks(task_text: str) -> bool:
    """Whether the original task names ``lh_checks`` as a word, so as a possible path."""
    return _CHECKS_WORD.search(task_text or "") is not None


def _task_names_file(task_text: str, path: str) -> bool:
    """Whether the original task names the file ``path`` by its base name."""
    name = posixpath.basename(path)
    return bool(name) and re.search(
        rf"(?<![A-Za-z0-9_.-]){re.escape(name)}(?![A-Za-z0-9_-])", task_text or ""
    ) is not None


def _new_check_directories(base: dict[str, object], candidate: dict[str, object]) -> set[str]:
    """Name each ``lh_checks`` directory the candidate adds that holds no baseline path."""
    existing = _prefixes(base)
    found: set[str] = set()
    for path in candidate.keys() - base.keys():
        parts = path.split("/")
        for index, part in enumerate(parts[:-1]):
            if part != CHECKS_DIRECTORY:
                continue
            directory = "/".join(parts[: index + 1])
            if directory not in existing:
                found.add(directory)
                break
    return found


def _resolution_steps(path: str, links: dict[str, str]) -> list[str] | None:
    """Every path ``path`` passes through while the checkout resolves it, following links.

    Returns:
        The successive repository-relative paths, the last being the
        resolved one, or None for an absolute target, an escape above the
        root or a link loop.
    """
    pending = [part for part in path.split("/") if part]
    resolved: list[str] = []
    steps: list[str] = []
    hops = 0
    while pending:
        part = pending.pop(0)
        if part == ".":
            continue
        if part == "..":
            if not resolved:
                return None
            resolved.pop()
            steps.append("/".join(resolved))
            continue
        current = "/".join([*resolved, part])
        if current in links:
            hops += 1
            target = links[current]
            if hops > _MAX_LINK_HOPS or target.startswith("/"):
                return None
            pending = [piece for piece in target.split("/") if piece] + pending
            continue
        resolved.append(part)
        steps.append(current)
    return steps or [""]


def _realpath(path: str, links: dict[str, str]) -> str | None:
    """Resolve ``path`` inside the tree as the checkout would, following every link on the way."""
    steps = _resolution_steps(path, links)
    return None if steps is None else steps[-1]


def _link_touches(path: str, links: dict[str, str], targets: _Targets) -> bool:
    """Whether resolving the link ``path`` passes through, or ends in, anything withheld.

    ``lh_checks/../program`` ends at an existing file but needs the withheld
    directory on the way; an unresolvable target that names it is counted too.
    """
    steps = _resolution_steps(path, links)
    if steps is None:
        return _CHECKS_WORD.search(links[path]) is not None
    return any(_inside(step, targets.directories) or step in targets.files for step in steps)


def _token_left(line: str, start: int) -> int:
    left = start
    while left > 0 and _PATH_CHARACTER.match(line[left - 1]):
        left -= 1
    return left


def _token_right(line: str, end: int) -> int:
    right = end
    while right < len(line) and _PATH_CHARACTER.match(line[right]):
        right += 1
    return right


def _path_reference(
    token: str, owner: str | None, targets: _Targets, existing: set[str], links: dict[str, str]
) -> bool:
    """Whether one path token can name something withheld.

    The token is resolved against its file's directory and the repository
    root, through links. One that lands on a withheld path refers to it; one
    that lands on another existing path does not; one that lands nowhere is
    judged by its components alone and refers to a directory whose trailing
    components it ends with (``lh_checks/x`` and the Go import
    ``example.com/demo/lh_checks`` can name ``crates/demo/lh_checks``;
    ``tests/lh_checks`` cannot).
    """
    token = token.replace("\\", "/")
    landed = False
    for base in dict.fromkeys(((owner or ""), "")):
        joined = posixpath.normpath(posixpath.join(base, token)) if not token.startswith("/") else None
        if joined is None or joined.startswith(".."):
            continue
        real = _realpath(joined, links) or joined
        if _inside(real, targets.directories) or real in targets.files:
            return True
        if real in existing:
            landed = True
    if landed:
        return False
    components = [part for part in token.split("/") if part not in ("", ".", "..")]
    while components and components[-1] != CHECKS_DIRECTORY:
        components.pop()
    for directory in targets.directories:
        parts = directory.split("/")
        shorter = min(len(components), len(parts))
        if shorter and components[-shorter:] == parts[-shorter:]:
            return True
    return False


def _line_refers(
    line: str, path: str | None, targets: _Targets, existing: set[str], links: dict[str, str]
) -> bool:
    """Whether one line of a file (or one command text, ``path`` None) refers to a withheld file.

    Args:
        line: The line.
        path: The file holding it, or None for a command text.
        targets: Everything that would be withheld, in each nameable form.
        existing: Every path and directory of the tree that would be published.
        links: Symbolic links of that tree and their targets.

    Returns:
        True when the line names a withheld path, directory, Go import path,
        Cargo target or package script.
    """
    for module in targets.imports:
        # The package itself or anything below it (``module/helpers``).
        if re.search(rf"(?<![\w./-]){re.escape(module)}(?![\w.-])", line):
            return True
    for name in targets.cargo_targets:
        if re.search(rf"--(?:test|bench|example)(?:\s+|=){re.escape(name)}(?![\w-])", line):
            return True
    for name in targets.scripts:
        if re.search(rf"\b(?:npm|pnpm|yarn|bun)\s+(?:run(?:-script)?\s+)?{re.escape(name)}(?![\w:-])", line):
            return True
    owner = posixpath.dirname(path) if path is not None else None
    suffix = posixpath.splitext(path)[1].lower() if path is not None else ""
    loose = path is None or (suffix not in _SOURCE_SUFFIXES and _RUNNER_LINE.search(line) is not None)
    loose = loose or (suffix == ".go" and "go:embed" in line)
    for found in _CHECKS_WORD.finditer(line):
        start, end = found.span()
        before, after = line[:start], line[end:]
        if after[:1] in ("/", "\\") or before[-1:] in ("/", "\\"):
            token = line[_token_left(line, start) : _token_right(line, end)]
            if _path_reference(token, owner, targets, existing, links):
                return True
            continue
        # A standalone argument (``pytest lh_checks``, ``//go:embed lh_checks``),
        # not part of a name such as the script ``lint:lh_checks``.
        if loose and before[-1:] in ("", " ", "\t", "=", "\"", "'") and after[:1] in (
            "", " ", "\t", ";", "&", "|", ")", "\"", "'",
        ):
            return True
        if before[-1:] in ("\"", "'", "`") and after[:1] == before[-1:]:
            return True
        if _SUBDIRS_LINE.match(line) or any(
            preceding.search(before) and following.match(after) for preceding, following in _BARE_REFERENCES
        ):
            return True
    return False


def references(line: str, directory: str) -> bool:
    """Whether one source line refers to ``directory`` (no tree context).

    Args:
        line: One line of a source file.
        directory: A checks directory, relative to the repository root.

    Returns:
        True when the line names the directory as a path, import, module or
        build subdirectory.
    """
    return _line_refers(line, "source.go", _Targets({directory}, set()), set(), {})


def _text(core: Path, oid: str, remaining: Callable[[], float | None]) -> str | None:
    data = _git(core, "cat-file", "blob", oid, remaining=remaining)
    if len(data) > _MAX_TEXT_BYTES:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _inserted_hunks(base: str, candidate: str) -> list[list[str]] | None:
    """The line runs the candidate inserts, or None when it also changes or deletes a line."""
    base_lines, lines = base.splitlines(keepends=True), candidate.splitlines(keepends=True)
    hunks: list[list[str]] = []
    for tag, _, _, start, end in difflib.SequenceMatcher(None, base_lines, lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        if tag != "insert":
            return None
        hunks.append(lines[start:end])
    return hunks


def _withheld_path(owner: str, value: str, targets: _Targets) -> bool:
    path = posixpath.normpath(posixpath.join(owner, value.replace("\\", "/")))
    return path in targets.files or _inside(path, targets.directories)


def _restore_cargo(path: str, base: str, candidate: str, targets: _Targets) -> bool:
    """Whether the manifest only inserts the controller's target tables.

    Each inserted run must consist of blank lines and whole ``[[test]]``,
    ``[[bench]]`` or ``[[example]]`` tables whose string ``name`` has the
    ``lh_`` prefix and whose string ``path`` is a withheld file; removing the
    runs is then exactly the baseline. The target names are collected.
    """
    hunks = _inserted_hunks(base, candidate)
    if not hunks:
        # Nothing inserted (a mode-only change, say) is nothing to take out.
        return False
    owner = posixpath.dirname(path)
    names: set[str] = set()
    for hunk in hunks:
        blocks: list[list[str]] = []
        for line in hunk:
            if _CARGO_TARGET_HEADER.match(line):
                blocks.append([line])
            elif blocks:
                blocks[-1].append(line)
            elif line.strip():
                return False
        if not blocks:
            return False
        for block in blocks:
            try:
                value = tomllib.loads("".join(block))
            except tomllib.TOMLDecodeError:
                return False
            if len(value) != 1:
                return False
            (kind, rows), = value.items()
            if kind not in _CARGO_CHECK_TABLES or not isinstance(rows, list) or len(rows) != 1:
                return False
            row = rows[0]
            target, name = row.get("path"), row.get("name", "")
            if (
                not isinstance(target, str) or not isinstance(name, str) or not name.startswith(LH_PREFIX)
                or not _withheld_path(owner, target, targets)
            ):
                return False
            names.add(name)
    targets.cargo_targets.update(names)
    return True


_SCRIPT_LINE = re.compile(r'^\s*"((?:[^"\\]|\\.)+)"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,?\s*$')


def _restore_package(path: str, base: str, candidate: str, targets: _Targets) -> bool:
    """Whether removing the controller's added top-level scripts gives exactly the baseline.

    Only keys the candidate adds to the top-level ``scripts`` object with the
    ``lh_`` prefix go. The text must then be the baseline byte for byte (a
    comma the candidate added to the line before a removed last entry goes
    with it), and it must parse as the candidate document without exactly
    those scripts, so a same-named line in another object never counts.
    """
    try:
        base_value, candidate_value = json.loads(base), json.loads(candidate)
    except ValueError:
        return False
    if not isinstance(base_value, dict) or not isinstance(candidate_value, dict):
        return False
    scripts, base_scripts = candidate_value.get("scripts"), base_value.get("scripts", {})
    if not isinstance(scripts, dict) or not isinstance(base_scripts, dict):
        return False
    added = {name for name in scripts if name.startswith(LH_PREFIX) and name not in base_scripts}
    if not added:
        return False
    lines = candidate.splitlines(keepends=True)
    removed = []
    for number, line in enumerate(lines):
        found = _SCRIPT_LINE.match(line)
        if found is not None and found.group(1) in added:
            removed.append(number)
    if len(removed) != len(added):
        return False
    variants = ["".join(line for number, line in enumerate(lines) if number not in removed)]
    trimmed = list(lines)
    for number in removed:
        previous = number - 1
        while previous in removed:
            previous -= 1
        if previous >= 0 and not lines[number].rstrip().endswith(","):
            trimmed[previous] = re.sub(r",(\s*)$", r"\1", trimmed[previous])
    variants.append("".join(line for number, line in enumerate(trimmed) if number not in removed))
    if base not in variants:
        return False
    expected = dict(candidate_value)
    expected["scripts"] = {name: command for name, command in scripts.items() if name not in added}
    if not expected["scripts"] and "scripts" not in base_value:
        expected.pop("scripts")
    if json.loads(base) != expected:
        return False
    targets.scripts.update(added)
    return True


_MANIFEST_RESTORERS = {
    "Cargo.toml": _restore_cargo,
    "package.json": _restore_package,
}


def _go_import_paths(
    core: Path, directories: set[str], candidate: dict[str, tuple[str, str, str]], remaining: Callable[[], float | None]
) -> set[str]:
    """The Go import path of each directory, from the nearest ``go.mod`` at or above it."""
    imports: set[str] = set()
    for directory in directories:
        parent = directory
        while True:
            manifest = f"{parent}/go.mod" if parent else "go.mod"
            entry = candidate.get(manifest)
            if entry is not None and entry[1] == "blob":
                text = _text(core, entry[2], remaining) or ""
                found = re.search(r"(?m)^\s*module\s+\"?([^\s\"]+)", text)
                if found is not None:
                    relative = posixpath.relpath(directory, parent or ".")
                    imports.add(found.group(1) if relative == "." else f"{found.group(1)}/{relative}")
                break
            if not parent:
                break
            parent = posixpath.dirname(parent)
    return imports


def _publishable_tree(
    core: Path,
    tree: str,
    withheld: list[str],
    replaced: dict[str, tuple[str, str]],
    remaining: Callable[[], float | None],
) -> str:
    """Write the candidate tree without ``withheld`` and with ``replaced`` entries.

    A private index file under the arena's own ``.git`` keeps the arena index
    and every checkout unchanged; only new objects are added to its store.
    """
    # ``--index-info`` removes a path given mode 0 and the null id of this
    # repository's hash length.
    null = "0" * len(tree)
    with tempfile.TemporaryDirectory(dir=core / ".git", prefix="lh-delivery-") as scratch:
        index = Path(scratch) / "index"
        _git(core, "read-tree", tree, remaining=remaining, index=index)
        records = [f"0 {null}\t".encode() + os.fsencode(path) + b"\0" for path in withheld]
        records += [f"{mode} {oid}\t".encode() + os.fsencode(path) + b"\0" for path, (mode, oid) in replaced.items()]
        _git(core, "update-index", "-z", "--index-info", remaining=remaining, data=b"".join(records), index=index)
        return _git(core, "write-tree", remaining=remaining, index=index).decode("ascii").strip()


def _first_reference(
    core: Path, tree: str, targets: _Targets, commands: Iterable[str], remaining: Callable[[], float | None]
) -> str | None:
    """The first command or path of ``tree`` that still refers to something withheld."""
    entries = _entries(core, tree, remaining)
    existing = _prefixes(entries)
    links = {
        path: os.fsdecode(_git(core, "cat-file", "blob", entry[2], remaining=remaining))
        for path, entry in entries.items() if entry[0] == _SYMLINK
    }
    for command in commands:
        unquoted = command.replace("\"", "").replace("'", "")
        if _LH_IDENTIFIER.search(unquoted) or any(
            _line_refers(line, None, targets, existing, links) for line in unquoted.splitlines()
        ):
            return COMMAND_REFERENCE
    for path in links:
        if _link_touches(path, links, targets):
            return path
    patterns = [CHECKS_DIRECTORY, *targets.imports, *targets.cargo_targets, *targets.scripts]
    arguments = [argument for pattern in patterns for argument in ("-e", pattern)]
    output = _git(
        core, "grep", "-I", "-z", "-n", "--no-color", "-F", *arguments, tree, "--",
        remaining=remaining, allowed=(0, 1),
    )
    prefix = len(tree) + 1
    for record in output.split(b"\n"):
        fields = record.split(b"\0", 2)
        if len(fields) != 3:
            continue
        path = os.fsdecode(fields[0][prefix:])
        if entries.get(path, ("",))[0] == _SYMLINK:
            continue
        # This is the tree that would be delivered, so anything left in it that
        # still names the withheld directory, one of its Go import paths, or an
        # ``lh_`` target or script is a reference, however it is spelled
        # (quoted, ``--prefix``, a dotted module, a ``cd`` on its own line).
        # Those names belong to LH alone, so no line needs reading further;
        # documentation counts too, since a doctest or included snippet runs it.
        return path
    return None


def _moved_paths(core: Path, baseline: str, tree: str, remaining: Callable[[], float | None]) -> set[str]:
    """Both sides of every rename Git finds between the two trees.

    A copy is not one: its source stays where it was, and an empty file such
    as ``__init__.py`` would otherwise pair with any other empty file.
    """
    records = _git(core, "diff", "--name-status", "-M", "-z", baseline, tree, remaining=remaining).split(b"\0")[:-1]
    moved: set[str] = set()
    index = 0
    while index < len(records):
        if records[index][:1] == b"R":
            moved.update(os.fsdecode(name) for name in records[index + 1 : index + 3])
            index += 3
        else:
            index += 2
    return moved


def deliverable_tree(
    core: Path,
    baseline: str,
    tree: str,
    *,
    registration: Registration | None = None,
    task_text: str = "",
    remaining: Callable[[], float | None] = lambda: _READ_TIMEOUT,
) -> DeliveredTree:
    """Derive the tree to publish from a candidate tree.

    Args:
        core: The private arena repository holding both trees.
        baseline: The S0 tree.
        tree: The selected candidate tree.
        registration: This Work's own check record, when readable: its
            command texts are scanned, and its definition files are reported.
        task_text: The original task; one naming ``lh_checks`` keeps everything.
        remaining: Returns the timeout for the next Git step.

    Returns:
        A new tree without the new ``lh_checks`` directories and the
        controller's manifest entries for them, or the candidate tree with
        the reason it is kept.
    """
    if baseline == tree:
        return DeliveredTree(tree)
    base = _entries(core, baseline, remaining)
    candidate = _entries(core, tree, remaining)
    directories = _new_check_directories(base, candidate)
    if not directories:
        return DeliveredTree(tree)
    named = tuple(sorted(directories))
    registration = registration or Registration(frozenset())
    try:
        if task_names_checks(task_text):
            raise _Kept("task_names_checks")
        if any(_inside(path, directories) for path in _moved_paths(core, baseline, tree, remaining)):
            raise _Kept("moved_from_baseline")
        withheld = sorted(path for path in candidate if _inside(path, directories))
        manifest = next((path for path in withheld if posixpath.basename(path) in _MODULE_MANIFESTS), None)
        if manifest is not None:
            raise _Kept("module_manifest_in_directory", manifest)
        named_file = next((path for path in withheld if _task_names_file(task_text, path)), None)
        if named_file is not None:
            # The task asked for this file; it is a deliverable wherever it was put.
            raise _Kept("task_names_file", named_file)
        targets = _Targets(set(directories), set(withheld))
        targets.imports = _go_import_paths(core, directories, candidate, remaining)
        replaced: dict[str, tuple[str, str]] = {}
        for path, entry in sorted(candidate.items()):
            restore = _MANIFEST_RESTORERS.get(posixpath.basename(path))
            previous = base.get(path)
            if (
                restore is None or previous is None or previous == entry or _inside(path, directories)
                or entry[1] != "blob" or previous[1] != "blob" or _SYMLINK in (entry[0], previous[0])
            ):
                continue
            base_text, candidate_text = _text(core, previous[2], remaining), _text(core, entry[2], remaining)
            if base_text is not None and candidate_text is not None and restore(
                path, base_text, candidate_text, targets
            ):
                # Back to the baseline bytes; a mode change of the candidate's stays.
                replaced[path] = (entry[0], previous[2])
        delivered = _publishable_tree(core, tree, withheld, replaced, remaining)
        if delivered == baseline:
            raise _Kept("no_task_changes_left")
        reference = _first_reference(core, delivered, targets, registration.commands, remaining)
        if reference is not None:
            raise _Kept("referenced", reference)
    except _Kept as kept:
        return DeliveredTree(tree, directories=named, kept_reason=kept.reason, kept_reference=kept.reference)
    registered = tuple(path for path in withheld if path in registration.files)
    return DeliveredTree(delivered, tuple(withheld), tuple(sorted(replaced)), named, registered=registered)


def evidence_of(delivered: DeliveredTree, *, held_candidate: bool = False) -> dict[str, Any]:
    """The publication diagnostics for one derived tree; empty when it found no new directory.

    Args:
        delivered: The derived tree.
        held_candidate: The caller already held the full candidate, so the
            withheld files are in its workspace after all.
    """
    if held_candidate and delivered.withheld:
        return {"kept_check_directories": list(delivered.directories), "kept_check_reason": "caller_holds_candidate"}
    if delivered.kept_reason is not None:
        evidence: dict[str, Any] = {
            "kept_check_directories": list(delivered.directories),
            "kept_check_reason": delivered.kept_reason,
        }
        if delivered.kept_reference is not None:
            evidence["kept_check_reference"] = delivered.kept_reference
        return evidence
    if delivered.withheld:
        return {
            "delivered_tree": delivered.tree,
            "withheld_check_files": list(delivered.withheld),
            "restored_check_registrations": list(delivered.restored),
            "registered_check_files": list(delivered.registered),
        }
    return {}
