# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The ``--pact`` / ``--pact-rlar`` flags and their pre-parser branches."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.pact import cli
from jiuwenswarm.pact.rlar import LEGACY_REVIEWER_MODE, RLAR_UPSTREAM_MODE

REPO_ROOT = Path(__file__).resolve().parents[2]


# -------------------------------------------------------------- flag handling

def test_exact_token_match_keeps_the_two_flags_apart():
    assert cli.selected_flags(["--pact", "do it"]) == ["--pact"]
    assert cli.selected_flags(["--pact-rlar", "do it"]) == ["--pact-rlar"]
    # A longer flag must not be read as the shorter one, nor a prefix as a flag.
    assert cli.selected_flags(["--pactfoo"]) == []
    assert cli.selected_flags(["--pact=x"]) == []


def test_flag_is_removed_and_the_rest_is_passed_through():
    flag, remaining = cli.split_pact_flag(["--task", "t.md", "--pact", "--cwd", "/r"])
    assert flag == "--pact" and remaining == ["--task", "t.md", "--cwd", "/r"]


def test_the_two_flags_are_mutually_exclusive():
    with pytest.raises(cli.UsageError, match="mutually exclusive"):
        cli.split_pact_flag(["--pact", "--pact-rlar"])


def test_neither_flag_combines_with_the_long_horizon_flag():
    for flag in ("--pact", "--pact-rlar"):
        with pytest.raises(cli.UsageError, match="cannot be combined with --lh"):
            cli.split_pact_flag([flag, "--lh"])


def test_each_flag_selects_its_reviewer_mode():
    assert cli.reviewer_mode_for("--pact") == LEGACY_REVIEWER_MODE
    assert cli.reviewer_mode_for("--pact-rlar") == RLAR_UPSTREAM_MODE


# ------------------------------------------------------------------ rejection

def _args(**overrides):
    parser = cli.build_parser("jiuwenswarm --pact")
    argv = overrides.pop("argv", [])
    return parser.parse_args(argv)


def test_missing_task_is_rejected_with_usage(tmp_path):
    args = _args(argv=["--cwd", str(tmp_path)])
    with pytest.raises(cli.UsageError, match="usage:"):
        cli.resolve(args, "--pact")


def test_a_non_repository_is_rejected(tmp_path):
    args = _args(argv=["do it", "--cwd", str(tmp_path)])
    with pytest.raises(cli.UsageError, match="not a Git repository root"):
        cli.resolve(args, "--pact")


def test_an_output_directory_inside_the_repository_is_rejected(tmp_path):
    workspace = tmp_path / "repo"
    (workspace / ".git").mkdir(parents=True)
    args = _args(argv=["do it", "--cwd", str(workspace), "--output", str(workspace / "runs")])
    with pytest.raises(cli.UsageError, match="must be outside the repository"):
        cli.resolve(args, "--pact")


def test_resolved_configuration_defaults_to_official_deepseek(tmp_path):
    workspace = tmp_path / "repo"
    (workspace / ".git").mkdir(parents=True)
    task = tmp_path / "task.md"
    task.write_text("Implement the thing.\n")
    args = _args(argv=["--task", str(task), "--cwd", str(workspace),
                       "--output", str(tmp_path / "out")])
    text, resolved_workspace, run_dir, config = cli.resolve(args, "--pact-rlar")
    assert text == "Implement the thing.\n"
    assert resolved_workspace == workspace.resolve() and run_dir == (tmp_path / "out").resolve()
    assert config.reviewer_mode == RLAR_UPSTREAM_MODE
    assert config.profile.api_base == "https://api.deepseek.com"
    assert config.profile.model_name == "deepseek-flash"
    assert config.require_inspection_evidence is False


def test_an_empty_task_file_is_rejected(tmp_path):
    workspace = tmp_path / "repo"
    (workspace / ".git").mkdir(parents=True)
    task = tmp_path / "task.md"
    task.write_text("   \n")
    args = _args(argv=["--task", str(task), "--cwd", str(workspace)])
    with pytest.raises(cli.UsageError, match="task text is empty"):
        cli.resolve(args, "--pact")


# ------------------------------------------------- the Process CLI entry point

def _run_entry(module: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c",
         f"import sys; sys.argv = ['prog', *{list(args)!r}];"
         f" import {module} as m; m.main()"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=180,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1"})


@pytest.mark.parametrize("module", [
    "jiuwenswarm.channels.process_cli.main",
    "jiuwenswarm.channels.cli.main",
])
def test_both_entry_points_route_the_flag_before_their_own_parser(module):
    """A PACT flag must be consumed without the normal CLI parser running."""
    done = _run_entry(module, "--pact", "--pact-rlar")
    assert done.returncode == 2
    assert "mutually exclusive" in done.stderr


@pytest.mark.parametrize("module", [
    "jiuwenswarm.channels.process_cli.main",
    "jiuwenswarm.channels.cli.main",
])
def test_both_entry_points_reject_the_long_horizon_combination(module):
    done = _run_entry(module, "--pact", "--lh")
    assert done.returncode == 2
    assert "cannot be combined with --lh" in done.stderr
