"""Prototype of the rlar-upstream-v2 reviewer mode (handoff reference, not production code).

Three behaviors that the reference runtime 88867a8 does not have:

1. The reviewer prompt is upstream's plain text, REVIEW_PROMPT + task + SAID.format(said=said),
   exactly as rlar-flow 7694ab0 builds it. No review packet, no previous review, no paths and no
   JSON framing. The Review schema goes to the CLI's structured-output option (--json-schema);
   review-notes is installed as a native skill of the reviewer's isolated profile.
2. The reviewer works in a mirror that carries the worker's own git state: a copy of the worker's
   repository metadata (HEAD, refs, index, stash, config) plus the candidate files. The mirror is
   verified against the source fingerprint, the git state and `git status` before any model call.
3. A git state digest (HEAD, symbolic HEAD, every ref, staged index entries) joins the review
   binding, so a commit, a branch switch or a change in what is staged starts a new review.

Requires the reference package `pact_cc` (commit 88867a8) on PYTHONPATH.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

from jiuwenswarm.pact.artifacts import _inventory, fingerprint_workspace
from jiuwenswarm.pact.rlar import parse_rlar_verdict, validate_rlar_verdict

MODE = "rlar-upstream-v2"
SKILL_NAME = "review-notes"
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates" / MODE
PINNED_SHA256 = {
    "prompt-texts.json": "415a5ab991ae9e28db06e536d1cae3757366ceac08a32d8e4a5d545257647345",
    "review-notes.SKILL.md": "91a5c680a4eec99c1636096ac0212ca4be84e9a74e5f2db1a87a2b8ff870af55",
    "review-schema.json": "7c8bb1a4f65df4bc78bfa4673f75157799e22d26794079700e97bd43a9d3969b",
    "rlar-init.py": "3e0ecb952626cb068ee790e3a573a154f9a88d923c17bc46ba907176ca9bc5fd",
    "LICENSE": "a0b6dd5508792b29e0eb6f0db5b361b470e91fd2cab3c613d7adf29658c5424f",
}
# Port-added texts. AMENDMENTS_HEADER is used only when a user adds to the task during an
# interactive run (E1); SCHEMA_SUFFIX_HEADER only when the CLI has no structured-output option.
AMENDMENTS_HEADER = "User additions to the task, in order:"
SCHEMA_SUFFIX_HEADER = "Return only one JSON object that matches this JSON Schema:"
# Files that belong to one worktree rather than to the shared repository.
PER_WORKTREE_FILES = ("HEAD", "index", "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "MERGE_MSG", "MERGE_MODE",
                      "MERGE_RR", "AUTO_MERGE", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG",
                      "config.worktree", "logs/HEAD", "info/sparse-checkout")
LOCK_FILES = ("index.lock", "HEAD.lock")
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_COUNT", "GIT_CEILING_DIRECTORIES")


class MirrorUnsupported(ValueError):
    """The repository cannot be mirrored faithfully; the caller falls back to the reference snapshot."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    # The user's own git configuration stays in effect: the mirror must show what the worker sees.
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_DROP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, env=env)
    if check and result.returncode:
        raise RuntimeError(f"git {args[0]} failed: " + result.stderr.decode(errors="replace"))
    return result


# ---------------------------------------------------------------- pinned texts, prompt, schema

def load_pinned(template_dir: Path = TEMPLATE_DIR) -> dict:
    """Load and hash-check the pinned files; the schema must carry the same field descriptions."""
    for name, digest in PINNED_SHA256.items():
        actual = _sha((template_dir / name).read_bytes())
        if actual != digest:
            raise ValueError(f"Pinned file changed: {name}")
    texts = json.loads((template_dir / "prompt-texts.json").read_text())
    schema = json.loads((template_dir / "review-schema.json").read_text())
    for field in ("done", "notes"):
        if schema["properties"][field]["description"] != texts["field_descriptions"][field]:
            raise ValueError(f"Schema and upstream field description differ: {field}")
    return {"REVIEW_PROMPT": texts["REVIEW_PROMPT"], "SAID": texts["SAID"], "schema": schema,
            "skill": (template_dir / "review-notes.SKILL.md").read_bytes()}


def effective_task(original_request: str, amendments: list[dict] | None = None) -> str:
    """Upstream's task string; user additions (interactive E1 only) follow as plain numbered text."""
    if not isinstance(original_request, str) or not original_request:
        raise ValueError("RLAR review requires the full original task")
    if not amendments:
        return original_request
    lines = [original_request, "", AMENDMENTS_HEADER]
    lines += [f"{number}. {item['text']}" for number, item in enumerate(amendments, 1)]
    return "\n".join(lines)


def build_prompt(pinned: dict, task: str, said: str) -> str:
    """Exactly upstream: REVIEW_PROMPT + task + SAID.format(said=said)."""
    if not isinstance(said, str):
        raise ValueError("RLAR worker claim must be a string")
    return pinned["REVIEW_PROMPT"] + task + pinned["SAID"].format(said=said)


def schema_suffix(schema: dict) -> str:
    """Adapter text, appended only when the CLI cannot take the schema as structured output."""
    return "\n\n" + SCHEMA_SUFFIX_HEADER + "\n" + json.dumps(schema, ensure_ascii=False, indent=2)


def install_skill(profile: Path, pinned: dict) -> Path:
    """Upstream gives the reviewer review-notes as a skill, not as prompt text."""
    path = profile / "skills" / SKILL_NAME / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pinned["skill"])
    return path


def reviewer_env(base_env: dict[str, str]) -> dict[str, str]:
    """No PACT paths reach the reviewer; only the recursion guard remains."""
    env = {key: value for key, value in base_env.items() if not key.startswith("PACT_")}
    env["PACT_ROLE"] = "reviewer"
    return env


def cli_command(cli: str, *, model: str, effort: str, schema: dict | None) -> list[str]:
    """Reference reviewer flags, plus the Skill tool and, when supported, --json-schema."""
    command = [cli, "--setting-sources", "user", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
               "--permission-mode", "dontAsk", "--tools", "Read,Glob,Grep,Bash,Skill",
               "--allowedTools", "Read", "Glob", "Grep", "Bash", "Skill",
               "--model", model, "--effort", effort, "--verbose", "--include-partial-messages",
               "--include-hook-events", "--output-format", "stream-json"]
    if schema is not None:
        command += ["--json-schema", json.dumps(schema, ensure_ascii=False, separators=(",", ":"))]
    return command + ["--print"]


def read_verdict(events: list[object], *, structured_key: str = "structured_output") -> tuple[dict, str]:
    """Structured output when present; otherwise the reference text extraction of the terminal result."""
    terminal = next((event for event in reversed(events)
                     if isinstance(event, dict) and event.get("type") == "result"), None)
    if terminal is None or terminal.get("subtype") != "success" or terminal.get("is_error") is not False:
        raise ValueError("Reviewer trace has no successful terminal result")
    structured = terminal.get(structured_key)
    if structured is not None:
        if not isinstance(structured, dict) or set(structured) - {"done", "notes"}:
            raise ValueError("Structured output does not match the Review schema")
        return validate_rlar_verdict(dict(structured)), "structured_output"
    text = terminal.get("result")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Reviewer terminal result has no verdict text")
    return parse_rlar_verdict(text), "result_text"


# ---------------------------------------------------------------- git state and the review mirror

def git_state(workspace: Path) -> dict:
    """What `git log`, `git branch` and staged diffs depend on; file contents are the fingerprint's."""
    head = _git(workspace, "rev-parse", "--verify", "-q", "HEAD", check=False)
    symbolic = _git(workspace, "symbolic-ref", "-q", "HEAD", check=False)
    refs = _git(workspace, "for-each-ref", "--format=%(objectname) %(refname)").stdout
    index = _git(workspace, "ls-files", "--stage", "-z").stdout
    return {"head": head.stdout.decode().strip() if head.returncode == 0 else None,
            "symbolic_ref": symbolic.stdout.decode().strip() if symbolic.returncode == 0 else None,
            "refs_sha256": _sha(refs), "index_sha256": _sha(index)}


def git_state_digest(workspace: Path) -> str:
    return _sha(json.dumps(git_state(workspace), sort_keys=True).encode())


def git_status_view(workspace: Path) -> bytes:
    """The worker's own `git status`, with branch and untracked detail, for end-to-end comparison."""
    return _git(workspace, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all").stdout


def _wait_for_locks(directories: list[Path], wait: float) -> None:
    deadline = time.time() + wait
    while True:
        held = [str(d / name) for d in directories for name in LOCK_FILES if (d / name).exists()]
        if not held:
            return
        if time.time() >= deadline:
            raise RuntimeError("Worker git repository is locked: " + ", ".join(held))
        time.sleep(0.1)


def _copy_git_metadata(git_dir: Path, common: Path, target: Path) -> int:
    """Copy the repository metadata the worker sees; other worktrees' records are left out."""
    def skip_worktrees(directory: str, names: list[str]) -> list[str]:
        return ["worktrees"] if Path(directory).resolve() == common and "worktrees" in names else []

    dropped = len(list((common / "worktrees").iterdir())) if (common / "worktrees").is_dir() else 0
    shutil.copytree(common, target, symlinks=True, ignore=skip_worktrees)
    if git_dir == common:
        return dropped
    # Linked worktree: shared repository plus this worktree's own HEAD, index and in-progress state.
    for name in PER_WORKTREE_FILES:
        origin, copy = git_dir / name, target / name
        if origin.is_file():
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, copy)
        elif copy.is_file():
            copy.unlink()  # the main worktree's state does not belong to this worktree
    if (git_dir / "refs").is_dir():
        shutil.copytree(git_dir / "refs", target / "refs", symlinks=True, dirs_exist_ok=True)
    return dropped


def _adjust_mirror_config(repo: Path, layout: str, common: Path) -> list[str]:
    """Settings that would tie the mirror to the worker's directory or leave processes behind."""
    adjustments = []
    # core.worktree would point the mirror's git commands at the worker's files; a filesystem
    # monitor daemon started for the mirror would outlive the review.
    for key in ("core.worktree", "core.fsmonitor"):
        if _git(repo, "config", "--local", "--get", key, check=False).returncode == 0:
            _git(repo, "config", "--local", "--unset-all", key)
            adjustments.append("unset " + key)
    # Worktrees of a bare repository: the copied shared config says bare, the mirror has files.
    if layout == "linked_worktree" and _git(repo, "config", "--local", "--get", "core.bare",
                                            check=False).stdout.strip() == b"true":
        _git(repo, "config", "--local", "core.bare", "false")
        adjustments.append("core.bare=false")
    # Relative alternates are relative to the original object directory.
    alternates = repo / ".git" / "objects" / "info" / "alternates"
    if alternates.is_file():
        lines = alternates.read_text().splitlines()
        fixed = [line if not line or line.startswith("#") or Path(line).is_absolute()
                 else str((common / "objects" / line).resolve()) for line in lines]
        if fixed != lines:
            alternates.write_text("\n".join(fixed) + "\n")
            adjustments.append("alternates made absolute")
    return adjustments


def mirror_workspace(workspace: Path, destination: Path, *, expected_fingerprint: str | None = None,
                     expected_git_digest: str | None = None, lock_wait: float = 5.0) -> dict:
    """Build destination/workspace with the worker's git state and candidate files, then verify it.

    The worker repository is only read. Raises MirrorUnsupported for populated submodules and
    unusual .git layouts, RuntimeError when the source is locked, changes while copying, or no
    longer matches the review checkpoint.
    """
    started = time.time()
    source = Path(workspace).resolve()
    destination = Path(destination).resolve()
    if destination == source or source in destination.parents or destination in source.parents:
        raise ValueError("The review mirror must be outside the worker workspace")
    if destination.exists():
        raise FileExistsError(destination)
    top = Path(_git(source, "rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
    if top != source:
        raise ValueError("workspace must be the Git repository root")
    git_dir = Path(_git(source, "rev-parse", "--absolute-git-dir").stdout.decode().strip()).resolve()
    common = Path(_git(source, "rev-parse", "--path-format=absolute", "--git-common-dir")
                  .stdout.decode().strip()).resolve()
    layout = ("directory" if (source / ".git").is_dir() and not (source / ".git").is_symlink()
              else "linked_worktree" if git_dir != common else "separate_git_dir")
    _wait_for_locks(list(dict.fromkeys([git_dir, common])), lock_wait)

    state = git_state(source)
    fingerprint = fingerprint_workspace(source)
    status = git_status_view(source)
    if expected_fingerprint is not None and fingerprint != expected_fingerprint:
        raise RuntimeError("Worker workspace no longer matches the review checkpoint")
    digest = _sha(json.dumps(state, sort_keys=True).encode())
    if expected_git_digest is not None and digest != expected_git_digest:
        raise RuntimeError("Worker git state no longer matches the review checkpoint")
    rows, deleted = _inventory(source)  # raises on an unmerged index, as the reference snapshot does
    populated = [row["path"] for row in rows if row["kind"] == "gitlink" and "content_hash" in row]
    if populated:
        raise MirrorUnsupported("populated submodules are not mirrored: " + ", ".join(populated))

    repo = destination / "workspace"
    repo.mkdir(parents=True)
    dropped = _copy_git_metadata(git_dir, common, repo / ".git")
    for row in rows:
        origin, copy = source / row["path"], repo / row["path"]
        copy.parent.mkdir(parents=True, exist_ok=True)
        if row["kind"] == "gitlink":
            copy.mkdir(exist_ok=True)
        elif row["kind"] == "symlink":
            copy.symlink_to(os.readlink(origin))
        else:
            shutil.copyfile(origin, copy, follow_symlinks=False)
            copy.chmod(0o755 if row["executable"] else 0o644)
    adjustments = _adjust_mirror_config(repo, layout, common)
    _git(repo, "update-index", "-q", "--refresh", check=False)  # stat cache only; contents unchanged

    if git_state(source) != state or fingerprint_workspace(source) != fingerprint:
        raise RuntimeError("Worker workspace changed while it was mirrored; review cannot start")
    checks = {"fingerprint": fingerprint_workspace(repo) == fingerprint,
              "git_state": git_state(repo) == state,
              "git_status": git_status_view(repo) == status}
    if not all(checks.values()):
        raise RuntimeError("Mirror does not reproduce the worker state: "
                           + ", ".join(name for name, ok in checks.items() if not ok))
    manifest = {"mode": MODE, "workspace": str(repo), "source_workspace": str(source),
                "git_layout": layout, "dropped_other_worktrees": dropped, "config_adjustments": adjustments,
                "git_state": state, "git_state_digest": digest, "candidate_hash": fingerprint,
                "git_status_sha256": _sha(status), "checks": checks, "files": rows,
                "deleted_tracked_paths": deleted, "elapsed_seconds": time.time() - started}
    (destination / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return manifest
