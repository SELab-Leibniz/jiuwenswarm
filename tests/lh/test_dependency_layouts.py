# Copyright (c) 2026 Chrys. All rights reserved.

"""Rules B and D at capture: the tracked lock alone decides the expected tree (phase 1 of #93).

The happy-dom / quill shape (an npm workspace with installs below workspace
packages) and the optique shape (a pnpm 10 workspace without a root
``package.json``) are captured when every location, edge, link and ``.bin``
entry the lock implies is what the disk holds, and rejected -- with the arena
left as it was -- when anything differs. The layouts supported before keep
their behavior (section 3.4 of the design); the range validator is tested on
its own.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from dependency_layout_support import (
    MODULES_YAML,
    PNPM_LOCK,
    STORE,
    build_npm_workspace,
    build_pnpm_no_root,
    git,
    install_package,
    jtext,
    link,
    pnpm_shim,
    write,
)
from jiuwenswarm.lh import check_prerequisites
from jiuwenswarm.lh.dependency_environment import (
    MANIFEST_SCHEMA,
    DependencySession,
    capture_dependency_input,
    descriptor_cleanup_available,
    unsupported_dependency_layout,
)
from jiuwenswarm.lh.dependency_layouts import LayoutProblem, satisfies

pytestmark = pytest.mark.skipif(
    not descriptor_cleanup_available(), reason="dependency capture is unavailable on this platform"
)


@pytest.fixture(autouse=True)
def isolated_git_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))


def capture(repo: Path, tmp_path: Path) -> dict:
    return capture_dependency_input(repo, tmp_path / "dependency-input", deadline=time.time() + 60)


def manifest_of(record: dict) -> dict:
    return json.loads((Path(record["input_dir"]) / "manifest.json").read_text())


def relock(repo: Path, change) -> None:
    """Change the tracked npm lock (and npm's record of the same entries) and commit it."""
    lock = json.loads((repo / "package-lock.json").read_text())
    change(lock["packages"])
    write(repo / "package-lock.json", jtext(lock))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "change the lock")


def rerecord(repo: Path, change) -> None:
    record_path = repo / "node_modules/.package-lock.json"
    record = json.loads(record_path.read_text())
    change(record["packages"])
    write(record_path, jtext(record))


def redeclare(repo: Path, package: str, change) -> None:
    """Change one tracked package.json and the lock's source entry for it the same way."""
    path = repo / (f"{package}/package.json" if package else "package.json")
    manifest = json.loads(path.read_text())
    change(manifest)
    write(path, jtext(manifest))
    relock(repo, lambda packages: change(packages[package]))


# -- the range validator (rule A's too) ----------------------------------------------------


@pytest.mark.parametrize(
    ("version", "spec", "expected"),
    [
        ("1.2.3", "^1.0.0", True), ("2.0.0", "^1.0.0", False), ("0.2.5", "^0.2.3", True), ("0.3.0", "^0.2.3", False),
        ("0.0.4", "^0.0.3", False), ("1.2.9", "~1.2.3", True), ("1.3.0", "~1.2.3", False), ("1.9.0", "1.x", True),
        ("3.0.0", "*", True), ("3.0.0", "", True), ("2.3.4", "1.2.3 - 2.3.4", True), ("3.0.0", "1.2 - 2", False),
        ("1.3.0", ">1.2", True), ("1.2.9", ">1.2", False), ("1.2.0", "<1.2", False), ("1.0.0", ">= 1.0.0 < 2", True),
        ("4.1.0", "^1 || ^4", True), ("2.0.0", "1.0.0", False),
        # A prerelease satisfies only a range naming a prerelease of the same release.
        ("1.0.0-beta", "*", False), ("1.2.3-beta.3", "^1.2.3-beta.2", True), ("1.2.4-beta", "^1.2.3-beta.2", False),
    ],
)
def test_the_range_validator_follows_npm_without_include_prerelease(version, spec, expected):
    assert satisfies(version, spec) is expected


@pytest.mark.parametrize("spec", ["latest", "file:../x", "npm:other@1", "workspace:*", "git+https://x.invalid/x", "1.x.3"])
def test_range_syntax_outside_the_fixed_grammar_is_refused(spec):
    with pytest.raises(LayoutProblem) as refused:
        satisfies("1.0.0", spec)
    assert refused.value.code == "range_unsupported"


# -- rule B: the happy-dom / quill shape -------------------------------------------------------


def test_an_npm_workspace_with_installs_below_workspace_packages_is_captured(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")

    record = capture(repo, tmp_path)

    assert (record["status"], record["layout"], record["roots"]) == (
        "ready", "npm-workspace", ["node_modules", "packages/a/node_modules"],
    )
    manifest = manifest_of(record)
    assert (manifest["schema"], manifest["layout"], manifest["basis"]) == (MANIFEST_SCHEMA, "npm-workspace", "tracked-lock")
    assert manifest["edges_complete"] is True
    expected = {item["path"]: item for item in manifest["expected"]}
    assert expected["node_modules/@demo/b"]["target"] == "packages/b"
    assert expected["packages/a/node_modules/x"]["version"] == "2.1.0"
    assert expected["packages/a/node_modules/.bin/tool"]["target"] == "../tool/cli.js"
    # The platform package that was not installed is allowed to be absent: only an optional edge reaches it.
    assert "node_modules/@esbuild/darwin-arm64" not in expected
    edge = next(item for item in manifest["edges"] if item["from"] == "packages/a" and item["name"] == "x")
    assert (edge["to"], edge["kind"], edge["present"]) == ("packages/a/node_modules/x", "required", True)
    # P4: every identity file is recorded with its Git mode.
    assert record["identity"]["package.json"].startswith("100644 ")


def test_the_writer_copy_of_rule_b_passes_the_full_tree_check_and_is_removed(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    record = capture(repo, tmp_path)
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "writer"), "HEAD")
    writer = tmp_path / "writer"

    with DependencySession(record, writer, "P0", deadline=time.time() + 60) as session:
        assert session.report()["status"] == "materialized"
        assert os.access(writer / "packages/a/node_modules/.bin/tool", os.X_OK)
        assert (writer / "node_modules/@demo/a").resolve() == (writer / "packages/a").resolve()
    assert session.report()["status"] == "clean"
    assert not (writer / "packages/a/node_modules").exists()


def _move_helper_below_b(repo: Path) -> None:
    (repo / "packages/b/node_modules").mkdir()
    shutil.move(str(repo / "node_modules/helper"), str(repo / "packages/b/node_modules/helper"))


def _transitive_missing(repo: Path) -> None:
    # R4: packages/a/node_modules/y needs x@2 below itself; the root has x@1.
    redeclare(repo, "packages/a", lambda entry: entry["dependencies"].update({"y": "^1.0.0"}))
    relock(repo, lambda packages: packages.update({
        "packages/a/node_modules/y": {"version": "1.0.0", "dependencies": {"x": "^2.0.0"}},
        "packages/a/node_modules/y/node_modules/x": {"version": "2.0.0"},
    }))
    install_package(repo, "packages/a/node_modules/y", {"version": "1.0.0"})
    rerecord(repo, lambda packages: packages.update({"packages/a/node_modules/y": {"version": "1.0.0"}}))


def _range_reaches_the_root(repo: Path) -> None:
    # The workspace wants x@2.0.0 exactly, its own copy is gone everywhere, the root has x@1.
    redeclare(repo, "packages/a", lambda entry: entry["dependencies"].update({"x": "2.0.0"}))
    relock(repo, lambda packages: packages.pop("packages/a/node_modules/x"))
    shutil.rmtree(repo / "packages/a/node_modules/x")
    rerecord(repo, lambda packages: packages.pop("packages/a/node_modules/x"))


def _optional_subtree(repo: Path) -> None:
    relock(repo, lambda packages: packages["node_modules/@esbuild/linux-x64"].update({"dependencies": {"libc": "1.0.0"}})
           or packages.update({"node_modules/libc": {"version": "1.0.0", "optional": True}}))


def _bundled_missing(repo: Path) -> None:
    relock(repo, lambda packages: packages["node_modules/helper"].update({"dependencies": {
        "runner": "^1.0.0", "inner": "1.0.0"}}) or packages.update({
        "node_modules/helper/node_modules/inner": {"version": "1.0.0", "inBundle": True}}))


def _peer_made_optional(repo: Path) -> None:
    path = repo / "packages/b/package.json"
    manifest = json.loads(path.read_text())
    manifest["peerDependencies"] = {"zz": "^1.0.0"}
    write(path, jtext(manifest))
    relock(repo, lambda packages: packages["packages/b"].update(
        {"peerDependencies": {"zz": "^1.0.0"}, "peerDependenciesMeta": {"zz": {"optional": True}}}))


def _link_version_out_of_range(repo: Path) -> None:
    redeclare(repo, "packages/a", lambda entry: entry["dependencies"].update({"@demo/b": "^2.0.0"}))


def _lock_omits_a_declaration(repo: Path) -> None:
    relock(repo, lambda packages: packages["packages/a"].pop("devDependencies"))


def _unresolvable(repo: Path) -> None:
    redeclare(repo, "packages/b", lambda entry: entry["dependencies"].update({"nowhere": "^1.0.0"}))


def _wrong_bin_provider(repo: Path) -> None:
    # The fstream / rimraf case: same command, same root, another version's file.
    (repo / "node_modules/.bin/runner").unlink()
    link(repo / "node_modules/.bin/runner", "../helper/node_modules/runner/bin/run.js")


def _bin_as_file(repo: Path) -> None:
    (repo / "node_modules/.bin/tool").unlink()
    write(repo / "node_modules/.bin/tool", "#!/bin/sh\nexec node ../tool/cli.js\n", 0o755)


def _non_executable_subroot_tool(repo: Path) -> None:
    # The nested tool 2.0.0 cannot run; the root's 1.0.0 can, and must not stand in for it.
    (repo / "packages/a/node_modules/tool/cli.js").chmod(0o644)


def _missing_subroot_bin(repo: Path) -> None:
    (repo / "packages/a/node_modules/.bin/tool").unlink()


def _relink(repo: Path, location: str, target: str) -> None:
    (repo / location).unlink()
    link(repo / location, target)


B_REJECTIONS = {
    "transitive-dependency-missing": _transitive_missing,
    "range-not-met-by-the-root-copy": _range_reaches_the_root,
    "whole-subroot-missing": lambda repo: shutil.rmtree(repo / "packages/a/node_modules"),
    "root-location-provided-in-a-subroot": _move_helper_below_b,
    "extra-package-in-subroot": lambda repo: install_package(repo, "packages/a/node_modules/extra", {"version": "1.0.0"}),
    "subroot-version-differs": lambda repo: install_package(repo, "packages/a/node_modules/x", {"version": "2.2.0"})
    if shutil.rmtree(repo / "packages/a/node_modules/x") is None else None,
    "subroot-is-a-symlink": lambda repo: (
        shutil.move(str(repo / "packages/a/node_modules"), str(repo / "elsewhere")),
        link(repo / "packages/a/node_modules", "../../elsewhere"),
    ),
    "workspace-link-target-wrong": lambda repo: _relink(repo, "node_modules/@demo/b", "../../packages/a"),
    "workspace-link-missing": lambda repo: (repo / "node_modules/@demo/a").unlink(),
    "workspace-link-replaced-by-a-directory": lambda repo: (
        (repo / "node_modules/@demo/a").unlink(), shutil.copytree(repo / "packages/a", repo / "node_modules/@demo/a"),
    ),
    "shadow-file-next-to-a-package": lambda repo: write(repo / "node_modules/x.js", "module.exports = 'shadow';\n"),
    "dot-file-next-to-the-packages": lambda repo: write(repo / "node_modules/.hidden.js", "module.exports = 1;\n"),
    "installed-optional-not-recorded": lambda repo: rerecord(
        repo, lambda packages: packages.pop("node_modules/@esbuild/linux-x64")
    ),
    "installed-optional-other-version": lambda repo: install_package(
        repo, "node_modules/@esbuild/linux-x64", {"version": "0.2.0"}
    ) if shutil.rmtree(repo / "node_modules/@esbuild/linux-x64") is None else None,
    "optional-package-misses-its-required-dependency": _optional_subtree,
    "bundled-dependency-missing": _bundled_missing,
    "peer-required-in-source-optional-in-lock": _peer_made_optional,
    "link-version-outside-the-range": _link_version_out_of_range,
    "lock-omits-a-declaration": _lock_omits_a_declaration,
    "required-edge-has-no-lock-location": _unresolvable,
    "bin-links-another-version": _wrong_bin_provider,
    "bin-entry-is-a-regular-file": _bin_as_file,
    "subroot-bin-not-executable": _non_executable_subroot_tool,
    "subroot-bin-missing": _missing_subroot_bin,
    "subroot-has-its-own-lock": lambda repo: write(repo / "packages/a/package-lock.json", "{}\n"),
}


# The first finding the capture stops at, per mutation (a fixed label, never a path).
B_CODES = {
    "bin-entry-is-a-regular-file": "bin_link_mismatch",
    "bin-links-another-version": "bin_link_mismatch",
    "bundled-dependency-missing": "install_drift",
    "extra-package-in-subroot": "install_drift",
    "installed-optional-not-recorded": "install_drift",
    "installed-optional-other-version": "install_drift",
    "link-version-outside-the-range": "lock_declaration_mismatch",
    "lock-omits-a-declaration": "lock_declaration_mismatch",
    "optional-package-misses-its-required-dependency": "install_drift",
    "peer-required-in-source-optional-in-lock": "lock_declaration_mismatch",
    "range-not-met-by-the-root-copy": "lock_declaration_mismatch",
    "required-edge-has-no-lock-location": "lock_incomplete",
    "root-location-provided-in-a-subroot": "install_drift",
    "shadow-file-next-to-a-package": "shadow_entry",
    "subroot-bin-missing": "bin_missing",
    "subroot-bin-not-executable": "bin_not_executable",
    "subroot-has-its-own-lock": "nested_install_record",
    "subroot-is-a-symlink": "root_not_directory",
    "subroot-version-differs": "install_drift",
    "transitive-dependency-missing": "install_drift",
    "dot-file-next-to-the-packages": "shadow_entry",
    "whole-subroot-missing": "install_drift",
    "workspace-link-missing": "install_drift",
    # Disk and lock disagree about the link: the missing link is judged as part of that drift.
    "workspace-link-replaced-by-a-directory": "install_drift",
    "workspace-link-target-wrong": "workspace_link_mismatch",
}


@pytest.mark.parametrize("mutation", sorted(B_REJECTIONS))
def test_a_rule_b_tree_that_is_not_the_locked_one_is_rejected_and_left_in_place(tmp_path, mutation):
    repo = build_npm_workspace(tmp_path / "repo")
    B_REJECTIONS[mutation](repo)

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", B_CODES[mutation]), record
    assert (repo / "node_modules").is_dir()
    assert not (tmp_path / "dependency-input").exists()
    assert not unsupported_dependency_layout(repo, deadline=time.time() + 60).status == "supported"


def test_an_unsupported_range_in_rule_b_is_a_layout_outside_the_range_and_routes(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    redeclare(repo, "packages/b", lambda entry: entry["dependencies"].update({"tool": "file:../tool"}))

    record = capture(repo, tmp_path)
    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)

    assert (record["status"], record["reason_code"]) == ("rejected", "range_unsupported")
    assert (decision.status, decision.reason_code, decision.routes) == ("unsupported_layout", "range_unsupported", True)


def test_a_subroot_ignored_only_by_info_exclude_has_no_legitimate_rule_source(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    write(repo / ".gitignore", "/node_modules/\n")
    git(repo, "commit", "-q", "-am", "ignore only the root install")
    write(repo / ".git/info/exclude", "packages/a/node_modules/\n")

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "ignore_source_untracked")
    assert (repo / "packages/a/node_modules/x").is_dir()


@pytest.mark.parametrize(
    "rules",
    ["node_modules/**\n!node_modules/**/\n!node_modules/x/index.js\n", "node_modules/\n!node_modules/\n"],
    ids=["deep-reinclusion", "negated-root"],
)
def test_rules_that_leave_a_materialized_path_unignored_reject_the_capture(tmp_path, rules):
    repo = build_npm_workspace(tmp_path / "repo")
    write(repo / ".gitignore", rules)
    git(repo, "commit", "-q", "-am", "re-include")

    record = capture(repo, tmp_path)

    assert record["status"] == "rejected"
    assert record["reason_code"] in {"root_not_ignored", "entry_not_ignored"}


# -- rule D: the optique shape -------------------------------------------------------------------


def test_a_pnpm_workspace_without_a_root_manifest_is_captured(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")

    record = capture(repo, tmp_path)

    assert (record["status"], record["layout"]) == ("ready", "pnpm-no-root-manifest"), record
    assert record["roots"] == ["node_modules", "packages/cli/node_modules", "packages/core/node_modules"]
    expected = {item["path"]: item for item in manifest_of(record)["expected"]}
    assert expected["packages/cli/node_modules/@demo/core"]["target"] == "packages/core"
    assert expected["packages/cli/node_modules/tsx"]["link"] == "store"
    assert expected["node_modules/.pnpm/node_modules/esbuild-lite"]["link"] == "store"
    assert expected["packages/cli/node_modules/.bin/tsx"]["bin"] == "shim"
    assert set(record["identity"]) >= {"pnpm-lock.yaml", "pnpm-workspace.yaml", "packages/cli/package.json"}

    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "writer"), "HEAD")
    with DependencySession(record, tmp_path / "writer", "P0", deadline=time.time() + 60) as session:
        assert session.report()["status"] == "materialized"
    assert session.report()["status"] == "clean"


def _uppercase_store_name(repo: Path) -> None:
    lock = PNPM_LOCK.replace("tiny@1.2.0", "Tiny@1.2.0").replace("      tiny:", "      Tiny:")
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "an upper-case package name")


D_REJECTIONS = {
    "package-in-the-root-store": lambda repo: install_package(repo, "node_modules/left-pad", {"version": "1.0.0"}),
    "bin-in-the-root-store": lambda repo: write(repo / "node_modules/.bin/tsx", pnpm_shim("../.pnpm/x"), 0o755),
    "installed-lock-differs": lambda repo: write(repo / STORE / "lock.yaml", PNPM_LOCK + "\n# changed\n"),
    "root-that-is-not-an-importer": lambda repo: (
        write(repo / "tools/package.json", jtext({"name": "tools"})),
        git(repo, "add", "-A"), git(repo, "commit", "-q", "-m", "tools"),
        install_package(repo, "tools/node_modules/dep", {"version": "1.0.0"}),
    ),
    "importer-link-to-the-wrong-store-package": lambda repo: _relink(
        repo, "packages/core/node_modules/tiny", "../../../node_modules/.pnpm/tsx@4.1.0/node_modules/tsx"
    ),
    "store-dependency-link-missing": lambda repo: (repo / STORE / "tsx@4.1.0/node_modules/esbuild-lite").unlink(),
    "store-name-that-pnpm-hashes": _uppercase_store_name,
    "shim-outside-the-template": lambda repo: write(
        repo / "packages/cli/node_modules/.bin/tsx", "#!/bin/sh\nexec node \"$(dirname \"$0\")/../tsx/dist/cli.mjs\"\n", 0o755
    ),
    "shim-runs-a-file-outside-the-bin-map": lambda repo: write(
        repo / "packages/cli/node_modules/.bin/tsx", pnpm_shim("../tsx/index.js"), 0o755
    ),
    # What pnpm 10 really writes: an absolute NODE_PATH, outside any checkout the copy lands in.
    "shim-with-an-absolute-node-path": lambda repo: write(
        repo / "packages/cli/node_modules/.bin/tsx",
        pnpm_shim("../tsx/dist/cli.mjs", ["/app/node_modules/.pnpm/node_modules"]), 0o755,
    ),
    "pnpm-9-install": lambda repo: write(repo / "node_modules/.modules.yaml", MODULES_YAML.replace("10.26.1", "9.15.0")),
    "hoisted-linker": lambda repo: write(
        repo / "node_modules/.modules.yaml", MODULES_YAML.replace("nodeLinker: isolated", "nodeLinker: hoisted")
    ),
}


D_CODES = {
    "bin-in-the-root-store": "store_not_pure",
    "hoisted-linker": "pnpm_no_root_manifest",
    "importer-link-to-the-wrong-store-package": "pnpm_store_mismatch",
    "installed-lock-differs": "pnpm_lock_drift",
    "package-in-the-root-store": "store_not_pure",
    "pnpm-9-install": "pnpm_no_root_manifest",
    "root-that-is-not-an-importer": "root_not_importer",
    "shim-outside-the-template": "bin_link_mismatch",
    "shim-runs-a-file-outside-the-bin-map": "bin_link_mismatch",
    "shim-with-an-absolute-node-path": "pnpm_shim_absolute_node_path",
    "store-dependency-link-missing": "pnpm_store_mismatch",
    "store-name-that-pnpm-hashes": "pnpm_no_root_manifest",
}


def test_an_absolute_shim_node_path_is_a_layout_outside_the_range_and_routes(tmp_path):
    """Rev 11, feedback 8: optique's real shims still route, now with their own reason."""
    repo = build_pnpm_no_root(tmp_path / "repo")
    D_REJECTIONS["shim-with-an-absolute-node-path"](repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)

    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "pnpm_shim_absolute_node_path", True,
    )


@pytest.mark.parametrize("mutation", sorted(D_REJECTIONS))
def test_a_rule_d_tree_that_is_not_the_locked_one_is_rejected_and_left_in_place(tmp_path, mutation):
    repo = build_pnpm_no_root(tmp_path / "repo")
    D_REJECTIONS[mutation](repo)

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", D_CODES[mutation]), record
    assert (repo / STORE).is_dir()
    assert not (tmp_path / "dependency-input").exists()


# -- the layouts supported before (section 3.4) ----------------------------------------------------


def test_the_old_pnpm_fixture_keeps_its_undeclared_links_and_only_declared_ones_are_expected(tmp_path):
    from test_dependency_environment import install_modules, make_repo

    repo = make_repo(tmp_path)
    install_modules(repo)

    record = capture(repo, tmp_path)

    assert record["status"] == "ready"
    manifest = manifest_of(record)
    assert [item["path"] for item in manifest["expected"]] == ["node_modules/offline-ui"]
    # No complete edge set: any root the candidate commits blocks the hand-over (P5).
    assert manifest["edges_complete"] is False


def test_a_declared_pnpm_link_that_points_elsewhere_is_rejected_in_the_old_layout(tmp_path):
    from test_dependency_environment import install_modules, make_repo

    repo = make_repo(tmp_path)
    install_modules(repo)
    _relink(repo, "node_modules/offline-ui", "../packages/shared")

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "workspace_link_mismatch")


def test_the_old_single_root_npm_layout_only_records_resolution_findings(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    lock = {"name": "p", "lockfileVersion": 3, "packages": {"": {"name": "p"}, "node_modules/dep": {"version": "1.0.0"}}}
    write(repo / "package.json", jtext({"name": "p", "devDependencies": {"dep": "1.0.0"}}))
    write(repo / "package-lock.json", jtext(lock))
    write(repo / ".gitignore", "node_modules/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "baseline")
    install_package(repo, "node_modules/dep", {"version": "1.0.0"})
    write(repo / "node_modules/.package-lock.json", jtext({"lockfileVersion": 3, "packages": {
        "node_modules/dep": {"version": "1.0.0"}}}))

    record = capture(repo, tmp_path)

    # The lock omits the root's declaration: recorded, not enforced, in the layout supported before.
    assert (record["status"], record["layout"]) == ("ready", "npm")
    assert record["resolution_warnings"]["codes"] == ["lock_declaration_mismatch"]
    assert manifest_of(record)["edges_complete"] is False


def test_a_lock_change_of_mode_alone_is_an_identity_change(tmp_path):
    """P4: the same blob with another Git mode is another identity."""
    from npm_project_support import build_project

    repo = build_project(tmp_path / "repo")
    record = capture(repo, tmp_path)
    checkout = tmp_path / "writer"
    git(repo, "worktree", "add", "-q", "--detach", str(checkout), "HEAD")
    (checkout / "package-lock.json").chmod(0o755)
    git(checkout, "update-index", "--chmod=+x", "package-lock.json")
    git(checkout, "commit", "-q", "-m", "make the lock executable")
    assert git(checkout, "rev-parse", "HEAD:package-lock.json") == git(repo, "rev-parse", "HEAD:package-lock.json")

    with DependencySession(record, checkout, "P1", deadline=time.time() + 60) as session:
        assert session.report()["status"] == "skipped"
        assert "identity changed" in session.report()["reason"]
    assert check_prerequisites._checkout_identity(str(checkout))["package-lock.json"].startswith("100755 ")


def test_capture_and_wrapper_share_the_ignore_verdict_parser():
    output = b".gitignore\x001\x00node_modules/\x00node_modules/x/\x00\x00\x00\x00keep.js\x00"
    verdicts = check_prerequisites.parse_ignore_verdicts(output, ["node_modules/x/", "keep.js"])

    assert verdicts == {"node_modules/x/": (".gitignore", "node_modules/"), "keep.js": ("", "")}
    assert check_prerequisites.ignore_findings(verdicts, {".gitignore"}) == [("keep.js", "not_ignored")]
    assert check_prerequisites.ignore_findings(
        {"a": (".gitignore", "!a")}, {".gitignore"}
    ) == [("a", "not_ignored")]
    assert check_prerequisites.ignore_findings(
        {"a": (".git/info/exclude", "a")}, {".gitignore"}
    ) == [("a", "rule_source")]
    assert subprocess.run(["git", "--version"], capture_output=True).returncode == 0


# -- rev 11: what real npm trees hold that the first rule B refused ---------------------------------


def _alias(repo: Path, spec: str = "npm:string-width@^4.2.0", *, installed: str = "4.2.3") -> None:
    relock(repo, lambda packages: packages["node_modules/helper"]["dependencies"].update({"string-width-cjs": spec})
           or packages.update({"node_modules/string-width-cjs": {"name": "string-width", "version": installed}}))
    write(repo / "node_modules/string-width-cjs/package.json", jtext({"name": "string-width", "version": installed}))
    rerecord(repo, lambda packages: packages.update(
        {"node_modules/string-width-cjs": {"name": "string-width", "version": installed}}))


def _unmet_peer(repo: Path) -> None:
    # @angular/* wants rxjs ^6.5.3; the tree npm installed has rxjs 7.
    redeclare(repo, "packages/b", lambda entry: entry.update({"peerDependencies": {"rxjs": "^6.5.3"}}))
    relock(repo, lambda packages: packages.update({"node_modules/rxjs": {"version": "7.8.0"}}))
    install_package(repo, "node_modules/rxjs", {"version": "7.8.0"})
    rerecord(repo, lambda packages: packages.update({"node_modules/rxjs": {"version": "7.8.0"}}))


def _missing_peer(repo: Path) -> None:
    # @webref/css's peer css-tree is not in the tree at all.
    redeclare(repo, "packages/b", lambda entry: entry.update({"peerDependencies": {"css-tree": "^2.0.0"}}))


def _workspace_bin_not_built(repo: Path) -> None:
    # happy-dom-sr: the workspace package names a bin its build has not produced; npm links nothing.
    redeclare(repo, "packages/b", lambda entry: entry.update({"bin": {"b-cli": "dist/cli.js"}}))


def _second_provider(repo: Path) -> None:
    # Two direct children offer `runner` (jest, playwright): npm links one of them.
    relock(repo, lambda packages: packages.update({"node_modules/runner-alt": {"version": "1.0.0", "bin": {"runner": "alt.js"}}}))
    install_package(repo, "node_modules/runner-alt", {"version": "1.0.0", "bin": {"runner": "alt.js"}})
    rerecord(repo, lambda packages: packages.update({"node_modules/runner-alt": {"version": "1.0.0", "bin": {"runner": "alt.js"}}}))


REAL_TREES = {
    "npm-alias": (_alias, set()),
    "peer-outside-its-range": (_unmet_peer, {"lock_declaration_mismatch"}),
    "peer-missing": (_missing_peer, {"lock_incomplete"}),
    "workspace-bin-not-built": (_workspace_bin_not_built, set()),
    "two-providers-of-one-command": (_second_provider, set()),
    "runner-cache-directory": (lambda repo: write(repo / "node_modules/.cache/jest/state.json", "{}\n"), set()),
}


@pytest.mark.parametrize("tree", sorted(REAL_TREES))
def test_what_npm_itself_installs_in_real_workspaces_is_captured(tmp_path, tree):
    repo = build_npm_workspace(tmp_path / "repo")
    change, warnings = REAL_TREES[tree]
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert (record["status"], record["layout"]) == ("ready", "npm-workspace"), record
    assert set(record.get("resolution_warnings", {}).get("codes", [])) == warnings


def _alias_of_another_package(repo: Path) -> None:
    _alias(repo, "npm:other-width@^4.2.0")


def _alias_out_of_range(repo: Path) -> None:
    _alias(repo, "npm:string-width@^5.0.0")


def _alias_installed_as_another_package(repo: Path) -> None:
    _alias(repo)
    write(repo / "node_modules/string-width-cjs/package.json", jtext({"name": "string-width-cjs", "version": "4.2.3"}))


def _peer_installed_at_another_version(repo: Path) -> None:
    _unmet_peer(repo)
    shutil.rmtree(repo / "node_modules/rxjs")
    install_package(repo, "node_modules/rxjs", {"version": "7.9.0"})


def _workspace_bin_wrong(repo: Path) -> None:
    _workspace_bin_not_built(repo)
    link(repo / "node_modules/.bin/b-cli", "../@demo/a/dist/cli.js")


def _second_provider_bin_deeper(repo: Path) -> None:
    _second_provider(repo)
    _relink(repo, "node_modules/.bin/runner", "../helper/node_modules/runner/bin/run.js")


STILL_REFUSED = {
    "alias-names-another-package": (_alias_of_another_package, "lock_declaration_mismatch"),
    "alias-range-not-met": (_alias_out_of_range, "lock_declaration_mismatch"),
    "alias-installed-as-another-package": (_alias_installed_as_another_package, "install_drift"),
    # A peer that does resolve is still held to the lock's version.
    "peer-installed-at-another-version": (_peer_installed_at_another_version, "install_drift"),
    "workspace-bin-entry-names-another-file": (_workspace_bin_wrong, "bin_link_mismatch"),
    # Review round 5: several providers at one level never admit a deeper package's file.
    "two-providers-but-a-deeper-file": (_second_provider_bin_deeper, "bin_link_mismatch"),
}


@pytest.mark.parametrize("tree", sorted(STILL_REFUSED))
def test_the_relaxed_rules_still_refuse_what_the_lock_does_not_say(tmp_path, tree):
    repo = build_npm_workspace(tmp_path / "repo")
    change, code = STILL_REFUSED[tree]
    change(repo)

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record


# -- review round 11: counterexamples the first rev-11 relaxations let through --------------------


def _plain_spec_on_an_alias_location(repo: Path) -> None:
    # An ordinary range never authorises another real package under the requested name.
    _alias(repo, "^4.2.0")


def _scoped_alias(repo: Path) -> None:
    relock(repo, lambda packages: packages["node_modules/helper"]["dependencies"].update({"vendored": "npm:@scope/real@^1.0.0"})
           or packages.update({"node_modules/vendored": {"name": "@scope/real", "version": "1.2.0"}}))
    write(repo / "node_modules/vendored/package.json", jtext({"name": "@scope/real", "version": "1.2.0"}))
    rerecord(repo, lambda packages: packages.update({"node_modules/vendored": {"name": "@scope/real", "version": "1.2.0"}}))


def _dev_range_beside_a_dependency_range(repo: Path) -> None:
    # dependencies.x = ^2 and devDependencies.x = ^1 on the root, which only has x@1: each edge is judged.
    redeclare(repo, "", lambda entry: entry.update({"dependencies": {"x": "^2.0.0"}, "devDependencies": {
        "runner": "^3.0.0", "x": "^1.0.0"}}))


def _peer_location_missing_with_an_ancestor_copy(repo: Path) -> None:
    redeclare(repo, "packages/a", lambda entry: entry.update({"peerDependencies": {"zed": "^2.0.0"}}))
    relock(repo, lambda packages: packages.update({
        "packages/a/node_modules/zed": {"version": "2.1.0"}, "node_modules/zed": {"version": "1.4.0"},
    }))
    install_package(repo, "node_modules/zed", {"version": "1.4.0"})
    rerecord(repo, lambda packages: packages.update({"node_modules/zed": {"version": "1.4.0"}}))


def _workspace_version_differs_behind_a_peer(repo: Path) -> None:
    def peer_only(entry: dict) -> None:
        entry["dependencies"].pop("@demo/b")
        entry["peerDependencies"] = {"@demo/b": "^1.0.0"}

    redeclare(repo, "packages/a", peer_only)
    relock(repo, lambda packages: packages["packages/b"].update({"version": "1.3.0"}))
    rerecord(repo, lambda packages: packages["packages/b"].update({"version": "1.3.0"}))


def _whole_subroot_bin_directory_missing(repo: Path) -> None:
    shutil.rmtree(repo / "packages/a/node_modules/.bin")


def _unbuilt_workspace_bin_with_an_ancestor_command(repo: Path) -> None:
    # packages/a links @demo/b itself; b names an unbuilt `runner`; the root's runner@3 would answer instead.
    redeclare(repo, "packages/b", lambda entry: entry.update({"bin": {"runner": "dist/runner.js"}}))
    relock(repo, lambda packages: packages.update(
        {"packages/a/node_modules/@demo/b": {"resolved": "packages/b", "link": True}}))
    link(repo / "packages/a/node_modules/@demo/b", "../../../b")
    rerecord(repo, lambda packages: packages.update(
        {"packages/a/node_modules/@demo/b": {"resolved": "packages/b", "link": True}}))


def _provider_file_jumps_to_the_root_version(repo: Path) -> None:
    (repo / "packages/a/node_modules/tool/cli.js").unlink()
    link(repo / "packages/a/node_modules/tool/cli.js", "../../../../node_modules/tool/cli.js")


def _record_without_a_version(repo: Path) -> None:
    rerecord(repo, lambda packages: packages["node_modules/x"].pop("version"))


def _record_says_directory_for_a_link(repo: Path) -> None:
    rerecord(repo, lambda packages: packages.update({"node_modules/@demo/a": {"version": "1.0.0"}}))


def _member_link_gone_everywhere(repo: Path) -> None:
    relock(repo, lambda packages: packages.pop("node_modules/@demo/a"))
    rerecord(repo, lambda packages: packages.pop("node_modules/@demo/a"))
    (repo / "node_modules/@demo/a").unlink()


def _extra_node_modules_inside_a_package(repo: Path) -> None:
    # Review round 11's original input: lib/ is no published test directory, so nothing proves it a fixture.
    # An unlocked name, so only the test-directory rule refuses it (review round 14).
    install_package(repo, "node_modules/helper/lib/node_modules/fixture-only", {"version": "9.9.9"})


def _oversized_package_json(repo: Path) -> None:
    path = repo / "node_modules/x/package.json"
    path.write_text(path.read_text() + " " * (1024 * 1024 + 1))


ROUND_11_B = {
    "plain-range-on-an-alias-location": (_plain_spec_on_an_alias_location, "lock_declaration_mismatch"),
    "dev-range-beside-a-dependency-range": (_dev_range_beside_a_dependency_range, "lock_declaration_mismatch"),
    "peer-location-missing-with-an-ancestor-copy": (_peer_location_missing_with_an_ancestor_copy, "install_drift"),
    "workspace-version-differs-behind-a-peer": (_workspace_version_differs_behind_a_peer, "lock_declaration_mismatch"),
    "whole-subroot-bin-directory-missing": (_whole_subroot_bin_directory_missing, "bin_missing"),
    "unbuilt-workspace-bin-with-an-ancestor-command": (_unbuilt_workspace_bin_with_an_ancestor_command, "bin_missing"),
    "provider-file-jumps-to-the-root-version": (_provider_file_jumps_to_the_root_version, "bin_link_mismatch"),
    "record-without-a-version": (_record_without_a_version, "install_drift"),
    "record-says-directory-for-a-link": (_record_says_directory_for_a_link, "install_drift"),
    "member-link-gone-everywhere": (_member_link_gone_everywhere, "lock_incomplete"),
    "extra-node-modules-inside-a-package": (_extra_node_modules_inside_a_package, "shadow_entry"),
    "oversized-package-json": (_oversized_package_json, "read_bound"),
}


@pytest.mark.parametrize("tree", sorted(ROUND_11_B))
def test_round_11_rule_b_counterexamples_are_refused(tmp_path, tree):
    repo = build_npm_workspace(tmp_path / "repo")
    change, code = ROUND_11_B[tree]
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert record["status"] in ("rejected", "skipped") and record["reason_code"] == code, record
    if code == "read_bound":
        # A bound is a resource finding: the request keeps LH instead of being routed.
        assert (decision.status, decision.routes) == ("resource", False), decision
    elif code != "install_drift":
        assert not decision.routes, decision


def test_a_scoped_npm_alias_is_captured(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    _scoped_alias(repo)

    record = capture(repo, tmp_path)

    assert record["status"] == "ready", record
    assert {item["path"]: item for item in manifest_of(record)["expected"]}["node_modules/vendored"]["package"] == "@scope/real"


def test_a_union_with_an_invalid_branch_is_refused_whichever_branch_comes_first():
    for spec in ("^1 || latest", "latest || ^1"):
        with pytest.raises(LayoutProblem):
            satisfies("1.4.0", spec)


def test_an_optional_peer_that_is_missing_is_a_recorded_warning(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")

    def optional_peer(entry: dict) -> None:
        entry.update({"peerDependencies": {"ghost": "^1.0.0"}, "peerDependenciesMeta": {"ghost": {"optional": True}}})

    redeclare(repo, "packages/b", optional_peer)

    record = capture(repo, tmp_path)

    assert record["status"] == "ready"
    assert "lock_incomplete" in record["resolution_warnings"]["codes"]
    assert record["resolution_warnings"]["samples"]


# -- review round 11: rule D --------------------------------------------------------------------------


def _optional_parent_misses_its_required_child(repo: Path) -> None:
    lock = PNPM_LOCK.replace(
        "    devDependencies:\n      tsx:\n", "    optionalDependencies:\n      tsx:\n"
    )
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    cli = json.loads((repo / "packages/cli/package.json").read_text())
    cli["optionalDependencies"] = cli.pop("devDependencies")
    write(repo / "packages/cli/package.json", jtext(cli))
    git(repo, "commit", "-q", "-am", "tsx is optional")
    shutil.rmtree(repo / STORE / "esbuild-lite@0.2.0")
    (repo / STORE / "tsx@4.1.0/node_modules/esbuild-lite").unlink()
    (repo / STORE / "node_modules/esbuild-lite").unlink()
    write(repo / "node_modules/.modules.yaml", MODULES_YAML.replace(
        "hoistedDependencies:\n  esbuild-lite@0.2.0:\n    esbuild-lite: private\n", "hoistedDependencies: {}\n"))


def _workspace_target_named_otherwise(repo: Path) -> None:
    core = json.loads((repo / "packages/core/package.json").read_text())
    core["name"] = "@demo/kernel"
    write(repo / "packages/core/package.json", jtext(core))
    git(repo, "commit", "-q", "-am", "rename the core package")


def _relative_shim_node_path(repo: Path) -> None:
    write(repo / "packages/cli/node_modules/.bin/tsx", pnpm_shim("../tsx/dist/cli.mjs", [".."]), 0o755)


def _shim_with_another_interpreter(repo: Path) -> None:
    write(
        repo / "packages/cli/node_modules/.bin/tsx",
        pnpm_shim("../tsx/dist/cli.mjs").replace('"$basedir/node"', '"$basedir/bash"').replace("exec node ", "exec bash "),
        0o755,
    )


def _absolute_node_path_and_a_wrong_target(repo: Path) -> None:
    write(
        repo / "packages/cli/node_modules/.bin/tsx",
        pnpm_shim("../tsx/index.js", ["/app/node_modules/.pnpm/node_modules"]), 0o755,
    )


ROUND_11_D = {
    "optional-parent-misses-its-required-child": (_optional_parent_misses_its_required_child, "pnpm_store_mismatch"),
    # A declaration error (lock and tracked manifest), never folded into a routing finding.
    "workspace-target-named-otherwise": (_workspace_target_named_otherwise, "workspace_declaration_mismatch"),
    "relative-shim-node-path": (_relative_shim_node_path, "bin_link_mismatch"),
    "shim-with-another-interpreter": (_shim_with_another_interpreter, "bin_link_mismatch"),
}


@pytest.mark.parametrize("tree", sorted(ROUND_11_D))
def test_round_11_rule_d_counterexamples_are_refused(tmp_path, tree):
    repo = build_pnpm_no_root(tmp_path / "repo")
    change, code = ROUND_11_D[tree]
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def test_rule_d_records_the_store_edges_it_checked(tmp_path):
    record = capture(build_pnpm_no_root(tmp_path / "repo"), tmp_path)

    edges = manifest_of(record)["edges"]
    assert {"from": "node_modules/.pnpm/tsx@4.1.0/node_modules/tsx", "name": "esbuild-lite",
            "to": "node_modules/.pnpm/tsx@4.1.0/node_modules/esbuild-lite", "kind": "required", "present": True} in edges


def test_a_declared_link_whose_real_target_differs_from_its_lexical_one_is_refused(tmp_path):
    """A link below a linked scope directory reads the right text yet resolves elsewhere."""
    from jiuwenswarm.lh.dependency_layouts import npm_plan

    repo = tmp_path / "repo"
    write(repo / "packages/a/package.json", jtext({"name": "@s/a", "version": "1.0.0"}))
    write(repo / "x/packages/a/package.json", jtext({"name": "@s/a", "version": "1.0.0"}))
    (repo / "x/y/z").mkdir(parents=True)
    (repo / "node_modules").mkdir()
    link(repo / "node_modules/@s", "../x/y/z")
    link(repo / "x/y/z/a", "../../packages/a")
    locked = {
        "": {"name": "root"},
        "packages/a": {"name": "@s/a", "version": "1.0.0"},
        "node_modules/@s/a": {"resolved": "packages/a", "link": True},
    }
    manifests = {"": {"name": "root"}, "packages/a": {"name": "@s/a", "version": "1.0.0"}}

    plan = npm_plan(
        repo, locked, {}, manifests, {"": "0" * 40, "packages/a": "0" * 40}, ["node_modules"],
        strict=False, is_private=lambda name: False,
    )

    assert [problem.code for problem in plan.problems] == ["workspace_link_mismatch"]


# -- real images on f657bb39: eicrud and optique ---------------------------------------------------


def _eicrud_like(repo: Path) -> None:
    """A drifted subroot whose .bin follows the other version (eicrud: 80 install differences)."""
    shutil.rmtree(repo / "packages/a/node_modules/tool")
    install_package(repo, "packages/a/node_modules/tool", {"version": "2.5.0", "bin": {"tool": "bin/tool.js"}})
    _relink(repo, "packages/a/node_modules/.bin/tool", "../tool/bin/tool.js")


def test_a_drifted_workspace_routes_as_install_drift_even_when_its_bin_follows_the_drift(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    _eicrud_like(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "install_drift", True), decision
    assert (record["status"], record["reason_code"]) == ("rejected", "install_drift")


def test_a_link_leaving_the_workspace_still_outranks_the_drift_it_comes_with(tmp_path):
    """Real eicrud: `cli/node_modules/@eicrud/shared -> /app/shared` beside 80 install differences."""
    repo = build_npm_workspace(tmp_path / "repo")
    _eicrud_like(repo)
    (repo / "node_modules/x/evil").symlink_to("/")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "absolute_link", False)
    # The capture gives the same reason, by the same priority, over every check it made.
    assert (record["status"], record["reason_code"]) == ("rejected", "absolute_link")


def test_a_wrong_shim_beside_an_absolute_node_path_routes_with_the_layout_limit(tmp_path):
    """What follows from the install is judged with the layout's own routing finding (rev 11, item 19)."""
    repo = build_pnpm_no_root(tmp_path / "repo")
    _absolute_node_path_and_a_wrong_target(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "pnpm_shim_absolute_node_path", True,
    )
    assert (record["status"], record["reason_code"]) == ("rejected", "pnpm_shim_absolute_node_path")


def test_a_wrong_shim_without_a_routing_finding_still_does_not_route(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    write(repo / "packages/cli/node_modules/.bin/tsx", pnpm_shim("../tsx/index.js"), 0o755)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)

    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "bin_link_mismatch", False)


def _second_tsx_provider(repo: Path) -> None:
    """Two direct dependencies of the importer offer `tsx`; pnpm links one of them."""
    lock = PNPM_LOCK.replace(
        "      tsx:\n        specifier: ^4.0.0\n        version: 4.1.0\n",
        "      tsx:\n        specifier: ^4.0.0\n        version: 4.1.0\n"
        "      tsx-alt:\n        specifier: ^1.0.0\n        version: 1.0.0\n",
    ).replace(
        "  tsx@4.1.0:\n    resolution: {integrity: sha512-dHN4}\n    hasBin: true\n",
        "  tsx@4.1.0:\n    resolution: {integrity: sha512-dHN4}\n    hasBin: true\n\n"
        "  tsx-alt@1.0.0:\n    resolution: {integrity: sha512-YWx0}\n    hasBin: true\n",
    ) + "\n  tsx-alt@1.0.0: {}\n"
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    cli = json.loads((repo / "packages/cli/package.json").read_text())
    cli["devDependencies"]["tsx-alt"] = "^1.0.0"
    write(repo / "packages/cli/package.json", jtext(cli))
    git(repo, "commit", "-q", "-am", "a second provider of tsx")
    from dependency_layout_support import store_package

    store_package(repo, "tsx-alt", "1.0.0", bins={"tsx": "alt.mjs"})
    link(repo / "packages/cli/node_modules/tsx-alt", "../../../node_modules/.pnpm/tsx-alt@1.0.0/node_modules/tsx-alt")
    # pnpm linked the second provider, not the first one it lists.
    write(repo / "packages/cli/node_modules/.bin/tsx", pnpm_shim("../tsx-alt/alt.mjs"), 0o755)


def test_one_of_several_pnpm_providers_may_own_a_shim(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    _second_tsx_provider(repo)

    assert unsupported_dependency_layout(repo, deadline=time.time() + 60).status == "supported"
    assert capture(repo, tmp_path)["status"] == "ready"


def test_optique_shaped_shims_route_the_same_way_in_the_preflight_and_the_capture(tmp_path):
    """Real optique: every shim exports the install's absolute NODE_PATH, one command has two providers."""
    repo = build_pnpm_no_root(tmp_path / "repo")
    _second_tsx_provider(repo)
    write(
        repo / "packages/cli/node_modules/.bin/tsx",
        pnpm_shim("../tsx-alt/alt.mjs", ["/app/node_modules/.pnpm/node_modules"]), 0o755,
    )

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "pnpm_shim_absolute_node_path", True,
    )
    assert (record["status"], record["reason_code"]) == ("rejected", "pnpm_shim_absolute_node_path")


def test_the_capture_reports_the_finding_the_decision_table_ranks_first():
    from jiuwenswarm.lh import dependency_environment

    problems = [
        dependency_environment._Reject("layout limit", code="pnpm_shim_absolute_node_path"),
        dependency_environment._Reject("safety finding", code="bin_link_mismatch"),
    ]

    with pytest.raises(dependency_environment._Reject) as raised:
        dependency_environment._note_all(None, problems)

    assert raised.value.code == "bin_link_mismatch"


# -- real images on ccd07b77: published test fixtures and pnpm's own-bin links ---------------------


def _fixture_below_a_test_directory(repo: Path) -> None:
    # happy-dom: node_modules/app-module-path/test/node_modules; quill: resolve/test/shadowed_core/node_modules
    # (which holds a `util` beside the core module of that name).
    install_package(repo, "node_modules/helper/test/fixtures/node_modules/fixture-only", {"version": "0.0.1"})
    install_package(repo, "node_modules/helper/test/shadowed_core/node_modules/util", {"version": "0.0.1"})


def test_a_published_fixture_node_modules_is_a_recorded_warning(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    _fixture_below_a_test_directory(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record
    assert "nested_fixture_node_modules" in record["resolution_warnings"]["codes"]


def _nested_below_a_bin_target(repo: Path) -> None:
    # runner's bin is bin/run.js: a node_modules beside it answers what the tool requires.
    install_package(repo, "node_modules/runner/bin/node_modules/evil", {"version": "6.6.6"})


def _nested_below_the_main_entry(repo: Path) -> None:
    path = repo / "node_modules/x/package.json"
    manifest = json.loads(path.read_text())
    manifest["main"] = "lib/index.js"
    path.write_text(jtext(manifest))
    write(repo / "node_modules/x/lib/index.js", "module.exports = require('evil');\n")
    install_package(repo, "node_modules/x/lib/node_modules/evil", {"version": "6.6.6"})


def _nested_below_an_exports_target(repo: Path) -> None:
    path = repo / "node_modules/x/package.json"
    manifest = json.loads(path.read_text())
    manifest["exports"] = {".": {"require": "./dist/cjs/index.js"}}
    path.write_text(jtext(manifest))
    install_package(repo, "node_modules/x/dist/node_modules/evil", {"version": "6.6.6"})


NOT_FIXTURES = {
    "below-a-bin-target": _nested_below_a_bin_target,
    "below-the-main-entry": _nested_below_the_main_entry,
    "below-an-exports-target": _nested_below_an_exports_target,
}


@pytest.mark.parametrize("shape", sorted(NOT_FIXTURES))
def test_a_nested_node_modules_beside_what_the_package_runs_is_a_shadow(tmp_path, shape):
    repo = build_npm_workspace(tmp_path / "repo")
    NOT_FIXTURES[shape](repo)

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "shadow_entry"), record


def _own_bin_shim(repo: Path, target: str) -> None:
    # optique's esbuild: pnpm links a package's own bin into its own node_modules/.bin.
    write(
        repo / STORE / "tsx@4.1.0/node_modules/tsx/node_modules/.bin/tsx",
        pnpm_shim(target),
        0o755,
    )


def test_a_store_packages_own_bin_shim_is_accepted(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    _own_bin_shim(repo, "../../dist/cli.mjs")

    assert unsupported_dependency_layout(repo, deadline=time.time() + 60).status == "supported"
    assert capture(repo, tmp_path)["status"] == "ready"


def test_a_store_packages_own_bin_shim_must_run_its_own_bin_file(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    _own_bin_shim(repo, "../../index.js")

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "bin_link_mismatch")


# -- review round 12 -----------------------------------------------------------------------------


def _set_manifest(repo: Path, location: str, **fields) -> None:
    path = repo / location / "package.json"
    manifest = json.loads(path.read_text())
    manifest.update(fields)
    path.write_text(jtext(manifest))


def _installed_bin_not_in_the_lock(repo: Path) -> None:
    # The installed tool@2 declares its bin; the lock and npm's record do not; the subroot .bin is gone.
    relock(repo, lambda packages: packages["packages/a/node_modules/tool"].pop("bin"))
    rerecord(repo, lambda packages: packages["packages/a/node_modules/tool"].pop("bin"))
    shutil.rmtree(repo / "packages/a/node_modules/.bin")


def _workspace_bin_only_in_its_manifest(repo: Path) -> None:
    # packages/b/package.json names an unbuilt `runner`; the lock's source entry does not.
    path = repo / "packages/b/package.json"
    manifest = json.loads(path.read_text())
    manifest["bin"] = {"runner": "dist/runner.js"}
    write(path, jtext(manifest))
    git(repo, "commit", "-q", "-am", "b names a bin")
    _unbuilt_workspace_bin_with_an_ancestor_command_lock_only(repo)


def _unbuilt_workspace_bin_with_an_ancestor_command_lock_only(repo: Path) -> None:
    relock(repo, lambda packages: packages.update(
        {"packages/a/node_modules/@demo/b": {"resolved": "packages/b", "link": True}}))
    link(repo / "packages/a/node_modules/@demo/b", "../../../b")
    rerecord(repo, lambda packages: packages.update(
        {"packages/a/node_modules/@demo/b": {"resolved": "packages/b", "link": True}}))


def _provider_file_inside_a_nested_install(repo: Path) -> None:
    # helper also offers `runner`; its file is a link into helper's own nested runner@1.0.0.
    relock(repo, lambda packages: packages["node_modules/helper"].update({"bin": {"runner": "cli.js"}}))
    rerecord(repo, lambda packages: packages["node_modules/helper"].update({"bin": {"runner": "cli.js"}}))
    _set_manifest(repo, "node_modules/helper", bin={"runner": "cli.js"})
    link(repo / "node_modules/helper/cli.js", "node_modules/runner/bin/run.js")
    _relink(repo, "node_modules/.bin/runner", "../helper/cli.js")


def _provider_file_through_a_missing_component(repo: Path) -> None:
    write(repo / "packages/a/node_modules/tool/real-cli.js", "#!/usr/bin/env node\n", 0o755)
    (repo / "packages/a/node_modules/tool/cli.js").unlink()
    link(repo / "packages/a/node_modules/tool/cli.js", "missing/../real-cli.js")


def _test_directory_reached_by_a_static_import(repo: Path) -> None:
    _set_manifest(repo, "node_modules/helper", main="index.js")
    write(repo / "node_modules/helper/index.js", "module.exports = require('./test/use');\n")
    write(repo / "node_modules/helper/test/use.js", "module.exports = require('fixture-only');\n")
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "9.9.9"})


# The fixtures below hold an unlocked name: a locked one would be refused before the rule each tests.
def _test_directory_behind_wildcard_exports(repo: Path) -> None:
    _set_manifest(repo, "node_modules/helper", exports={"./*": "./test/*.js"})
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "9.9.9"})


def _exports_pattern_covering_everything(repo: Path) -> None:
    # "./*" names no directory, yet reaches test/ as much as anything else.
    _set_manifest(repo, "node_modules/helper", exports={"./*": "./*.js"})
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "9.9.9"})


ROUND_12_B = {
    "exports-pattern-covering-everything": (_exports_pattern_covering_everything, "shadow_entry"),
    "installed-bin-not-in-the-lock": (_installed_bin_not_in_the_lock, "bin_link_mismatch"),
    # Both sides are tracked: a declaration error, kept out of any folding (review round 13).
    "workspace-bin-only-in-its-manifest": (_workspace_bin_only_in_its_manifest, "bin_declaration_mismatch"),
    "provider-file-inside-a-nested-install": (_provider_file_inside_a_nested_install, "bin_link_mismatch"),
    "provider-file-through-a-missing-component": (_provider_file_through_a_missing_component, "bin_link_mismatch"),
    "test-directory-reached-by-a-static-import": (_test_directory_reached_by_a_static_import, "shadow_entry"),
    "test-directory-behind-wildcard-exports": (_test_directory_behind_wildcard_exports, "shadow_entry"),
}


@pytest.mark.parametrize("tree", sorted(ROUND_12_B))
def test_round_12_rule_b_counterexamples_are_refused(tmp_path, tree):
    repo = build_npm_workspace(tmp_path / "repo")
    change, code = ROUND_12_B[tree]
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def test_a_rule_b_ignore_failure_ranks_every_path_not_only_the_first(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    # The root is not ignored (a routing finding) and node_modules/x/ is re-included (a safety finding).
    write(repo / ".gitignore", "node_modules/**\n!node_modules/x/\n")
    git(repo, "commit", "-q", "-am", "rules")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "entry_not_ignored"), record
    assert not decision.routes, decision


def _optional_store_child(lock: str) -> str:
    return lock.replace(
        "  tsx@4.1.0:\n    dependencies:\n      esbuild-lite: 0.2.0\n",
        "  tsx@4.1.0:\n    optionalDependencies:\n      esbuild-lite: 0.2.0\n",
    )


def _optional_child_link_missing(repo: Path, *, hoisted: bool) -> None:
    lock = _optional_store_child(PNPM_LOCK)
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "esbuild-lite is optional for tsx")
    (repo / STORE / "tsx@4.1.0/node_modules/esbuild-lite").unlink()
    if not hoisted:
        (repo / STORE / "node_modules/esbuild-lite").unlink()
        write(repo / "node_modules/.modules.yaml", MODULES_YAML.replace(
            "hoistedDependencies:\n  esbuild-lite@0.2.0:\n    esbuild-lite: private\n", "hoistedDependencies: {}\n"))


def _ordinary_importer_name_bound_elsewhere(repo: Path) -> None:
    lock = PNPM_LOCK.replace(
        "  packages/core:\n    dependencies:\n      tiny:\n        specifier: ^1.0.0\n        version: 1.2.0\n",
        "  packages/core:\n    dependencies:\n      tiny:\n        specifier: ^1.0.0\n        version: other@1.2.0\n",
    ).replace("  tiny@1.2.0:\n    resolution", "  other@1.2.0:\n    resolution: {integrity: sha512-b3RoZXI=}\n\n  tiny@1.2.0:\n    resolution")
    lock = lock.replace("  tiny@1.2.0: {}\n", "  other@1.2.0: {}\n\n  tiny@1.2.0: {}\n")
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "core's tiny is another package")
    from dependency_layout_support import store_package

    store_package(repo, "other", "1.2.0")
    _relink(repo, "packages/core/node_modules/tiny", "../../../node_modules/.pnpm/other@1.2.0/node_modules/other")


def _bin_directory_as_a_link(repo: Path) -> None:
    link(repo / "packages/core/node_modules/.bin", "../../../node_modules/.pnpm/tiny@1.2.0/node_modules/tiny")


def _modules_yaml_not_a_map(repo: Path) -> None:
    write(repo / "node_modules/.modules.yaml", "[]\n")


def _workspace_name_wrong_beside_an_absolute_node_path(repo: Path) -> None:
    _workspace_target_named_otherwise(repo)
    D_REJECTIONS["shim-with-an-absolute-node-path"](repo)


ROUND_12_D = {
    "optional-child-link-missing-with-a-hoisted-substitute": (
        lambda repo: _optional_child_link_missing(repo, hoisted=True), "pnpm_store_mismatch",
    ),
    "ordinary-importer-name-bound-elsewhere": (_ordinary_importer_name_bound_elsewhere, "lock_declaration_mismatch"),
    "bin-directory-as-a-link": (_bin_directory_as_a_link, "shadow_entry"),
    "modules-yaml-not-a-map": (_modules_yaml_not_a_map, "pnpm_store_mismatch"),
    # A declaration error does not follow from the install: it is not folded into a layout limit.
    "workspace-name-wrong-beside-an-absolute-node-path": (
        _workspace_name_wrong_beside_an_absolute_node_path, "workspace_declaration_mismatch",
    ),
}


@pytest.mark.parametrize("tree", sorted(ROUND_12_D))
def test_round_12_rule_d_counterexamples_are_refused(tmp_path, tree):
    repo = build_pnpm_no_root(tmp_path / "repo")
    change, code = ROUND_12_D[tree]
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def test_an_optional_store_child_that_is_absent_is_recorded_as_absent(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    _optional_child_link_missing(repo, hoisted=False)

    record = capture(repo, tmp_path)

    assert record["status"] == "ready", record
    edge = next(item for item in manifest_of(record)["edges"] if item["name"] == "esbuild-lite")
    assert (edge["kind"], edge["present"]) == ("optional", False)


def test_an_oversized_shim_is_a_bound_even_beside_a_layout_limit(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    D_REJECTIONS["shim-with-an-absolute-node-path"](repo)
    write(repo / STORE / "tsx@4.1.0/node_modules/tsx/node_modules/.bin/tsx", "#" * (1024 * 1024 + 1), 0o755)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)

    assert (decision.status, decision.routes) == ("resource", False), decision


def test_a_store_package_behind_a_link_is_never_read(tmp_path, monkeypatch):
    from jiuwenswarm.lh import dependency_layouts

    repo = build_pnpm_no_root(tmp_path / "repo")
    outside = tmp_path / "outside-store"
    shutil.move(str(repo / STORE / "tiny@1.2.0"), str(outside))
    (repo / STORE / "tiny@1.2.0").symlink_to(outside)
    reads: list[str] = []
    real_read = dependency_layouts.read_bounded

    def recording_read(path, bound):
        reads.append(os.path.realpath(path))
        return real_read(path, bound)

    monkeypatch.setattr(dependency_layouts, "read_bounded", recording_read)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)

    assert not decision.routes
    assert not [path for path in reads if path.startswith(os.path.realpath(outside))]


def test_a_store_directory_linked_inside_the_workspace_is_not_a_store_package(tmp_path):
    """The link stays inside the workspace (no root-link finding): the store check itself must refuse it."""
    repo = build_pnpm_no_root(tmp_path / "repo")
    shutil.move(str(repo / STORE / "tiny@1.2.0"), str(repo / "elsewhere"))
    (repo / STORE / "tiny@1.2.0").symlink_to("../../elsewhere")

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "store_not_pure"), record


# -- review round 13 -------------------------------------------------------------------------------


def _optional_alias_importer_answered_by_an_ancestor(repo: Path) -> None:
    """packages/core/child declares `tiny: npm:other@^2.0.0` optionally; its link is missing; core has tiny@1.2.0."""
    lock = PNPM_LOCK.replace(
        "  packages/core:\n",
        "  packages/core/child:\n    optionalDependencies:\n      tiny:\n        specifier: npm:other@^2.0.0\n"
        "        version: other@2.0.0\n\n  packages/core:\n",
    ).replace("  tiny@1.2.0:\n    resolution", "  other@2.0.0:\n    resolution: {integrity: sha512-b3Ro}\n\n  tiny@1.2.0:\n    resolution")
    lock = lock.replace("  tiny@1.2.0: {}\n", "  other@2.0.0: {}\n\n  tiny@1.2.0: {}\n")
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    write(repo / "packages/core/child/package.json", jtext({
        "name": "@demo/child", "version": "0.1.0", "optionalDependencies": {"tiny": "npm:other@^2.0.0"}}))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a nested importer with an optional alias")
    from dependency_layout_support import store_package

    store_package(repo, "other", "2.0.0")


def _fixture_reached_through_a_linked_entry(repo: Path) -> None:
    # helper's main is index.js, a link to test/use.js, which requires fixture-only: test/node_modules answers.
    _set_manifest(repo, "node_modules/helper", main="index.js")
    write(repo / "node_modules/helper/test/use.js", "module.exports = require('fixture-only');\n")
    (repo / "node_modules/helper/index.js").unlink()
    link(repo / "node_modules/helper/index.js", "test/use.js")
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "9.9.9"})


def _fixture_holding_a_locked_name(repo: Path) -> None:
    # Reached by a concatenated path no scan can see: a locked name inside a fixture is refused anyway.
    _set_manifest(repo, "node_modules/helper", main="index.js")
    write(repo / "node_modules/helper/index.js", "module.exports = require('./te' + 'st/use');\n")
    write(repo / "node_modules/helper/test/use.js", "module.exports = require('runner');\n")
    install_package(repo, "node_modules/helper/test/node_modules/runner", {"version": "9.9.9"})


def _workspace_declaration_with_its_link_missing(repo: Path) -> None:
    # The lock places @demo/b's link at packages/a/node_modules/@demo/b but resolves it to packages/a.
    relock(repo, lambda packages: packages.update(
        {"packages/a/node_modules/@demo/b": {"resolved": "packages/a", "link": True}}))


def _bin_declaration_conflict_beside_drift(repo: Path) -> None:
    _workspace_bin_only_in_its_manifest(repo)
    shutil.rmtree(repo / "node_modules/x")
    install_package(repo, "node_modules/x", {"version": "1.4.1"})


ROUND_13 = {
    "optional-alias-importer-answered-by-an-ancestor": (
        build_pnpm_no_root, _optional_alias_importer_answered_by_an_ancestor, "pnpm_store_mismatch",
    ),
    "fixture-reached-through-a-linked-entry": (build_npm_workspace, _fixture_reached_through_a_linked_entry, "shadow_entry"),
    "fixture-holding-a-locked-name": (build_npm_workspace, _fixture_holding_a_locked_name, "shadow_entry"),
    "workspace-declaration-with-its-link-missing": (
        build_npm_workspace, _workspace_declaration_with_its_link_missing, "workspace_declaration_mismatch",
    ),
    "bin-declaration-conflict-beside-drift": (
        build_npm_workspace, _bin_declaration_conflict_beside_drift, "bin_declaration_mismatch",
    ),
}


@pytest.mark.parametrize("tree", sorted(ROUND_13))
def test_round_13_counterexamples_are_refused_without_routing(tmp_path, tree):
    build, change, code = ROUND_13[tree]
    repo = build(tmp_path / "repo")
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def test_a_linked_hoisted_layer_is_refused_before_anything_below_it_is_read(tmp_path, monkeypatch):
    """The hoisted layer linked to a directory inside the workspace raises no root-link finding."""
    from jiuwenswarm.lh import dependency_layouts

    repo = build_pnpm_no_root(tmp_path / "repo")
    elsewhere = repo / "elsewhere"
    shutil.move(str(repo / STORE / "node_modules"), str(elsewhere))
    write(elsewhere / ".bin/tsx", pnpm_shim("../tsx/dist/cli.mjs"), 0o755)
    (repo / STORE / "node_modules").symlink_to("../../elsewhere")
    reads: list[str] = []
    real_read = dependency_layouts.read_bounded

    def recording_read(path, bound):
        reads.append(os.path.realpath(path))
        return real_read(path, bound)

    monkeypatch.setattr(dependency_layouts, "read_bounded", recording_read)

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "store_not_pure"), record
    assert not [path for path in reads if path.startswith(os.path.realpath(elsewhere))]


def test_a_linked_old_pnpm_importer_root_is_never_read_through(tmp_path, monkeypatch):
    from jiuwenswarm.lh import dependency_environment
    from test_dependency_environment import install_modules, make_repo

    repo = make_repo(tmp_path)
    install_modules(repo)
    outside = tmp_path / "outside-root"
    shutil.move(str(repo / "packages/app/node_modules"), str(outside))
    write(outside / ".pnpm/lock.yaml", "lockfileVersion: '9.0'\n")
    (repo / "packages/app/node_modules").symlink_to(outside)
    real_same = dependency_environment._same_bytes

    def guarded(path, expected):
        assert not os.path.realpath(path).startswith(os.path.realpath(outside)), path
        return real_same(path, expected)

    monkeypatch.setattr(dependency_environment, "_same_bytes", guarded)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert not decision.routes and record["status"] == "rejected"


# -- real image on 7a1dd316: happy-dom's madge ships test/cjs/node_modules ----------------------------


def _madge_shaped(repo: Path, *, code_reaches_test: bool) -> None:
    """madge: main ./lib/api, scripts and a changelog that name test/ for its own development."""
    _set_manifest(
        repo,
        "node_modules/helper",
        main="./lib/api",
        scripts={"test": "mocha test/*.js", "pretest": "./test/output.sh"},
    )
    # test/cjs/x.js is in the fixture's subtree: its `fixture-only` is test/cjs/node_modules/fixture-only.
    body = "module.exports = require('../test/cjs/x');\n" if code_reaches_test else "module.exports = {};\n"
    write(repo / "node_modules/helper/lib/api.js", body)
    write(repo / "node_modules/helper/CHANGELOG.md", "Moved fixtures to ./test/cjs/ (see `require('./test/x')`).\n")
    write(repo / "node_modules/helper/test/cjs/x.js", "module.exports = require('fixture-only');\n")
    install_package(repo, "node_modules/helper/test/cjs/node_modules/fixture-only", {"version": "1.0.0"})


def test_a_fixture_named_only_by_scripts_and_documents_is_a_fixture(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    _madge_shaped(repo, code_reaches_test=False)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record
    assert "nested_fixture_node_modules" in record["resolution_warnings"]["codes"]


def test_a_fixture_the_packages_code_requires_is_a_shadow(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    _madge_shaped(repo, code_reaches_test=True)

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "shadow_entry"), record


def _app_module_path_shaped(repo: Path) -> None:
    install_package(repo, "node_modules/helper/test/node_modules/installed-module", {"version": "1.0.0"})


def _resolve_shadowed_core_shaped(repo: Path) -> None:
    install_package(repo, "node_modules/helper/test/shadowed_core/node_modules/util", {"version": "0.0.1"})


def _resolve_symlinked_shaped(repo: Path) -> None:
    # The fixture's parent is `_`; the test directory is further up. Links inside test/ point within it.
    write(repo / "node_modules/helper/test/resolver/symlinked/_/node_modules/foo.js", "module.exports = 1;\n")
    write(repo / "node_modules/helper/test/resolver/symlinked/_/symlink_target/index.js", "module.exports = 2;\n")
    link(repo / "node_modules/helper/test/resolver/symlinked/package", "_/symlink_target")
    link(repo / "node_modules/helper/test/resolver/symlinked/_/node_modules/package", "../symlink_target")


HAPPY_DOM_FIXTURES = {
    "madge-test-cjs": lambda repo: _madge_shaped(repo, code_reaches_test=False),
    "app-module-path-test": _app_module_path_shaped,
    "resolve-shadowed-core": _resolve_shadowed_core_shaped,
    "resolve-symlinked-underscore": _resolve_symlinked_shaped,
}


@pytest.mark.parametrize("shape", sorted(HAPPY_DOM_FIXTURES))
def test_every_fixture_shape_of_the_real_happy_dom_tree_is_accepted(tmp_path, shape):
    repo = build_npm_workspace(tmp_path / "repo")
    HAPPY_DOM_FIXTURES[shape](repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record
    assert "nested_fixture_node_modules" in record["resolution_warnings"]["codes"]


# -- real image on f21a1498: npm's bin normalisation (editorconfig's directories.bin) -----------------


def _add_installed(repo: Path, location: str, entry: dict, manifest: dict, files: dict[str, int]) -> None:
    relock(repo, lambda packages: packages.update({location: entry}))
    rerecord(repo, lambda packages: packages.update({location: entry}))
    write(repo / location / "package.json", jtext(manifest))
    for path, mode in files.items():
        write(repo / location / path, "#!/usr/bin/env node\n", mode)


def _editorconfig_shaped(repo: Path, *, lock_bins: dict[str, str]) -> None:
    """editorconfig 1.0.4: no `bin`, `directories.bin: ./bin`; the lock records the expanded map."""
    _add_installed(
        repo,
        "node_modules/editorconfig",
        {"version": "1.0.4", "bin": lock_bins},
        {"name": "editorconfig", "version": "1.0.4", "directories": {"bin": "./bin", "lib": "./lib"}},
        {"bin/editorconfig": 0o755, "bin/editorconfig-extra": 0o755},
    )
    for command in lock_bins:
        link(repo / f"node_modules/.bin/{command}", f"../editorconfig/bin/{command}")


def _scoped_string_bin(repo: Path) -> None:
    """`bin` as a string names one command after the last segment of a scoped name."""
    _add_installed(
        repo,
        "node_modules/@scope/tool-cli",
        {"version": "2.0.0", "bin": {"tool-cli": "cli.js"}},
        {"name": "@scope/tool-cli", "version": "2.0.0", "bin": "./cli.js"},
        {"cli.js": 0o755},
    )
    link(repo / "node_modules/.bin/tool-cli", "../@scope/tool-cli/cli.js")


NORMALISED_BINS = {
    "directories-bin": lambda repo: _editorconfig_shaped(
        repo, lock_bins={"editorconfig": "bin/editorconfig", "editorconfig-extra": "bin/editorconfig-extra"}
    ),
    "string-bin-of-a-scoped-package": _scoped_string_bin,
}


@pytest.mark.parametrize("shape", sorted(NORMALISED_BINS))
def test_a_bin_map_npm_normalises_matches_the_lock(tmp_path, shape):
    repo = build_npm_workspace(tmp_path / "repo")
    NORMALISED_BINS[shape](repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record


def test_a_bin_map_that_still_differs_after_normalising_is_refused(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    # directories.bin holds two commands; the lock records only one.
    _editorconfig_shaped(repo, lock_bins={"editorconfig": "bin/editorconfig"})

    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "bin_link_mismatch"), record


# -- review round 14 -------------------------------------------------------------------------------


def _fixture_behind_a_subdirectory_manifest(repo: Path) -> None:
    # require('./lib') reads lib/package.json, whose main leads into test/: its fixture answers `fixture-only`.
    _set_manifest(repo, "node_modules/helper", main="index.js")
    write(repo / "node_modules/helper/index.js", "module.exports = require('./lib');\n")
    write(repo / "node_modules/helper/lib/package.json", jtext({"main": "../test/use.js"}))
    write(repo / "node_modules/helper/test/use.js", "module.exports = require('fixture-only');\n")
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "9.9.9"})


def _fixture_file_named_after_a_locked_package(repo: Path) -> None:
    # require('runner') from test/ loads test/node_modules/runner.js: a file answers a bare name too.
    write(repo / "node_modules/helper/test/node_modules/runner.js", "module.exports = 'not the locked runner';\n")


def _fixture_root_linked_to_the_root_install(repo: Path) -> None:
    # The fixture directory is the root install itself: runner@3.1.0 answers what helper locks at 1.0.0.
    link(repo / "node_modules/helper/test/node_modules", "../../../node_modules")


def _fixture_root_linked_to_unlocked_names(repo: Path) -> None:
    # Listed through its link the fixture holds no locked name; but what it answers is wherever it leads.
    install_package(repo, "node_modules/helper/vendor/fixture-only", {"version": "9.9.9"})
    link(repo / "node_modules/helper/test/node_modules", "../vendor")


def _fixture_scope_linked_elsewhere(repo: Path) -> None:
    link(repo / "node_modules/helper/test/node_modules/@demo", "../../../../node_modules/@demo")


def _workspace_bins_both_unnormalisable_beside_drift(repo: Path) -> None:
    # Both sides name `.helper` (which this check does not normalise); only the manifest names `runner`.
    path = repo / "packages/b/package.json"
    manifest = json.loads(path.read_text())
    manifest["bin"] = {".helper": "dist/help.js", "runner": "dist/runner.js"}
    write(path, jtext(manifest))
    git(repo, "commit", "-q", "-am", "b names two bins")
    relock(repo, lambda packages: packages["packages/b"].update({"bin": {".helper": "dist/help.js"}}))
    shutil.rmtree(repo / "node_modules/x")
    install_package(repo, "node_modules/x", {"version": "1.4.1"})


def _lister(repo: Path, *, lock_bins: dict[str, str], files: dict[str, int], linked_bin: bool = False) -> None:
    """A package that declares only `directories.bin: ./bin`; npm walks that directory recursively."""
    location = "node_modules/lister"
    entry = {"version": "1.0.0", **({"bin": lock_bins} if lock_bins else {})}
    relock(repo, lambda packages: packages.update({location: entry}))
    rerecord(repo, lambda packages: packages.update({location: entry}))
    write(repo / location / "package.json", jtext({"name": "lister", "version": "1.0.0", "directories": {"bin": "./bin"}}))
    folder = "real-bin" if linked_bin else "bin"
    for path, mode in files.items():
        write(repo / location / folder / path, "#!/usr/bin/env node\n", mode)
    if linked_bin:
        link(repo / location / "bin", "real-bin")
    for command, path in lock_bins.items():
        link(repo / f"node_modules/.bin/{command}", f"../lister/{path}")


def _directories_bin_missing_a_nested_command(repo: Path) -> None:
    _lister(repo, lock_bins={"lister": "bin/lister"}, files={"lister": 0o755, "sub/lister-sub": 0o755})


def _directories_bin_through_a_link(repo: Path) -> None:
    _lister(repo, lock_bins={}, files={"lister": 0o755}, linked_bin=True)


def _directories_bin_with_one_command_twice(repo: Path) -> None:
    # npm keeps whichever `twin` its directory walk meets last: no order to derive it from, even when
    # the lock happens to name the one a particular walk would keep.
    _lister(repo, lock_bins={"twin": "bin/a/twin"}, files={"a/twin": 0o755, "b/twin": 0o755})


ROUND_14 = {
    "fixture-behind-a-subdirectory-manifest": (_fixture_behind_a_subdirectory_manifest, "shadow_entry"),
    "fixture-file-named-after-a-locked-package": (_fixture_file_named_after_a_locked_package, "shadow_entry"),
    "fixture-root-linked-to-the-root-install": (_fixture_root_linked_to_the_root_install, "shadow_entry"),
    "fixture-root-linked-to-unlocked-names": (_fixture_root_linked_to_unlocked_names, "shadow_entry"),
    "fixture-scope-linked-elsewhere": (_fixture_scope_linked_elsewhere, "shadow_entry"),
    "workspace-bins-both-unnormalisable-beside-drift": (
        _workspace_bins_both_unnormalisable_beside_drift, "bin_declaration_mismatch",
    ),
    "directories-bin-missing-a-nested-command": (_directories_bin_missing_a_nested_command, "bin_link_mismatch"),
    "directories-bin-through-a-link": (_directories_bin_through_a_link, "bin_link_mismatch"),
    "directories-bin-with-one-command-twice": (_directories_bin_with_one_command_twice, "bin_link_mismatch"),
}


@pytest.mark.parametrize("tree", sorted(ROUND_14))
def test_round_14_counterexamples_are_refused_without_routing(tmp_path, tree):
    change, code = ROUND_14[tree]
    repo = build_npm_workspace(tmp_path / "repo")
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def _snapshot_alias(repo: Path) -> None:
    """tsx depends on esbuild-lite under the alias `esb`, a name only its snapshot spells."""
    lock = PNPM_LOCK.replace(
        "  tsx@4.1.0:\n    dependencies:\n      esbuild-lite: 0.2.0\n",
        "  tsx@4.1.0:\n    dependencies:\n      esb: esbuild-lite@0.2.0\n",
    )
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "tsx uses esbuild-lite as esb")
    (repo / STORE / "tsx@4.1.0/node_modules/esbuild-lite").unlink()
    link(repo / STORE / "tsx@4.1.0/node_modules/esb", "../../esbuild-lite@0.2.0/node_modules/esbuild-lite")


def test_a_snapshot_alias_is_captured(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    _snapshot_alias(repo)

    record = capture(repo, tmp_path)

    assert record["status"] == "ready", record


def test_a_fixture_holding_a_name_only_a_snapshot_uses_is_refused(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    _snapshot_alias(repo)
    write(repo / STORE / "tsx@4.1.0/node_modules/tsx/test/node_modules/esb/index.js", "module.exports = 0;\n")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "shadow_entry"), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "shadow_entry", False), decision


NORMALISED_RECURSIVE_BINS = {
    # npm walks directories.bin into its subdirectories; each regular file is one command.
    "nested-command": lambda repo: _lister(
        repo,
        lock_bins={"lister": "bin/lister", "lister-sub": "bin/sub/lister-sub"},
        files={"lister": 0o755, "sub/lister-sub": 0o755},
    ),
    # A directory that is not there is no command at all, for npm as here.
    "directory-not-there": lambda repo: _lister(repo, lock_bins={}, files={}),
}


@pytest.mark.parametrize("shape", sorted(NORMALISED_RECURSIVE_BINS))
def test_directories_bin_is_walked_as_npm_walks_it(tmp_path, shape):
    repo = build_npm_workspace(tmp_path / "repo")
    NORMALISED_RECURSIVE_BINS[shape](repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record


# -- review round 15 -------------------------------------------------------------------------------


def _fixture_root_dangling_at_capture(repo: Path) -> None:
    # Nothing is there when the capture looks; whatever later appears at vendor/ answers from test/.
    _set_manifest(repo, "node_modules/helper", main="index.js")
    write(repo / "node_modules/helper/index.js", "module.exports = require('./test/use');\n")
    write(repo / "node_modules/helper/test/use.js", "module.exports = require('runner');\n")
    link(repo / "node_modules/helper/test/node_modules", "../../../vendor")


def _fixture_behind_a_linked_subdirectory_manifest(repo: Path) -> None:
    # require('./lib') reads lib/package.json, a link to entry.json whose main leads into test/.
    _set_manifest(repo, "node_modules/helper", main="index.js")
    write(repo / "node_modules/helper/index.js", "module.exports = require('./lib');\n")
    write(repo / "node_modules/helper/entry.json", jtext({"main": "../test/use.js"}))
    link(repo / "node_modules/helper/lib/package.json", "../entry.json")
    write(repo / "node_modules/helper/test/use.js", "module.exports = require('fixture-only');\n")
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "9.9.9"})


def _fixture_holding_a_locked_built_in_name(repo: Path) -> None:
    # require('buffer/') skips the built-in module: a locked buffer is displaced by the fixture's.
    entry = {"version": "6.0.3"}
    relock(repo, lambda packages: packages.update({"node_modules/buffer": entry}))
    rerecord(repo, lambda packages: packages.update({"node_modules/buffer": entry}))
    install_package(repo, "node_modules/buffer", entry)
    install_package(repo, "node_modules/helper/test/node_modules/buffer", {"version": "9.9.9"})


def _local_tool(repo: Path, bin_field: object, lock_bins: dict[str, str] | None) -> None:
    """tool@2.0.0 below packages/a declares `bin` empty and `directories.bin`: npm drops the empty map."""
    location = "packages/a/node_modules/tool"
    for change in (relock, rerecord):
        change(repo, lambda packages: packages[location].pop("bin"))
        if lock_bins:
            change(repo, lambda packages: packages[location].update({"bin": lock_bins}))
    write(repo / location / "package.json", jtext(
        {"name": "tool", "version": "2.0.0", "bin": bin_field, "directories": {"bin": "./bin"}}))
    write(repo / location / "bin/local", "#!/usr/bin/env node\n", 0o755)
    write(repo / location / "bin/linux/tool", "#!/usr/bin/env node\n", 0o755)
    (repo / "packages/a/node_modules/.bin/tool").unlink()
    for command, path in (lock_bins or {}).items():
        link(repo / f"packages/a/node_modules/.bin/{command}", f"../tool/{path}")


ROUND_15 = {
    "fixture-root-dangling-at-capture": (_fixture_root_dangling_at_capture, "shadow_entry"),
    "fixture-behind-a-linked-subdirectory-manifest": (_fixture_behind_a_linked_subdirectory_manifest, "shadow_entry"),
    # packages/a's scripts would find the root's tool@1.1.0 for `tool`: the local commands are not in the lock.
    "empty-bin-object-beside-directories-bin": (lambda repo: _local_tool(repo, {}, None), "bin_link_mismatch"),
    "null-bin-beside-directories-bin": (lambda repo: _local_tool(repo, None, None), "bin_link_mismatch"),
}


@pytest.mark.parametrize("tree", sorted(ROUND_15))
def test_round_15_counterexamples_are_refused_without_routing(tmp_path, tree):
    change, code = ROUND_15[tree]
    repo = build_npm_workspace(tmp_path / "repo")
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def test_a_locked_package_named_like_a_built_in_is_no_fixture_exemption(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    _fixture_holding_a_locked_built_in_name(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "shadow_entry"), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", "shadow_entry", False), decision


@pytest.mark.parametrize("bin_field", [{}, None], ids=["empty-object", "null"])
def test_an_empty_bin_map_is_dropped_before_directories_bin_as_npm_does(tmp_path, bin_field):
    repo = build_npm_workspace(tmp_path / "repo")
    _local_tool(repo, bin_field, {"local": "bin/local", "tool": "bin/linux/tool"})

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record


def test_a_snapshot_field_that_is_no_map_is_a_finding_not_an_exception(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    lock = PNPM_LOCK.replace(
        "  tiny@1.2.0: {}\n",
        "  tiny@1.2.0: {}\n\n  unused@1.0.0:\n    optionalDependencies: true\n",
    ).replace("  tiny@1.2.0:\n    resolution", "  unused@1.0.0:\n    resolution: {integrity: sha512-dW51c2Vk}\n\n  tiny@1.2.0:\n    resolution")
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "a malformed snapshot")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "lock_invalid"), record
    assert (decision.reason_code, decision.routes) == ("lock_invalid", False), decision


def test_pnpm_keeps_an_empty_bin_map_and_reads_no_directory(tmp_path):
    # @pnpm/package-bins reads directories.bin only for a falsy bin: `{}` gives tiny no command, no shim.
    repo = build_pnpm_no_root(tmp_path / "repo")
    location = STORE + "/tiny@1.2.0/node_modules/tiny"
    write(repo / location / "package.json", jtext(
        {"name": "tiny", "version": "1.2.0", "bin": {}, "directories": {"bin": "./bin"}}))
    write(repo / location / "bin/tiny-cli", "#!/usr/bin/env node\n", 0o755)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record


# -- review round 16 -------------------------------------------------------------------------------


def _fixture_with_a_deeper_root(repo: Path) -> Path:
    """helper/test/node_modules holds only the unlocked fixture-only; fixture-only has its own node_modules."""
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "1.0.0"})
    write(repo / "node_modules/helper/test/node_modules/fixture-only/index.js", "module.exports = require('runner');\n")
    return repo / "node_modules/helper/test/node_modules/fixture-only/node_modules"


def _deeper_fixture_root_linked_away(repo: Path) -> None:
    # Whatever later appears at vendor/ answers fixture-only's require('runner').
    link(_fixture_with_a_deeper_root(repo), "../../../../../vendor")


def _deeper_fixture_root_holding_a_locked_file(repo: Path) -> None:
    write(_fixture_with_a_deeper_root(repo) / "runner.js", "module.exports = 'not the locked runner';\n")


def _deeper_fixture_scope_linked_away(repo: Path) -> None:
    link(_fixture_with_a_deeper_root(repo) / "@demo", "../../../../../../node_modules/@demo")


ROUND_16 = {
    "deeper-fixture-root-linked-away": (_deeper_fixture_root_linked_away, "shadow_entry"),
    "deeper-fixture-root-holding-a-locked-file": (_deeper_fixture_root_holding_a_locked_file, "shadow_entry"),
    "deeper-fixture-scope-linked-away": (_deeper_fixture_scope_linked_away, "shadow_entry"),
}


@pytest.mark.parametrize("tree", sorted(ROUND_16))
def test_round_16_counterexamples_are_refused_without_routing(tmp_path, tree):
    change, code = ROUND_16[tree]
    repo = build_npm_workspace(tmp_path / "repo")
    change(repo)

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", code), record
    assert (decision.status, decision.reason_code, decision.routes) == ("unsafe", code, False), decision


def test_a_deeper_fixture_root_of_unlocked_names_is_still_a_fixture(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only/node_modules/inner-only", {"version": "1.0.0"})
    install_package(repo, "node_modules/helper/test/node_modules/fixture-only", {"version": "1.0.0"})

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record
    assert "nested_fixture_node_modules" in record["resolution_warnings"]["codes"]


@pytest.mark.parametrize("field_name", ["dependencies", "devDependencies", "optionalDependencies"])
def test_an_importer_field_that_is_no_map_is_a_finding_not_an_exception(tmp_path, field_name):
    repo = build_pnpm_no_root(tmp_path / "repo")
    lock = PNPM_LOCK.replace(
        "  packages/core:\n    dependencies:\n",
        f"  packages/core:\n    {field_name}: true\n    dependencies:\n"
        if field_name != "dependencies"
        else "  packages/core:\n    dependencies: true\n    devDependencies:\n",
    )
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "a malformed importer field")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert (record["status"], record["reason_code"]) == ("rejected", "lock_invalid"), record
    assert (decision.reason_code, decision.routes) == ("lock_invalid", False), decision


def test_pnpm_reads_a_package_entries_with_its_own_bin_rule(tmp_path):
    # pnpm keeps `bin: {}`: directories.bin names no command, so test/bin is no entry and test/ holds a fixture.
    repo = build_pnpm_no_root(tmp_path / "repo")
    location = STORE + "/tiny@1.2.0/node_modules/tiny"
    write(repo / location / "package.json", jtext(
        {"name": "tiny", "version": "1.2.0", "bin": {}, "directories": {"bin": "./test/bin"}}))
    write(repo / location / "test/bin/tiny-cli", "#!/usr/bin/env node\n", 0o755)
    write(repo / location / "test/node_modules/fixture-only/index.js", "module.exports = 0;\n")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record


# -- review round 17 -------------------------------------------------------------------------------


def test_an_importer_field_written_as_null_reads_as_absent(tmp_path):
    # pnpm never writes one, but YAML `optionalDependencies:` with nothing after it is null: no dependencies.
    repo = build_pnpm_no_root(tmp_path / "repo")
    lock = PNPM_LOCK.replace("  packages/core:\n    dependencies:\n", "  packages/core:\n    optionalDependencies:\n    dependencies:\n")
    write(repo / "pnpm-lock.yaml", lock)
    write(repo / STORE / "lock.yaml", lock)
    git(repo, "commit", "-q", "-am", "an importer field written as null")

    decision = unsupported_dependency_layout(repo, deadline=time.time() + 60)
    record = capture(repo, tmp_path)

    assert decision.status == "supported", decision
    assert record["status"] == "ready", record
