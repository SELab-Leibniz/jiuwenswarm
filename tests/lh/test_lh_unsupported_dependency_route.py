"""Route a hosted ``--lh`` run-JSON whose dependencies the suite cannot hand to its checks.

A suite run judges candidates with public checks executed in a fresh checkout
that receives the project's installed dependencies only through the hosted
dependency capture.  When the workspace installs Node dependencies in a layout
that capture rejects or skips, those checks have no test runner; the process
entry then runs the document as an ordinary one-shot run instead.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from jiuwenswarm.lh import run_json as run_json_module
from jiuwenswarm.lh.dependency_environment import (
    capture_dependency_input,
    descriptor_cleanup_available,
    unsupported_dependency_layout,
)

pytestmark = pytest.mark.skipif(
    not descriptor_cleanup_available(), reason="hosted dependency capture is unavailable on this platform"
)


@pytest.fixture(autouse=True)
def isolated_git_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The preflight reads every Git configuration scope; keep the test machine's own out of it."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def npm_repo(tmp_path: Path, *, track_lock: bool, roots: tuple[str, ...]) -> Path:
    """An npm project whose dependencies are installed (untracked) under ``roots``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "route@example.invalid")
    git(repo, "config", "user.name", "Route test")
    lock = {"name": "p", "lockfileVersion": 3, "packages": {"": {"name": "p"}, "node_modules/dep": {"version": "1.0.0"}}}
    # npm records only the installed packages in node_modules/.package-lock.json.
    installed = {"name": "p", "lockfileVersion": 3, "packages": {"node_modules/dep": {"version": "1.0.0"}}}
    write(repo / "package.json", json.dumps({"name": "p", "devDependencies": {"dep": "1.0.0"}}) + "\n")
    write(repo / "package-lock.json", json.dumps(lock) + "\n")
    ignore = "node_modules/\n" + ("" if track_lock else "package-lock.json\n")
    write(repo / ".gitignore", ignore)
    for root in roots:
        parent = root[: -len("node_modules")].rstrip("/")
        if parent:
            write(repo / parent / "package.json", json.dumps({"name": parent.replace("/", "-")}) + "\n")
        write(repo / root / "dep/package.json", '{"name":"dep","version":"1.0.0"}\n')
        write(repo / root / ".package-lock.json", json.dumps(installed) + "\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "baseline")
    return repo


def test_a_project_without_node_modules_keeps_lh(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo / "main.py", "print(1)\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.email=a@b.invalid", "-c", "user.name=a", "commit", "-qm", "b")
    decision = unsupported_dependency_layout(repo)
    assert (decision.status, decision.reason_code, decision.routes) == ("not_applicable", "no_node_modules", False)


def test_a_supported_root_npm_install_keeps_lh(tmp_path):
    repo = npm_repo(tmp_path, track_lock=True, roots=("node_modules",))
    decision = unsupported_dependency_layout(repo)
    assert (decision.status, decision.routes) == ("supported", False)
    # The preflight agrees with the capture it predicts.
    record = capture_dependency_input(repo, tmp_path / "input")
    assert record["status"] == "ready"


def test_an_untracked_lock_is_reported_and_leaves_the_workspace_untouched(tmp_path):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    before = sorted(str(p.relative_to(repo)) for p in repo.rglob("*"))
    decision = unsupported_dependency_layout(repo)
    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "npm_untracked_lock", True,
    )
    assert sorted(str(p.relative_to(repo)) for p in repo.rglob("*")) == before
    assert capture_dependency_input(repo, tmp_path / "input")["status"] == "skipped"


def test_npm_roots_outside_the_repository_root_are_reported(tmp_path):
    repo = npm_repo(tmp_path, track_lock=True, roots=("backend/node_modules", "frontend/node_modules"))
    # The root lock claims neither subdirectory and neither has its own lock: not a
    # layout the decision table names, so the run keeps --lh and the capture rejects it.
    decision = unsupported_dependency_layout(repo)
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "npm_unrecognised_roots", False)
    assert capture_dependency_input(repo, tmp_path / "input")["status"] == "rejected"


def test_independent_npm_projects_are_reported(tmp_path):
    repo = npm_repo(tmp_path, track_lock=True, roots=("backend/node_modules", "frontend/node_modules"))
    for project in ("backend", "frontend"):
        (repo / project / "package-lock.json").write_text((repo / "package-lock.json").read_text())
    git(repo, "rm", "-q", "package-lock.json")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "independent projects")
    decision = unsupported_dependency_layout(repo)
    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "npm_multi_root_independent", True,
    )


def test_a_git_failure_is_not_reported_as_a_layout(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    (repo / ".git").rename(repo / ".git-moved")
    decision = unsupported_dependency_layout(repo)
    assert (decision.status, decision.routes) == ("inspection_failed", False)


def run_document(tmp_path: Path, workspace: Path) -> Path:
    document = tmp_path / "run.json"
    document.write_text(json.dumps({
        "schema_version": "0.1", "type": "run", "input": "do the task",
        "mode": "agent.code.normal", "max_turns": 500, "timeout_seconds": 600,
        "workspace": {"cwd": str(workspace), "project_dir": str(workspace), "trusted_dirs": [str(workspace)]},
    }))
    return document


def test_the_router_names_the_reason_for_an_unsupported_suite(tmp_path):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    reason = run_json_module.lh_unsupported_reason(str(run_document(tmp_path, repo)), [])
    assert reason is not None and "not tracked" in reason


@pytest.mark.parametrize(
    "argv",
    [["--no-dependency-materialization"], ["--workflow", "benchmark"]],
)
def test_the_router_keeps_lh_when_the_suite_does_not_capture_dependencies(tmp_path, argv):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    assert run_json_module.lh_unsupported_reason(str(run_document(tmp_path, repo)), argv) is None


def test_the_router_keeps_lh_for_stdin_and_unreadable_documents(tmp_path):
    assert run_json_module.lh_unsupported_reason("-", []) is None
    assert run_json_module.lh_unsupported_reason(str(tmp_path / "missing.json"), []) is None


def test_the_process_entry_runs_an_unsupported_document_without_lh(tmp_path, monkeypatch, capsys):
    from jiuwenswarm.channels.process_cli import main as main_module
    from jiuwenswarm.channels.process_cli import machine_entry

    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(run_json_module, "lh_unsupported_reason", lambda source, argv: "layout reason")
    monkeypatch.setattr(run_json_module, "execute_lh_run_json", lambda source, argv: calls.append(("lh", source)) or 0)
    monkeypatch.setattr(machine_entry, "execute_source", lambda source, **kw: calls.append(("normal", source)) or 0)
    monkeypatch.setattr(main_module.sys, "argv", ["jiuwenswarm-process", "--run-json", "doc.json", "--lh"])
    with pytest.raises(SystemExit) as exited:
        main_module.main()
    assert exited.value.code == 0
    assert calls == [("normal", "doc.json")]
    assert "layout reason" in capsys.readouterr().err


def test_the_process_entry_keeps_lh_for_a_supported_document(tmp_path, monkeypatch):
    from jiuwenswarm.channels.process_cli import main as main_module
    from jiuwenswarm.channels.process_cli import machine_entry

    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(run_json_module, "lh_unsupported_reason", lambda source, argv: None)
    monkeypatch.setattr(run_json_module, "execute_lh_run_json", lambda source, argv: calls.append(("lh", source)) or 0)
    monkeypatch.setattr(machine_entry, "execute_source", lambda source, **kw: calls.append(("normal", source)) or 0)
    monkeypatch.setattr(main_module.sys, "argv", ["jiuwenswarm-process", "--run-json", "doc.json", "--lh"])
    with pytest.raises(SystemExit):
        main_module.main()
    assert calls == [("lh", "doc.json")]
