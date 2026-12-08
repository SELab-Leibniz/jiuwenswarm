"""Immutable workspace candidates and faithful DeepSWE grading summaries.

Callers must stop workspace writers before taking a final candidate. Only tracked
paths and git's non-ignored untracked paths are included. Ignored source files are
not guessed into a candidate; this selection rule is recorded in every manifest.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import Any


def _git(root: Path, *args: str, input: bytes | None = None) -> bytes:
    env = dict(os.environ)
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_AUTHOR_NAME": "PACT snapshot", "GIT_AUTHOR_EMAIL": "snapshot@localhost",
                "GIT_COMMITTER_NAME": "PACT snapshot", "GIT_COMMITTER_EMAIL": "snapshot@localhost"})
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG_COUNT"):
        env.pop(name, None)
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "commit.gpgsign=false",
         "-c", "core.autocrlf=false", "-C", str(root), *args],
        input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
    if result.returncode:
        raise RuntimeError("git " + args[0] + " failed: " + result.stderr.decode(errors="replace"))
    return result.stdout


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _paths(root: Path, *args: str) -> list[str]:
    return [os.fsdecode(value) for value in _git(root, "ls-files", "-z", *args).split(b"\0") if value]


def _inventory(workspace: Path) -> tuple[list[dict[str, Any]], list[str]]:
    tracked = set(_paths(workspace, "--cached"))
    gitlinks = {}
    for entry in _git(workspace, "ls-files", "--stage", "-z").split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        if stage != b"0":
            raise ValueError("Unmerged candidate index")
        if mode == b"160000":
            gitlinks[os.fsdecode(path)] = oid.decode()
    names = sorted(tracked | set(_paths(workspace, "--others", "--exclude-standard")))
    rows, deleted = [], []
    for name in names:
        rel = Path(name)
        if rel.is_absolute() or ".." in rel.parts or ".git" in rel.parts:
            raise ValueError("Unsafe candidate path")
        path = workspace / rel
        if name in gitlinks and not path.is_symlink() and (not path.exists() or path.is_dir()):
            oid = gitlinks[name]
            row = {"path": name, "kind": "gitlink", "executable": False,
                   "size": len(oid), "sha256": _sha(oid.encode()), "git_oid": oid}
            if path.exists() and any(path.iterdir()):
                top = Path(os.fsdecode(_git(path, "rev-parse", "--show-toplevel")).strip()).resolve()
                if top != path.resolve():
                    raise ValueError("Populated submodule is not an independent Git checkout: " + name)
                if (_git(path, "rev-parse", "HEAD").decode().strip() != oid
                        or _git(path, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none")):
                    raise ValueError("Modified submodule requires separate export: " + name)
                row["content_hash"] = fingerprint_workspace(path)
            rows.append(row)
            continue
        if not path.exists() and not path.is_symlink():
            if name in tracked:
                deleted.append(name)
            continue
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            data = os.fsencode(os.readlink(path))
            kind, executable = "symlink", False
        elif stat.S_ISREG(info.st_mode):
            data = path.read_bytes()
            kind, executable = "file", bool(info.st_mode & 0o111)
        else:
            raise ValueError("Unsupported candidate entry (including submodules): " + name)
        rows.append({"path": name, "kind": kind, "executable": executable,
                     "size": len(data), "sha256": _sha(data)})
    return rows, deleted


def fingerprint_workspace(workspace: Path) -> str:
    """Hash selected file contents and unpopulated submodule commit references."""
    rows, _ = _inventory(Path(workspace).resolve())
    return _sha(json.dumps(rows, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode())


def _copy_candidate_rows(source: Path, repo: Path, rows: list[dict]) -> None:
    for row in rows:
        src, dst = source / row["path"], repo / row["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        if row["kind"] == "gitlink":
            if "content_hash" in row:
                _git(src, "clone", "--no-hardlinks", "--no-checkout", "--", str(src), str(dst))
                _git(dst, "read-tree", row["git_oid"])
                child_rows, _ = _inventory(src)
                _copy_candidate_rows(src, dst, child_rows)
                if fingerprint_workspace(dst) != row["content_hash"]:
                    raise RuntimeError("Submodule bytes changed during snapshot: " + row["path"])
            else:
                dst.mkdir()
        elif row["kind"] == "symlink":
            dst.symlink_to(os.readlink(src))
        else:
            shutil.copyfile(src, dst, follow_symlinks=False)
            dst.chmod(0o755 if row["executable"] else 0o644)


def snapshot_workspace(workspace: Path, destination: Path,
                       base_commit: str | None = None) -> dict[str, Any]:
    """Make a separate committed candidate without modifying the worker repo.

    The destination must not exist. On a concurrent workspace mutation this raises
    rather than certifying a mixed-time snapshot. Caller should archive the error.
    """
    source = Path(workspace).resolve()
    destination = Path(destination).resolve()
    if destination == source or source in destination.parents:
        raise ValueError("Snapshot metadata must be outside the worker workspace")
    if destination.exists():
        raise FileExistsError(destination)
    source_top = Path(os.fsdecode(_git(source, "rev-parse", "--show-toplevel")).strip()).resolve()
    if source_top != source:
        raise ValueError("workspace must be the Git repository root")
    head = _git(source, "rev-parse", "HEAD").decode().strip()
    base = _git(source, "rev-parse", "--verify", (base_commit or head) + "^{commit}").decode().strip()
    rows, deleted = _inventory(source)
    original_links = {}
    for entry in _git(source, "ls-tree", "-r", "-z", base).split(b"\0"):
        if entry.startswith(b"160000 "):
            metadata, name = entry.split(b"\t", 1)
            original_links[os.fsdecode(name)] = metadata.split()[-1].decode()
    if original_links != {r["path"]: r["git_oid"] for r in rows if r["kind"] == "gitlink"}:
        raise ValueError("Changed submodule references require separate deliverable objects")
    before = fingerprint_workspace(source)
    status = _git(source, "status", "--porcelain=v1", "-z")
    staged = _git(source, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--cached", "HEAD")
    unstaged = _git(source, "diff", "--binary", "--no-ext-diff", "--no-textconv")
    destination.mkdir(parents=True)
    repo = destination / "workspace"
    _git(source, "clone", "--no-hardlinks", "--no-checkout", "--", str(source), str(repo))
    _copy_candidate_rows(source, repo, rows)
    # Populate raw blobs rather than running git-add clean filters. Preserve
    # exact bytes even when the repo has .gitattributes conversion rules.
    _git(repo, "read-tree", "--empty")
    index_entries = []
    for row in rows:
        path = repo / row["path"]
        if row["kind"] == "gitlink":
            index_entries.append(b"160000 " + row["git_oid"].encode() + b"\t" + os.fsencode(row["path"]) + b"\0")
            continue
        data = os.fsencode(os.readlink(path)) if row["kind"] == "symlink" else path.read_bytes()
        blob = _git(repo, "hash-object", "-w", "--stdin", input=data).strip()
        mode = b"120000" if row["kind"] == "symlink" else b"100755" if row["executable"] else b"100644"
        index_entries.append(mode + b" " + blob + b"\t" + os.fsencode(row["path"]) + b"\0")
    _git(repo, "update-index", "-z", "--index-info", input=b"".join(index_entries))
    _git(repo, "commit", "--allow-empty", "--no-verify", "-m", "PACT final workspace snapshot")
    final = _git(repo, "rev-parse", "HEAD").decode().strip()
    tree = _git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    after = fingerprint_workspace(source)
    copied = fingerprint_workspace(repo)
    if before != after or copied != before:
        raise RuntimeError("Workspace changed during snapshot; candidate is not certified")
    patch = _git(repo, "diff", "--binary", "--no-ext-diff", "--no-textconv", base, final, "--")
    patch_path = destination / "model.patch"
    patch_path.write_bytes(patch)
    (destination / "worker-status.z").write_bytes(status)
    (destination / "worker-staged.patch").write_bytes(staged)
    (destination / "worker-unstaged.patch").write_bytes(unstaged)
    source_index = _git(source, "rev-parse", "--git-path", "index").decode().strip()
    index_path = Path(source_index)
    if not index_path.is_absolute():
        index_path = source / index_path
    if index_path.is_file():
        shutil.copyfile(index_path, destination / "worker-index")
    result = {
        "workspace": str(repo), "source_workspace": str(source),
        "worker_head": head, "base_commit": base, "final_snapshot_commit": final,
        "final_tree_hash": tree, "candidate_hash": before,
        "model_patch_sha256": _sha(patch), "patch": str(patch_path),
        "artifact_source": "host_final_snapshot", "selection_policy":
        "tracked plus git ls-files --others --exclude-standard; ignored untracked files excluded",
        "files": rows, "deleted_tracked_paths": deleted,
        "has_uncommitted_changes": bool(status),
    }
    result["manifest"] = str(destination / "manifest.json")
    (destination / "manifest.json").write_text(json.dumps(result, ensure_ascii=True, indent=2) + "\n")
    return result


def _read_json(path: Path, warnings: list[str]) -> Any:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        warnings.append(path.name + ": " + type(exc).__name__)
        return None


def parse_grade(verifier_dir: Path, task_config: Path, *, timed_out: bool = False) -> dict[str, Any]:
    """Preserve official scores, and keep partial observations distinct."""
    directory, config_path = Path(verifier_dir), Path(task_config)
    config = json.loads(config_path.read_text())
    groups = {group: list(dict.fromkeys(str(x).strip() for x in config[group + "_node_ids"]
                                       if str(x).strip())) for group in ("p2p", "f2p")}
    group_sets = {group: set(ids) for group, ids in groups.items()}
    warnings: list[str] = []
    official = _read_json(directory / "reward.json", warnings)
    ctrf = _read_json(directory / "ctrf.json", warnings)
    needed = {"reward", "p2p_passed", "p2p_total", "f2p_passed", "f2p_total", "p2p", "f2p"}
    valid = isinstance(official, dict) and needed.issubset(official) and official.get("reward") in (0, 1)
    if valid:
        for group in groups:
            total, passed = official[group + "_total"], official[group + "_passed"]
            if (type(total) is not int or type(passed) is not int or
                    total != len(groups[group]) or not 0 <= passed <= total):
                warnings.append("Official " + group + " counts do not match the frozen test set")
                valid = False
    observations: dict[tuple[str, str], dict[str, Any]] = {}
    rank = {"passed": 0, "skipped": 1, "missing": 2, "unknown": 2, "failed": 3}
    entries = ctrf.get("results", {}).get("tests", []) if isinstance(ctrf, dict) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", ""))
        group = next((g for g in groups if name.startswith("[" + g + "] ")), None)
        if group is None:
            continue
        node_id = name[len(group) + 3:]
        if node_id not in group_sets[group]:
            continue
        status = str(entry.get("status", "unknown"))
        message = str(entry.get("message", ""))
        if "missing from report" in message:
            status = "missing"
        if status not in rank:
            status = "unknown"
        key = group, node_id
        if key not in observations or rank[status] >= rank[observations[key]["observed_status"]]:
            observations[key] = {"group": group, "test_id": node_id, "observed_status": status,
                                 "official_status": entry.get("status"), "message": message}
    tests = []
    for group, ids in groups.items():
        for node_id in ids:
            tests.append(observations.get((group, node_id), {
                "group": group, "test_id": node_id, "observed_status": "unknown",
                "official_status": None, "message": "No per-test observation available"}))
    crash_sentinel = (directory / "reward.txt").is_file() and (directory / "reward.txt").read_text().strip() == "-1"
    result: dict[str, Any] = {
        "official": official, "reward": official["reward"] if valid else None,
        "scoring_complete": bool(valid), "timed_out": bool(timed_out),
        "grading_status": "scored" if valid else ("verifier_timeout" if timed_out else
                          "verifier_error" if crash_sentinel else "incomplete"),
        "metric_source": "official" if valid else "derived_partial" if observations else "unavailable",
        "crash_sentinel": crash_sentinel, "tests": tests, "warnings": warnings,
        "config_sha256": _sha(config_path.read_bytes()),
    }
    for group, ids in groups.items():
        subset = [row for row in tests if row["group"] == group]
        result[group + "_node_ids"] = ids
        result["expected_" + group + "_total"] = len(ids)
        result["observed_" + group + "_passed"] = sum(row["observed_status"] == "passed" for row in subset)
        for status in rank:
            result[group + "_" + status + "_count"] = sum(row["observed_status"] == status for row in subset)
        for suffix in ("passed", "total"):
            result[group + "_" + suffix] = official[group + "_" + suffix] if valid else None
        result[group + "_ratio"] = official[group] if valid else None
    return result
