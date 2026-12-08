# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The child must start inside the repository under test.

A PACT child runs with its working directory set to the candidate repository.
``python -m`` puts that directory first on ``sys.path``, so a repository holding
a top-level module named like one the runtime imports shadows it and the child
dies during startup, before any model call: the worker makes no edits and the
run delivers an empty candidate. The platform's own invocation uses the console
script and never sees this, which makes the failure look PACT-specific.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.pact.child import PROCESS_CLI_SCRIPT, process_cli_command

# Imported by the runtime after startup, so a repository copy wins the lookup.
SHADOWED = "logging"


@pytest.fixture
def shadowing_repo(tmp_path):
    """A repository that shadows a module the runtime imports."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / f"{SHADOWED}.py").write_text("raise SystemExit('the repository was imported')\n")
    return repo


def test_the_installed_console_script_is_preferred():
    command = process_cli_command()
    assert command == [str(Path(sys.executable).with_name(PROCESS_CLI_SCRIPT))]
    assert "-m" not in command


def test_the_fallback_refuses_to_prepend_the_working_directory(monkeypatch, tmp_path):
    # An interpreter with no console script beside it: the module form is used,
    # and -P is what keeps the candidate repository off sys.path.
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    command = process_cli_command()
    assert command[1:3] == ["-P", "-m"]
    assert command[-1] == "jiuwenswarm.channels.process_cli.main"


def test_the_chosen_command_starts_inside_a_shadowing_repository(shadowing_repo):
    """The real check: the command PACT uses must survive that repository."""
    done = subprocess.run([*process_cli_command(), "--help"], cwd=shadowing_repo,
                          capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0, done.stderr[-1500:]
    assert "the repository was imported" not in done.stderr


def test_the_plain_module_form_is_what_would_have_failed(shadowing_repo):
    """Documents the defect, so a revert to the plain form fails here."""
    done = subprocess.run(
        [sys.executable, "-m", "jiuwenswarm.channels.process_cli.main", "--help"],
        cwd=shadowing_repo, capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode != 0
    # The repository's own module ran, which is exactly the defect.
    assert "the repository was imported" in done.stderr
