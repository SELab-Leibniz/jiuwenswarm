# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The evaluation platform's entry: ``--run-json DOC --pact``.

The platform appends ``JIUWENSWARM_EXTRA_ARGS`` to its own
``jiuwenswarm-run --run-json FILE`` line, so these tests drive the exact shape a
trial produces and read the answer back with a copy of the platform's own
result reader. No model is contacted: the children are the fake child.
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.pact import run_json
from jiuwenswarm.pact.cli import dispatch
from jiuwenswarm.pact.config import ambient_profile, child_environment, resolve_api_key

FAKE = Path(__file__).resolve().parent / "fake_child.py"

# Verbatim from the platform: pipeline/lib/jiuwenswarm_trial.py::rundoc, which
# builds the document every DeepSWE trial runs.
PLATFORM_MODE = "agent.code.normal"
PLATFORM_MAX_TURNS = 500


def platform_document(repo: Path, task: str = "Implement the thing.",
                      timeout: int | None = 600) -> dict:
    """The run document ``jiuwenswarm_trial.py rundoc`` writes."""
    doc = {
        "schema_version": "0.1",
        "type": "run",
        "input": task,
        "mode": PLATFORM_MODE,
        "workspace": {"cwd": str(repo), "project_dir": str(repo), "trusted_dirs": [str(repo)]},
        "max_turns": PLATFORM_MAX_TURNS,
    }
    if timeout is not None:
        doc["timeout_seconds"] = timeout
    return doc


def read_result(text: str) -> dict | None:
    """A copy of the platform's reader: pipeline/lib/jiuwenswarm_usage.py::read_result.

    Kept faithful on purpose. If this stops finding PACT's terminal line, the
    platform's report, score and exit-code handling stop working too.
    """
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{") or '"result"' not in line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "result":
            return obj
    return None


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def isolated_git(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        "[user]\n\tname = T\n\temail = t@e\n[init]\n\tdefaultBranch = main\n"
        "[commit]\n\tgpgsign = false\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_GLOBAL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def repo(tmp_path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    git(workspace, "init", "-q")
    (workspace / "main.py").write_text("value = 0\n")
    git(workspace, "add", "-A")
    git(workspace, "commit", "-qm", "base")
    return workspace


@pytest.fixture
def trial(tmp_path, repo, monkeypatch):
    """One trial, run the way the platform runs it."""
    record = tmp_path / "invocations.json"
    script = tmp_path / "script.json"
    monkeypatch.setenv("PACT_FAKE_RECORD", str(record))
    monkeypatch.setenv("PACT_FAKE_SCRIPT", str(script))
    monkeypatch.setenv("PACT_FAKE_WORKSPACE", str(repo))
    # A trial's connection: exported by the run shell, with no key file anywhere.
    monkeypatch.setenv("API_KEY", "sk-trial-environment-key")
    monkeypatch.setenv("API_BASE", "https://api.deepseek.com")
    monkeypatch.setenv("MODEL_NAME", "deepseek-v9-trial")
    monkeypatch.setenv("MODEL_PROVIDER", "OpenAI")
    monkeypatch.setenv("ENDPOINT_PROFILE", "deepseek")
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "seeded-data-dir"))

    def run(steps, *, extra_args=("--pact",), document=None, document_text=None,
            path=None, out=None):
        script.write_text(json.dumps(steps))
        source = path or (tmp_path / "jiuwenswarm_run.json")
        if document_text is not None:
            Path(source).write_text(document_text, encoding="utf-8")
        elif path is None or document is not None:
            Path(source).write_text(json.dumps(document if document is not None
                                               else platform_document(repo)) + "\n")
        argv = ["--run-json", str(source), *extra_args,
                "--output", str(out or tmp_path / "pact-run")]
        stream = io.StringIO()
        flag = "--pact-rlar" if "--pact-rlar" in extra_args else "--pact"
        rest = [item for item in argv if item not in ("--pact", "--pact-rlar")]
        source_path, options = run_json.find_run_json(rest)
        code = run_json.execute(source_path, options, flag=flag, stream=stream,
                                command=[sys.executable, str(FAKE)])
        calls = json.loads(record.read_text()) if record.exists() else []
        return code, stream.getvalue(), calls

    return run


def legacy_finish(reason="Verified by reading main.py and running the checks."):
    return json.dumps({"scope": "overall", "scopeAssessment": "sufficient",
                       "recommendation": "finish", "reason": reason,
                       "evidenceRefs": ["main.py"], "nextAction": "",
                       "remainingUncertainty": [], "stateProposals": []})


def legacy_needs_work(reason="main.py still returns a constant."):
    return json.dumps({"scope": "overall", "scopeAssessment": "needs_work",
                       "recommendation": "continue", "reason": reason,
                       "evidenceRefs": ["main.py:1"], "nextAction": "Implement it.",
                       "remainingUncertainty": [], "stateProposals": []})


WORKER_DONE = {"role": "worker", "output": "Implemented and tested.",
               "edit_source": {"main.py": "def value():\n    return 1\n"},
               "usage": {"total_tokens": 100, "model_calls": 2}}
REVIEWER_FINISH = {"role": "reviewer", "output": legacy_finish(),
                   "usage": {"total_tokens": 40, "model_calls": 1}}


# ------------------------------------------------------- argument splitting

def test_find_run_json_accepts_both_spellings():
    assert run_json.find_run_json(["--run-json", "/tmp/d.json"]) == ("/tmp/d.json", [])
    assert run_json.find_run_json(["--run-json=/tmp/d.json"]) == ("/tmp/d.json", [])


def test_find_run_json_keeps_the_other_arguments_in_order():
    source, rest = run_json.find_run_json(["--max-rounds", "3", "--run-json", "/d.json", "-q"])
    assert source == "/d.json"
    assert rest == ["--max-rounds", "3", "-q"]


def test_find_run_json_without_the_flag_reports_no_document():
    assert run_json.find_run_json(["--max-rounds", "2"]) == (None, ["--max-rounds", "2"])


def test_find_run_json_rejects_a_flag_with_no_path():
    with pytest.raises(run_json.RunDocumentError):
        run_json.find_run_json(["--run-json"])


# ------------------------------------------------------- document validation

def test_read_document_accepts_the_platform_document(tmp_path, repo):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(platform_document(repo)))
    assert run_json.read_document(str(source))["mode"] == PLATFORM_MODE


@pytest.mark.parametrize("document, fragment", [
    ({"schema_version": "9.9", "type": "run", "input": "x"}, "schema_version"),
    ({"type": "event", "input": "x"}, "document type"),
    ({"type": "run", "input": "   "}, "nonempty input"),
    ({"type": "run"}, "nonempty input"),
    ([], "JSON object"),
])
def test_read_document_rejects_what_it_cannot_run(tmp_path, document, fragment):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(document))
    with pytest.raises(run_json.RunDocumentError, match=fragment):
        run_json.read_document(str(source))


def test_read_document_reports_a_missing_file_without_a_traceback(tmp_path):
    with pytest.raises(run_json.RunDocumentError, match="cannot read"):
        run_json.read_document(str(tmp_path / "absent.json"))


def test_document_turns_enforces_jiuwenswarms_ceiling():
    assert run_json.document_turns({"max_turns": 500}) == 500
    assert run_json.document_turns({}) is None
    with pytest.raises(run_json.RunDocumentError, match="1000"):
        run_json.document_turns({"max_turns": 1001})
    with pytest.raises(run_json.RunDocumentError, match="positive integer"):
        run_json.document_turns({"max_turns": True})


def test_document_timeout_accepts_the_optional_field():
    assert run_json.document_timeout({"timeout_seconds": 900}) == 900.0
    assert run_json.document_timeout({}) is None
    with pytest.raises(run_json.RunDocumentError, match="positive number"):
        run_json.document_timeout({"timeout_seconds": 0})


def test_workspace_keys_are_reported_for_rebinding(repo):
    workspace, template = run_json.document_workspace(platform_document(repo))
    assert workspace == repo.resolve()
    assert set(template) == {"cwd", "project_dir", "trusted_dirs"}


# ------------------------------------------------- options beside a document

def test_options_reject_what_the_document_already_owns():
    for argument in ("--task", "--cwd", "--workdir"):
        with pytest.raises(run_json.RunDocumentError, match="already carries"):
            run_json.parse_options([argument, "/x"], prog="t")


def test_options_default_the_model_to_the_trials_environment(monkeypatch):
    monkeypatch.setenv("MODEL_NAME", "deepseek-v9-trial")
    monkeypatch.setenv("API_BASE", "https://api.example.invalid")
    options = run_json.parse_options([], prog="t")
    assert options.model is None
    profile = ambient_profile(model_name=options.model, api_base=options.api_base)
    assert profile.model_name == "deepseek-v9-trial"
    assert profile.api_base == "https://api.example.invalid"


def test_an_explicit_model_still_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("MODEL_NAME", "deepseek-v9-trial")
    options = run_json.parse_options(["--model", "deepseek-flash"], prog="t")
    assert ambient_profile(model_name=options.model).model_name == "deepseek-flash"


# --------------------------------------------------- the trial's connection

def test_the_trials_exported_key_is_used_when_no_key_file_exists(monkeypatch, tmp_path):
    monkeypatch.setenv("API_KEY", "sk-from-the-run-shell")
    from dataclasses import replace

    profile = replace(ambient_profile(), key_file=tmp_path / "absent")
    assert resolve_api_key(profile, allow_environment=True) == "sk-from-the-run-shell"
    # Outside a trial the key file is still the only source.
    with pytest.raises(Exception):
        resolve_api_key(profile, allow_environment=False)


def test_a_trial_keeps_its_seeded_data_dir(monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", "/tmp/jiuwenswarm")
    kept = child_environment(ambient_profile(), "k", role="worker", preserve_instance=True)
    dropped = child_environment(ambient_profile(), "k", role="worker")
    assert kept["JIUWENSWARM_DATA_DIR"] == "/tmp/jiuwenswarm"
    assert "JIUWENSWARM_DATA_DIR" not in dropped


# ------------------------------------------------------------- the whole run

def test_a_finished_trial_reports_completed_on_the_protocol(trial):
    code, out, calls = trial([WORKER_DONE, REVIEWER_FINISH])
    result = read_result(out)
    assert code == 0
    assert result is not None, out
    assert result["status"] == "completed"
    assert result["exit_code"] == 0
    assert result["error"] is None
    assert result["pact"]["receipt_valid"] is True
    assert result["pact"]["reviews"] == 1
    assert [call["role"] for call in calls] == ["worker", "reviewer"]


def test_the_result_is_the_last_line_and_the_only_one(trial):
    _code, out, _calls = trial([
        {**WORKER_DONE, "events": [{"event_type": "chat.tool_call",
                                    "payload": {"tool": {"call_id": "c1", "name": "write_file",
                                                         "arguments": {"path": "main.py"},
                                                         "status": "completed", "result": "ok"}}}]},
        REVIEWER_FINISH])
    lines = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert [line["type"] for line in lines].count("result") == 1
    assert lines[-1]["type"] == "result"
    assert [line["sequence"] for line in lines] == list(range(1, len(lines) + 1))


def test_child_events_reach_the_transcript_with_their_role(trial):
    _code, out, _calls = trial([
        {**WORKER_DONE, "events": [{"event_type": "chat.tool_call",
                                    "payload": {"tool": {"name": "write_file"}}}]},
        {**REVIEWER_FINISH, "events": [{"event_type": "chat.tool_call",
                                        "payload": {"tool": {"name": "read_file"}}}]}])
    events = [json.loads(line) for line in out.splitlines()
              if json.loads(line)["type"] == "event"]
    assert [event["pact"]["role"] for event in events] == ["worker", "reviewer"]
    assert all(event["pact"]["round"] == 1 for event in events)


def test_both_children_are_counted_in_the_reported_usage(trial):
    _code, out, _calls = trial([WORKER_DONE, REVIEWER_FINISH])
    usage = read_result(out)["usage"]
    # 100 + 40 worker/reviewer tokens, 2 + 1 model calls: a review is not free.
    assert usage["total_tokens"] == 140
    assert usage["model_calls"] == 3


def test_the_documents_mode_turns_and_workspace_reach_the_worker(trial, repo):
    _code, _out, calls = trial([WORKER_DONE, REVIEWER_FINISH])
    worker = next(call["request"] for call in calls if call["role"] == "worker")
    assert worker["mode"] == PLATFORM_MODE
    assert worker["max_turns"] == PLATFORM_MAX_TURNS
    assert worker["workspace"] == {"cwd": str(repo), "project_dir": str(repo),
                                   "trusted_dirs": [str(repo)]}


def test_the_reviewer_is_bound_to_its_own_copy_not_the_repository(trial, repo):
    _code, _out, calls = trial([WORKER_DONE, REVIEWER_FINISH])
    reviewer = next(call["request"] for call in calls if call["role"] == "reviewer")
    binding = reviewer["workspace"]
    # The platform's three keys are kept, every one of them pointing elsewhere.
    assert set(binding) == {"cwd", "project_dir", "trusted_dirs"}
    assert binding["project_dir"] == binding["cwd"] != str(repo)
    assert binding["trusted_dirs"] == [binding["cwd"]]
    assert str(repo) not in json.dumps(binding)


def test_the_trials_model_is_used_rather_than_pacts_default(trial):
    _code, out, calls = trial([WORKER_DONE, REVIEWER_FINISH])
    assert read_result(out)["pact"]["model"] == "deepseek-v9-trial"
    assert {call["model_name"] for call in calls} == {"deepseek-v9-trial"}
    assert all(call["has_key"] for call in calls)


def test_pact_rlar_selects_the_upstream_reviewer(trial, tmp_path):
    code, out, _calls = trial(
        [WORKER_DONE, {"role": "reviewer", "output": "",
                       "output_json": {"done": True, "notes": "Mirrored git state checked."},
                       "usage": {"total_tokens": 20}}],
        extra_args=("--pact-rlar",))
    result = read_result(out)
    assert code == 0
    assert result["pact"]["reviewer_mode"] == "rlar-upstream-v2"
    assert result["output"] == "Mirrored git state checked."


def test_an_unfinished_run_reports_failed_with_a_reason(trial):
    code, out, _calls = trial([WORKER_DONE, {"role": "reviewer", "output": legacy_needs_work()}],
                              extra_args=("--pact", "--max-rounds", "1"))
    result = read_result(out)
    assert code == 3
    assert result["status"] == "failed"
    assert result["exit_code"] == 3
    assert result["error"]["code"].startswith("PACT_")
    assert result["pact"]["receipt_valid"] is False
    # The worker's edit stays in the repository for the platform to capture.
    assert result["pact"]["rounds"] == 1


def test_an_exhausted_budget_reports_a_timeout(trial, repo):
    code, out, _calls = trial([WORKER_DONE, REVIEWER_FINISH],
                              document=platform_document(repo, timeout=1))
    result = read_result(out)
    assert code == 124
    assert result["status"] == "timed_out"
    assert result["exit_code"] == 124


def test_a_broken_document_still_produces_one_result_line(trial, tmp_path):
    code, out, calls = trial([WORKER_DONE], document_text="{not json")
    result = read_result(out)
    assert code == 2
    assert result["status"] == "failed"
    assert result["error"]["code"] == "INVALID_INPUT"
    assert calls == []


def test_a_bad_extra_argument_is_reported_as_a_result_not_an_exit(trial):
    code, out, calls = trial([WORKER_DONE], extra_args=("--pact", "--nonsense"))
    result = read_result(out)
    assert code == 2
    assert result["status"] == "failed"
    assert "nonsense" in result["error"]["message"]
    assert calls == []


def test_a_workspace_that_is_not_a_repository_is_reported(trial, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    code, out, _calls = trial([WORKER_DONE], document={
        "schema_version": "0.1", "type": "run", "input": "x",
        "workspace": {"cwd": str(plain)}, "max_turns": 10})
    assert code == 2
    assert "not a Git repository" in read_result(out)["error"]["message"]


# ------------------------------------------------------------ the dispatcher

def test_dispatch_routes_a_document_to_the_platform_entry(monkeypatch, tmp_path, repo):
    source = tmp_path / "run.json"
    source.write_text(json.dumps(platform_document(repo)))
    seen = {}

    def fake_execute(path, options, *, flag, **kwargs):
        seen.update(path=path, options=options, flag=flag)
        return 0

    monkeypatch.setattr(run_json, "execute", fake_execute)
    # Exactly the platform's line: the runner's own argument, then EXTRA_ARGS.
    code = dispatch(["--run-json", str(source), "--pact-rlar"], prog_base="jiuwenswarm-process")
    assert code == 0
    assert seen == {"path": str(source), "options": [], "flag": "--pact-rlar"}


def test_dispatch_without_a_document_still_takes_a_typed_task(monkeypatch):
    called = {}

    def fake_main(argv, *, prog):
        called.update(argv=argv, prog=prog)
        return 0

    monkeypatch.setattr("jiuwenswarm.pact.cli.main", fake_main)
    assert dispatch(["--pact", "Do the thing."], prog_base="jiuwenswarm") == 0
    assert called["argv"] == ["Do the thing."]


# ------------------------------------- the real entry point, as a subprocess

@pytest.mark.parametrize("flag", ["--pact", "--pact-rlar"])
def test_the_installed_runner_accepts_the_flag_beside_a_document(tmp_path, flag):
    """``jiuwenswarm-run --run-json FILE --pact`` is the platform's own line.

    ``bin/jiuwenswarm-run`` execs ``jiuwenswarm-process``, so this runs the
    module the platform really invokes. The workspace is deliberately not a
    repository: the run is rejected before any model is contacted, which is
    enough to prove the pre-parser, the dispatcher and the protocol writer are
    wired together.
    """
    source = tmp_path / "jiuwenswarm_run.json"
    source.write_text(json.dumps({
        "schema_version": "0.1", "type": "run", "input": "Implement the thing.",
        "mode": PLATFORM_MODE, "workspace": {"cwd": str(tmp_path)},
        "max_turns": PLATFORM_MAX_TURNS}))
    done = subprocess.run(
        [sys.executable, "-m", "jiuwenswarm.channels.process_cli.main",
         "--run-json", str(source), flag],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    result = read_result(done.stdout)
    assert done.returncode == 2, done.stderr[-2000:]
    assert result is not None, done.stdout[-2000:]
    assert result["error"]["code"] == "INVALID_INPUT"
    assert "not a Git repository" in result["error"]["message"]


@pytest.mark.parametrize("extra, fragment", [
    (["--pact", "--pact-rlar"], "mutually exclusive"),
    (["--pact", "--lh"], "--lh"),
])
def test_a_mistyped_extra_args_is_reported_on_the_protocol(tmp_path, repo, extra, fragment):
    """The field is typed into a web form, so its mistakes must reach the report."""
    source = tmp_path / "jiuwenswarm_run.json"
    source.write_text(json.dumps(platform_document(repo)))
    done = subprocess.run(
        [sys.executable, "-m", "jiuwenswarm.channels.process_cli.main",
         "--run-json", str(source), *extra],
        capture_output=True, text=True, timeout=300,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    result = read_result(done.stdout)
    assert done.returncode == 2
    assert result is not None, done.stdout[-1500:]
    assert result["error"]["code"] == "INVALID_ARGUMENTS"
    assert fragment in result["error"]["message"]


# ------------------------------------- the reason a worker turn failed

# Verbatim shape of the event the runtime emitted when the model endpoint
# answered 402 in deepswe_subset build 37: the reason the run stopped was only
# ever visible here, never in the terminal result line.
BALANCE_ERROR = {
    "event_type": "chat.error",
    "error": ("[181001] model call failed, reason: openAI API async stream error: "
              "APIStatusError: Error code: 402 - {'error': {'message': "
              "'Insufficient Balance', 'type': 'insufficient_balance_error'}}"),
}


def test_a_failed_worker_turn_reports_why_it_failed(trial):
    code, out, _calls = trial([{"role": "worker", "exit_code": 1, "status": "failed",
                                "events": [{"event_type": "chat.error",
                                            "payload": BALANCE_ERROR}],
                                "usage": {"model_calls": 0}}])
    result = read_result(out)
    assert code == 3
    assert result["pact"]["status"] == "worker_turn_failed"
    assert result["pact"]["reviews"] == 0
    # The cause must travel in the result line, which is all a report shows.
    assert "402" in result["error"]["message"]
    assert "Insufficient Balance" in result["error"]["message"]


def test_a_child_error_object_is_preferred_over_the_event_stream(trial):
    code, out, _calls = trial([{"role": "worker", "exit_code": 2, "status": "failed",
                                "output_json": None,
                                "events": [{"event_type": "chat.error",
                                            "payload": BALANCE_ERROR}],
                                "error": {"code": "SESSION_NOT_FOUND",
                                          "message": "no such session"}}])
    message = read_result(out)["error"]["message"]
    assert "SESSION_NOT_FOUND" in message and "no such session" in message


def test_a_silent_child_failure_still_names_the_exit_code(trial):
    code, out, _calls = trial([{"role": "worker", "exit_code": 7, "status": "failed"}])
    assert "exited 7" in read_result(out)["error"]["message"]
