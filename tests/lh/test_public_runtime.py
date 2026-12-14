"""Hosted checks receive bounded execution hints without running candidate code."""

from __future__ import annotations

import json
import os

import pytest

from jiuwenswarm.lh import research_export as research
from jiuwenswarm.lh.public_runtime import PublicCheckRuntime
from partial_review_support import CHECKS, SUFFIX_REPAIRED, Script, ScriptedNative, run_hosted


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable lookup")
def test_capture_only_publishes_fixed_names_without_invoking_any_tool(tmp_path, monkeypatch):
    tools = tmp_path / "private-location"
    tools.mkdir()
    ran = tmp_path / "ran"
    for name in ("node", "private-tool", "deno"):
        binary = tools / name
        binary.write_text(f"#!/bin/sh\nprintf 'ran' > '{ran}'\n")
        binary.chmod(0o600 if name == "deno" else 0o700)
    monkeypatch.setenv("PATH", str(tools))
    runtime = PublicCheckRuntime.capture()
    record = runtime.summary()
    assert record["path_lookup"] == "observed" and record["found"] == ["node"]
    assert "deno" in record["not_found"]
    assert "TypeScript" in runtime.guidance()
    (tools / "deno").chmod(0o700)
    assert "deno" in runtime.missing
    current = PublicCheckRuntime.capture()
    assert "deno" in current.found and "deno" not in current.missing
    assert current.guidance() != runtime.guidance()
    text = json.dumps(record) + runtime.guidance()
    assert str(tools) not in text and "private-tool" not in text
    assert not ran.exists()


@pytest.mark.parametrize("path", [None, "", ".", "tools:./bin:"])
def test_unknown_search_path_does_not_claim_missing_tools(monkeypatch, path):
    if path is None:
        monkeypatch.delenv("PATH", raising=False)
    else:
        monkeypatch.setenv("PATH", path)
    runtime = PublicCheckRuntime.capture()
    assert runtime.summary() == {"path_lookup": "unknown", "found": [], "not_found": []}
    assert not runtime.review_hint(("deno run main.ts",))


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable lookup")
def test_relative_entries_never_use_the_planners_current_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    absolute = tmp_path / "bin"
    absolute.mkdir()
    for binary in (tmp_path / "deno", absolute / "node"):
        binary.touch(mode=0o700)
    monkeypatch.setenv("PATH", f".:{absolute}:")
    runtime = PublicCheckRuntime.capture()
    assert runtime.summary()["path_lookup"] == "partial"
    assert runtime.found == ("node",)
    assert "Relative entries remain unknown" in runtime.guidance()


def test_lookup_failure_is_advisory(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setenv("PATH", "/bin")
    monkeypatch.setattr("jiuwenswarm.lh.public_runtime.shutil.which", fail)
    assert PublicCheckRuntime.capture().found is None


def test_audit_mentions_are_hints_never_shell_rewrites_or_raw_command_echoes():
    runtime = PublicCheckRuntime(("node", "python3"))
    guarded = "if command -v deno; then deno run test.ts; else node test.js; fi"
    advice = runtime.review_hint((guarded, "node test.js --db postgres://private-value@localhost"))
    assert "deno" in advice and "guarded alternatives" in advice
    assert "possible service" in advice and "private-value" not in advice
    assert not runtime.review_hint(("node ./deno.js", "./node_modules/.bin/tsx test.ts"))
    assert not PublicCheckRuntime(("node", "deno")).review_hint((guarded,))
    assert "possible service" in PublicCheckRuntime(None).review_hint(("python3 test.py --host 127.0.0.1",))


@pytest.mark.parametrize("command", [
    "const app = module.createNestApplication(); await app.init()",
    "const db = await MikroORM.init(options)",
    "app = create_app(config)",
    "conn = create_engine(settings.url)",
])
def test_review_traces_implicit_connections_without_a_literal_endpoint(command):
    runtime = PublicCheckRuntime(("node",))
    assert runtime.mentions((command,))["possible_service"]
    assert "ORM startup" in runtime.review_hint((command,))


def test_debug_records_only_fixed_mentions_for_redacted_commands(tmp_path, monkeypatch):
    private = "test-secret-value-8842"
    monkeypatch.setenv("SAMPLE_TOKEN", private)
    command = "deno run test.ts --host localhost --label " + private
    with research.recording(True, tmp_path / "logs", tmp_path / "repo") as log:
        research.emit("public_runtime", PublicCheckRuntime(("node",)))
        research.emit("baseline", {"rows": {"probe": {"command": command}}})
        data = (log.root / "verification/baseline-results.json").read_bytes()
        assert private.encode() not in data
        row = json.loads(data)["runs"][0]["checks"][0]
        assert row["command_redacted"] and row["command"] == "[redacted]"
        assert row["runtime_mentions"] == {"missing_tools": ["deno"], "possible_service": True}


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.asyncio
async def test_hosted_review_can_replace_a_missing_runner_before_verification(tmp_path, monkeypatch, debug):
    # Script the two model replies, but run the resulting checks through the real hosted controller.
    runtime = PublicCheckRuntime(("node", "python3"))
    captures, prompts = [], []
    reply, public = ScriptedNative._reply, ScriptedNative._public

    def capture():
        captures.append(True)
        return runtime

    def draft(self, kwargs, final, **options):
        stage = kwargs["stage"]
        if stage.startswith("public-verification") and stage.endswith("-synthesis") and "-review-" not in stage:
            value = json.loads(final)
            for check in value.get("checks", []):
                if check["target_ac_ids"] == ["suffix"]:
                    check["command"] = "deno eval 'const app = module.createNestApplication(); await app.init()'"
                    final = json.dumps(value)
        return reply(self, kwargs, final, **options)

    async def inspect_public(self, kwargs, prompt):
        prompts.append((kwargs["stage"], prompt))
        return await public(self, kwargs, prompt)

    monkeypatch.setattr(PublicCheckRuntime, "capture", staticmethod(capture))
    monkeypatch.setattr(ScriptedNative, "_reply", draft)
    monkeypatch.setattr(ScriptedNative, "_public", inspect_public)
    logs = tmp_path / "logs"
    run = await run_hosted(
        tmp_path, Script(later_drafts=(SUFFIX_REPAIRED,)),
        "--lh-diagnostics-dir", str(logs), "--max-role-calls", "48", *(["--debug"] if debug else []),
    )
    assert captures == [True]
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert all(runtime.guidance() in prompt for stage, prompt in prompts if stage.endswith("-investigation"))
    flagged = [(stage, prompt) for stage, prompt in prompts if "Execution audit:" in prompt]
    assert any(stage.endswith("-investigation") for stage, _ in flagged)
    assert any(stage.endswith("-synthesis") for stage, _ in flagged)
    assert all("-review-" in stage and "possible service" in prompt and "deno" in prompt for stage, prompt in flagged)
    if not debug:
        assert not (logs / "lh-research").exists()
        return
    root = logs / "lh-research" / "verification"
    assert json.loads((root / "runtime.json").read_bytes()) == runtime.summary()
    checks = json.loads((root / "p0-results.json").read_bytes())["runs"][0]["checks"]
    assert any(check["command"] == CHECKS["suffix"] and check["status"] == "failed" for check in checks)
    assert all(check["runtime_mentions"] == {"missing_tools": [], "possible_service": False} for check in checks)
    assert not any("deno" in check["command"] for check in checks)


@pytest.mark.asyncio
async def test_changed_tool_visibility_prevents_public_checkpoint_reuse(tmp_path):
    from types import SimpleNamespace

    from public_verification_support import plugin
    from test_native_planning_checkpoint import criteria, fixture

    pair = SimpleNamespace(
        goal_contract=SimpleNamespace(acceptance_criteria=criteria(), model_dump_json=lambda **kw: "{}"),
        initial_plan=SimpleNamespace(model_dump_json=lambda **kw: "{}"),
    )
    first = PublicCheckRuntime(("node",))
    changed = PublicCheckRuntime(("node", "deno"))
    for ordinal, (runtime, new_calls) in enumerate(((first, 2), (first, 0), (changed, 2)), 1):
        runner, native = fixture(tmp_path, ordinal=ordinal)
        await plugin("valid")._bounded_public_verification(
            runner, SimpleNamespace(deadline=None, public_runtime=runtime), None,
            SimpleNamespace(rendered="Requirement"), SimpleNamespace(delta=""), pair,
        )
        assert len(native.calls) == new_calls
        assert all(runtime.guidance() in prompt for prompt, _ in native.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hosted, verify, custom_runner", [(False, None, None), (True, "make check", None), (True, None, True)]
)
async def test_no_lookup_for_unhosted_explicit_or_custom_checks(monkeypatch, hosted, verify, custom_runner):
    from types import SimpleNamespace

    from public_verification_support import Admission, context, plugin

    native = plugin("valid")
    native._side_args = SimpleNamespace(hosted_run_json=hosted, workflow="suite", verify_command=verify)
    native.public_criterion_concurrency = 4
    native.resume_completed_planning = True
    native._runner_factory = custom_runner
    monkeypatch.setattr(PublicCheckRuntime, "capture", staticmethod(lambda: pytest.fail("unexpected lookup")))
    await native.generate_pact_input(context(Admission()), SimpleNamespace(delta=""), "Requirement", hints="")
