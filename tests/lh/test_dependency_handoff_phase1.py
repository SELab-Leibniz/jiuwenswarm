# Copyright (c) 2026 Chrys. All rights reserved.

"""The verification wrapper's phase-1 checks of a hand-over (P2, P5, P6) and the acceptance eligibility.

After the copy, every expected entry of the manifest is checked in the
checkout (P2) and every materialized path must be ignored by a tracked
``.gitignore`` of the candidate (P6). The checkout's own ``node_modules`` are
recorded before the copy and kept at that state between derived checks (P5).
Each derived row says whether it can show that handed dependencies reached a
real assertion (section 8).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from dependency_layout_support import build_npm_workspace, build_pnpm_no_root, link
from jiuwenswarm.lh import check_prerequisites
from jiuwenswarm.lh.dependency_environment import capture_dependency_input, descriptor_cleanup_available
from npm_project_support import TOOL, build_project, git
from test_dependency_handoff_integrity import checkout_of, derived, receive, run_in_process, run_wrapper, supplied

pytestmark = pytest.mark.skipif(
    not descriptor_cleanup_available(), reason="dependency capture is unavailable on this platform"
)

SUMMARY = "printf 'Tests:       1 passed, 1 total\\n'"


def captured(repo: Path, tmp_path: Path) -> dict:
    record = capture_dependency_input(repo, tmp_path / "dependency-input", deadline=time.time() + 60)
    assert record["status"] == "ready", record
    return record


def handed(record: dict) -> list[str]:
    return [record["input_dir"], record["manifest_sha256"]]


def manifest_of(record: dict) -> dict:
    return json.loads((Path(record["input_dir"]) / "manifest.json").read_text())


def by_name(rows: list[dict]) -> dict[str, dict]:
    return {row["name"]: row for row in rows}


# -- the hand-over of the new layouts --------------------------------------------------------------


def test_a_rule_b_copy_is_watched_and_its_subroot_tools_run(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = run_wrapper(
        tmp_path, checkout, candidate,
        [derived("tools", "test -x packages/a/node_modules/.bin/tool && test -L node_modules/@demo/a && " + SUMMARY)],
        handed(record),
    )

    (row,) = rows
    assert row["status"] == "passed", row
    assert (row["dependency_handoff"]["state"], row["dependency_handoff"]["roots"]) == (
        "materialized_watched", ["node_modules", "packages/a/node_modules"],
    )
    assert (row["acceptance_eligible"], row["acceptance_reason"]) == (True, "eligible")


def test_a_rule_d_copy_is_watched_and_its_shim_starts_the_tool(tmp_path):
    repo = build_pnpm_no_root(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = run_wrapper(
        tmp_path, checkout, candidate,
        [derived("shim", "test -x packages/cli/node_modules/.bin/tsx && test -f packages/cli/node_modules/tsx/dist/cli.mjs")],
        handed(record),
    )

    (row,) = rows
    assert row["status"] == "passed", row
    assert row["dependency_handoff"]["state"] == "materialized_watched"


# -- P2: the copy is checked against the expected entries ------------------------------------------


@pytest.mark.parametrize(
    "tamper",
    [
        "tool-not-executable", "workspace-link-elsewhere", "bin-link-dangling", "bin-link-to-the-root-tool",
        "package-version", "provider-file-jumps-to-the-root-version", "bin-link-respelled",
    ],
)
def test_the_full_tree_check_finds_what_differs_from_the_expected_entries(tmp_path, monkeypatch, tamper):
    repo = build_npm_workspace(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    checkout_of(repo, checkout)
    # The wrapper works on the real path of its start directory.
    checkout = checkout.resolve()
    monkeypatch.chdir(checkout)
    handoff, manifest, _guard = receive(tmp_path, record, checkout)
    assert handoff["state"] == "materialized_watched", handoff
    assert check_prerequisites.verify_expected_layout(str(checkout), manifest) is None

    if tamper == "tool-not-executable":
        # The nested tool 2.0.0 cannot run; the root's 1.1.0 could, and must not stand in for it.
        (checkout / "packages/a/node_modules/tool/cli.js").chmod(0o644)
    elif tamper == "workspace-link-elsewhere":
        (checkout / "node_modules/@demo/b").unlink()
        link(checkout / "node_modules/@demo/b", "../../packages/a")
    elif tamper == "bin-link-dangling":
        os.unlink(checkout / "node_modules/tool/cli.js")
    elif tamper == "bin-link-to-the-root-tool":
        # Executable and inside the copy, but another version's file than the provider's.
        (checkout / "packages/a/node_modules/.bin/tool").unlink()
        link(checkout / "packages/a/node_modules/.bin/tool", "../../../../node_modules/tool/cli.js")
    elif tamper == "bin-link-respelled":
        # Same file, other spelling: the link must read exactly what npm wrote.
        (checkout / "packages/a/node_modules/.bin/tool").unlink()
        link(checkout / "packages/a/node_modules/.bin/tool", "../tool/./cli.js")
    elif tamper == "provider-file-jumps-to-the-root-version":
        # The .bin link is literally right; the provider's own file now leads to the root's tool 1.1.0.
        (checkout / "packages/a/node_modules/tool/cli.js").unlink()
        link(checkout / "packages/a/node_modules/tool/cli.js", "../../../../node_modules/tool/cli.js")
    else:
        package = checkout / "packages/a/node_modules/x/package.json"
        os.chmod(package, 0o644)
        package.write_text(json.dumps({"name": "x", "version": "2.9.9"}))

    assert check_prerequisites.verify_expected_layout(str(checkout), manifest) is not None


def test_a_copy_that_fails_the_full_tree_check_refuses_every_check(tmp_path, monkeypatch):
    repo = build_npm_workspace(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "supplied-ran"
    monkeypatch.setattr(check_prerequisites, "verify_expected_layout", lambda root, manifest: "simulated mismatch")

    rows = run_in_process(
        tmp_path, monkeypatch, checkout, candidate,
        [supplied("public-1", f"touch {marker}"), derived("tools", "true")],
        (Path(record["input_dir"]), record["manifest_sha256"]),
    )

    assert not marker.exists()
    assert all(row["dependency_handoff"]["state"] == "materialized_unwatched" for row in rows)
    assert all(row["dependency_prerequisite"]["kind"] == "dependency_integrity" for row in rows)


# A store-internal shim exactly as pnpm 10.26.1 wrote it in the optique image.
REAL_STORE_SHIM = (
    '#!/bin/sh\n'
    'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")\n'
    '\n'
    'case `uname` in\n'
    '    *CYGWIN*|*MINGW*|*MSYS*)\n'
    '        if command -v cygpath > /dev/null 2>&1; then\n'
    '            basedir=`cygpath -w "$basedir"`\n'
    '        fi\n'
    '    ;;\n'
    'esac\n'
    '\n'
    'if [ -z "$NODE_PATH" ]; then\n'
    '  export NODE_PATH="/app/node_modules/.pnpm/jsesc@3.1.0/node_modules/jsesc/bin/node_modules:/app/node_modules/.pnpm/jsesc@3.1.0/node_modules/jsesc/node_modules:/app/node_modules/.pnpm/jsesc@3.1.0/node_modules:/app/node_modules/.pnpm/node_modules"\n'
    'else\n'
    '  export NODE_PATH="/app/node_modules/.pnpm/jsesc@3.1.0/node_modules/jsesc/bin/node_modules:/app/node_modules/.pnpm/jsesc@3.1.0/node_modules/jsesc/node_modules:/app/node_modules/.pnpm/jsesc@3.1.0/node_modules:/app/node_modules/.pnpm/node_modules:$NODE_PATH"\n'
    'fi\n'
    'if [ -x "$basedir/node" ]; then\n'
    '  exec "$basedir/node"  "$basedir/../../../../../../jsesc@3.1.0/node_modules/jsesc/bin/jsesc" "$@"\n'
    'else\n'
    '  exec node  "$basedir/../../../../../../jsesc@3.1.0/node_modules/jsesc/bin/jsesc" "$@"\n'
    'fi\n'
)


def test_the_shim_parser_reads_a_real_pnpm_10_shim():
    shim = check_prerequisites.parse_pnpm_shim(REAL_STORE_SHIM)

    assert shim is not None
    assert shim["exec"] == "../../../../../../jsesc@3.1.0/node_modules/jsesc/bin/jsesc"
    assert shim["node_path"][-1] == "/app/node_modules/.pnpm/node_modules"
    assert check_prerequisites.parse_pnpm_shim(REAL_STORE_SHIM.replace("else\n", "else \n")) is None


def test_the_shim_parser_accepts_only_the_pnpm_10_template():
    from dependency_layout_support import pnpm_shim

    assert check_prerequisites.parse_pnpm_shim(pnpm_shim("../x/cli.js")) == {
        "exec": "../x/cli.js", "prog": "node", "node_path": None,
    }
    assert check_prerequisites.parse_pnpm_shim(pnpm_shim("../x/cli.js", ["/app/node_modules/.pnpm/node_modules"]))[
        "node_path"
    ] == ["/app/node_modules/.pnpm/node_modules"]
    assert check_prerequisites.parse_pnpm_shim("#!/bin/sh\nexec node ../x/cli.js \"$@\"\n") is None
    assert check_prerequisites.shim_node_path_problem(
        "a/node_modules/.bin/x", ["/app/node_modules/.pnpm/node_modules"], ["node_modules", "a/node_modules"]
    ) is not None


# -- P6: the candidate's rules, asked on the real copied directories ------------------------------


def candidate_ignoring_only_by_exclude(repo: Path) -> None:
    (repo / ".gitignore").write_text("")
    git(repo, "commit", "-q", "-am", "the candidate drops its ignore rule")
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/exclude").write_text("node_modules/\n")


def test_a_copy_ignored_only_by_info_exclude_is_removed_as_not_ignored_by_the_candidate(tmp_path):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    candidate_ignoring_only_by_exclude(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = run_wrapper(tmp_path, checkout, candidate, [derived("bare", "test ! -e node_modules")], handed(record))

    (row,) = rows
    assert row["status"] == "passed"
    assert row["dependency_handoff"]["state"] == "copy_failed_clean"
    assert row["dependency_handoff"]["reason"].startswith("not_ignored_by_candidate")
    assert not (checkout / "node_modules").exists()


def test_a_copy_not_ignored_whose_removal_is_unconfirmed_is_dirty(tmp_path, monkeypatch):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    candidate_ignoring_only_by_exclude(repo)
    checkout = tmp_path / "verification"
    checkout_of(repo, checkout)
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(check_prerequisites, "_remove_tree", lambda path: None)

    handoff, _manifest, guard = receive(tmp_path, record, checkout)

    assert guard is None
    assert handoff["state"] == "copy_failed_dirty"
    assert handoff["state"] in check_prerequisites._REFUSING_HANDOFF_STATES


# -- P5: the checkout's own node_modules -----------------------------------------------------------


def commit_fixture_root(repo: Path) -> None:
    """The candidate commits a dependency root of its own (force-added below an ignored name)."""
    fixture = repo / "fixtures/node_modules/mock.js"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("module.exports = 'mock';\n")
    git(repo, "add", "-f", "fixtures/node_modules/mock.js")
    git(repo, "commit", "-q", "-m", "a fixture below node_modules")


def test_what_a_check_adds_below_initial_and_new_roots_is_gone_before_the_next_one(tmp_path):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    commit_fixture_root(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    pollute = (
        "mkdir -p fixtures/node_modules/tool src/node_modules/x && echo 1 > fixtures/node_modules/tool/index.js"
        " && echo 1 > src/node_modules/x/index.js"
    )
    after = (
        "test ! -e fixtures/node_modules/tool && test ! -e src/node_modules && test -f fixtures/node_modules/mock.js"
        f" && test -x node_modules/.bin/{TOOL}"
    )

    rows = by_name(run_wrapper(
        tmp_path, checkout, candidate, [derived("pollute", pollute), derived("after", after)], handed(record)
    ))

    assert rows["pollute"]["dependency_handoff"]["state"] == "materialized_watched"
    assert rows["after"]["status"] == "passed", rows["after"]
    residue = rows["pollute"]["outer_root_residue"]
    assert "fixtures/node_modules/tool" in residue["added"] and "src/node_modules" in residue["added"]
    assert residue["restored"] is True
    assert (rows["pollute"]["acceptance_eligible"], rows["pollute"]["acceptance_reason"]) == (
        False, "outer_roots_changed",
    )


def test_outer_roots_that_cannot_be_put_back_stop_every_later_check(tmp_path, monkeypatch):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    commit_fixture_root(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "later-ran"
    monkeypatch.setattr(check_prerequisites._OuterRoots, "_restore", lambda self, **kwargs: "simulated removal failure")

    rows = by_name(run_in_process(
        tmp_path, monkeypatch, checkout, candidate,
        [
            derived("pollute", "mkdir -p fixtures/node_modules/tool && echo 1 > fixtures/node_modules/tool/index.js"),
            derived("later", f"touch {marker}"),
            supplied("supplied-later", f"touch {marker}"),
        ],
        (Path(record["input_dir"]), record["manifest_sha256"]),
    ))

    assert rows["pollute"]["outer_root_residue"]["restored"] is False
    assert not marker.exists()
    for name in ("later", "supplied-later"):
        assert rows[name]["status"] == "failed"
        assert rows[name]["dependency_prerequisite"]["kind"] == "dependency_integrity"


def test_the_last_check_that_pollutes_an_initial_root_is_recorded_and_not_eligible(tmp_path):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    commit_fixture_root(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    (row,) = run_wrapper(
        tmp_path, checkout, candidate,
        [derived("last", "echo 1 > fixtures/node_modules/extra.js && " + SUMMARY)],
        handed(record),
    )

    assert row["status"] == "passed"
    assert row["outer_root_residue"]["added"] == ["fixtures/node_modules/extra.js"]
    assert row["outer_root_residue"]["restored"] is True
    assert (row["acceptance_eligible"], row["acceptance_reason"]) == (False, "outer_roots_changed")


def test_a_candidate_root_on_a_captured_lookup_path_blocks_the_hand_over(tmp_path):
    repo = build_npm_workspace(tmp_path / "repo")
    record = captured(repo, tmp_path)
    # packages/b resolves x through packages/b/node_modules first: the candidate's copy would win.
    shadow = repo / "packages/b/node_modules/x/index.js"
    shadow.parent.mkdir(parents=True)
    shadow.write_text("module.exports = 'shadow';\n")
    git(repo, "add", "-f", "packages/b/node_modules/x/index.js")
    git(repo, "commit", "-q", "-m", "the candidate's own x")
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    (row,) = run_wrapper(tmp_path, checkout, candidate, [derived("bare", "test ! -e node_modules")], handed(record))

    assert row["status"] == "passed"
    assert (row["dependency_handoff"]["status"], row["dependency_handoff"]["state"]) == (
        "skipped", "candidate_resolution_root",
    )


def test_supplied_commands_still_share_the_checkout_before_the_first_derived_check(tmp_path):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    rows = by_name(run_wrapper(
        tmp_path, checkout, candidate,
        [
            supplied("supplied-1", "mkdir -p out && echo product > out/product.txt"),
            supplied("supplied-2", "test -f out/product.txt"),
            derived("clean", 'test -z "$(git status --porcelain)" && test ! -e out'),
        ],
        handed(record),
    ))

    assert [rows[name]["status"] for name in ("supplied-1", "supplied-2", "clean")] == ["passed"] * 3


# -- section 8: which results can show a real assertion ran -----------------------------------------


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("printf 'Tests:       0 total\\n'", "no_tests_executed"),
        # Skipped, todo and pending tests executed no assertion.
        ("printf 'Tests:       5 skipped, 5 total\\n'", "no_tests_executed"),
        ("true", "no_test_summary"),
        (f"echo '// changed' >> node_modules/{TOOL}/bin/tinytest.js && " + SUMMARY, "dependencies_changed"),
    ],
    ids=["zero-tests", "all-skipped", "no-summary", "changed-the-runner-then-passed"],
)
def test_a_result_that_cannot_show_an_executed_assertion_is_not_eligible(tmp_path, command, reason):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    (row,) = run_wrapper(tmp_path, checkout, candidate, [derived("probe", command)], handed(record))

    assert row["status"] == "passed"
    assert (row["acceptance_eligible"], row["acceptance_reason"]) == (False, reason)


# -- review round 11: an integrity failure stops everything after it; same-length rewrites show -----


def test_an_outer_root_scan_that_fails_stops_every_later_command(tmp_path, monkeypatch):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    commit_fixture_root(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "later-ran"
    calls = {"count": 0}
    real_changes = check_prerequisites._OuterRoots.changes

    def failing_changes(self):
        calls["count"] += 1
        if calls["count"] >= 2:
            raise ValueError("simulated scan failure")
        return real_changes(self)

    monkeypatch.setattr(check_prerequisites._OuterRoots, "changes", failing_changes)

    rows = by_name(run_in_process(
        tmp_path, monkeypatch, checkout, candidate,
        [derived("first", "true"), derived("later", f"touch {marker}"), supplied("supplied-later", f"touch {marker}")],
        (Path(record["input_dir"]), record["manifest_sha256"]),
    ))

    assert not marker.exists()
    for name in ("later", "supplied-later"):
        assert rows[name]["dependency_prerequisite"]["kind"] == "dependency_integrity", rows[name]


def test_a_guard_that_cannot_restore_stops_later_supplied_commands_too(tmp_path, monkeypatch):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "later-ran"

    def broken_restore(self, found):
        self.trusted, self.reason = False, "simulated restore failure"
        return False

    monkeypatch.setattr(check_prerequisites._DependencyGuard, "restore", broken_restore)

    rows = by_name(run_in_process(
        tmp_path, monkeypatch, checkout, candidate,
        [
            derived("tamper", f"echo '// changed' >> node_modules/{TOOL}/bin/tinytest.js"),
            derived("later", f"touch {marker}"),
            supplied("supplied-later", f"touch {marker}"),
        ],
        (Path(record["input_dir"]), record["manifest_sha256"]),
    ))

    assert not marker.exists()
    for name in ("later", "supplied-later"):
        assert rows[name]["dependency_prerequisite"]["kind"] == "dependency_integrity", rows[name]


def test_a_same_length_rewrite_of_a_committed_root_file_is_seen_and_put_back(tmp_path):
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    commit_fixture_root(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    rewrite = "printf \"module.exports = 'MOCK';\\n\" > fixtures/node_modules/mock.js && " + SUMMARY

    (row,) = run_wrapper(tmp_path, checkout, candidate, [derived("last", rewrite)], handed(record))

    assert row["status"] == "passed"
    assert row["outer_root_residue"]["changed"] == ["fixtures/node_modules/mock.js"]
    assert row["outer_root_residue"]["restored"] is True
    assert (row["acceptance_eligible"], row["acceptance_reason"]) == (False, "outer_roots_changed")


def test_a_cache_below_any_node_modules_level_is_not_an_install_but_a_shadow_file_is():
    packages = frozenset({"node_modules/helper", "node_modules/x"})
    directories = ("node_modules/.bin",)
    paths = [
        "node_modules/helper/node_modules/.cache/jest/state.json",
        "node_modules/.cache/vitest/results.json",
        "node_modules/x.js",
        "node_modules/helper/index.js",
    ]

    assert check_prerequisites._installed_entries(paths, packages, directories) == [
        "node_modules/x.js", "node_modules/helper/index.js",
    ]


def test_a_rewrite_git_does_not_report_is_not_accepted_as_put_back(tmp_path):
    """Review round 12: a clean Git status is no proof that a committed root file has its bytes again."""
    repo = build_project(tmp_path / "repo")
    record = captured(repo, tmp_path)
    commit_fixture_root(repo)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    hide = (
        "printf \"module.exports = 'MOCK';\\n\" > fixtures/node_modules/mock.js && "
        "git update-index --assume-unchanged fixtures/node_modules/mock.js"
    )

    rows = by_name(run_wrapper(
        tmp_path, checkout, candidate,
        [derived("hide", hide), derived("after", "grep -q mock fixtures/node_modules/mock.js && " + SUMMARY)],
        handed(record),
    ))

    assert rows["after"]["dependency_prerequisite"]["kind"] == "dependency_integrity", rows["after"]
    assert rows["after"].get("acceptance_eligible") is not True


def test_the_last_check_gets_its_final_put_back_and_confirmation(tmp_path):
    """Review round 12: a last check that edits what a workspace link resolves to is no evidence."""
    repo = build_npm_workspace(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    (row,) = run_wrapper(
        tmp_path, checkout, candidate,
        [derived("last", "printf ' ' >> packages/a/package.json && " + SUMMARY)],
        handed(record),
    )

    assert row["status"] == "passed"
    assert (row["acceptance_eligible"], row["acceptance_reason"]) == (False, "dependencies_changed")
    # The final put-back really ran: the workspace manifest has its committed bytes again.
    assert (checkout / "packages/a/package.json").read_bytes() == (repo / "packages/a/package.json").read_bytes()


def test_a_handed_workspace_command_rewritten_behind_git_stops_the_next_check(tmp_path):
    """Review round 13: a workspace tool a shim starts is checked by content at every boundary."""
    from dependency_layout_support import pnpm_shim, write as write_file

    repo = build_pnpm_no_root(tmp_path / "repo")
    core = json.loads((repo / "packages/core/package.json").read_text())
    core["bin"] = {"core-cli": "dist/cli.js"}
    write_file(repo / "packages/core/package.json", json.dumps(core, indent=2) + "\n")
    write_file(repo / "packages/core/dist/cli.js", "console.log('original');\n", 0o755)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "core ships a command")
    write_file(repo / "packages/cli/node_modules/.bin/core-cli", pnpm_shim("../@demo/core/dist/cli.js"), 0o755)
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    hide = (
        "printf \"console.log('REWRITE');\\n\" > packages/core/dist/cli.js && "
        "git update-index --assume-unchanged packages/core/dist/cli.js"
    )

    rows = by_name(run_wrapper(
        tmp_path, checkout, candidate,
        [derived("hide", hide), derived("after", "grep -q original packages/core/dist/cli.js && " + SUMMARY)],
        handed(record),
    ))

    assert rows["hide"]["dependency_handoff"]["state"] == "materialized_watched", rows["hide"]
    assert rows["after"]["dependency_prerequisite"]["kind"] == "dependency_integrity", rows["after"]


def test_a_handed_workspace_command_moved_to_a_twin_file_stops_the_next_check(tmp_path):
    """Review round 14: the same bytes elsewhere resolve other dependencies; the real location is fixed too."""
    from dependency_layout_support import pnpm_shim, write as write_file

    repo = build_pnpm_no_root(tmp_path / "repo")
    core = json.loads((repo / "packages/core/package.json").read_text())
    core["bin"] = {"core-cli": "dist/cli.js"}
    write_file(repo / "packages/core/package.json", json.dumps(core, indent=2) + "\n")
    for twin in ("first", "second"):
        write_file(repo / f"packages/core/{twin}/cli.js", "require('tiny');\n", 0o755)
    link(repo / "packages/core/dist/cli.js", "../first/cli.js")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "core ships a command through a link")
    write_file(repo / "packages/cli/node_modules/.bin/core-cli", pnpm_shim("../@demo/core/dist/cli.js"), 0o755)
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    move = (
        "ln -sfn ../second/cli.js packages/core/dist/cli.js && "
        "git update-index --assume-unchanged packages/core/dist/cli.js"
    )

    rows = by_name(run_wrapper(
        tmp_path, checkout, candidate,
        [derived("move", move), derived("after", "readlink packages/core/dist/cli.js")],
        handed(record),
    ))

    assert rows["move"]["dependency_handoff"]["state"] == "materialized_watched", rows["move"]
    assert rows["after"]["dependency_prerequisite"]["kind"] == "dependency_integrity", rows["after"]


def test_a_put_back_that_reports_success_is_still_confirmed(tmp_path, monkeypatch):
    """Review round 14: the confirmation after the put-back is its own guard, not the put-back's word."""
    repo = build_npm_workspace(tmp_path / "repo")
    record = captured(repo, tmp_path)
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    marker = tmp_path / "next-ran"

    def claims_restored(_checkout):
        return {"entries": [], "omitted": 0, "head_moved": False, "restored": True}

    monkeypatch.setattr(check_prerequisites, "_put_back", claims_restored)

    rows = by_name(run_in_process(
        tmp_path, monkeypatch, checkout, candidate,
        [derived("edit", "printf ' ' >> packages/a/package.json"), derived("next", f"touch {marker}")],
        (Path(record["input_dir"]), record["manifest_sha256"]),
    ))

    # The edit really ran on a watched copy: only the confirmation is left to catch it.
    assert rows["edit"]["dependency_handoff"]["state"] == "materialized_watched", rows["edit"]
    assert rows["edit"].get("dependency_prerequisite") is None, rows["edit"]
    assert not marker.exists()
    assert rows["next"]["dependency_prerequisite"]["kind"] == "dependency_integrity", rows["next"]


def test_a_candidate_root_between_a_workspace_command_and_its_package_blocks_the_hand_over(tmp_path):
    """Review round 15: a command below its package searches the directories between them first."""
    from dependency_layout_support import pnpm_shim, write as write_file

    repo = build_pnpm_no_root(tmp_path / "repo")
    core = json.loads((repo / "packages/core/package.json").read_text())
    core["directories"] = {"bin": "./tools/bin"}
    write_file(repo / "packages/core/package.json", json.dumps(core, indent=2) + "\n")
    write_file(repo / "packages/core/tools/bin/sub/core-cli", "#!/usr/bin/env node\nrequire('tiny');\n", 0o755)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "core ships a command below tools/bin/sub")
    write_file(
        repo / "packages/cli/node_modules/.bin/core-cli", pnpm_shim("../@demo/core/tools/bin/sub/core-cli"), 0o755,
    )
    record = captured(repo, tmp_path)
    # The candidate adds a tiny of its own where the command looks before packages/core/node_modules.
    write_file(repo / "packages/core/tools/node_modules/tiny.js", "module.exports = 'candidate';\n")
    git(repo, "add", "-f", "packages/core/tools/node_modules/tiny.js")
    git(repo, "commit", "-q", "-m", "the candidate's own tiny")
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)

    (row,) = run_wrapper(tmp_path, checkout, candidate, [derived("bare", "true")], handed(record))

    assert (row["dependency_handoff"]["status"], row["dependency_handoff"]["state"]) == (
        "skipped", "candidate_resolution_root",
    ), row["dependency_handoff"]


def _command_through_the_copy(repo: Path) -> None:
    """dist/cli.js is a tracked link back through the workspace link in the copy (review round 16)."""
    from dependency_layout_support import write as write_file

    core = json.loads((repo / "packages/core/package.json").read_text())
    core["bin"] = {"core-cli": "dist/cli.js"}
    write_file(repo / "packages/core/package.json", json.dumps(core, indent=2) + "\n")
    write_file(repo / "packages/core/tools/bin/sub/core-cli", "#!/usr/bin/env node\nrequire('tiny');\n", 0o755)
    link(repo / "packages/core/dist/cli.js", "../../cli/node_modules/@demo/core/tools/bin/sub/core-cli")


def _null_bin_command_turned_into_a_link(repo: Path) -> None:
    """`bin: null` and directories.bin; the candidate later points the command back through the copy."""
    from dependency_layout_support import write as write_file

    core = json.loads((repo / "packages/core/package.json").read_text())
    core.update(bin=None, directories={"bin": "./tools/bin"})
    write_file(repo / "packages/core/package.json", json.dumps(core, indent=2) + "\n")
    for path in ("tools/bin/sub/core-cli", "tools/src/cli.js"):
        write_file(repo / "packages/core" / path, "#!/usr/bin/env node\nrequire('tiny');\n", 0o755)


_RELINK = ("packages/core/tools/bin/sub/core-cli", "../../../../cli/node_modules/@demo/core/tools/src/cli.js")
COMMANDS_THROUGH_THE_COPY = {
    # shape: (prepare, shim target, the candidate's relink, the candidate's tiny, hand-over state)
    "tracked-link-back-through-the-copy": (
        _command_through_the_copy, "../@demo/core/dist/cli.js", None,
        "packages/core/tools/node_modules/tiny.js", "candidate_resolution_root",
    ),
    # Only the relinked command looks up from tools/src: no rule that ignores the candidate's link sees it.
    "null-bin-command-turned-into-a-link": (
        _null_bin_command_turned_into_a_link, "../@demo/core/tools/bin/sub/core-cli", _RELINK,
        "packages/core/tools/src/node_modules/tiny.js", "candidate_resolution_root",
    ),
    # The relinked command no longer looks up from its old directory: a root there changes nothing.
    "null-bin-command-moved-away-from-a-candidate-root": (
        _null_bin_command_turned_into_a_link, "../@demo/core/tools/bin/sub/core-cli", _RELINK,
        "packages/core/tools/bin/sub/node_modules/tiny.js", "materialized_watched",
    ),
}


def _hand_over_with_a_candidate_tiny(tmp_path: Path, repo: Path, record: dict, tiny: str) -> dict:
    from dependency_layout_support import write as write_file

    write_file(repo / tiny, "module.exports = 'candidate';\n")
    git(repo, "add", "-A")
    git(repo, "add", "-f", tiny)
    git(repo, "commit", "-q", "-m", "the candidate's own tiny")
    checkout = tmp_path / "verification"
    candidate = checkout_of(repo, checkout)
    (row,) = run_wrapper(tmp_path, checkout, candidate, [derived("bare", "true")], handed(record))
    return row["dependency_handoff"]


@pytest.mark.parametrize("shape", sorted(COMMANDS_THROUGH_THE_COPY))
def test_a_command_resolved_back_through_the_copy_still_counts_its_lookup_roots(tmp_path, shape):
    """Review rounds 16 and 17: the candidate's links and the captured links are followed in turn."""
    from dependency_layout_support import pnpm_shim, write as write_file

    prepare, shim_target, relink, tiny, state = COMMANDS_THROUGH_THE_COPY[shape]
    repo = build_pnpm_no_root(tmp_path / "repo")
    prepare(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "core ships a command")
    write_file(repo / "packages/cli/node_modules/.bin/core-cli", pnpm_shim(shim_target), 0o755)
    record = captured(repo, tmp_path)
    if relink is not None:
        (repo / relink[0]).unlink()
        link(repo / relink[0], relink[1])

    handoff = _hand_over_with_a_candidate_tiny(tmp_path, repo, record, tiny)

    assert handoff["state"] == state, handoff


def _core_command(repo: Path, dist_link: str) -> None:
    from dependency_layout_support import pnpm_shim, write as write_file

    core = json.loads((repo / "packages/core/package.json").read_text())
    core["bin"] = {"core-cli": "dist/cli.js"}
    write_file(repo / "packages/core/package.json", json.dumps(core, indent=2) + "\n")
    link(repo / "packages/core/dist/cli.js", dist_link)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "core ships a command through links")
    write_file(repo / "packages/cli/node_modules/.bin/core-cli", pnpm_shim("../@demo/core/dist/cli.js"), 0o755)


def _link_chain(repo: Path, links: int) -> None:
    """dist/cli.js -> dist/l1 -> ... -> ../tools/cli.js: ``links`` tracked links in all."""
    from dependency_layout_support import write as write_file

    write_file(repo / "packages/core/tools/cli.js", "#!/usr/bin/env node\nrequire('tiny');\n", 0o755)
    for index in range(1, links):
        target = f"l{index + 1}" if index + 1 < links else "../tools/cli.js"
        link(repo / f"packages/core/dist/l{index}", target)
    _core_command(repo, "l1" if links > 1 else "../tools/cli.js")


@pytest.mark.parametrize("hops", [32, 33, 40])
def test_a_long_link_chain_to_a_command_still_counts_its_lookup_roots(tmp_path, hops):
    """Review round 17: the captured link and the tracked chain together, up to Linux's 40 links."""
    repo = build_pnpm_no_root(tmp_path / "repo")
    _link_chain(repo, hops - 1)
    record = capture_dependency_input(repo, tmp_path / "dependency-input", deadline=time.time() + 60)
    if record["status"] != "ready":
        pytest.skip(f"this system follows fewer than {hops} links in one path: {record.get('reason')}")

    handoff = _hand_over_with_a_candidate_tiny(tmp_path, repo, record, "packages/core/tools/node_modules/tiny.js")

    assert handoff["state"] == "candidate_resolution_root", handoff


def test_a_command_path_node_reads_otherwise_than_the_system_is_not_handed_over(tmp_path):
    """Review round 17: Node folds `current/..` in a link target before resolving `current`; the system does not."""
    from dependency_layout_support import write as write_file

    repo = build_pnpm_no_root(tmp_path / "repo")
    for path in ("tools/cli.js", "other/cli.js"):
        write_file(repo / "packages/core" / path, "#!/usr/bin/env node\nrequire('tiny');\n", 0o755)
    write_file(repo / "packages/core/other/v1/README", "tracked, so the directory is in the checkout too\n")
    link(repo / "packages/core/tools/current", "../other/v1")
    _core_command(repo, "../../cli/node_modules/@demo/core/tools/current/../cli.js")
    record = captured(repo, tmp_path)

    handoff = _hand_over_with_a_candidate_tiny(tmp_path, repo, record, "packages/core/tools/node_modules/tiny.js")

    assert (handoff["status"], handoff["state"]) == ("skipped", "candidate_resolution_root"), handoff


def _command_manifest(root: Path) -> dict:
    """The manifest entries ``command_resolution_roots`` reads: the copy's workspace link and one shim."""
    (root / "packages/cli").mkdir(parents=True, exist_ok=True)
    return {
        "schema": check_prerequisites._DEPENDENCY_MANIFEST_SCHEMA,
        "roots": ["packages/cli/node_modules"],
        "entries": [
            {"path": "packages/cli/node_modules", "kind": "dir"},
            {"path": "packages/cli/node_modules/@demo", "kind": "dir"},
            {"path": "packages/cli/node_modules/@demo/core", "kind": "link", "target": "../../../core"},
        ],
        "expected": [{
            "path": "packages/cli/node_modules/.bin/core-cli", "bin": "shim",
            "file": "packages/cli/node_modules/@demo/core/dist/cli.js", "package": "packages/cli/node_modules/@demo/core",
        }],
    }


@pytest.mark.parametrize("hops", [33, 40, 41])
def test_command_lookup_roots_follow_every_link_a_path_may_take_and_no_more(tmp_path, hops):
    """Up to 40 links in one path (Linux's bound) are followed; past it nothing is decided: ``None``."""
    from dependency_layout_support import write as write_file

    root = tmp_path / "checkout"
    write_file(root / "packages/core/tools/cli.js", "require('tiny');\n")
    links = hops - 1
    for index in range(1, links):
        link(root / f"packages/core/dist/l{index}", f"l{index + 1}" if index + 1 < links else "../tools/cli.js")
    link(root / "packages/core/dist/cli.js", "l1")

    found = check_prerequisites.command_resolution_roots(str(root), _command_manifest(root))

    if hops <= 40:
        assert found == {"packages/core/tools/node_modules"}, found
    else:
        assert found is None


def test_command_lookup_roots_are_undecided_where_node_and_the_system_part(tmp_path):
    from dependency_layout_support import write as write_file

    root = tmp_path / "checkout"
    for path in ("tools/cli.js", "other/cli.js"):
        write_file(root / "packages/core" / path, "require('tiny');\n")
    (root / "packages/core/other/v1").mkdir(parents=True)
    link(root / "packages/core/tools/current", "../other/v1")
    link(root / "packages/core/dist/cli.js", "../../cli/node_modules/@demo/core/tools/current/../cli.js")

    assert check_prerequisites.command_resolution_roots(str(root), _command_manifest(root)) is None
