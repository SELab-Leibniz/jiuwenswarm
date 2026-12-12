"""Route a hosted ``--lh`` run-JSON whose dependencies the suite cannot hand to its checks.

A suite run judges candidates with public checks executed in a fresh checkout
that receives the project's installed dependencies only through the hosted
dependency capture.  When the workspace installs Node dependencies in a layout
the decision table routes, those checks would have no test runner; the one
outer process entry then runs the document as an ordinary one-shot run in the
same JSONL stream, after an ``lh.routed`` event.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import time
from pathlib import Path

import pytest

from jiuwenswarm.channels.process_cli.protocol import OneShotRunResult, RunStatus
from jiuwenswarm.channels.process_cli.protocol.jsonl import decode_jsonl
from jiuwenswarm.lh import run_json as run_json_module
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


def run_document(tmp_path: Path, workspace: Path, *, timeout: int | None = 600, **extra) -> Path:
    document = tmp_path / "run.json"
    record = {
        "schema_version": "0.1", "type": "run", "input": "do the task",
        "mode": "agent.code.normal", "max_turns": 500,
        "workspace": {"cwd": str(workspace), "project_dir": str(workspace), "trusted_dirs": [str(workspace)]},
        **extra,
    }
    if timeout is not None:
        record["timeout_seconds"] = timeout
    document.write_text(json.dumps(record))
    return document


def support(tmp_path: Path) -> list[str]:
    """Worker and configuration the LH option contract needs, without installing anything."""
    worker = tmp_path / "jiuwenswarm-process"
    worker.write_text("#!/bin/sh\n")
    config = tmp_path / "config.yaml"
    config.write_text("{}\n")
    return ["--worker-bin", str(worker), "--config-template", str(config), "--output", str(tmp_path / "lh-out")]


HOSTED = ["--host-timeout-seconds", "3600"]


def test_the_router_routes_a_hosted_suite_with_an_unsupported_layout(tmp_path):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    decision = run_json_module.preflight_decision(str(run_document(tmp_path, repo)), [*support(tmp_path), *HOSTED])
    assert (decision.status, decision.reason_code, decision.routes) == (
        "unsupported_layout", "npm_untracked_lock", True,
    )


def test_an_unhosted_document_with_only_a_json_timeout_is_not_routed(tmp_path):
    """Intended change: routing needs a real host ceiling, so the capture it predicts would run."""
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    decision = run_json_module.preflight_decision(str(run_document(tmp_path, repo)), support(tmp_path))
    assert (decision.status, decision.reason_code, decision.routes) == ("not_applicable", "not_hosted", False)


@pytest.mark.parametrize(
    ("argv", "reason_code"),
    [
        (["--no-dependency-materialization"], "materialization_disabled"),
        (["--workflow", "benchmark"], "not_suite"),
        (["--control-profile", "bounded", "--verify", "true"], "bounded_profile"),
        (["--work-id", "w", "--expected-revision", "1"], "explicit_work_id"),
        (["--verify", "true"], "explicit_verify"),
        (["--verify", " "], "explicit_verify"),
    ],
)
def test_the_router_keeps_lh_when_routing_would_lose_what_the_request_asked_for(tmp_path, argv, reason_code):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    decision = run_json_module.preflight_decision(
        str(run_document(tmp_path, repo)), [*support(tmp_path), *HOSTED, *argv]
    )
    assert (decision.status, decision.reason_code, decision.routes) == ("not_applicable", reason_code, False)


@pytest.mark.parametrize(
    "argv",
    [
        ["--max-turns", "0"],
        ["--transport-recovery-attempts", "11"],
        ["--snapshot-max-total-bytes", "0"],
        ["--window-seconds", "0"],
        ["--max-role-calls", "0"],
        ["--review-interval", "0"],
        ["--finish-reserve-seconds", "7200"],
        ["--control-profile", "bounded"],
        ["--memgraph-command", "true"],
    ],
)
def test_options_the_controller_rejects_are_never_routed(tmp_path, argv):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    decision = run_json_module.preflight_decision(
        str(run_document(tmp_path, repo)), [*support(tmp_path), *HOSTED, *argv]
    )
    assert not decision.routes
    # bounded without --verify is not_applicable before its contract is checked.
    assert decision.status in {"invalid_arguments", "not_applicable"}
    if argv[0] != "--control-profile":
        assert (decision.status, decision.reason_code) == ("invalid_arguments", "argument_validation")


def test_the_router_keeps_lh_for_stdin_unreadable_documents_and_the_switch(tmp_path, monkeypatch):
    assert run_json_module.preflight_decision("-", []) == LayoutDecision("not_applicable", "stdin")
    missing = run_json_module.preflight_decision(str(tmp_path / "missing.json"), [])
    assert (missing.status, missing.routes) == ("inspection_failed", False)
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    monkeypatch.setenv(run_json_module.ROUTING_SWITCH_ENV, "off")
    switched = run_json_module.preflight_decision(str(run_document(tmp_path, repo)), [*support(tmp_path), *HOSTED])
    assert switched == LayoutDecision("not_applicable", "routing_disabled")


# -- the one outer entry: one request, one stream, one budget --------------------------


class Stream(io.StringIO):
    def __init__(self, broken: bool = False) -> None:
        super().__init__()
        self.broken = broken
        self.attempts = 0

    def write(self, text: str) -> int:
        self.attempts += 1
        if self.broken:
            raise BrokenPipeError("closed by the reader")
        return super().write(text)


def run_entry(monkeypatch, source: Path, argv: list[str], *, stream: Stream | None = None, entry: float | None = None):
    from jiuwenswarm.channels.process_cli import machine_entry

    stream = stream or Stream()
    monkeypatch.setattr(machine_entry, "protocol_stdout", lambda: contextlib.nullcontext(stream))
    code = run_json_module.execute_lh_run_json(str(source), argv, entry=entry)
    return code, stream


def records(stream: Stream) -> list[dict]:
    # The whole stream is one valid one-shot document: one request, contiguous
    # sequence, consistent session, exactly one terminal result.
    decode_jsonl(stream.getvalue())
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def ordinary(monkeypatch, seen: dict):
    from jiuwenswarm.channels.process_cli import machine_entry

    async def run(run_input, writer, **bounds):
        seen.update(bounds, request_id=writer.request_id, input=run_input.input)
        writer.session_id = "ordinary-session"
        return OneShotRunResult(
            sequence=writer.sequence, request_id=writer.request_id, session_id=writer.session_id,
            status=RunStatus.COMPLETED, exit_code=0, output="done",
        )

    monkeypatch.setattr(machine_entry, "execute_run_input", run)


def no_controller(monkeypatch, started: list) -> None:
    from jiuwenswarm.lh import cli

    async def controller(options):
        started.append(options)
        from jiuwenswarm.lh.controller import BenchmarkOutcome

        return BenchmarkOutcome(None, False, "budget_exhausted", "work")

    monkeypatch.setattr(cli, "run_controller", controller)


ROUTED_FIELDS = {"event_type", "decision", "stage", "status", "reason_code", "layout", "roots_count", "controller_rev"}


def test_a_routed_request_is_one_stream_with_the_inputs_request_id(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    source = run_document(tmp_path, repo, request_id="req-doc")
    seen: dict = {}
    started: list = []
    ordinary(monkeypatch, seen)
    no_controller(monkeypatch, started)

    code, stream = run_entry(monkeypatch, source, [*support(tmp_path), *HOSTED])

    found = records(stream)
    assert code == 0 and started == []
    assert [record["type"] for record in found] == ["event", "result"]
    routed = found[0]
    assert (routed["event_type"], routed["sequence"], routed["request_id"]) == ("lh.routed", 0, "req-doc")
    assert set(routed["payload"]) == ROUTED_FIELDS
    assert {key: routed["payload"][key] for key in ("decision", "stage", "status", "reason_code", "layout")} == {
        "decision": "ordinary", "stage": "preflight", "status": "unsupported_layout",
        "reason_code": "npm_untracked_lock", "layout": "npm-untracked-lock",
    }
    assert routed["payload"]["roots_count"] == 1
    assert found[-1]["request_id"] == "req-doc" and found[-1]["session_id"] == "ordinary-session"
    assert seen["request_id"] == "req-doc" and seen["input"] == "do the task"


def test_the_routed_run_keeps_the_model_deadline_inside_the_host_ceiling(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    source = run_document(tmp_path, repo, timeout=None)
    seen: dict = {}
    ordinary(monkeypatch, seen)
    entry = time.time()

    run_entry(
        monkeypatch, source,
        [*support(tmp_path), "--budget-seconds", "5000", "--budget-started-at-unix", str(entry - 900),
         "--host-timeout-seconds", "10000"],
        entry=entry,
    )

    # The caller's 900 seconds count: the model deadline is entry + 4100, not hard - 35 = entry + 9965.
    assert seen["deadline_unix"] == pytest.approx(entry + 4100)
    assert seen["cleanup_deadline_unix"] == pytest.approx(entry + 10000)


def test_a_routed_run_never_ends_after_the_hard_deadline_less_its_cleanup(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    source = run_document(tmp_path, repo, timeout=None)
    seen: dict = {}
    ordinary(monkeypatch, seen)
    entry = time.time()

    run_entry(monkeypatch, source, [*support(tmp_path), "--host-timeout-seconds", "1000"], entry=entry)

    assert seen["deadline_unix"] == pytest.approx(entry + 1000 - run_json_module.ORDINARY_CLEANUP_RESERVE_SECONDS)


@pytest.mark.parametrize("hosted", [True, False], ids=["hosted-empty", "unhosted"])
def test_an_lh_run_reports_its_dependency_capture(tmp_path, monkeypatch, hosted):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo / "main.py", "print(1)\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.email=a@b.invalid", "-c", "user.name=a", "commit", "-qm", "b")
    started: list = []
    no_controller(monkeypatch, started)

    code, stream = run_entry(
        monkeypatch, run_document(tmp_path, repo), [*support(tmp_path), *(HOSTED if hosted else [])]
    )

    found = records(stream)
    assert len(started) == 1 and code == 1
    finished = next(record["payload"] for record in found if record.get("event_type") == "lh.finished")
    expected = {
        "preflight_status": "not_applicable",
        "preflight_reason_code": "no_node_modules" if hosted else "not_hosted",
        "capture_status": "empty" if hosted else "not_applicable",
        "basis": None,
        "layout": None,
        "roots_count": 0,
        "reason_code": None,
    }
    assert finished["dependency_capture"] == expected


def test_a_supported_layout_runs_lh_and_reports_a_ready_capture(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=True, roots=("node_modules",))
    started: list = []
    no_controller(monkeypatch, started)

    _code, stream = run_entry(monkeypatch, run_document(tmp_path, repo), [*support(tmp_path), *HOSTED])

    found = records(stream)
    assert not [record for record in found if record.get("event_type") == "lh.routed"]
    assert started and isinstance(started[0].dependency_capture, dict)
    finished = next(record["payload"] for record in found if record.get("event_type") == "lh.finished")
    assert finished["dependency_capture"] == {
        "preflight_status": "supported", "preflight_reason_code": "supported", "capture_status": "ready",
        "basis": "tracked-lock", "layout": "npm-root", "roots_count": 1, "reason_code": None,
    }
    assert started[0].dependency_capture["preflight_status"] == "supported"


def test_an_lh_startup_failure_carries_the_preflight_in_its_details(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    started: list = []
    no_controller(monkeypatch, started)

    code, stream = run_entry(
        monkeypatch, run_document(tmp_path, repo), [*support(tmp_path), *HOSTED, "--max-turns", "0"]
    )

    found = records(stream)
    assert code != 0 and started == []
    assert not [record for record in found if record.get("event_type") in ("lh.enabled", "lh.routed")]
    details = found[-1]["error"]["details"]
    assert details == {"preflight_status": "invalid_arguments", "startup_failed": True}
    # The closed details survive the protocol's own encode/decode.
    result = decode_jsonl(stream.getvalue())[-1]
    assert dict(result.error.details) == details


def test_an_invalid_document_keeps_its_own_details_beside_the_startup_fields(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    source = run_document(tmp_path, repo, request_id="req-bad", unknown_field=1)

    code, stream = run_entry(monkeypatch, source, [*support(tmp_path), *HOSTED])

    found = records(stream)
    assert code == 2 and found[-1]["request_id"] == "req-bad"
    details = found[-1]["error"]["details"]
    assert details["preflight_status"] == "not_run" and details["startup_failed"] is True
    assert set(details) > {"preflight_status", "startup_failed"}


def test_an_expired_budget_is_an_argument_error_before_anything_runs(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    monkeypatch.setenv(run_json_module.HOST_DEADLINE_ENV, str(time.time() - 1))

    code, stream = run_entry(monkeypatch, run_document(tmp_path, repo), support(tmp_path))

    found = records(stream)
    assert code == 2 and found[-1]["error"]["code"] == "INVALID_ARGUMENTS"


def test_a_preflight_that_uses_up_the_budget_ends_in_a_timeout_without_a_model(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    started: list = []
    seen: dict = {}
    no_controller(monkeypatch, started)
    ordinary(monkeypatch, seen)
    real_time = time.time
    offset = [0.0]
    monkeypatch.setattr(run_json_module.time, "time", lambda: real_time() + offset[0])

    def slow_preflight(*args, **kwargs):
        offset[0] = 4000.0
        return LayoutDecision("supported", "supported", "npm-root", 1)

    monkeypatch.setattr(run_json_module, "unsupported_dependency_layout", slow_preflight)

    code, stream = run_entry(monkeypatch, run_document(tmp_path, repo), [*support(tmp_path), *HOSTED])

    found = records(stream)
    assert (code, found[-1]["status"], found[-1]["error"]["code"]) == (124, "timed_out", "TIMEOUT")
    assert started == [] and seen == {}
    assert found[-1]["error"]["details"]["startup_failed"] is True


def test_a_broken_output_is_not_retried_and_exits_nonzero(tmp_path, monkeypatch):
    repo = npm_repo(tmp_path, track_lock=False, roots=("node_modules",))
    seen: dict = {}
    ordinary(monkeypatch, seen)
    stream = Stream(broken=True)

    code, _stream = run_entry(monkeypatch, run_document(tmp_path, repo), [*support(tmp_path), *HOSTED], stream=stream)

    # The lh.routed line was the one attempt: no retry, no terminal result, no ordinary run.
    assert code != 0
    assert stream.attempts == 1
    assert seen == {}


def test_the_process_entry_hands_the_document_to_the_one_outer_entry(tmp_path, monkeypatch):
    from jiuwenswarm.channels.process_cli import main as main_module
    from jiuwenswarm.channels.process_cli import machine_entry

    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(
        run_json_module, "execute_lh_run_json",
        lambda source, argv, **kw: calls.append(("lh", source, type(kw.get("entry")))) or 0,
    )
    monkeypatch.setattr(machine_entry, "execute_source", lambda source, **kw: calls.append(("normal", source)) or 0)
    monkeypatch.setattr(main_module.sys, "argv", ["jiuwenswarm-process", "--run-json", "doc.json", "--lh"])
    with pytest.raises(SystemExit) as exited:
        main_module.main()
    assert exited.value.code == 0
    # One entry, entered with the process start time; it decides between LH and ordinary itself.
    assert calls == [("lh", "doc.json", float)]
