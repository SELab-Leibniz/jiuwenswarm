"""Exercise the same hosted paths with and without research evidence."""

from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.lh import research_export as research
from jiuwenswarm.lh.run_json import LHArgumentError, parse_lh_arguments
from partial_review_support import COMPLETE, SUFFIX_REPAIRED, Script, ScriptedNative, run_hosted


def read(path):
    return json.loads(path.read_bytes())


def verify_manifest(root):
    manifest = read(root / "manifest.json")
    assert manifest["write_errors"] == 0
    paths = {x.relative_to(root).as_posix() for x in root.rglob("*") if x.is_file()}
    assert paths == set(manifest["files"]) | {"manifest.json"}
    for name, row in manifest["files"].items():
        data = (root / name).read_bytes()
        assert len(data) == row["bytes"]
        assert hashlib.sha256(data).hexdigest() == row["sha256"]
    assert sum((root / p).stat().st_size for p in paths) <= research.MAX_BYTES
    return manifest


@pytest.mark.asyncio
async def test_hosted_partial_repair(tmp_path):
    logs = tmp_path / "logs"
    root = logs / "lh-research"
    run = await run_hosted(
        tmp_path, Script(later_drafts=(SUFFIX_REPAIRED,)),
        "--lh-diagnostics-dir", str(logs), "--debug", "--max-role-calls", "48",
    )
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert run.finished["research"]["written"] and (logs / "lh-public-review.json").is_file()
    assert verify_manifest(root)["status"] == "finished"
    candidates = read(root / "candidates/index.json")
    assert [row["stage"] for row in candidates] == ["p0", "repair-001", "final"]
    assert candidates[-1]["patch"] == candidates[1]["patch"]
    for row in candidates:
        assert hashlib.sha256((root / row["patch"]).read_bytes()).hexdigest() == row["sha256"]
    assert candidates[-1]["tree"] == run.report["candidate"]["tree"]
    assert read(root / "verification/p1-results.json") == {"status": "not_run"}
    assert read(root / "verification/p0-results.json")["runs"][0]["checks"]
    assert read(root / "feedback/partial-review-feedback.json")["first_draft"]["counts"]["environment"] == 0
    assert read(root / "verification/baseline-results.json")["runs"]
    assert read(root / "feedback/partial-review-feedback.json")["stop"] == "all_reviewed_checks_passed"
    assert read(root / "feedback/failure-routing.json")[0]["asked"]
    assert read(root / "goal-contract.json")["acceptance_criteria"]
    assert read(root / "verification/public-checks.json")
    assert read(root / "selection.json")["stop_reason"] == run.report["stop_reason"]
    with gzip.open(root / "verification/check-outputs.jsonl.gz") as stream:
        outputs = [json.loads(line) for line in stream]
    assert {"p0", "repair-001"} <= {row["stage"] for row in outputs}
    assert any(row["stderr"]["text"] for row in outputs)
    assert run.finished["research"]["bytes"] == sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


class BehavioralScript(Script):
    @property
    def criteria(self):
        return list(self.reviewed)


# The Fix1 parent predates dangling-symlink support. Keep the same acceptance
# assertions so a change in either arm is visible during the replay experiment.
_OLD_LINK = pytest.mark.xfail(strict=True, raises=AssertionError, reason="Fix1 cannot snapshot a dangling guide link")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,missing_link",
    [(False, False), (True, False), pytest.param(False, True, marks=_OLD_LINK), pytest.param(True, True, marks=_OLD_LINK)],
)
async def test_research_keeps_the_same_accepted_repair(tmp_path, monkeypatch, enabled, missing_link):
    if missing_link:
        import partial_review_support as support

        build = support.build_repository

        def with_missing_link(path, project):
            repo = build(path, project)
            (repo / ".config").mkdir()
            (repo / ".config" / "guide").symlink_to("unavailable.md")
            support.git(repo, "add", ".config/guide")
            support.git(repo, "commit", "-qm", "Keep a dangling guide link")
            return repo

        monkeypatch.setattr(support, "build_repository", with_missing_link)
    logs = tmp_path / "logs"
    options = ["--lh-diagnostics-dir", str(logs)]
    if enabled:
        options.append("--lh-debug")
    previous = ScriptedNative._side_call
    verdicts = []

    def reply(self, kwargs, prompt):
        if "[SUITE_PLANNER]" in prompt:
            return self._reply(kwargs, json.dumps(self.script.plan()))
        if "exactly one JSON object containing verdict" in prompt:
            verdicts.append("complete")
            return self._reply(kwargs, json.dumps({"verdict": "complete", "reason": "Verified."}))
        return previous(self, kwargs, prompt)

    monkeypatch.setattr(ScriptedNative, "_side_call", reply)
    run = await run_hosted(
        tmp_path, BehavioralScript(later_drafts=(COMPLETE,)),
        "--max-stalled-turns", "2", "--max-role-calls", "48", *options,
    )
    assert verdicts and run.report["internal_accepted"] is True
    assert run.report["stop_reason"] == "accepted"
    assert run.delivered_words() == COMPLETE
    if missing_link:
        assert (run.repository / ".config" / "guide").readlink() == Path("unavailable.md")
    assert (logs / "lh-public-review.json").is_file()
    root = logs / "lh-research"
    if not enabled:
        assert "research" not in run.finished and not root.exists()
        return
    assert verify_manifest(root)["status"] == "finished"
    index = read(root / "candidates/index.json")
    assert [row["stage"] for row in index] == ["p0", "p1", "repair-001", "final"]
    assert index[2]["checkpoint"] != index[1]["checkpoint"]
    assert index[2]["patch"] == index[1]["patch"]
    assert read(root / "verification/repair-001-results.json")["runs"][0]["checkpoint"] == index[2]["checkpoint"]
    assert index[-1]["patch"] == index[1]["patch"]
    first = read(root / "verification/p0-results.json")["runs"][0]
    assert first["checkpoint"] == index[0]["checkpoint"]
    assert first["status"] == "failed"
    assert {row["command_sha256"] for row in first["checks"]} == {
        row["command_sha256"] for row in read(root / "verification/p1-results.json")["runs"][0]["checks"]
    }
    assert read(root / "verification/p1-results.json")["runs"][0]["status"] == "passed"
    assert read(root / "review/acceptance.json")["accepted"]
    selection = read(root / "selection.json")
    assert selection["selected_verification"]["checkpoint"] == index[-1]["checkpoint"]
    assert selection["selected_verification"]["tree"] == index[-1]["tree"]
    assert read(root / "errors/publication.json")["publication"]["selected_tree"] == index[-1]["tree"]
    # Independently replay both archived patches from the exact same base.
    for row in index[:2]:
        replay = tmp_path / row["stage"]
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", str(run.repository), str(replay)], check=True)
        subprocess.run(["git", "apply", str(root / row["patch"])], cwd=replay, check=True)
        assert (replay / run.project.draft_path).read_text() == (
            COMPLETE if row["stage"] == "p1" else Script().first_draft
        )


@pytest.mark.asyncio
async def test_hosted_p0_is_published_after_independent_review_with_no_fictitious_p1(tmp_path):
    logs = tmp_path / "logs"
    root = logs / "lh-research"
    run = await run_hosted(
        tmp_path, BehavioralScript(first_draft=COMPLETE, acceptance_verdict="complete", planner_replies_plan=True),
        "--max-stalled-turns", "2", "--max-role-calls", "48", "--lh-diagnostics-dir", str(logs), "--debug",
    )
    assert run.delivered_words() == COMPLETE
    assert run.report["internal_accepted"]
    assert run.report["long_horizon"]["p0_direct_review"]
    assert verify_manifest(root)["status"] == "finished"
    index = read(root / "candidates/index.json")
    assert "p1" not in {entry["stage"] for entry in index}
    assert index[-1]["tree"] == index[0]["tree"]
    assert read(root / "verification/p1-results.json") == {"status": "not_run"}
    assert read(root / "verification/p0-results.json")["runs"][0]["status"] == "passed"
    decisions = [json.loads(row) for row in (root / "review/candidate-comparisons.jsonl").read_text().splitlines()]
    assert any(d.get("reason") == "direct_review" and d["p0_tree"] == index[0]["tree"] for d in decisions)


@pytest.mark.asyncio
async def test_hosted_export_replays_the_stronger_unaccepted_p0(tmp_path):
    logs = tmp_path / "logs"
    root = logs / "lh-research"
    run = await run_hosted(
        tmp_path, BehavioralScript(
            first_draft=SUFFIX_REPAIRED, later_drafts=(Script().first_draft,), planner_replies_plan=True,
        ),
        "--max-stalled-turns", "2", "--max-role-calls", "48", "--lh-diagnostics-dir", str(logs), "--debug",
    )
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert not run.report["internal_accepted"]
    index = read(root / "candidates/index.json")
    assert index[0]["tree"] != index[1]["tree"]
    assert index[-1]["tree"] == index[0]["tree"]
    decisions = [json.loads(row) for row in (root / "review/candidate-comparisons.jsonl").read_text().splitlines()]
    assert any(d.get("reason") == "strict_regression" and d["lost"] and not d["gained"] for d in decisions)


def test_debug_requires_an_exact_switch_and_never_a_directory_alone(tmp_path):
    assert not parse_lh_arguments([]).lh_debug
    assert not parse_lh_arguments(["--lh-diagnostics-dir", str(tmp_path)]).lh_debug
    assert all(parse_lh_arguments([flag]).lh_debug for flag in ("--lh-debug", "--debug"))
    with pytest.raises(LHArgumentError):
        parse_lh_arguments(["--lh-deb"])
    with research.recording(False, tmp_path / "logs", tmp_path / "repo"):
        research.emit("error", ValueError(), "disabled")
    assert not (tmp_path / "logs").exists()


def test_typescript_parameter_and_string_operations_keep_replayable_patches(tmp_path, monkeypatch):
    monkeypatch.setenv("EXAMPLE_API_KEY", "private-example-value")
    ref = SimpleNamespace(checkpoint="x", tree="t")
    patch = tmp_path / "patch"
    body = (
        "diff --git a/src/parser.ts b/src/parser.ts\n"
        "+const parseToken = (token: string): Unit => {\n"
        "+    const firstToken = text.slice(index + 1).trim();\n"
        "+    const token = text.trim().toLowerCase();\n"
        "+    const endToken = rawEnd?.trim().toLowerCase();\n"
        "+    const maxToken = (minmaxMatch[2] ?? '').trim();\n"
        "+    const rawToken = parts[2]!.trim();\n"
        "+    const moreToken = (parts[2] ?? \"\").trim().toLowerCase();\n"
        "+};\n"
    )
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        patch.write_text(body)
        research.emit("candidate", ref, patch)
        first = read(log.root / "candidates/index.json")[0]
        assert first["patch"] and (log.root / first["patch"]).read_text() == body
        for extra in (
            "+const token = 'sample-value-here';",
            "+const accessToken = 'sample-value-here';",
            "+const token = raw_sample_value;",
            "+const accessToken = (parts[2] ?? 'sample-value-here').trim();",
            "+const maxToken = (parts[2] ?? '').trim(); const token = 'abc123';",
            "+const maxToken = parts[2]!.trim(); // private-example-value",
            "+const accessToken = 'value'.trim();",
            "+const token = env['SECRET'];",
            "+const token = abc?.trim(); const password = 'sample-value';",
            "+const token = text.trim(); const secret = 'other-value';",
            "+const token = text.trim(); // private-example-value",
            "+const token = text.trim(); // ghp_" + "a" * 24,
            "+const parse = (token: string = 'sensitive-example') => token;",
        ):
            patch.write_text(body + extra + "\n")
            research.emit("candidate", ref, patch)
            assert read(log.root / "candidates/index.json")[-1]["reason"] == "sensitive_or_binary"
        assert log._sensitive("token: string")


def test_sensitive_patch_private_fields_and_untrusted_paths_are_excluded(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    secret = "private-test-value-83"
    monkeypatch.setenv("SERVICE_API_KEY", secret)
    candidate = SimpleNamespace(checkpoint="aa", tree="bb")
    patch = tmp_path / "patch"
    patch.write_text("diff --git a/.env b/.env\n+do-not-copy\n")
    with research.recording(True, logs, tmp_path / "repo") as log:
        root = log.root
        research.emit("candidate", candidate, patch)
        patch.write_text("+new " + secret)
        research.emit("candidate", candidate, patch)
        research.emit("planning", "example", {
            "schema": "pact-runtime/goal-contract/v1", "goal": secret,
            "session": "hidden-session", "env": {"value": "hidden-env"}, "messages": ["hidden-message"],
            "headers": {"x": "hidden-header"}, "nested": ["Authorization: Bearer hidden-token"],
        })
        assert not any((root / "candidates").glob("*.patch"))
        assert verify_manifest(root)["redactions"] >= 3
        outside = tmp_path / "private"
        outside.mkdir()
        (root / "errors").symlink_to(outside, target_is_directory=True)
        research.emit("error", RuntimeError("no"), "test")
        assert not list(outside.iterdir())
        assert read(root / "manifest.json")["write_errors"] == 1
    for p in root.rglob("*"):
        if p.is_file():
            text = p.read_bytes()
            assert all(x not in text for x in (secret.encode(), b"hidden-", b"do-not-copy"))
    with research.recording(True, logs, tmp_path / "repo") as log:
        assert log is None
    with research.recording(True, tmp_path / "repo/logs", tmp_path / "repo") as log:
        assert log is None
    assert not (tmp_path / "repo").exists()


def test_quota_is_hard_and_failure_preserves_earlier_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(research, "MAX_BYTES", 3 * 1024 * 1024)
    patch = tmp_path / "input"
    ref = SimpleNamespace(tree="1", checkpoint="2")
    with pytest.raises(RuntimeError, match="example"):
        with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
            root = log.root
            for n in range(3):
                patch.write_text("+" + str(n) + "x" * (600 * 1024))
                research.emit("candidate", ref, patch)
            assert verify_manifest(root)["truncated"]
            raise RuntimeError("example")
    assert verify_manifest(root)["status"] == "interrupted"
    assert (root / "candidates/repair-001.patch").exists()
    assert not (root / "candidates/repair-002.patch").exists()
    error = read(root / "errors/exceptions.jsonl")
    assert error["type"] == "RuntimeError" and error["frames"]
    assert not list(root.rglob(".*"))


def test_abrupt_process_exit_preserves_already_sealed_artifacts(tmp_path):
    script = """
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from jiuwenswarm.lh.research_export import recording, emit
base = Path(sys.argv[1])
patch = base / "patch"
patch.write_text("+evidence")
with recording(True, base / "logs", base / "repo"):
    ref = SimpleNamespace(checkpoint="origin", tree="tree")
    emit("phase", "p0_started", SimpleNamespace(revision=2, candidate=ref, advisory={}), {})
    emit("candidate", ref, patch)
    os._exit(17)
"""
    result = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)])
    assert result.returncode == 17
    root = tmp_path / "logs/lh-research"
    assert verify_manifest(root)["status"] == "running"
    assert (root / "candidates/p0.patch").read_text() == "+evidence"
    assert not (root / "selection.json").exists()



def test_routes_retain_individual_refusals_without_sessions(tmp_path):
    from jiuwenswarm.lh import failure_routing

    answers = [
        {"check": "other", "route": "author_defect", "requirement": "x", "observation": "y"},
        {"check": "one", "route": "author_defect", "requirement": "unrelated", "observation": "y"},
        {"check": "one", "route": "unrecognized"},
    ]
    question = [{"check": "one", "criterion_id": "a", "criterion": "the public requirement"}]
    routes, refused = failure_routing.decisions(
        "<pact-public-failure-routing>" + json.dumps(answers) + "</pact-public-failure-routing>", question
    )
    row = failure_routing.record(
        status="answered", asked=question, routes=routes, refusals=refused, prompt_sha256="0" * 64,
        session="private-caller-session",
    )
    state = SimpleNamespace(advisory={}, revision=1, candidate=SimpleNamespace(tree="ab"))
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        research.emit("phase", "p0_saved", state, {"partial_review_feedback": {"routing": [row]}})
        recorded = read(log.root / "feedback/failure-routing.json")[0]
        assert "session" not in recorded
        assert [r["reason"] for r in recorded["refusals"]] == [
            "unknown_check", "requirement_not_grounded", "malformed",
        ]


def test_large_and_mismatched_output_only_retains_receipt_tail(tmp_path):
    source = tmp_path / "file"
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        source.write_text("unrelated")
        assert log._stream(source, "sealed") == {"text": "sealed", "truncated": True}
        source.write_text("x" * research._STREAM_LIMIT + "sealed")
        assert log._stream(source, "sealed") == {"text": "sealed", "truncated": True}
        source.write_text("small sealed")
        assert log._stream(source, "sealed") == {"text": "small sealed", "truncated": False}


def test_private_check_commands_are_still_linkable_to_routing(tmp_path):
    from jiuwenswarm.lh.failure_routing import command_digest

    command = "mock({password: 'fixture-value-42'})"
    row = {"name": "one", "command": command, "exit_code": 1, "stderr_tail": "cookie: fixture-value-42"}
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        for value in (command, command, "npm test"):
            research.emit("baseline", {"rows": {"one": {**row, "command": value}}})
        root = log.root
        runs = read(root / "verification/baseline-results.json")["runs"]
        checks = [r["checks"][0] for r in runs]
        assert [c["command_sha256"] for c in checks] == [
            command_digest(command), command_digest(command), command_digest("npm test"),
        ]
        assert [c["command_redacted"] for c in checks] == [True, True, False]
        assert [c["command"] for c in checks] == ["[redacted]", "[redacted]", "npm test"]
        with gzip.open(root / "verification/check-outputs.jsonl.gz") as stream:
            output = [json.loads(line) for line in stream]
        assert [item["run"] for item in output] == [r["run"] for r in runs]
        assert all(o["stderr"]["redacted"] and not o["stdout"]["redacted"] for o in output)
        assert all(o["stderr"]["text"] == "[redacted]" for o in output)
        assert "fixture-value-42" not in json.dumps([output, checks])
        assert row["command"] == command
        verify_manifest(root)


def test_diagnostics_apply_credential_rules_to_patch_and_compressed_output(monkeypatch, tmp_path):
    secret = "private-caller-auth-value-for-the-test"
    monkeypatch.setenv("SAMPLE_AUTH", secret)
    tokens = [secret, "glpat-" + "f" * 20, "xoxb-" + "z" * 20, "pk-" + "y" * 20]
    patch = tmp_path / "patch"
    ref = SimpleNamespace(tree="abc", checkpoint="bbb")
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        for token in tokens:
            patch.write_text("+text " + token)
            research.emit("candidate", ref, patch)
        research.emit("baseline", {
            "status": "completed", "rows": {
                token: {"name": str(i), "command": "echo " + token, "stdout_tail": token, "stderr_tail": ""}
                for i, token in enumerate(tokens)
            },
        })
        root = log.root
        assert all(row.get("reason") == "sensitive_or_binary" for row in read(root / "candidates/index.json"))
        with gzip.open(root / "verification/check-outputs.jsonl.gz") as stream:
            output = stream.read()
        assert len(output.splitlines()) == len(tokens)
        results = (root / "verification/baseline-results.json").read_bytes()
        assert all(token.encode() not in results + output for token in tokens)
        verify_manifest(root)


@pytest.mark.asyncio
async def test_contract_exception_keeps_the_controller_result_and_safe_frames(tmp_path, git_repo_factory, monkeypatch):
    from jiuwenswarm.lh.controller import LongHorizonBenchmark
    from jiuwenswarm.pact_core.runtime import RuntimeContractError
    from test_suite_flow import plugin, trial

    controller = LongHorizonBenchmark(trial(tmp_path, git_repo_factory), plugin=plugin([]))

    async def fail(runtime, output):
        try:
            raise FileNotFoundError("frozen source missing")
        except FileNotFoundError as cause:
            raise RuntimeContractError("example contract rejection") from cause

    monkeypatch.setattr(controller, "_execute_with_finish_boundary", fail)
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        outcome = await controller.run()
        assert outcome.internal_failure and outcome.runtime_error_category == "pact_contract"
        assert outcome.stop_reason == "runtime_error"
        error = read(log.root / "errors/exceptions.jsonl")
        assert error["stage"] == "controller"
        assert error["detail"] == "example contract rejection"
        assert error["causes"][0]["detail"] == "frozen source missing"
        assert error["causes"][0]["type"] == "FileNotFoundError"
        assert error["causes"][0]["frames"][-1]["function"] == "fail"
        assert error["frames"][-1]["function"] == "fail"
        assert all(set(item) == {"function", "file", "line"} for item in error["frames"])
        assert read(log.root / "selection.json")["stop_reason"] == outcome.stop_reason
        verify_manifest(log.root)


def test_chained_errors_are_bounded_and_redacted_without_recording_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("SERVICE_API_KEY", "credential-for-assertion")
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        outer = RuntimeError("checkpoint rejected")
        inner = ValueError("credential-for-assertion")
        outer.__cause__ = inner
        inner.__cause__ = outer
        research.emit("error", outer, "controller")
        entry = read(log.root / "errors/exceptions.jsonl")
        assert len(entry["causes"]) == 1
        assert entry["causes"][0]["detail"] == "[redacted]"
        assert entry["detail"] == "checkpoint rejected"
        research.emit("planning", "goal", {
            "schema": "pact-runtime/goal-contract/v1", "message": "private", "messages": ["private"],
        })
        assert "private" not in (log.root / "goal-contract.json").read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("debug,failed", [(False, False), (True, False), (True, True)])
async def test_native_receipts_preserve_usage_without_session_data(tmp_path, monkeypatch, debug, failed):
    from jiuwenswarm.lh import cli
    from jiuwenswarm.long_horizon.worker import WorkerExecutionError

    caller = tmp_path / "caller"
    caller.mkdir()
    binary = tmp_path / "native"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        f"code = {int(failed)}\n"
        "print(json.dumps(dict(schema_version='0.1', type='result', sequence=0,\n"
        "    request_id=request['request_id'], session_id='private-session',\n"
        "    status='failed' if code else 'completed', exit_code=code, output='private-output',\n"
        "    error={'code': 'TEST', 'message': 'fake failure'} if code else None,\n"
        "    usage={'input_tokens': 11, 'output_tokens': 7, 'private_metric': 999})))\n"
        "sys.exit(code)\n"
    )
    binary.chmod(0o700)
    template = tmp_path / "config.yaml"
    template.write_text("models:\n  default:\n    api_key: ${TEST_MODEL_API_KEY}\n")
    monkeypatch.setattr(cli, "arguments_from_namespace", lambda _: SimpleNamespace(turn_timeout_seconds=10))
    options = SimpleNamespace(worker_bin=binary, config_template=template, native_transport_recovery=False)
    logs = tmp_path / "logs"
    with research.recording(debug, logs, caller) as log:
        worker = cli.load_plugin(options)._worker
        if debug:
            log.stage = "p0_started"
        call = worker.run(
            stage="benchmark-worker", prompt="private-prompt", workspace=caller, output_dir=tmp_path / "call",
        )
        if failed:
            with pytest.raises(WorkerExecutionError) as exc:
                await call
            result = exc.value.result
        else:
            result = await call
        assert result.usage["input_tokens"] == 11 and result.usage["private_metric"] == 999
        assert result.session_id == "private-session" and result.exit_code == int(failed)
        if not debug:
            assert log is None and not logs.exists()
            return
        receipt = log.root / "review/native-usage.jsonl"
        row = read(receipt)
        assert row["phase_at_finish"] == "p0_started" and row["stage"] == "benchmark-worker"
        assert row["status"] == ("failed" if failed else "completed")
        assert row["terminal_received"] and row["exit_code"] == int(failed)
        assert row["usage"] == {"input_tokens": 11, "output_tokens": 7}
        assert row["observed_duration_seconds"] >= 0
        assert "private" not in receipt.read_text()
        assert verify_manifest(log.root)["status"] == "running"


def test_native_usage_does_not_invent_unknown_counts(tmp_path):
    with research.recording(True, tmp_path / "logs", tmp_path / "caller") as log:
        research.emit("native_usage", {
            "stage": "example", "usage": {"total_tokens": True, "input_tokens": -1, "other": 17},
            "prompt": "private",
        })
        row = read(log.root / "review/native-usage.jsonl")
        assert row["usage"] is None and "prompt" not in row
