# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-executed public checks: local executor, leader shell and sandbox safety."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from jiuwenswarm.long_horizon.host.checks import CheckSpec, checks_digest, run_checks

pytestmark = pytest.mark.skipif(os.name == "nt", reason="checks run through bash")


@pytest.mark.asyncio
async def test_local_checks_bind_results_to_the_candidate(tmp_path):
    checks = [
        CheckSpec(name="ok", command="test -f marker.txt"),
        CheckSpec(name="bad", command="echo boom >&2; exit 3"),
        CheckSpec(name="off", command="exit 1", disposition="suspended"),
    ]
    (tmp_path / "marker.txt").write_text("x", encoding="utf-8")
    verification = await run_checks(checks, cwd=tmp_path, candidate="p1", candidate_tree="tree-1",
                                    deadline_unix=None)
    assert verification.status == "failed"
    assert [(row.name, row.status, row.exit_code) for row in verification.results] == [
        ("ok", "passed", 0), ("bad", "failed", 3)]
    assert "boom" in verification.results[1].stderr_tail
    assert verification.bound_to("tree-1", checks_digest(checks))
    assert not verification.bound_to("tree-2", checks_digest(checks))
    assert "bad: failed" in verification.summary()


@pytest.mark.asyncio
async def test_no_active_check_is_unavailable_and_timeouts_are_reported(tmp_path):
    from jiuwenswarm.long_horizon.host.checks import run_command

    empty = await run_checks([], cwd=tmp_path, candidate="p0", candidate_tree="t", deadline_unix=None)
    assert empty.status == "unavailable" and empty.results == []
    started = time.monotonic()
    exit_code, _out, _err, timed_out = await run_command("sleep 5", tmp_path, timeout=0.3)
    assert timed_out and exit_code is None and time.monotonic() - started < 4
    late = await run_checks([CheckSpec(name="late", command="true")], cwd=tmp_path, candidate="p0",
                            candidate_tree="t", deadline_unix=time.time() + 1)
    assert late.status == "timeout" and late.results[0].status == "skipped"


class _Shell:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    async def execute_cmd(self, command, *, cwd=None, timeout=None, environment=None, shell_type="auto"):
        self.calls.append((command, cwd, timeout, shell_type))
        if self.fail:
            raise RuntimeError("container gone")
        data = SimpleNamespace(exit_code=0, stdout="from leader", stderr="", timed_out=False)
        return SimpleNamespace(code=0, message="", data=data)


@pytest.mark.asyncio
async def test_leader_shell_runs_checks_with_explicit_cwd(tmp_path):
    shell = _Shell()
    leader = SimpleNamespace(sys_operation=SimpleNamespace(mode="local", shell=lambda: shell))
    verification = await run_checks([CheckSpec(name="c", command="pytest -q")], cwd=tmp_path, candidate="p1",
                                    candidate_tree="t", deadline_unix=None, leader=leader)
    assert verification.status == "passed"
    assert shell.calls[0][0] == "pytest -q" and shell.calls[0][1] == str(tmp_path)


@pytest.mark.asyncio
async def test_sandboxed_leader_failure_never_falls_back_to_the_host(tmp_path):
    shell = _Shell(fail=True)
    leader = SimpleNamespace(sys_operation=SimpleNamespace(mode="sandbox", shell=lambda: shell))
    verification = await run_checks([CheckSpec(name="c", command="touch host-marker")], cwd=tmp_path,
                                    candidate="p1", candidate_tree="t", deadline_unix=None, leader=leader)
    assert verification.status == "failed" and verification.results[0].status == "error"
    assert not (tmp_path / "host-marker").exists()
    failing_local = SimpleNamespace(sys_operation=SimpleNamespace(mode="local", shell=lambda: _Shell(fail=True)))
    unknown = await run_checks([CheckSpec(name="c", command="touch host-marker")], cwd=tmp_path,
                               candidate="p1", candidate_tree="t", deadline_unix=None, leader=failing_local)
    # A failed leader call has an unknown outcome and is never re-run locally.
    assert unknown.results[0].status == "error" and not (tmp_path / "host-marker").exists()
    shell_less = SimpleNamespace(sys_operation=SimpleNamespace(mode="local"))
    local = await run_checks([CheckSpec(name="c", command="touch host-marker")], cwd=tmp_path,
                             candidate="p1", candidate_tree="t", deadline_unix=None, leader=shell_less)
    assert local.status == "passed" and (tmp_path / "host-marker").exists()
