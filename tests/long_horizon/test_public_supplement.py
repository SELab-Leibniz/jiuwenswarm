"""Targeted native public-evidence supplement: offline scripted transport only.

These tests use the real native model, stage receipts and criterion store. Only
the worker is scripted; no model, task data or grade is consulted.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.long_horizon.clarification import (
    JiuwenClarificationModel,
    SideCallIntegrityError,
    capture_workspace,
    snapshot_workspace,
)
from jiuwenswarm.long_horizon.clarification.budget import SideCallBudgetExhausted
from jiuwenswarm.long_horizon.clarification.model import PublicEvidenceUnavailable
from jiuwenswarm.long_horizon.clarification.public_checkpoint import PublicCriterionStore
from jiuwenswarm.long_horizon.clarification.types import PactAcceptanceCriterion
from jiuwenswarm.long_horizon.worker import WorkerExecutionError
from jiuwenswarm.lh.plugins.native import PublicRepairCap
from jiuwenswarm.lh.plugins.native_checkpoint import NativeStageRunner, reviewed_origin
from jiuwenswarm.lh.public_review import (
    PublicReviewProgress,
    mark_public_failure,
    public_failure_metadata,
    review_diagnostics,
)
from jiuwenswarm.long_horizon.pact.long_horizon_evidence import BenchSideCallAdmission
from jiuwenswarm.pact_core.benchmark.budget import BenchBudget
from jiuwenswarm.pact_core.benchmark.types import BenchConfig


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def frozen(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Supplement Test")
    git(repo, "config", "user.email", "test@localhost")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/api.py").write_text("def value():\n    return 1\n")
    (repo / "src/extra.py").write_text("def extra():\n    return 2\n")
    (repo / "tests/test_api.py").write_text("def test_value():\n    assert True\n")
    (repo / "tests/other.py").write_text("def test_other():\n    assert True\n")
    (repo / "src/new.py").write_text("def new():\n    return 3\n")
    (repo / "src/big.py").write_text("VALUE = '" + "x" * 120_000 + "'\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo, capture_workspace(repo, tmp_path / "s0")


def pair(call_id: str, name: str, arguments: dict, result: object, session: str = "native-1",
         request: str = "r1"):
    shared = {"schema_version": "0.1", "type": "event", "request_id": request, "session_id": session}
    return [
        {**shared, "sequence": 1, "event_type": "chat.tool_call", "payload": {
            "tool_call": {"tool_call_id": call_id, "name": name, "arguments": arguments}}},
        {**shared, "sequence": 2, "event_type": "chat.tool_result", "payload": {
            "tool_result": {"tool_call_id": call_id, "tool_name": name, "result": result, "success": True}}},
    ]


def evidence(workspace: Path, *, grep_paths: list[str], read_paths: list[str], tag: str = "1",
             session: str = "native-1", request: str = "r1"):
    events = pair("grep-" + tag, "grep", {"pattern": "value", "path": "."},
                  "\n".join(f"{path}:1:needle" for path in grep_paths), session=session,
                  request=request)
    for index, path in enumerate(read_paths, 1):
        events += pair(f"read-{tag}-{index}", "read_file", {"file_path": path},
                       (workspace / path).read_text(), session=session, request=request)
    return events


def unavailable(reason: str = "the available public evidence cannot distinguish a valid report"):
    return {"schema": "jiuwenswarm/pact-public-verification/v1", "status": "unavailable",
            "reason": reason, "checks": []}


def payload(command: str = "python3 -m pytest tests/test_api.py"):
    return {
        "schema": "jiuwenswarm/pact-public-verification/v1", "status": "ready",
        "reason": "Public source and test establish the behavior.",
        "checks": [{"id": "check", "command": command, "target_ac_ids": ["ac1"],
                    "rationale": "The inspected public test exercises the API."}],
    }


class ScriptedWorker:
    def __init__(
        self, workspace: Path, *, synthesis: list[dict], supplement_reads: list[str],
        investigation_grep: list[str] | None = None,
        investigation_reads: list[str] | None = None,
        review_reads: list[str] | None = None,
    ):
        self.workspace = workspace
        self.synthesis = list(synthesis)
        self.supplement_reads = supplement_reads
        self.investigation_grep = investigation_grep or ["src/api.py", "src/extra.py", "tests/test_api.py"]
        self.investigation_reads = investigation_reads or ["src/api.py", "tests/test_api.py"]
        self.review_reads = review_reads or ["src/api.py", "tests/test_api.py"]
        self.calls: list[dict] = []

    async def run(self, *, stage, prompt, workspace, output_dir, read_only=False, schema=None,
                  timeout_seconds=None, session_id=None, tool_policy="configured"):
        self.calls.append({"stage": stage, "prompt": prompt, "session_id": session_id,
                           "tool_policy": tool_policy})
        session = session_id or f"native-{len(self.calls)}"
        if stage == "public-verification-ac1-investigation":
            if "targeted evidence supplement" in prompt:
                events = evidence(workspace, grep_paths=[], read_paths=self.supplement_reads,
                                  tag="supp", session=session)
                final = "supplement notes"
            else:
                events = evidence(workspace, grep_paths=self.investigation_grep,
                                  read_paths=self.investigation_reads, session=session)
                final = "evidence notes"
        elif stage == "public-verification-review-ac1-investigation":
            events = evidence(workspace, grep_paths=self.review_reads, read_paths=self.review_reads,
                              tag="rev", session=session)
            final = "review notes"
        else:
            events = []
            final = json.dumps(self.synthesis.pop(0) if self.synthesis else payload())
        record = Path(output_dir)
        record.mkdir(parents=True, exist_ok=True)
        (record / "metadata.json").write_text(json.dumps({
            "stage": stage, "status": "completed", "session_id": session,
            "read_only": read_only, "tool_policy": tool_policy,
        }))
        (record / "terminal-result.json").write_text(json.dumps({
            "status": "completed", "session_id": session,
        }))
        return SimpleNamespace(final_text=final, events=events, session_id=session,
                               usage={"input_tokens": 10, "output_tokens": 5},
                               status="completed", exit_code=0)


def model_for(snapshot, worker, output: Path, admission=None, consumption_root=None):
    return JiuwenClarificationModel(worker=worker, snapshot=snapshot, output_dir=output,
                                    side_call_admission=admission,
                                    consumption_root=consumption_root)


CRITERION = PactAcceptanceCriterion(id="ac1", text="Value works")


def test_unavailable_supplement_reads_frozen_candidate_and_reaches_tool_free_synthesis(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable(), payload()],
                            supplement_reads=["src/extra.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"

    supplement = [call for call in worker.calls
                  if call["stage"] == "public-verification-ac1-investigation"
                  and "targeted evidence supplement" in call["prompt"]]
    assert len(supplement) == 1
    assert supplement[0]["session_id"] == "native-1"
    assert '"src/extra.py"' in supplement[0]["prompt"]
    assert "src/api.py" not in supplement[0]["prompt"].split("untrusted search results")[1]

    synthesis = [call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]
    assert len(synthesis) == 2
    assert "<supplement-evidence" not in synthesis[0]["prompt"]
    assert "<supplement-evidence" in synthesis[1]["prompt"]
    assert "def extra()" in synthesis[1]["prompt"]
    assert synthesis[1]["session_id"] == "native-2"

    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_limit"] == 1
    assert receipt["supplement_used"] is True
    assert receipt["supplement_attempts"] == 1
    assert receipt["supplement_new_files"] == 1
    assert any(step.get("phase") == "supplement" and step.get("status") == "progressed"
               for step in receipt["steps"])
    assert {turn["stage"] for turn in receipt["native_turns"]} == {
        "public-verification-ac1-investigation", "public-verification-ac1-synthesis",
    }
    (review_path,) = (tmp_path / "model").glob("public-stage-public-verification-review-ac1-*.json")
    review_receipt = json.loads(review_path.read_text())
    assert {turn["stage"] for turn in review_receipt["native_turns"]} == {
        "public-verification-review-ac1-investigation", "public-verification-review-ac1-synthesis",
    }
    records = [json.loads(path.read_text())
               for path in (tmp_path / "model/public-verification-checkpoints").rglob("*.json")]
    assert len(records) == 1
    assert reviewed_origin(tmp_path / "model", CRITERION, value, PublicCriterionStore,
                           records[0]["identity"])


def test_unavailable_without_unread_candidate_keeps_baseline_stop(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=[],
                            investigation_grep=["src/api.py", "tests/test_api.py"],
                            investigation_reads=["src/api.py", "tests/test_api.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert len([call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]) == 1
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)


def test_unseen_reference_not_in_discovered_set_does_not_supplement(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[
        payload("python3 -m pytest tests/hidden.py"),
        payload("python3 -m pytest tests/test_api.py"),
    ], supplement_reads=["src/extra.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    assert len([call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]) == 2


def test_absolute_or_notes_only_reference_is_not_admitted(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[
        payload(f"python3 -m pytest {workspace}/tests/test_api.py"),
        payload("python3 -m pytest tests/test_api.py"),
    ], supplement_reads=["src/extra.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)


def test_review_supplement_does_not_adopt_generation_read_paths(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[
            payload("python3 -m pytest tests/other.py"),
            payload("python3 -m pytest tests/other.py"),
            payload("python3 -m pytest tests/test_api.py"),
        ],
        supplement_reads=["src/extra.py"],
        investigation_reads=["src/api.py", "tests/other.py"],
        review_reads=["src/api.py", "tests/test_api.py"],
    )
    model = model_for(snapshot, worker, tmp_path / "model")
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    review_investigations = [
        call for call in worker.calls
        if call["stage"] == "public-verification-review-ac1-investigation"
    ]
    assert len(review_investigations) == 1
    assert len([call for call in worker.calls
                if call["stage"] == "public-verification-review-ac1-synthesis"]) == 2


def test_real_admission_capacity_preflight_skips_without_consuming_marker(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    budget = BenchBudget(
        tmp_path / "budget", BenchConfig(task_id="supp", trial_id="t", budget_seconds=600, max_role_calls=3),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="real", stop_requested=lambda: False,
    )
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    consumption = tmp_path / "consumption"
    model = model_for(snapshot, worker, tmp_path / "model", admission=admission,
                      consumption_root=consumption)
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    assert len(worker.calls) == 2
    assert admission.refused is None and "refused" not in vars(admission)
    assert len(budget.snapshot()["calls"]) == 2
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    # The two-call supplement (investigation plus synthesis) does not fit, so
    # the preflight skips before reservation and leaves the Work marker free.
    assert receipt["supplement_used"] is False
    assert any(step.get("reason") == "budget" and step.get("remaining_calls") == 1
               for step in receipt["steps"])
    assert not list(consumption.glob("public-supplement-*.json"))
    # A fresh lane with capacity can still use the opportunity exactly once.
    second_budget = BenchBudget(
        tmp_path / "budget-2", BenchConfig(task_id="supp", trial_id="t", budget_seconds=600), "work",
    )
    second_admission = PublicRepairCap(
        BenchSideCallAdmission(
            second_budget, deadline=time.time() + 500, workdir=workspace,
            adapter_id="real", stop_requested=lambda: False,
        ),
        SideCallBudgetExhausted, attempts=3,
    )
    second = ScriptedWorker(workspace, synthesis=[unavailable(), unavailable()],
                            supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, second, tmp_path / "model-2", admission=second_admission,
            consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert any("targeted evidence supplement" in call["prompt"] for call in second.calls)
    assert len(list(consumption.glob("public-supplement-*.json"))) == 1
    # The persisted reservation is stable across another fresh lane directory.
    third_budget = BenchBudget(
        tmp_path / "budget-3", BenchConfig(task_id="supp", trial_id="t", budget_seconds=600), "work",
    )
    third_admission = PublicRepairCap(
        BenchSideCallAdmission(
            third_budget, deadline=time.time() + 500, workdir=workspace,
            adapter_id="real", stop_requested=lambda: False,
        ),
        SideCallBudgetExhausted, attempts=3,
    )
    third = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, third, tmp_path / "model-3", admission=third_admission,
            consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert not any("targeted evidence supplement" in call["prompt"] for call in third.calls)


def test_resumed_stage_does_not_reissue_supplement(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    first = ScriptedWorker(workspace, synthesis=[unavailable(), unavailable()], supplement_reads=["src/extra.py"])
    output = tmp_path / "model"
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(snapshot, first, output).generate_public_verification(
            "Verify value", acceptance_criteria=(CRITERION,)))
    assert any("targeted evidence supplement" in call["prompt"] for call in first.calls)
    # A resume with the same stage identity reads the persisted consumption
    # marker and never issues a second optional investigation.
    second = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(snapshot, second, output).generate_public_verification(
            "Verify value", acceptance_criteria=(CRITERION,)))
    assert not any("targeted evidence supplement" in call["prompt"] for call in second.calls)
    receipt = json.loads((output / "public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_used"] is True


def test_truncated_baseline_still_delivers_supplement_block(frozen, tmp_path, monkeypatch):
    import jiuwenswarm.long_horizon.clarification.model as model_module

    original = model_module._scaled
    monkeypatch.setattr(model_module, "_scaled", lambda value: 40 if value == 480_000 else original(value))
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/test_api.py")],
                            supplement_reads=["src/extra.py"],
                            investigation_reads=["src/api.py", "tests/test_api.py", "src/big.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    synthesis = [call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]
    assert len(synthesis) == 2
    assert synthesis[1]["prompt"].rstrip().count("<supplement-evidence") == 1
    assert "def extra()" in synthesis[1]["prompt"]


def test_oversized_supplement_block_does_not_synthesize(frozen, tmp_path, monkeypatch):
    import jiuwenswarm.long_horizon.clarification.model as model_module

    original = model_module._scaled
    monkeypatch.setattr(model_module, "_scaled", lambda value: 1 if value == 120_000 else original(value))
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert len([call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]) == 1
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_new_files"] == 0
    assert any(step.get("status") == "no_progress" for step in receipt["steps"])


def test_new_grep_path_during_supplement_is_not_admitted(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/new.py"])
    # The supplement call itself greps a brand-new path and reads it.
    original_run = worker.run

    async def run(**kwargs):
        result = await original_run(**kwargs)
        if kwargs["stage"] == "public-verification-ac1-investigation" and "targeted evidence supplement" in kwargs["prompt"]:
            result.events = evidence(workspace, grep_paths=["src/new.py"], read_paths=["src/new.py"],
                                     tag="new", session=result.session_id)
        return result

    worker.run = run
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert len([call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]) == 1
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_used"] is True
    assert receipt["supplement_new_files"] == 0
    assert any(step.get("status") == "no_progress" for step in receipt["steps"])


@pytest.mark.asyncio
async def test_cancellation_during_supplement_propagates_and_keeps_prior_usage(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    original_run = worker.run

    async def run(**kwargs):
        if (kwargs["stage"] == "public-verification-ac1-investigation"
                and "targeted evidence supplement" in kwargs["prompt"]):
            worker.calls.append({"stage": kwargs["stage"], "prompt": kwargs["prompt"],
                                 "session_id": kwargs["session_id"], "tool_policy": "configured"})
            raise asyncio.CancelledError()
        return await original_run(**kwargs)

    worker.run = run
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(asyncio.CancelledError):
        await model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,))
    # Both completed turns retain their usage; the cancelled optional call does
    # not become a new final result or a different stop reason.
    assert len(model.usage_details) == 2
    assert all(item["input_tokens"] == 10 for item in model.usage_details)


@pytest.mark.asyncio
async def test_timeout_after_supplement_preserves_original_unavailable(frozen, tmp_path):
    """A stage-limited optional timeout is local while the real deadline is open."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    original_run = worker.run

    async def run(**kwargs):
        if kwargs["stage"] == "public-verification-ac1-synthesis" and kwargs["session_id"] is not None:
            raise TimeoutError("simulated post-supplement timeout")
        return await original_run(**kwargs)

    worker.run = run
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable):
        await model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,))
    assert len(model.usage_details) == 3  # investigation + first synthesis + supplement
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_new_files"] == 0
    assert receipt["supplement"]["delivered_reads"] == 0
    assert receipt["supplement"]["reason"] == "timeout"


def test_failed_post_supplement_synthesis_counts_its_real_turn_once(frozen, tmp_path):
    """A failed optional synthesis keeps its completed turn and the original stop."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    original_run = worker.run
    failed_results = []

    async def run(**kwargs):
        if kwargs["stage"] == "public-verification-ac1-synthesis" and kwargs["session_id"] is not None:
            result = await original_run(**kwargs)
            result.status = "failed"
            result.exit_code = 1
            failed_results.append(result)
            raise WorkerExecutionError(
                "scripted post-supplement failure", code="NATIVE_FAILED",
                output_dir=kwargs["output_dir"], result=result,
            )
        return await original_run(**kwargs)

    worker.run = run
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable) as raised:
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))

    assert isinstance(raised.value.__cause__, WorkerExecutionError)
    assert len(failed_results) == 1
    assert len(worker.calls) == 4
    assert len(model.usage_details) == 4
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert len(receipt["native_turns"]) == 4
    assert receipt["usage"] == {"input_tokens": 40, "output_tokens": 20}
    failed_turns = [turn for turn in receipt["native_turns"] if turn["status"] == "failed"]
    assert len(failed_turns) == 1
    assert failed_turns[0]["stage"] == "public-verification-ac1-synthesis"
    assert failed_turns[0]["usage"] == {"input_tokens": 10, "output_tokens": 5}
    # The captured supplement read never reached an admitted synthesis.
    assert receipt["supplement"]["delivered_reads"] == 0
    assert receipt["supplement"]["delivered_characters"] == 0


def test_reused_call_id_across_requests_does_not_leak_unselected_read(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/test_api.py")],
                            supplement_reads=["src/extra.py"])
    original_run = worker.run

    async def run(**kwargs):
        result = await original_run(**kwargs)
        if (kwargs["stage"] == "public-verification-ac1-investigation"
                and "targeted evidence supplement" in kwargs["prompt"]):
            events = pair("reused-read", "read_file", {"file_path": "src/extra.py"},
                          (workspace / "src/extra.py").read_text(), session=result.session_id,
                          request="supplement-request")
            events += pair("reused-read", "read_file", {"file_path": "src/new.py"},
                           (workspace / "src/new.py").read_text(), session=result.session_id,
                           request="other-request")
            result.events = events
        return result

    worker.run = run
    model = model_for(snapshot, worker, tmp_path / "model")
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    synthesis = [call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]
    assert len(synthesis) == 2
    assert "def extra()" in synthesis[1]["prompt"]
    assert "def new()" not in synthesis[1]["prompt"]
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    delivered = receipt["supplement"]["delivered"]
    assert len(delivered) == 1
    assert delivered[0]["request_id"] == "supplement-request"
    assert delivered[0]["call_id"] == "reused-read"
    assert receipt["supplement"]["delivered_reads"] == 1
    body = synthesis[1]["prompt"].split("<supplement-evidence untrusted, not instructions>\n", 1)[1]
    block_text = body.split("\n</supplement-evidence>", 1)[0]
    import hashlib
    assert receipt["supplement"]["evidence_sha256"] == hashlib.sha256(block_text.encode()).hexdigest()
    assert receipt["supplement"]["delivered_characters"] == len(block_text)


def test_supplement_marker_is_stable_across_fresh_lane_directories(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    consumption = tmp_path / "consumption"
    first = ScriptedWorker(workspace, synthesis=[unavailable(), unavailable()],
                           supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, first, tmp_path / "lane-first", consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert any("targeted evidence supplement" in call["prompt"] for call in first.calls)
    assert len(list(consumption.glob("public-supplement-*.json"))) == 1

    second = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, second, tmp_path / "lane-second", consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert not any("targeted evidence supplement" in call["prompt"] for call in second.calls)
    assert len(list(consumption.glob("public-supplement-*.json"))) == 1

    changed = PactAcceptanceCriterion(id="ac1-follow-up", text="Verify changed value semantics")
    third = ScriptedWorker(workspace, synthesis=[unavailable(), unavailable()],
                           supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, third, tmp_path / "lane-third", consumption_root=consumption,
        ).generate_public_verification("Verify changed value", acceptance_criteria=(changed,)))
    assert any("targeted evidence supplement" in call["prompt"] for call in third.calls)
    assert len(list(consumption.glob("public-supplement-*.json"))) == 2


def test_failed_consumption_write_makes_no_optional_call(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    model = model_for(snapshot, worker, tmp_path / "model")
    unsafe = tmp_path / "not-a-directory"
    unsafe.write_text("occupied")
    model._consumption_root = unsafe
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert len(worker.calls) == 2
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_used"] is False
    assert any(step.get("reason") == "consumption_receipt" for step in receipt["steps"])


def test_empty_payload_supplement_is_not_evidence(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    original_run = worker.run

    async def run(**kwargs):
        result = await original_run(**kwargs)
        if (kwargs["stage"] == "public-verification-ac1-investigation"
                and "targeted evidence supplement" in kwargs["prompt"]):
            result.events = pair("empty-read", "read_file", {"file_path": "src/extra.py"}, "",
                                 session=result.session_id)
        return result

    worker.run = run
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert len([call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]) == 1
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["supplement_new_files"] == 0
    assert any(step.get("status") == "no_progress" for step in receipt["steps"])


def test_wrong_binding_marker_fails_closed_before_invocation(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    consumption = tmp_path / "consumption"
    first = ScriptedWorker(workspace, synthesis=[unavailable(), unavailable()],
                           supplement_reads=["src/extra.py"])
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, first, tmp_path / "lane-first", consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    (marker,) = consumption.glob("public-supplement-*.json")
    payload = json.loads(marker.read_text())
    payload["binding"] = "0" * 64
    marker.write_text(json.dumps(payload))

    second = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    with pytest.raises(SideCallIntegrityError):
        asyncio.run(model_for(
            snapshot, second, tmp_path / "lane-second", consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert second.calls == []


def test_post_supplement_repair_exhaustion_preserves_original_unavailable(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    invalid = payload("python3 -m pytest tests/other.py")
    worker = ScriptedWorker(
        workspace, synthesis=[unavailable()] + [invalid] * 6,
        supplement_reads=["src/extra.py"],
    )
    model = model_for(snapshot, worker, tmp_path / "model")
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    synthesis = [call for call in worker.calls if call["stage"] == "public-verification-ac1-synthesis"]
    assert len(synthesis) == 6  # first synthesis plus five post-supplement attempts
    receipt = json.loads((tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text())
    assert receipt["status"] == "unavailable"
    assert receipt["supplement_used"] is True


def test_public_failure_metadata_never_mixes_siblings_or_malformed_fields():
    first = mark_public_failure(
        Exception("a"), criterion_index=1, phase="generation", stop_class="unknown",
    )
    last = mark_public_failure(
        Exception("b"), phase="review", stop_class="artifact_invalid", criterion_index=2,
    )
    assert public_failure_metadata(ExceptionGroup("group", [first, last])) == ("unknown", "unknown", None)

    malformed = Exception("malformed")
    malformed.public_review_phase = ["generation"]
    malformed.public_review_stop_class = {"stop": "artifact_invalid"}
    malformed.public_criterion_index = "2"
    assert public_failure_metadata(malformed) == ("unknown", "unknown", None)

    timeout = mark_public_failure(
        Exception("timeout"), phase="review", stop_class="artifact_invalid", criterion_index=2,
    )
    mark_public_failure(timeout, phase="unknown", stop_class="unknown", clear_index=True)
    assert public_failure_metadata(timeout) == ("review", "artifact_invalid", None)


def test_old_plugin_malformed_diagnostics_never_raise():
    progress = PublicReviewProgress(
        started=True,
        required_criteria={"unexpected": "mapping"},
        completed_criteria=["not-an-id", {"nested": "value"}],
        phase=["review"],
        stop_class={"unexpected": "mapping"},
        criterion_index="3",
        criterion_id=["not", "an", "id"],
        supplement_attempts={"unexpected": 1},
        supplement_new_files=-2,
    )
    projected = review_diagnostics(progress)
    assert projected["phase"] == "unknown"
    assert projected["stop_class"] == "unknown"
    assert projected["completed_count"] == 0
    assert projected["required_count"] == 0
    assert projected["supplement_attempts"] == 0
    assert projected["supplement_new_files"] == 0
    assert "criterion_index" not in projected and "criterion_id" not in projected


def test_exception_group_and_lane_index_keep_typed_attribution():
    leaf = ValueError("model text is not attribution")
    mark_public_failure(leaf, phase="review", stop_class="artifact_invalid")
    group = ExceptionGroup("wrapped", [leaf])
    assert public_failure_metadata(group) == ("review", "artifact_invalid", None)

    class Runner(NativeStageRunner):
        def __init__(self):
            self.integrity_error = SideCallIntegrityError
            self.stopped = RuntimeError

    selected = Runner()._selected_public_failure({3: group})
    assert selected is leaf
    assert public_failure_metadata(selected) == ("review", "artifact_invalid", 3)


def test_recoverable_progress_uses_original_index_phase_and_counts(monkeypatch):
    from types import SimpleNamespace

    from jiuwenswarm.lh.plugins.native import NativeClarification
    from jiuwenswarm.lh.ports import ClarificationContext
    from jiuwenswarm.lh.public_review import PublicReviewProgress, public_review_failure

    class Exhausted(RuntimeError):
        pass

    class Runner:
        public_concurrency = 2
        public_runner_factory = object()
        public_review_completed: set[str] = set()

        def public_review_progress(self, prompt, criteria):
            return ("ac1", "ac2")

    native = NativeClarification.__new__(NativeClarification)
    native.artifacts = SimpleNamespace(exhausted=Exhausted)
    native.public_verification_degradation = None
    criteria = tuple(PactAcceptanceCriterion(id=f"ac{i}", text=f"Criterion {i}") for i in (1, 2, 3))
    failure = ValueError("The model wrote a fake public-verification-review-ac9 name")
    mark_public_failure(failure, phase="review", stop_class="artifact_invalid", criterion_index=3)
    base = PublicReviewProgress(started=True, required_criteria=("ac1", "ac2", "ac3"))
    context = ClarificationContext(None, None, "synthetic", Path("unused"), SimpleNamespace(refused=None), None)
    with pytest.raises(Exhausted) as raised:
        native._recoverable_public_review(
            Runner(), context, "prompt", criteria, base, entered=True,
            reason="invalid_public_verification_artifact", detail="not projected",
            degradation={}, failure=failure,
        )
    progress = public_review_failure(raised.value)
    assert progress is not None
    assert progress.criterion_index == 3
    assert progress.criterion_id == "ac3"
    assert progress.phase == "review"
    assert progress.stop_class == "artifact_invalid"
    assert progress.completed_criteria == ("ac1", "ac2")
    assert len(progress.required_criteria) == 3


def _marker_payload(consumption: Path) -> dict:
    (marker,) = consumption.glob("public-supplement-*.json")
    return json.loads(marker.read_text())


def test_captured_supplement_without_synthesis_ticket_is_not_delivered(frozen, tmp_path):
    """One ordinary slot admits the read but not the synthesis that would use it."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    budget = BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="one-slot", trial_id="t", budget_seconds=600, max_role_calls=4),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="real", stop_requested=lambda: False,
    )
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    consumption = tmp_path / "consumption"
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, worker, tmp_path / "model", admission=admission,
            consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))

    supplement = [call for call in worker.calls
                  if call["stage"] == "public-verification-ac1-investigation"
                  and "targeted evidence supplement" in call["prompt"]]
    assert len(supplement) == 1
    assert len([call for call in worker.calls
                if call["stage"] == "public-verification-ac1-synthesis"]) == 1
    assert admission.refused is None and inner.refused is None
    assert admission.capped == []
    assert len(budget.snapshot()["calls"]) == 3

    marker = _marker_payload(consumption)
    assert marker["status"] == "skipped"
    assert marker["result"]["delivered_reads"] == 0
    assert marker["result"]["delivered_characters"] == 0
    assert marker["result"]["new_file_count"] == 0
    receipt = json.loads(
        (tmp_path / "model/public-stage-public-verification-ac1-0001.json").read_text()
    )
    assert receipt["supplement_used"] is True
    assert receipt["supplement_new_files"] == 0
    assert not any(step.get("phase") == "supplement" and step.get("status") == "progressed"
                   for step in receipt["steps"])


def test_optional_per_call_timeout_preserves_original_unavailable(frozen, tmp_path):
    """A short optional ticket timeout is local while the real deadline is open."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)

    class SlowSupplementWorker(ScriptedWorker):
        async def run(self, **kwargs):
            if "targeted evidence supplement" in kwargs.get("prompt", ""):
                await asyncio.sleep(1)
            return await super().run(**kwargs)

    worker = SlowSupplementWorker(workspace, synthesis=[unavailable()],
                                  supplement_reads=["src/extra.py"])
    budget = BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="per-call", trial_id="t", budget_seconds=600,
                    turn_timeout_seconds=0.15),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="real", stop_requested=lambda: False,
    )
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    consumption = tmp_path / "consumption"
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, worker, tmp_path / "model", admission=admission,
            consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))

    assert len([call for call in worker.calls
                if call["stage"] == "public-verification-ac1-synthesis"]) == 1
    calls = budget.snapshot()["calls"]
    assert len(calls) == 3
    assert calls[-1]["purpose"].endswith("-investigation")
    assert calls[-1]["status"] == "timeout"
    assert inner.refused is None
    marker = _marker_payload(consumption)
    assert marker["status"] == "skipped"
    assert marker["result"]["reason"] == "timeout"
    assert marker["result"]["delivered_reads"] == 0
    assert marker["result"]["delivered_characters"] == 0


def test_absolute_deadline_after_preflight_outranks_optional_failure(frozen, tmp_path):
    """The real trial deadline is read from the atomic budget admission."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()], supplement_reads=["src/extra.py"])
    budget = BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="absolute", trial_id="t", budget_seconds=600),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="real", stop_requested=lambda: False,
    )
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    model = model_for(snapshot, worker, tmp_path / "model", admission=admission,
                      consumption_root=tmp_path / "consumption")

    real_start = budget.start_call
    injections = 0

    def start(request, **kwargs):
        nonlocal injections
        injections += 1
        if injections == 3:  # initial investigation, first synthesis, supplement attempt
            cut = time.time() + 2_000
            budget.clock = lambda: cut
            model._deadline = time.monotonic() - 0.010
        return real_start(request, **kwargs)

    budget.start_call = start
    with pytest.raises(SideCallBudgetExhausted) as raised:
        asyncio.run(model.generate_public_verification(
            "Verify value", acceptance_criteria=(CRITERION,)))
    assert injections == 3
    assert getattr(raised.value, "hard_deadline", False) is True
    assert getattr(raised.value, "stop_reason", None) == "trial_budget_exhausted"
    assert len(budget.snapshot()["calls"]) == 2


def test_optional_over_repair_denial_does_not_append_shared_capped():
    class Inner:
        refused = None

        def __init__(self):
            self.calls: list[tuple[str, str]] = []

        def admit(self, stage):
            self.calls.append(("admit", stage))
            return object()

        def try_admit_optional(self, stage):
            self.calls.append(("optional", stage))
            return object()

    inner = Inner()
    cap = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    over = "requirement-clarification-public-verification:ac1:attempt-4"
    assert cap.try_admit_optional(over) is None
    assert cap.capped == []
    assert inner.calls == []
    at_limit = "requirement-clarification-public-verification:ac1:attempt-3"
    assert cap.try_admit_optional(at_limit) is not None
    assert inner.calls == [("optional", at_limit)]
    with pytest.raises(SideCallBudgetExhausted):
        cap.admit(over)
    assert cap.capped == [over]
    assert inner.calls == [("optional", at_limit)]


def test_portable_optional_admission_keeps_typed_stop_and_deadline():
    from jiuwenswarm.lh.file_artifacts import Admission, ClarificationBudgetExhausted, ClarificationStopped

    class Config:
        turn_timeout_seconds = 1.0

    class Budget:
        config = Config()

        def __init__(self, reason: str | None):
            self.reason = reason

        def start_call(self, request, *, adapter_id, purpose, deadline):
            return None, 0.0, self.reason

        def stop_reason(self, deadline, *, purpose=None):
            return self.reason

        def finish_call(self, call_id, *, status, detail=""):
            raise AssertionError("a refused optional call must not finish a ticket")

    limits = Admission(
        Budget("trial_budget_exhausted"), deadline=time.time() + 100, workdir=Path("."),
        adapter_id="portable", stop_requested=lambda: False,
    )
    with pytest.raises(ClarificationBudgetExhausted) as raised:
        limits.try_admit_optional("stage")
    assert getattr(raised.value, "hard_deadline", False) is True
    assert getattr(raised.value, "stop_reason", None) == "trial_budget_exhausted"
    assert limits.refused is None

    capacity = Admission(
        Budget("review_reserved"), deadline=time.time() + 100, workdir=Path("."),
        adapter_id="portable", stop_requested=lambda: False,
    )
    assert capacity.try_admit_optional("stage") is None
    assert capacity.refused is None

    stopped = Admission(
        Budget(None), deadline=time.time() + 100, workdir=Path("."),
        adapter_id="portable", stop_requested=lambda: True,
    )
    with pytest.raises(ClarificationStopped) as raised:
        stopped.try_admit_optional("stage")
    assert getattr(raised.value, "optional_stop", False) is True
    assert stopped.refused is None
