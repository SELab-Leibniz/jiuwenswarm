"""Ported prototype tests for rlar-upstream-v2 (handoff reference-ext).

The assertions are unchanged; only the import paths and the template location
move into :mod:`jiuwenswarm.pact`.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.pact.artifacts import fingerprint_workspace
from jiuwenswarm.pact import rlar_upstream as up

HERE = Path(__file__).resolve().parent
TEMPLATES = up.TEMPLATE_DIR
VIEWS = (("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"),
         ("log", "--all", "--format=%H %P %s"), ("branch", "-a", "-vv"), ("stash", "list"),
         ("diff",), ("diff", "--cached"), ("tag",), ("rev-parse", "--abbrev-ref", "HEAD"))


def git(cwd: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True).stdout


def views(repo: Path, skip: tuple[str, ...] = ()) -> dict:
    return {" ".join(args): git(repo, *args) for args in VIEWS if args[0] not in skip}


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "global-ignore").write_text("*.log\n")
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Tester\n\temail = tester@example.com\n"
        "[init]\n\tdefaultBranch = main\n[protocol \"file\"]\n\tallow = always\n"
        "[commit]\n\tgpgsign = false\n"
        f"[core]\n\texcludesFile = {home / 'global-ignore'}\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_GLOBAL"):
        monkeypatch.delenv(name, raising=False)


def make_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    git(root, "init", "-q")
    (root / "app.py").write_text("value = 1\n")
    (root / "keep.txt").write_text("keep\n")
    (root / "gone.txt").write_text("to be deleted\n")
    (root / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (root / ".gitignore").write_text("build/\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    return root


def worker_like_state(repo: Path) -> None:
    """Branch with a commit, a tag, a stash, staged and unstaged edits, untracked, deletion, mode, symlink."""
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("value = 2\n")
    git(repo, "commit", "-qam", "feature work")
    git(repo, "tag", "v1")
    (repo / "keep.txt").write_text("stashed\n")
    git(repo, "stash", "-q")
    (repo / "app.py").write_text("value = 3\n")
    git(repo, "add", "app.py")
    (repo / "app.py").write_text("value = 4\n")
    (repo / "notes.md").write_text("untracked\n")
    (repo / "debug.log").write_text("ignored only by the global excludes file\n")
    (repo / "gone.txt").unlink()
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("keep.txt")
    (repo / "build").mkdir()
    (repo / "build" / "out.o").write_text("ignored build output\n")


# ---------------------------------------------------------------- prompt, schema, skill, env, CLI

def upstream_literals() -> dict:
    tree = ast.parse((TEMPLATES / "rlar-init.py").read_text())
    return {node.targets[0].id: ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            and getattr(node.targets[0], "id", None) in ("REVIEW_PROMPT", "SAID")}


def test_prompt_is_upstream_concatenation_without_packet():
    pinned, literals = up.load_pinned(), upstream_literals()
    assert pinned["REVIEW_PROMPT"] == literals["REVIEW_PROMPT"] and pinned["SAID"] == literals["SAID"]
    prompt = up.build_prompt(pinned, "Make the parser accept tabs.", "Done; tests pass.")
    assert prompt == (literals["REVIEW_PROMPT"] + "Make the parser accept tabs."
                      + literals["SAID"].format(said="Done; tests pass."))
    for leaked in ("review_packet", "previous_review", "snapshot_workspace", "candidate_patch",
                   "observations", "review_time_limit", "deadline_unix", "reviewer_mode"):
        assert leaked not in prompt


def test_prompt_example_is_stable():
    example = json.loads((HERE / "prompt-example.json").read_text())
    prompt = up.build_prompt(up.load_pinned(), up.effective_task(example["task"]), example["said"])
    assert prompt == (HERE / "prompt-example.txt").read_text()
    assert hashlib.sha256(prompt.encode()).hexdigest() == example["prompt_sha256"]


def test_claim_with_braces_is_inserted_verbatim():
    prompt = up.build_prompt(up.load_pinned(), "T", "kept {said} and {} as written")
    assert "<agent_said>\nkept {said} and {} as written\n</agent_said>" in prompt


def test_user_additions_are_plain_numbered_text():
    additions = [{"revision": 2, "source": "user_prompt", "text": "Also handle tabs."},
                 {"revision": 3, "source": "user_prompt", "text": "Keep the public API."}]
    assert up.effective_task("Original.", additions) == (
        "Original.\n\nUser additions to the task, in order:\n1. Also handle tabs.\n2. Keep the public API.")
    assert up.effective_task("Original.", []) == "Original."
    with pytest.raises(ValueError):
        up.effective_task("", [])


def test_schema_is_the_upstream_review_model():
    schema = up.load_pinned()["schema"]
    assert schema["additionalProperties"] is False and schema["required"] == ["done", "notes"]
    assert schema["properties"]["done"]["type"] == "boolean"
    assert schema["properties"]["notes"]["type"] == "string"
    assert up.schema_suffix(schema).startswith("\n\nReturn only one JSON object that matches this JSON Schema:\n")


def test_pinned_file_change_is_refused(tmp_path):
    copy = tmp_path / "templates"
    copy.mkdir()
    for path in TEMPLATES.iterdir():
        (copy / path.name).write_bytes(path.read_bytes())
    (copy / "review-notes.SKILL.md").write_text("edited\n")
    with pytest.raises(ValueError, match="Pinned file changed"):
        up.load_pinned(copy)


def test_skill_is_installed_verbatim_and_env_has_no_pact_paths(tmp_path):
    path = up.install_skill(tmp_path / "profile", up.load_pinned())
    assert path == tmp_path / "profile" / "skills" / "review-notes" / "SKILL.md"
    assert path.read_bytes() == (TEMPLATES / "review-notes.SKILL.md").read_bytes()
    env = up.reviewer_env({"PATH": "/bin", "PACT_RUN_DIR": "/r", "PACT_HOME": "/h",
                           "PACT_PROCESS_REGISTRY": "/p", "PACT_REVIEW_DEADLINE_UNIX": "1", "PACT_ROLE": "worker"})
    assert env == {"PATH": "/bin", "PACT_ROLE": "reviewer"}


def test_cli_command_adds_skill_tool_and_schema():
    schema = up.load_pinned()["schema"]
    command = up.cli_command("/opt/codeagent", model="deepseek-flash", effort="max", schema=schema)
    assert command[command.index("--tools") + 1] == "Read,Glob,Grep,Bash,Skill"
    assert "Skill" in command[command.index("--allowedTools"):command.index("--model")]
    assert json.loads(command[command.index("--json-schema") + 1]) == schema
    assert command[-1] == "--print"
    assert "--json-schema" not in up.cli_command("/opt/codeagent", model="m", effort="max", schema=None)


def test_read_verdict_prefers_structured_output_and_falls_back_to_text():
    def result(**fields):
        return [{"type": "result", "subtype": "success", "is_error": False, **fields}]
    assert up.read_verdict(result(structured_output={"done": False, "notes": "Fix a.py:3.\n"}, result="x")) == (
        {"done": False, "notes": "Fix a.py:3.\n"}, "structured_output")
    verdict, source = up.read_verdict(result(result='Review:\n{"done": true, "notes": ""}'))
    assert verdict == {"done": True, "notes": ""} and source == "result_text"
    for bad in ({"done": "yes", "notes": "x"}, {"done": False, "notes": " "}, {"done": True, "notes": "", "x": 1}):
        with pytest.raises(ValueError):
            up.read_verdict(result(structured_output=bad))
    with pytest.raises(ValueError):
        up.read_verdict([{"type": "result", "subtype": "error_max_turns", "is_error": True}])


# ---------------------------------------------------------------- git state and mirror

def test_mirror_reproduces_the_worker_git_view(tmp_path):
    repo = make_repo(tmp_path / "worker")
    worker_like_state(repo)
    before = views(repo)
    index_before = (repo / ".git" / "index").read_bytes()
    manifest = up.mirror_workspace(repo, tmp_path / "mirror")
    mirror = Path(manifest["workspace"])
    assert (repo / ".git" / "index").read_bytes() == index_before  # the worker repository is only read
    assert views(mirror) == before
    assert manifest["checks"] == {"fingerprint": True, "git_state": True, "git_status": True}
    assert manifest["git_layout"] == "directory" and manifest["config_adjustments"] == []
    assert up.git_state(mirror) == up.git_state(repo)
    assert (mirror / "debug.log").is_file() and not (mirror / "build").exists()
    assert os.readlink(mirror / "link") == "keep.txt" and os.access(mirror / "run.sh", os.X_OK)


def test_mirror_changes_never_reach_the_worker(tmp_path):
    repo = make_repo(tmp_path / "worker")
    worker_like_state(repo)
    state, fingerprint = up.git_state(repo), fingerprint_workspace(repo)
    mirror = Path(up.mirror_workspace(repo, tmp_path / "mirror")["workspace"])
    git(mirror, "add", "-A")
    git(mirror, "commit", "-qm", "reviewer commit")
    git(mirror, "checkout", "-q", "-b", "reviewer-branch")
    git(mirror, "stash", "drop", "-q")
    (mirror / "app.py").write_text("changed by the reviewer\n")
    assert up.git_state(repo) == state and fingerprint_workspace(repo) == fingerprint


def test_git_digest_tracks_commit_branch_and_staging_while_fingerprint_does_not(tmp_path):
    repo = make_repo(tmp_path / "worker")
    (repo / "app.py").write_text("value = 2\n")
    fingerprint, digests = fingerprint_workspace(repo), [up.git_state_digest(repo)]
    git(repo, "add", "app.py")
    digests.append(up.git_state_digest(repo))
    git(repo, "commit", "-qm", "commit only")
    digests.append(up.git_state_digest(repo))
    git(repo, "checkout", "-q", "-b", "other")
    digests.append(up.git_state_digest(repo))
    assert fingerprint_workspace(repo) == fingerprint
    assert len(set(digests)) == 4


def test_linked_worktree_mirror_has_its_own_head_index_and_no_main_state(tmp_path):
    main = make_repo(tmp_path / "main")
    worktree = tmp_path / "wt"
    git(main, "worktree", "add", "-q", "-b", "feature", str(worktree))
    (worktree / "app.py").write_text("value = 9\n")
    git(worktree, "add", "app.py")
    (worktree / "extra.txt").write_text("untracked\n")
    # Per-worktree files that only the main worktree has must not appear in the mirror.
    (main / ".git" / "MERGE_MSG").write_text("main worktree only\n")
    (main / ".git" / "BISECT_LOG").write_text("main worktree only\n")
    before = views(worktree, skip=("branch",))
    manifest = up.mirror_workspace(worktree, tmp_path / "mirror")
    mirror = Path(manifest["workspace"])
    assert manifest["git_layout"] == "linked_worktree" and manifest["dropped_other_worktrees"] == 1
    assert (mirror / ".git").is_dir() and not (mirror / ".git" / "worktrees").exists()
    assert not (mirror / ".git" / "MERGE_MSG").exists() and not (mirror / ".git" / "BISECT_LOG").exists()
    # `git worktree add` writes the worktree's own ORIG_HEAD; the mirror carries that one.
    own = main / ".git" / "worktrees" / "wt"
    assert (mirror / ".git" / "ORIG_HEAD").read_bytes() == (own / "ORIG_HEAD").read_bytes()
    assert (mirror / ".git" / "HEAD").read_bytes() == (own / "HEAD").read_bytes() == b"ref: refs/heads/feature\n"
    assert views(mirror, skip=("branch",)) == before
    # Known difference: `git branch` no longer marks branches checked out in other worktrees with "+".
    assert b"+ main" in git(worktree, "branch") and b"+ main" not in git(mirror, "branch")


def test_worktree_of_a_bare_repository_is_mirrored(tmp_path):
    origin = make_repo(tmp_path / "origin")
    bare = tmp_path / "bare.git"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(bare))
    worktree = tmp_path / "wt"
    git(bare, "worktree", "add", "-q", str(worktree), "main")
    (worktree / "app.py").write_text("value = 5\n")
    before = views(worktree, skip=("branch",))
    manifest = up.mirror_workspace(worktree, tmp_path / "mirror")
    assert "core.bare=false" in manifest["config_adjustments"]
    assert views(Path(manifest["workspace"]), skip=("branch",)) == before


def test_unborn_and_detached_heads(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    (empty / "a.txt").write_text("x\n")
    git(empty, "add", "a.txt")
    state = up.git_state(empty)
    assert state["head"] is None and state["symbolic_ref"] == "refs/heads/main"
    mirror = Path(up.mirror_workspace(empty, tmp_path / "m1")["workspace"])
    assert git(mirror, "status", "--porcelain=v2", "--branch") == git(empty, "status", "--porcelain=v2", "--branch")
    repo = make_repo(tmp_path / "detached")
    git(repo, "checkout", "-q", "--detach")
    assert up.git_state(repo)["symbolic_ref"] is None
    manifest = up.mirror_workspace(repo, tmp_path / "m2")
    assert views(Path(manifest["workspace"])) == views(repo)


def test_locked_repository_is_not_mirrored(tmp_path):
    repo = make_repo(tmp_path / "worker")
    (repo / ".git" / "index.lock").write_text("")
    with pytest.raises(RuntimeError, match="locked"):
        up.mirror_workspace(repo, tmp_path / "mirror", lock_wait=0.2)
    assert not (tmp_path / "mirror").exists()


def test_unmerged_index_is_rejected(tmp_path):
    repo = make_repo(tmp_path / "worker")
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "app.py").write_text("side\n")
    git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "main")
    (repo / "app.py").write_text("main\n")
    git(repo, "commit", "-qam", "main")
    subprocess.run(["git", "-C", str(repo), "merge", "-q", "side"], capture_output=True)
    with pytest.raises(ValueError, match="Unmerged"):
        up.mirror_workspace(repo, tmp_path / "mirror")


def test_populated_submodule_is_unsupported_and_unpopulated_is_mirrored(tmp_path):
    sub = make_repo(tmp_path / "sub")
    repo = make_repo(tmp_path / "worker")
    git(repo, "submodule", "add", "-q", str(sub), "vendor/sub")
    git(repo, "commit", "-qm", "add submodule")
    with pytest.raises(up.MirrorUnsupported):
        up.mirror_workspace(repo, tmp_path / "m1")
    git(repo, "submodule", "deinit", "-q", "-f", "vendor/sub")
    manifest = up.mirror_workspace(repo, tmp_path / "m2")
    assert views(Path(manifest["workspace"])) == views(repo)


def test_destination_and_checkpoint_rules(tmp_path):
    repo = make_repo(tmp_path / "worker")
    with pytest.raises(ValueError):
        up.mirror_workspace(repo, repo / "inside")
    (tmp_path / "exists").mkdir()
    with pytest.raises(FileExistsError):
        up.mirror_workspace(repo, tmp_path / "exists")
    with pytest.raises(RuntimeError, match="checkpoint"):
        up.mirror_workspace(repo, tmp_path / "m1", expected_fingerprint="0" * 64)
    with pytest.raises(RuntimeError, match="git state"):
        up.mirror_workspace(repo, tmp_path / "m2", expected_git_digest="0" * 64)
    manifest = up.mirror_workspace(repo, tmp_path / "m3", expected_fingerprint=fingerprint_workspace(repo),
                                   expected_git_digest=up.git_state_digest(repo))
    assert manifest["git_state_digest"] == up.git_state_digest(repo)


def test_settings_that_tie_the_mirror_to_the_worker_are_adjusted(tmp_path):
    base = make_repo(tmp_path / "base")
    repo = tmp_path / "worker"
    git(tmp_path, "clone", "-q", "--shared", str(base), str(repo))
    alternates = repo / ".git" / "objects" / "info" / "alternates"
    alternates.write_text(os.path.relpath(base / ".git" / "objects", repo / ".git" / "objects") + "\n")
    git(repo, "config", "core.fsmonitor", "false")
    git(repo, "config", "core.worktree", str(repo))
    before = views(repo)
    manifest = up.mirror_workspace(repo, tmp_path / "mirror")
    assert set(manifest["config_adjustments"]) == {"unset core.worktree", "unset core.fsmonitor",
                                                   "alternates made absolute"}
    assert views(Path(manifest["workspace"])) == before
