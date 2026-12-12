# Copyright (c) 2026 Chrys. All rights reserved.

"""The hosted-suite dependency preflight returns one decision taken over all of its checks.

``unsupported_dependency_layout`` is read-only. It runs every layout check the
capture applies, proves that the caller's workspace and the run's prepared S0
tree agree about every file it reads, and summarises by a fixed priority. Only
an ``unsupported_layout`` or one of three unsafe findings routes the request.
Every Git-semantics case runs with its own ``HOME`` and ``XDG_CONFIG_HOME``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from jiuwenswarm.lh.dependency_environment import (
    LayoutDecision,
    capture_dependency_input,
    descriptor_cleanup_available,
    unsupported_dependency_layout,
)

pytestmark = pytest.mark.skipif(
    not descriptor_cleanup_available(), reason="hosted dependency capture is unavailable on this platform"
)


@pytest.fixture(autouse=True)
def isolated_git_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private user configuration, really seen by every Git child process."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    return home


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=Preflight", "-c", "user.email=preflight@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    return done.stdout


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def jtext(value: object) -> str:
    return json.dumps(value) + "\n"


def committed(repo: Path, files: dict[str, str]) -> Path:
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    for name, text in files.items():
        write(repo / name, text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "baseline")
    return repo


def install(root: Path, packages: dict[str, str], *, record: dict | None = None) -> None:
    """Packages on disk below ``root`` and npm's own install record."""
    for name, version in packages.items():
        write(root / name / "package.json", jtext({"name": name, "version": version}))
    entries = {f"node_modules/{name}": {"version": version} for name, version in packages.items()}
    write(root / ".package-lock.json", jtext(record or {"lockfileVersion": 3, "packages": entries}))


LOCK = {"name": "p", "lockfileVersion": 3, "packages": {"": {"name": "p"}, "node_modules/dep": {"version": "1.0.0"}}}


def meriyah(tmp_path: Path, *, ignore: str = "node_modules/\npackage-lock.json\n") -> Path:
    """Only package.json is tracked; npm's lock is on disk and ignored by the tracked rules."""
    repo = committed(tmp_path / "repo", {"package.json": jtext({"name": "p"}), ".gitignore": ignore})
    write(repo / "package-lock.json", jtext(LOCK))
    install(repo / "node_modules", {"dep": "1.0.0"})
    return repo


def tracked_npm(tmp_path: Path) -> Path:
    repo = committed(
        tmp_path / "repo",
        {"package.json": jtext({"name": "p"}), "package-lock.json": jtext(LOCK), ".gitignore": "node_modules/\n"},
    )
    install(repo / "node_modules", {"dep": "1.0.0"})
    return repo


def decide(repo: Path, **options) -> LayoutDecision:
    return unsupported_dependency_layout(repo, deadline=time.time() + 60, **options)


def snapshot(repo: Path) -> list[tuple[str, int]]:
    return sorted((str(path.relative_to(repo)), path.lstat().st_mtime_ns) for path in repo.rglob("*"))


# -- the decision table -----------------------------------------------------------


def test_untracked_lock_is_an_unsupported_layout_that_routes_and_touches_nothing(tmp_path):
    repo = meriyah(tmp_path)
    before = snapshot(repo)

    decision = decide(repo)

    assert decision == LayoutDecision("unsupported_layout", "npm_untracked_lock", "npm-untracked-lock", 1)
    assert decision.routes
    assert snapshot(repo) == before
    assert decision.as_dict() == {
        "status": "unsupported_layout", "reason_code": "npm_untracked_lock", "layout": "npm-untracked-lock",
        "roots_count": 1,
    }


def test_a_supported_root_npm_install_is_supported_and_agrees_with_the_capture(tmp_path):
    repo = tracked_npm(tmp_path)

    decision = decide(repo)

    assert (decision.status, decision.layout, decision.routes) == ("supported", "npm-root", False)
    assert capture_dependency_input(repo, tmp_path / "input")["status"] == "ready"


def test_a_supported_pnpm_workspace_is_supported(tmp_path):
    from test_dependency_environment import install_modules, make_repo

    repo = make_repo(tmp_path)
    install_modules(repo)

    decision = decide(repo)

    assert (decision.status, decision.layout, decision.routes) == ("supported", "pnpm", False)


def test_no_node_modules_is_not_applicable(tmp_path):
    repo = committed(tmp_path / "repo", {"main.py": "print(1)\n"})
    assert decide(repo) == LayoutDecision("not_applicable", "no_node_modules")


def delegation(tmp_path: Path) -> Path:
    """Two independent npm projects; each install differs from its own lock."""
    repo = committed(
        tmp_path / "repo",
        {
            ".gitignore": "node_modules/\n",
            "backend/package.json": jtext({"name": "backend"}),
            "backend/package-lock.json": jtext(LOCK),
            "frontend/package.json": jtext({"name": "frontend"}),
            "frontend/package-lock.json": jtext(LOCK),
        },
    )
    for project in ("backend", "frontend"):
        write(repo / project / "node_modules/dep/package.json", jtext({"name": "dep", "version": "9.9.9"}))
    return repo


def test_independent_npm_projects_are_an_unsupported_layout_without_install_drift(tmp_path):
    decision = decide(delegation(tmp_path))

    assert decision == LayoutDecision("unsupported_layout", "npm_multi_root_independent", "npm-multi-root", 2)
    assert decision.routes


def workspace_lock(*extra: str) -> dict:
    packages = {
        "": {"name": "root", "workspaces": ["cli", "shared"]},
        "cli": {"name": "cli", "version": "1.0.0"},
        "shared": {"name": "shared", "version": "1.0.0"},
        "node_modules/cli": {"resolved": "cli", "link": True},
        "node_modules/shared": {"resolved": "shared", "link": True},
        "node_modules/dep": {"version": "1.0.0"},
        "cli/node_modules/js-yaml": {"version": "4.1.0"},
    }
    return {"name": "root", "lockfileVersion": 3, "packages": packages}


def npm_workspace(tmp_path: Path, *, drift: bool, nested_record: bool) -> Path:
    """npm workspaces with a root install and one below a workspace package (eicrud / happy-dom shape)."""
    lock = workspace_lock()
    repo = committed(
        tmp_path / "repo",
        {
            ".gitignore": "node_modules/\n",
            "package.json": jtext({"name": "root", "workspaces": ["cli", "shared"]}),
            "package-lock.json": jtext(lock),
            "cli/package.json": jtext({"name": "cli", "version": "1.0.0"}),
            "shared/package.json": jtext({"name": "shared", "version": "1.0.0"}),
        },
    )
    root_record = {"lockfileVersion": 3, "packages": {"node_modules/dep": {"version": "1.0.0"}}}
    if drift:
        root_record["packages"]["node_modules/@unrs/resolver-binding-linux-x64-gnu"] = {"version": "1.0.0"}
    install(repo / "node_modules", {"dep": "1.0.0"}, record=root_record)
    write(repo / "cli/node_modules/js-yaml/package.json", jtext({"name": "js-yaml", "version": "4.2.0"}))
    if nested_record:
        write(
            repo / "cli/node_modules/.package-lock.json",
            jtext({"lockfileVersion": 3, "packages": {"node_modules/js-yaml": {"version": "4.2.0"}}}),
        )
    return repo


@pytest.mark.parametrize(
    ("drift", "nested_record", "expected"),
    [
        (True, True, ("unsafe", "install_drift")),
        (False, True, ("unsafe", "install_drift")),
        (True, False, ("unsafe", "install_drift")),
        (False, False, ("unsafe", "install_drift")),
    ],
    ids=["eicrud", "nested-record-drifts", "root-record-drifts", "subroot-drifts"],
)
def test_npm_workspace_roots_route_and_install_drift_comes_first(tmp_path, drift, nested_record, expected):
    """Phase 1: rule B qualifies these layouts; an install that differs from the lock still routes."""
    decision = decide(npm_workspace(tmp_path, drift=drift, nested_record=nested_record))

    assert (decision.status, decision.reason_code, decision.layout) == (*expected, "npm-workspace")
    assert decision.routes


def test_a_nested_record_that_agrees_with_the_lock_is_still_a_nested_install_record(tmp_path):
    from dependency_layout_support import build_npm_workspace, jtext as indented, npm_lock

    repo = build_npm_workspace(tmp_path / "repo")
    nested = {key[len("packages/a/") :]: value for key, value in npm_lock()["packages"].items()
              if key.startswith("packages/a/node_modules/")}
    write(repo / "packages/a/node_modules/.package-lock.json", indented({"lockfileVersion": 3, "packages": nested}))

    decision = decide(repo)

    assert (decision.status, decision.reason_code) == ("unsafe", "nested_install_record")
    assert decision.routes


def test_a_happy_dom_shaped_npm_workspace_is_supported(tmp_path):
    from dependency_layout_support import build_npm_workspace

    decision = decide(build_npm_workspace(tmp_path / "repo"))

    assert (decision.status, decision.layout, decision.roots_count, decision.routes) == (
        "supported", "npm-workspace", 2, False,
    )


def test_an_optique_shaped_pnpm_workspace_is_supported(tmp_path):
    from dependency_layout_support import build_pnpm_no_root

    decision = decide(build_pnpm_no_root(tmp_path / "repo"))

    assert (decision.status, decision.layout, decision.roots_count, decision.routes) == (
        "supported", "pnpm-no-root-manifest", 3, False,
    )


def test_pnpm_workspace_without_a_root_manifest_outside_the_supported_range_routes(tmp_path):
    """A rule-D install made by another pnpm major version is a layout outside the supported range."""
    from dependency_layout_support import MODULES_YAML, build_pnpm_no_root

    repo = build_pnpm_no_root(tmp_path / "repo")
    write(repo / "node_modules/.modules.yaml", MODULES_YAML.replace("pnpm@10.26.1", "pnpm@9.15.0"))

    decision = decide(repo)

    assert (decision.status, decision.reason_code, decision.layout) == (
        "unsupported_layout", "pnpm_no_root_manifest", "pnpm-no-root-manifest",
    )
    assert decision.routes


def test_a_tracked_yarn_lock_over_an_npm_install_is_a_foreign_lock(tmp_path):
    repo = committed(
        tmp_path / "repo",
        {
            ".gitignore": "node_modules/\n",
            "package.json": jtext({"name": "katex", "packageManager": "yarn@4.1.1"}),
            "yarn.lock": "# yarn lockfile v1\n",
        },
    )
    install(repo / "node_modules", {"dep": "1.0.0"})

    decision = decide(repo)

    assert (decision.status, decision.reason_code, decision.layout) == (
        "unsupported_layout", "foreign_lock", "npm-foreign-lock",
    )


def test_an_unsafe_finding_that_does_not_route_wins_over_an_unsupported_layout(tmp_path):
    repo = meriyah(tmp_path)
    shutil.move(str(repo / "node_modules"), str(tmp_path / "elsewhere"))
    (repo / "node_modules").symlink_to(tmp_path / "elsewhere")

    decision = decide(repo)

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "root_not_directory", False)


def test_a_root_only_its_contents_are_ignored_for_routes_as_root_not_ignored(tmp_path):
    decision = decide(meriyah(tmp_path, ignore="node_modules/**\npackage-lock.json\n"))

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "root_not_ignored", True)


def test_a_drifted_single_root_install_is_unsafe_and_does_not_route(tmp_path):
    repo = tracked_npm(tmp_path)
    install(repo / "node_modules", {"dep": "1.0.0"}, record={"lockfileVersion": 3, "packages": {
        "node_modules/dep": {"version": "2.0.0"},
    }})

    decision = decide(repo)

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "install_record_mismatch", False)


def test_a_git_failure_is_an_inspection_failure_not_a_layout(tmp_path):
    repo = meriyah(tmp_path)
    (repo / ".git").rename(repo / ".git-moved")

    decision = decide(repo)

    assert (decision.status, decision.routes) == ("inspection_failed", False)


def test_bounds_are_resource_and_an_expired_deadline_is_an_inspection_failure(tmp_path):
    repo = meriyah(tmp_path)

    bounded = unsupported_dependency_layout(repo, max_entries=1, deadline=time.time() + 60)
    expired = unsupported_dependency_layout(repo, deadline=time.time() - 1)

    assert (bounded.status, bounded.routes) == ("resource", False)
    assert (expired.status, expired.reason_code, expired.routes) == ("inspection_failed", "deadline", False)


# -- the workspace and S0 agree (precondition 4) ----------------------------------------


def diverges(decision: LayoutDecision) -> bool:
    return (decision.status, decision.reason_code, decision.routes) == ("inspection_failed", "worktree_diverges", False)


def test_the_meriyah_shape_lock_ignored_by_a_tracked_rule_routes(tmp_path):
    assert decide(meriyah(tmp_path)).routes


def test_the_default_template_exclude_file_is_not_a_rule(tmp_path):
    repo = meriyah(tmp_path)
    write(repo / ".git/info/exclude", "# git ls-files --others --exclude-from=.git/info/exclude\n# *.[oa]\n\n")

    assert decide(repo).routes


@pytest.mark.parametrize(
    "change",
    [
        "lock-only-in-info-exclude",
        "identity-in-untracked-directory",
        "identity-in-untracked-directory-hidden-from-status",
        "uncommitted-manifest",
        "uncommitted-gitignore",
        "untracked-gitignore",
        "dependency-file-force-added-to-index",
        "reincluded-private-file-below-root",
        "subdirectory-workspace",
    ],
)
def test_a_workspace_that_may_differ_from_its_prepared_tree_never_routes(tmp_path, change):
    repo = meriyah(tmp_path)
    workspace = repo
    if change == "lock-only-in-info-exclude":
        write(repo / ".gitignore", "node_modules/\n")
        git(repo, "commit", "-q", "-am", "drop the lock rule")
        write(repo / ".git/info/exclude", "package-lock.json\n")
    elif change.startswith("identity-in-untracked-directory"):
        write(repo / "tools/package.json", jtext({"name": "tools"}))
        if change.endswith("hidden-from-status"):
            git(repo, "config", "status.showUntrackedFiles", "no")
    elif change == "uncommitted-manifest":
        write(repo / "package.json", jtext({"name": "p", "version": "2.0.0"}))
    elif change == "uncommitted-gitignore":
        write(repo / ".gitignore", "node_modules/\npackage-lock.json\n*.log\n")
    elif change == "untracked-gitignore":
        write(repo / "docs/.gitignore", "*.tmp\n")
    elif change == "dependency-file-force-added-to-index":
        git(repo, "add", "-f", "node_modules/dep/package.json")
    elif change == "reincluded-private-file-below-root":
        write(
            repo / ".gitignore",
            "node_modules/**\n!node_modules/dep/\nnode_modules/dep/**\n!node_modules/dep/npm-debug.log\n"
            "package-lock.json\n",
        )
        git(repo, "commit", "-q", "-am", "re-include a log")
        write(repo / "node_modules/dep/npm-debug.log", "debug\n")
    else:
        workspace = repo / "sub"
        write(workspace / "package.json", jtext({"name": "sub"}))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "a subdirectory project")
        shutil.move(str(repo / "node_modules"), str(workspace / "node_modules"))

    assert diverges(decide(workspace)), decide(workspace)


def test_a_force_tracked_ignored_lock_removed_from_the_index_never_routes(tmp_path):
    repo = meriyah(tmp_path)
    git(repo, "add", "-f", "package-lock.json")
    git(repo, "commit", "-q", "-m", "force-track the ignored lock")
    git(repo, "rm", "-q", "--cached", "package-lock.json")

    assert diverges(decide(repo))


@pytest.mark.parametrize(
    "rules",
    [
        {".gitignore": "node_modules/\nPACKAGE-LOCK.JSON\n"},
        {".gitignore": "node_modules/\npackage-lock.json\n.GITIGNORE\n"},
        {".gitattributes": ".GITIGNORE text eol=lf\n"},
        {".gitattributes": ".gitignore ident\n"},
        {".gitattributes": "package.json filter=lfs\n"},
    ],
    ids=["case-only-lock-rule", "rule-file-ignores-itself", "case-only-attribute", "ident", "filter"],
)
def test_rules_that_decide_differently_by_case_or_convert_files_never_route(tmp_path, rules):
    repo = meriyah(tmp_path)
    for name, text in rules.items():
        write(repo / name, text)
    git(repo, "add", "-f", *rules)
    git(repo, "commit", "-q", "-m", "rules")

    assert diverges(decide(repo))


@pytest.mark.parametrize(
    "change",
    ["modified-on-disk", "different-in-index", "untracked-on-disk", "only-in-index"],
)
def test_attribute_files_are_compared_on_disk_in_the_index_and_in_head(tmp_path, change):
    repo = meriyah(tmp_path)
    if change in ("modified-on-disk", "different-in-index"):
        write(repo / ".gitattributes", "*.md -diff\n")
        git(repo, "add", ".gitattributes")
        git(repo, "commit", "-q", "-m", "attributes")
        write(repo / ".gitattributes", "*.md -diff\n*.txt -diff\n")
        if change == "different-in-index":
            git(repo, "add", ".gitattributes")
            write(repo / ".gitattributes", "*.md -diff\n")
    elif change == "untracked-on-disk":
        write(repo / ".gitattributes", "*.md -diff\n")
    else:
        write(repo / ".gitattributes", "*.md -diff\n")
        git(repo, "add", ".gitattributes")
        (repo / ".gitattributes").unlink()

    assert diverges(decide(repo))


@pytest.mark.parametrize(
    "configure",
    [
        "global-autocrlf-under-local-false",
        "xdg-autocrlf-beside-a-plain-gitconfig",
        "xdg-attr-tree",
        "include-if",
        "template-dir",
        "user-ignore-file-hides-a-manifest",
        "local-attr-tree",
    ],
)
def test_configuration_that_a_fresh_repository_would_read_differently_never_routes(
    tmp_path, isolated_git_configuration, configure
):
    repo = meriyah(tmp_path)
    home = isolated_git_configuration
    if configure == "global-autocrlf-under-local-false":
        write(home / ".gitconfig", "[core]\n\tautocrlf = input\n")
        git(repo, "config", "core.autocrlf", "false")
    elif configure == "xdg-autocrlf-beside-a-plain-gitconfig":
        write(home / ".gitconfig", "[user]\n\tname = Someone\n")
        write(home / ".config/git/config", "[core]\n\tautocrlf = input\n")
    elif configure == "xdg-attr-tree":
        write(home / ".gitconfig", "[user]\n\tname = Someone\n")
        write(home / ".config/git/config", "[attr]\n\ttree = HEAD\n")
    elif configure == "include-if":
        write(home / ".gitconfig", '[includeIf "gitdir:/nowhere/"]\n\tpath = other\n')
    elif configure == "template-dir":
        git(repo, "config", "init.templateDir", str(tmp_path / "templates"))
    elif configure == "user-ignore-file-hides-a-manifest":
        # Rev 11: a user-level ignore file matters only through what a fresh add -A would take in.
        write(home / ".config/git/ignore", "tools/\n")
        write(repo / "tools/package.json", jtext({"name": "tools"}))
    else:
        git(repo, "config", "attr.tree", "HEAD")

    assert diverges(decide(repo))


def test_attributes_in_the_common_directory_of_a_linked_worktree_never_route(tmp_path):
    repo = meriyah(tmp_path)
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    shutil.move(str(repo / "node_modules"), str(linked / "node_modules"))
    shutil.copy(repo / "package-lock.json", linked / "package-lock.json")
    assert decide(linked).routes
    write(repo / ".git/info/attributes", "*.md -diff\n")

    assert diverges(decide(linked))


# -- rev 11: what a fresh repository adds, and line endings it does not change ----------------------


def test_line_ending_attributes_on_files_without_a_cr_byte_still_route(tmp_path):
    """meriyah and ink-grid track ``* text=auto eol=lf``: adding a file without a CR byte changes nothing."""
    repo = meriyah(tmp_path)
    write(repo / ".gitattributes", "* text=auto eol=lf\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-q", "-m", "line endings")

    assert decide(repo).routes


def test_a_line_ending_attribute_on_a_file_that_holds_a_cr_byte_never_routes(tmp_path):
    repo = committed(
        tmp_path / "repo", {"package.json": '{"name": "p"}\r\n', ".gitignore": "node_modules/\npackage-lock.json\n"}
    )
    write(repo / "package-lock.json", jtext(LOCK))
    install(repo / "node_modules", {"dep": "1.0.0"})
    write(repo / ".gitattributes", "* text=auto eol=lf\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-q", "-m", "line endings after a CRLF manifest")

    assert diverges(decide(repo))


def test_another_managers_lock_ignored_only_by_info_exclude_still_routes(tmp_path):
    """delegation: the image's info/exclude names each project's bun.lock."""
    repo = delegation(tmp_path)
    for project in ("backend", "frontend"):
        write(repo / project / "bun.lock", "{}\n")
    write(repo / ".git/info/exclude", "backend/bun.lock\nfrontend/bun.lock\n")

    decision = decide(repo)

    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "npm_multi_root_independent", True,
    )


@pytest.mark.parametrize("where", ["info-exclude", "user-ignore"])
def test_an_unrelated_file_ignored_outside_the_tracked_rules_still_routes(tmp_path, isolated_git_configuration, where):
    repo = meriyah(tmp_path)
    write(repo / "notes.swp", "scratch\n")
    target = repo / ".git/info/exclude" if where == "info-exclude" else isolated_git_configuration / ".config/git/ignore"
    write(target, "*.swp\n")

    assert decide(repo).routes


@pytest.mark.parametrize("hidden", ["manifest", "dependency-root"])
def test_what_only_info_exclude_ignores_never_routes_when_it_decides_the_layout(tmp_path, hidden):
    if hidden == "manifest":
        repo = meriyah(tmp_path)
        write(repo / "tools/package.json", jtext({"name": "tools"}))
        write(repo / ".git/info/exclude", "tools/\n")
    else:
        repo = meriyah(tmp_path, ignore="package-lock.json\n")
        write(repo / ".git/info/exclude", "node_modules/\n")

    assert diverges(decide(repo))


# -- review round 11 --------------------------------------------------------------------------------


def test_a_tracked_rule_file_a_fresh_repository_would_ignore_never_routes(tmp_path, isolated_git_configuration):
    """The user-level ignore names .gitignore; the caller's local configuration hides that rule, S0 would not."""
    repo = meriyah(tmp_path)
    write(isolated_git_configuration / ".config/git/ignore", ".gitignore\n")
    git(repo, "config", "core.excludesFile", os.devnull)

    assert diverges(decide(repo))


@pytest.mark.parametrize("shape", ["independent-projects", "untracked-lock"])
@pytest.mark.parametrize("target", ["relative-escape", "absolute"])
def test_a_link_inside_a_root_that_leaves_the_workspace_never_routes(tmp_path, shape, target):
    repo = delegation(tmp_path) if shape == "independent-projects" else meriyah(tmp_path)
    root = repo / ("backend/node_modules" if shape == "independent-projects" else "node_modules")
    outside = tmp_path / "outside"
    outside.mkdir()
    depth = len(root.relative_to(tmp_path).parts)
    (root / "evil").symlink_to(("../" * depth + "outside") if target == "relative-escape" else str(outside))

    decision = decide(repo)

    assert (decision.status, decision.routes) == ("unsafe", False), decision
    assert decision.reason_code in {"link_escapes", "absolute_link"}


def test_the_install_record_below_a_linked_root_is_never_read(tmp_path, monkeypatch):
    from jiuwenswarm.lh import dependency_environment

    repo = tracked_npm(tmp_path)
    shutil.move(str(repo / "node_modules"), str(tmp_path / "elsewhere"))
    (repo / "node_modules").symlink_to(tmp_path / "elsewhere")

    def must_not_compare(*args, **kwargs):
        raise AssertionError("read an install record through a linked root")

    monkeypatch.setattr(dependency_environment, "_compare_install_record", must_not_compare)

    decision = decide(repo)

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "root_not_directory", False)


def test_the_installed_pnpm_lock_behind_a_linked_store_is_never_read(tmp_path, monkeypatch):
    from dependency_layout_support import STORE, build_pnpm_no_root
    from jiuwenswarm.lh import dependency_environment

    repo = build_pnpm_no_root(tmp_path / "repo")
    shutil.move(str(repo / STORE), str(tmp_path / "store"))
    (repo / STORE).symlink_to(tmp_path / "store")

    def must_not_read(*args, **kwargs):
        raise AssertionError("read the installed lock through a linked store")

    monkeypatch.setattr(dependency_environment, "_same_bytes", must_not_read)

    decision = decide(repo)

    assert (decision.status, decision.routes) == ("unsafe", False), decision


@pytest.mark.parametrize(
    ("attributes", "routes"),
    [("package.json crlf\n", True), ("package.json text eol=crlf\n", True), ("package.json working-tree-encoding=UTF-16\n", False)],
    ids=["crlf-without-cr", "eol-crlf-without-cr", "working-tree-encoding"],
)
def test_line_ending_attributes_alone_are_harmless_and_other_conversions_are_not(tmp_path, attributes, routes):
    repo = meriyah(tmp_path)
    write(repo / ".gitattributes", attributes)
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-q", "-m", "attributes")

    decision = decide(repo)

    assert decision.routes is routes
    if not routes:
        assert diverges(decision)


def delegation_with_a_root_lock(tmp_path: Path, *, claims: bool) -> Path:
    """The real delegation image: the root tracks package.json and a lock that installs nothing below it."""
    repo = delegation(tmp_path)
    root_lock = {"name": "root", "lockfileVersion": 3, "packages": {"": {"name": "root", "devDependencies": {"concurrently": "^9.0.0"}}}}
    if claims:
        root_lock["packages"]["backend"] = {"name": "backend"}
    write(repo / "package.json", jtext({"name": "root", "devDependencies": {"concurrently": "^9.0.0"}}))
    write(repo / "package-lock.json", jtext(root_lock))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "root project")
    for project in ("backend", "frontend"):
        write(repo / project / "bun.lock", "{}\n")
    write(repo / ".git/info/exclude", "backend/bun.lock\nfrontend/bun.lock\n")
    return repo


def test_the_real_delegation_shape_is_an_independent_multi_root_layout(tmp_path):
    decision = decide(delegation_with_a_root_lock(tmp_path, claims=False))

    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "npm_multi_root_independent", True,
    ), decision


def test_a_root_lock_that_claims_a_subproject_is_not_independent(tmp_path):
    decision = decide(delegation_with_a_root_lock(tmp_path, claims=True))

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "npm_unrecognised_roots", False)


def test_a_negation_in_info_exclude_cannot_hide_an_inherited_rule(tmp_path, isolated_git_configuration):
    """Review round 12: info/exclude outranks core.excludesFile, and the fresh repository has no info/exclude."""
    repo = meriyah(tmp_path)
    write(isolated_git_configuration / ".config/git/ignore", ".gitignore\n")
    git(repo, "config", "core.excludesFile", os.devnull)
    write(repo / ".git/info/exclude", "!.gitignore\n")

    assert diverges(decide(repo))


def test_a_negation_after_a_byte_order_mark_is_still_a_negation(tmp_path, isolated_git_configuration):
    """Review round 13: Git reads a UTF-8 BOM on the first line of a rule file as no part of the rule."""
    repo = meriyah(tmp_path)
    write(isolated_git_configuration / ".config/git/ignore", ".gitignore\n")
    git(repo, "config", "core.excludesFile", os.devnull)
    (repo / ".git/info/exclude").write_bytes(b"\xef\xbb\xbf!.gitignore\n")

    assert diverges(decide(repo))
