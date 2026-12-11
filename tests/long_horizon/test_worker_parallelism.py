"""Tools a writing Worker starts get bounded parallel pools.

A container limited by CPU quota still reports every host CPU; test runners
that size their pool from it can exhaust the container's memory.
"""

from __future__ import annotations

from jiuwenswarm.long_horizon import worker as worker_module


def test_unset_pool_variables_get_the_bounded_default(monkeypatch):
    monkeypatch.setattr(worker_module, "_cgroup_cpu_quota", lambda: None)
    env = worker_module._bounded_parallelism_environment({"PATH": "/bin"})
    assert env["PATH"] == "/bin"
    assert env[worker_module.WORKER_PARALLELISM_ENV_VAR] == "2"
    assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
    assert env["CARGO_BUILD_JOBS"] == "2"
    assert env["GOMAXPROCS"] == "2"
    assert env["MAKEFLAGS"] == "-j2"


def test_values_the_task_already_sets_are_kept(monkeypatch):
    monkeypatch.setattr(worker_module, "_cgroup_cpu_quota", lambda: None)
    env = worker_module._bounded_parallelism_environment({"MAKEFLAGS": "-j1", "GOMAXPROCS": "8"})
    assert env["MAKEFLAGS"] == "-j1"
    assert env["GOMAXPROCS"] == "8"


def test_an_explicit_override_wins_over_the_quota(monkeypatch):
    monkeypatch.setattr(worker_module, "_cgroup_cpu_quota", lambda: 16)
    env = worker_module._bounded_parallelism_environment({worker_module.WORKER_PARALLELISM_ENV_VAR: "3"})
    assert env["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "3"


def test_a_cpu_quota_is_honoured_but_capped(monkeypatch):
    monkeypatch.setattr(worker_module, "_cgroup_cpu_quota", lambda: 1)
    assert worker_module._worker_parallelism({}) == 1
    monkeypatch.setattr(worker_module, "_cgroup_cpu_quota", lambda: 32)
    assert worker_module._worker_parallelism({}) == 4


def test_cpu_quota_parsing(tmp_path, monkeypatch):
    real_path = worker_module.Path

    def fake(value: str):
        cpu_max = tmp_path / "cpu.max"
        cpu_max.write_text(value)

        def path(arg, *rest):
            if str(arg) == "/sys/fs/cgroup/cpu.max":
                return cpu_max
            return real_path(arg, *rest)

        monkeypatch.setattr(worker_module, "Path", path)

    fake("200000 100000\n")
    assert worker_module._cgroup_cpu_quota() == 2
    fake("max 100000\n")
    assert worker_module._cgroup_cpu_quota() is None
    fake("50000 100000\n")
    assert worker_module._cgroup_cpu_quota() == 1


def test_writing_roles_are_told_to_bound_test_runner_pools():
    guidance = worker_module._PROCESS_POOL_GUIDANCE
    assert "--maxWorkers=2" in guidance
    assert worker_module.WORKER_PARALLELISM_ENV_VAR in guidance
