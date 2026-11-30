"""Typed unread-reference supplement: offline scripted transport only.

These tests exercise the real stage receipts, consumption markers, admission
wrappers and model loop. Only the native worker is scripted; no provider,
benchmark, task data or grade is consulted.
"""

from __future__ import annotations

import asyncio
import errno
import inspect
import json
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwenswarm.long_horizon.clarification import (
    JiuwenClarificationModel,
    capture_workspace,
    snapshot_workspace,
)
from jiuwenswarm.long_horizon.clarification.budget import SideCallBudgetExhausted
from jiuwenswarm.long_horizon.clarification.model import PublicEvidenceUnavailable
from jiuwenswarm.long_horizon.clarification.public_checkpoint import PublicCriterionStore
from jiuwenswarm.long_horizon.clarification.types import PactAcceptanceCriterion
from jiuwenswarm.long_horizon.worker import WorkerExecutionError
from jiuwenswarm.lh.plugins.native import PublicRepairCap
from jiuwenswarm.lh.plugins.native_checkpoint import reviewed_origin
from jiuwenswarm.long_horizon.pact.long_horizon_evidence import BenchSideCallAdmission
from jiuwenswarm.pact_core.benchmark.budget import BenchBudget
from jiuwenswarm.pact_core.benchmark.types import BenchConfig

STAGE = "public-verification-ac1"
SYNTHESIS = STAGE + "-synthesis"
INVESTIGATION = STAGE + "-investigation"
CRITERION = PactAcceptanceCriterion(id="ac1", text="Value works")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def frozen(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Typed Reference Test")
    git(repo, "config", "user.email", "test@localhost")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/api.py").write_text("def value():\n    return 1\n")
    (repo / "src/extra.py").write_text("def extra():\n    return 2\n")
    (repo / "src/injected_only.py").write_text("BODY = 'not a grep file field'\n")
    (repo / "src/attempted.py").write_text("ATTEMPTED = True\n")
    (repo / "tests/test_api.py").write_text("def test_value():\n    assert True\n")
    (repo / "tests/other.py").write_text("def test_other():\n    assert True\n")
    for index in range(10):
        (repo / f"tests/c{index:02d}.py").write_text(f"def test_c{index:02d}():\n    assert True\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo, capture_workspace(repo, tmp_path / "s0")


def pair(call_id: str, name: str, arguments: dict, result: object, *, session: str,
         request: str, success: bool = True) -> list[dict]:
    shared = {"schema_version": "0.1", "type": "event", "request_id": request, "session_id": session}
    return [
        {**shared, "sequence": 1, "event_type": "chat.tool_call", "payload": {
            "tool_call": {"tool_call_id": call_id, "name": name, "arguments": arguments}}},
        {**shared, "sequence": 2, "event_type": "chat.tool_result", "payload": {
            "tool_result": {"tool_call_id": call_id, "tool_name": name, "result": result,
                            "success": success}}},
    ]


def evidence(workspace: Path, *, grep_paths: list[str], read_paths: list[str],
             failed_reads: list[str] | None = None, grep_result: str | None = None,
             tag: str = "1", session: str = "native-1", request: str = "r1") -> list[dict]:
    result = grep_result if grep_result is not None else "\n".join(
        f"{path}:1:needle" for path in grep_paths
    )
    events = pair("grep-" + tag, "grep", {"pattern": "value", "path": "."}, result,
                  session=session, request=request)
    for index, path in enumerate(read_paths, 1):
        events += pair(f"read-{tag}-{index}", "read_file", {"file_path": path},
                       (workspace / path).read_text(), session=session, request=request)
    for index, path in enumerate(failed_reads or (), 1):
        events += pair(f"failed-read-{tag}-{index}", "read_file", {"file_path": path},
                       "permission denied", session=session, request=request, success=False)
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
        self, workspace: Path, *, synthesis: list[dict | str],
        supplement_reads: list[str] | None = None,
        investigation_grep: list[str] | None = None,
        investigation_reads: list[str] | None = None,
        grep_result: str | None = None,
        failed_reads: list[str] | None = None,
    ):
        self.workspace = workspace
        self.synthesis = list(synthesis)
        self.supplement_reads = supplement_reads or ["tests/other.py"]
        self.investigation_grep = investigation_grep or ["src/api.py", "tests/other.py"]
        self.investigation_reads = investigation_reads or ["src/api.py", "tests/test_api.py"]
        self.grep_result = grep_result
        self.failed_reads = failed_reads or []
        self.calls: list[dict] = []
        self.synthesis_answers: list[str] = []
        self.fail_supplement_with: BaseException | None = None

    async def run(self, *, stage, prompt, workspace, output_dir, read_only=False, schema=None,
                  timeout_seconds=None, session_id=None, tool_policy="configured"):
        self.calls.append({"stage": stage, "prompt": prompt, "session_id": session_id,
                           "tool_policy": tool_policy})
        session = session_id or f"native-{len(self.calls)}"
        supplement = "targeted evidence supplement" in prompt
        if self.fail_supplement_with is not None and supplement:
            failure = self.fail_supplement_with
            self.fail_supplement_with = None
            failure.result = SimpleNamespace(
                final_text="failed supplement notes",
                events=evidence(workspace, grep_paths=[], read_paths=self.supplement_reads,
                                tag="failed-supp", session=session, request="failed-supp"),
                session_id=session,
                usage={"input_tokens": 40, "output_tokens": 20},
                status="failed", exit_code=1,
            )
            raise failure
        if stage == INVESTIGATION:
            if supplement:
                events = evidence(workspace, grep_paths=[], read_paths=self.supplement_reads,
                                  tag="supp", session=session, request="supp")
            else:
                events = evidence(workspace, grep_paths=self.investigation_grep,
                                  read_paths=self.investigation_reads,
                                  failed_reads=self.failed_reads,
                                  grep_result=self.grep_result,
                                  session=session, request="first")
            final = "supplement notes" if supplement else "evidence notes"
        elif stage == "public-verification-review-ac1-investigation":
            events = evidence(workspace, grep_paths=["src/api.py", "tests/test_api.py"],
                              read_paths=["src/api.py", "tests/test_api.py"],
                              tag="review", session=session, request="review")
            final = "review notes"
        else:
            events = []
            item = self.synthesis.pop(0) if self.synthesis else payload()
            if isinstance(item, str):
                final = item
                self.synthesis_answers.append(item)
            else:
                final = json.dumps(item)
                self.synthesis_answers.append(json.dumps(item))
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


def receipt_for(output: Path, stage: str = STAGE) -> dict:
    return json.loads((output / f"public-stage-{stage}-0001.json").read_text())


def synthesis_steps(receipt: dict) -> list[dict]:
    return [step for step in receipt["steps"] if step.get("phase") == "synthesis"]


def supplement_steps(receipt: dict) -> list[dict]:
    return [step for step in receipt["steps"] if step.get("phase") == "supplement"]


def test_typed_unread_supplement_accepts_and_retains_original_rejection(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"),
                   payload("python3 -m pytest tests/other.py")],
        supplement_reads=["tests/other.py"],
    )
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output)
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"

    supplement_calls = [call for call in worker.calls if "targeted evidence supplement" in call["prompt"]]
    assert len(supplement_calls) == 1
    assert supplement_calls[0]["stage"] == INVESTIGATION

    receipt = receipt_for(output)
    steps = synthesis_steps(receipt)
    assert [step["attempt"] for step in steps] == [1, 2]
    assert steps[0]["status"] == "rejected"
    assert "tests/other.py" in steps[0]["unread_paths"]
    assert steps[1]["status"] == "accepted"
    assert receipt["supplement_used"] is True
    assert receipt["supplement_new_files"] == 1

    rejected = list(output.glob(f"rejected-{SYNTHESIS}-*.json"))
    assert len(rejected) == 1
    saved = json.loads(rejected[0].read_text())
    assert saved["attempt"] == 1
    assert "tests/other.py" in saved["unread_paths"]
    assert saved["final_text"] == worker.synthesis_answers[0]

    supplement = supplement_steps(receipt)
    assert any(step["status"] == "captured" and isinstance(step.get("sequence"), int)
               for step in supplement)
    assert receipt["supplement"]["delivered_reads"] == 1


def test_typed_unread_honest_unavailable_stops_without_further_calls(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"), unavailable()],
        supplement_reads=["tests/other.py"],
    )
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output)
    with pytest.raises(PublicEvidenceUnavailable) as raised:
        asyncio.run(model.generate_public_verification(
            "Verify value", acceptance_criteria=(CRITERION,)))
    assert raised.value.__cause__ is not raised.value
    assert worker.synthesis_answers == [
        json.dumps(payload("python3 -m pytest tests/other.py")),
        json.dumps(unavailable()),
    ]
    assert len([call for call in worker.calls if call["stage"] == SYNTHESIS]) == 2
    assert not any("-review-" in call["stage"] for call in worker.calls)

    receipt = receipt_for(output)
    assert receipt["status"] == "unavailable"
    assert [step["status"] for step in synthesis_steps(receipt)] == ["rejected", "unavailable"]
    assert receipt["supplement_used"] is True
    assert receipt["supplement_new_files"] == 1
    assert len(receipt["native_turns"]) == 4
    assert len(model.usage_details) == 4


def test_unavailable_pair_preflight_keeps_the_last_slot_available(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    consumption = tmp_path / "consumption"
    first_worker = ScriptedWorker(workspace, synthesis=[unavailable()],
                                  supplement_reads=["tests/other.py"])
    first_budget = BenchBudget(
        tmp_path / "budget-first",
        BenchConfig(task_id="pair", trial_id="t", budget_seconds=600, max_role_calls=3),
        "work",
    )
    first_inner = BenchSideCallAdmission(
        first_budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="pair", stop_requested=lambda: False,
    )
    first_admission = PublicRepairCap(first_inner, SideCallBudgetExhausted, attempts=3)
    first_output = tmp_path / "model-first"
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, first_worker, first_output, admission=first_admission,
            consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert not any("targeted evidence supplement" in call["prompt"]
                   for call in first_worker.calls)
    assert first_inner.refused is None
    assert len(first_budget.snapshot()["calls"]) == 2
    assert not list(consumption.glob("public-supplement-*.json"))
    first_receipt = receipt_for(first_output)
    assert first_receipt["supplement_used"] is False
    capacity_step = next(step for step in supplement_steps(first_receipt)
                         if step.get("reason") == "capacity")
    assert capacity_step["remaining_calls"] == 1
    assert capacity_step["pair_stop"] == "review_reserved"

    # The skipped pair did not consume the immutable opportunity: a later lane
    # with real pair capacity still receives the single supplement.
    second_worker = ScriptedWorker(
        workspace,
        synthesis=[unavailable(), payload("python3 -m pytest tests/test_api.py")],
        supplement_reads=["tests/other.py"],
    )
    second_output = tmp_path / "model-second"
    value, _ = asyncio.run(model_for(
        snapshot, second_worker, second_output, consumption_root=consumption,
    ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    assert len([call for call in second_worker.calls
                if "targeted evidence supplement" in call["prompt"]]) == 1
    assert len(list(consumption.glob("public-supplement-*.json"))) == 1


def test_same_capacity_without_candidates_never_touches_optional_work(frozen, tmp_path):
    """Absent candidates skip before any optional directory or hard-stop probe."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"),
                   payload("python3 -m pytest tests/test_api.py")],
        # tests/other.py is referenced but never discovered, so no candidate
        # exists and there is no optional work to reserve or persist.
        investigation_grep=["src/api.py", "tests/test_api.py"],
    )
    budget = BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="no-candidate", trial_id="t", budget_seconds=600,
                    max_role_calls=4),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="no-candidate", stop_requested=lambda: False,
    )
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    consumption = tmp_path / "consumption"
    output = tmp_path / "model"
    with pytest.raises(SideCallBudgetExhausted):
        asyncio.run(model_for(
            snapshot, worker, output, admission=admission,
            consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert len([call for call in worker.calls if call["stage"] == SYNTHESIS]) == 2
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    assert len(budget.snapshot()["calls"]) == 3
    assert not consumption.exists()
    generation = receipt_for(output)
    assert generation["status"] == "completed"
    assert generation["supplement_used"] is False
    reasons = [step.get("reason") for step in supplement_steps(generation)]
    assert reasons and all(reason == "no_candidate" for reason in reasons)


def test_typed_unread_capacity_skip_leaves_the_mandatory_repair_available(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py")],
        supplement_reads=["tests/other.py"],
    )
    budget = BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="typed", trial_id="t", budget_seconds=600, max_role_calls=4),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=workspace,
        adapter_id="typed", stop_requested=lambda: False,
    )
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    consumption = tmp_path / "consumption"
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output, admission=admission,
                      consumption_root=consumption)
    with pytest.raises(SideCallBudgetExhausted):
        asyncio.run(model.generate_public_verification(
            "Verify value", acceptance_criteria=(CRITERION,)))
    assert inner.refused == "review_reserved"
    assert admission.refused == "review_reserved"
    assert len(budget.snapshot()["calls"]) == 3
    # The pair preflight skipped before the marker, so the mandatory original
    # repair turn received the third call instead of an optional supplement.
    synthesis_calls = [call for call in worker.calls if call["stage"] == SYNTHESIS]
    assert len(synthesis_calls) == 2
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)

    generation = receipt_for(output)
    assert generation["status"] == "completed"
    assert generation["supplement_used"] is False
    assert generation["supplement_new_files"] == 0
    assert not list(consumption.glob("public-supplement-*.json"))
    capacity_step = next(step for step in supplement_steps(generation)
                         if step.get("reason") == "capacity")
    assert capacity_step["remaining_calls"] == 2
    assert capacity_step["pair_stop"] == "review_reserved"
    review = json.loads(next(output.glob(
        "public-stage-public-verification-review-ac1-*.json")).read_text())
    assert review["status"] == "suspended"


def test_typed_unread_repair_exhaustion_retains_terminal_rejection(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py")] + ["{malformed"] * 5,
        supplement_reads=["tests/other.py"],
    )
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output)
    with pytest.raises(SideCallBudgetExhausted):
        asyncio.run(model.generate_public_verification(
            "Verify value", acceptance_criteria=(CRITERION,)))
    synthesis_calls = [call for call in worker.calls if call["stage"] == SYNTHESIS]
    assert len(synthesis_calls) == 6
    rejected = sorted(output.glob(f"rejected-{SYNTHESIS}-*.json"))
    assert len(rejected) == 6
    attempts = [json.loads(path.read_text())["attempt"] for path in rejected]
    assert attempts == [1, 2, 3, 4, 5, 6]
    last = json.loads(rejected[-1].read_text())
    assert last["final_text"] == "{malformed"
    first = json.loads(rejected[0].read_text())
    assert "tests/other.py" in first["unread_paths"]

    receipt = receipt_for(output)
    assert receipt["status"] == "suspended"
    assert [step["status"] for step in synthesis_steps(receipt)] == ["rejected"] * 6
    assert len(receipt["native_turns"]) == 8


def test_failed_supplement_worker_usage_is_counted_once(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"),
                   payload("python3 -m pytest tests/test_api.py")],
        supplement_reads=["tests/other.py"],
    )
    failure = RuntimeError("offline supplement worker failure")
    worker.fail_supplement_with = failure
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output)
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"

    receipt = receipt_for(output)
    assert receipt["supplement"]["status"] == "failed"
    assert receipt["supplement"]["delivered_reads"] == 0
    # first investigation, first synthesis and repair synthesis are completed;
    # the failed supplement remains separate audit data.
    assert [turn["status"] for turn in receipt["native_turns"]] == ["completed"] * 3
    (failed,) = receipt["failed_turns"]
    assert failed["usage"] == {"input_tokens": 40, "output_tokens": 20}
    attempts = [*receipt["native_turns"], failed]
    turn_usage = {
        "input_tokens": sum(turn["usage"]["input_tokens"] for turn in attempts),
        "output_tokens": sum(turn["usage"]["output_tokens"] for turn in attempts),
    }
    assert receipt["usage"] == turn_usage == {"input_tokens": 70, "output_tokens": 35}

    (record,) = (output / "public-verification-checkpoints").rglob("*.json")
    identity = json.loads(record.read_text())["identity"]
    origin = reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)
    assert origin["references"]


def test_failed_optional_investigation_is_audited_outside_completed_provenance(frozen, tmp_path):
    """A real FAILED native turn stays traceable without breaking reviewed_origin."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"),
                   payload("python3 -m pytest tests/test_api.py")],
        supplement_reads=["tests/other.py"],
    )
    original_run = worker.run

    async def run(**kwargs):
        result = await original_run(**kwargs)
        if (kwargs["stage"] == INVESTIGATION
                and "targeted evidence supplement" in kwargs["prompt"]):
            result.status = "failed"
            result.exit_code = 1
            record = Path(kwargs["output_dir"])
            for name in ("metadata.json", "terminal-result.json"):
                value = json.loads((record / name).read_text())
                value["status"] = "failed"
                (record / name).write_text(json.dumps(value))
            raise WorkerExecutionError("scripted native supplement failure", code="NATIVE_FAILED",
                                       output_dir=record, result=result)
        return result

    worker.run = run
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output)
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"

    receipt = receipt_for(output)
    assert receipt["status"] == "completed"
    assert [turn["status"] for turn in receipt["native_turns"]] == ["completed"] * 3
    assert [turn["stage"] for turn in receipt["native_turns"]] == [
        INVESTIGATION, SYNTHESIS, SYNTHESIS,
    ]
    (failed,) = receipt["failed_turns"]
    assert failed["status"] == "failed"
    assert failed["stage"] == INVESTIGATION
    attempts = [*receipt["native_turns"], failed]
    assert sorted(turn["sequence"] for turn in attempts) == [1, 2, 3, 4]
    generation_calls = [call for call in worker.calls
                        if not call["stage"].startswith("public-verification-review-")]
    assert len(attempts) == len(generation_calls) == 4
    assert receipt["usage"] == {"input_tokens": 40, "output_tokens": 20}
    assert json.loads((Path(failed["output_dir"]) / "metadata.json").read_text())["status"] == "failed"
    # The failed attempt's read never becomes inspected/delivered provenance.
    assert "tests/other.py" not in receipt["inspected_paths"]
    assert not any(call["name"] == "read_file" and call["path"] == "tests/other.py"
                   for call in receipt["tool_calls"])
    assert receipt["supplement_new_files"] == 0
    assert receipt["supplement"]["delivered_reads"] == 0

    (record,) = (output / "public-verification-checkpoints").rglob("*.json")
    identity = json.loads(record.read_text())["identity"]
    origin = reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)
    assert origin["references"]


def test_optional_failure_marker_does_not_leak_into_later_stage(frozen, tmp_path):
    """A reused result id must not move a later successful turn into failed_turns."""
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"),
                   payload("python3 -m pytest tests/test_api.py"),
                   payload("python3 -m pytest tests/test_api.py")],
        supplement_reads=["tests/other.py"],
    )
    original_run = worker.run
    failed_result = None

    async def run(**kwargs):
        nonlocal failed_result
        result = await original_run(**kwargs)
        if (kwargs["stage"] == INVESTIGATION
                and "targeted evidence supplement" in kwargs["prompt"]):
            result.status = "failed"
            result.exit_code = 1
            failed_result = result
            record = Path(kwargs["output_dir"])
            for name in ("metadata.json", "terminal-result.json"):
                value = json.loads((record / name).read_text())
                value["status"] = "failed"
                (record / name).write_text(json.dumps(value))
            raise WorkerExecutionError(
                "scripted native supplement failure", code="NATIVE_FAILED",
                output_dir=record, result=result,
            )
        if (kwargs["stage"] == "public-verification-review-ac1-synthesis"
                and failed_result is not None):
            # Simulate CPython reusing the released optional result's id by
            # returning the exact same object for a later successful stage.
            failed_result.final_text = json.dumps(payload("python3 -m pytest tests/test_api.py"))
            failed_result.events = []
            failed_result.status = "completed"
            failed_result.exit_code = 0
            failed_result.session_id = "review-synthesis-reused"
            return failed_result
        return result

    worker.run = run
    output = tmp_path / "model"
    model = model_for(snapshot, worker, output)
    value, _ = asyncio.run(model.generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"

    generation = receipt_for(output)
    assert [turn["status"] for turn in generation["native_turns"]] == ["completed"] * 3
    (failed,) = generation["failed_turns"]
    assert failed["status"] == "failed"
    assert failed["stage"] == INVESTIGATION

    review = json.loads(next(
        output.glob("public-stage-public-verification-review-ac1-*.json"),
    ).read_text())
    assert review["status"] == "completed"
    assert "failed_turns" not in review
    assert [turn["status"] for turn in review["native_turns"]] == ["completed"] * 2


def test_marker_enospc_is_not_published_and_resume_can_consume(frozen, tmp_path, monkeypatch):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    consumption = tmp_path / "consumption"
    real_fdopen = os.fdopen
    faults = {"count": 0}

    def faulty_fdopen(descriptor, *args, **kwargs):
        stream = real_fdopen(descriptor, *args, **kwargs)
        if faults["count"] or not any(frame.function == "reserve_marker" for frame in inspect.stack()):
            return stream

        class FailingStream:
            def __enter__(self):
                stream.__enter__()
                return self

            def __exit__(self, *exc_info):
                return stream.__exit__(*exc_info)

            def write(self, _data):
                faults["count"] += 1
                raise OSError(errno.ENOSPC, "offline exhausted disk")

            def __getattr__(self, name):
                return getattr(stream, name)

        return FailingStream()

    monkeypatch.setattr(os, "fdopen", faulty_fdopen)
    first = ScriptedWorker(workspace, synthesis=[unavailable()],
                           supplement_reads=["tests/other.py"])
    first_output = tmp_path / "model-first"
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(
            snapshot, first, first_output, consumption_root=consumption,
        ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert faults["count"] == 1
    assert not list(consumption.glob("public-supplement-*.json"))
    assert not any("targeted evidence supplement" in call["prompt"] for call in first.calls)

    second = ScriptedWorker(
        workspace,
        synthesis=[unavailable(), payload("python3 -m pytest tests/other.py")],
        supplement_reads=["tests/other.py"],
    )
    second_output = tmp_path / "model-second"
    value, _ = asyncio.run(model_for(
        snapshot, second, second_output, consumption_root=consumption,
    ).generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    assert len([call for call in second.calls
                if "targeted evidence supplement" in call["prompt"]]) == 1
    markers = list(consumption.glob("public-supplement-*.json"))
    assert len(markers) == 1
    marker = json.loads(markers[0].read_text())
    assert marker["status"] == "progressed"
    assert marker["result"]["delivered_reads"] == 1


def test_grep_hit_body_cannot_inject_candidate_paths(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[unavailable(), payload("python3 -m pytest tests/other.py")],
        supplement_reads=["tests/other.py"],
        investigation_grep=["tests/other.py", "src/api.py"],
        grep_result=(
            "src/api.py:1:also mentions tests/injected_only.py and src/extra.py\n"
            "tests/other.py:1:def test_other():"
        ),
    )
    output = tmp_path / "model"
    value, _ = asyncio.run(model_for(snapshot, worker, output).generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    supplement = [call for call in worker.calls if "targeted evidence supplement" in call["prompt"]]
    assert len(supplement) == 1
    assert "tests/other.py" in supplement[0]["prompt"]
    assert "tests/injected_only.py" not in supplement[0]["prompt"]
    assert "src/extra.py" not in supplement[0]["prompt"]
    receipt = receipt_for(output)
    assert receipt["supplement"]["candidates"] == ["tests/other.py"]


def test_typed_reference_after_candidate_eight_is_selected(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    discovered = [f"tests/c{index:02d}.py" for index in range(10)]
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/c09.py"),
                   payload("python3 -m pytest tests/c09.py")],
        supplement_reads=["tests/c09.py"],
        investigation_grep=discovered + ["src/api.py"],
    )
    output = tmp_path / "model"
    value, _ = asyncio.run(model_for(snapshot, worker, output).generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    supplement = [call for call in worker.calls if "targeted evidence supplement" in call["prompt"]]
    assert len(supplement) == 1
    assert "tests/c09.py" in supplement[0]["prompt"]
    receipt = receipt_for(output)
    assert receipt["supplement"]["candidates"] == ["tests/c09.py"]
    assert receipt["supplement_new_files"] == 1


def test_attempted_read_is_excluded_from_candidates(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(
        workspace,
        synthesis=[unavailable(), payload("python3 -m pytest tests/other.py")],
        supplement_reads=["tests/other.py"],
        investigation_grep=["src/attempted.py", "tests/other.py", "src/api.py"],
        failed_reads=["src/attempted.py"],
    )
    output = tmp_path / "model"
    value, _ = asyncio.run(model_for(snapshot, worker, output).generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    supplement = [call for call in worker.calls if "targeted evidence supplement" in call["prompt"]]
    assert len(supplement) == 1
    assert "tests/other.py" in supplement[0]["prompt"]
    assert "src/attempted.py" not in supplement[0]["prompt"]
    receipt = receipt_for(output)
    assert receipt["supplement"]["candidates"] == ["tests/other.py"]


def test_untyped_reference_without_candidate_keeps_mandatory_repair(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    # tests/other.py is referenced but never discovered by a paired grep.
    worker = ScriptedWorker(
        workspace,
        synthesis=[payload("python3 -m pytest tests/other.py"),
                   payload("python3 -m pytest tests/test_api.py")],
        investigation_grep=["src/api.py"],
    )
    output = tmp_path / "model"
    value, _ = asyncio.run(model_for(snapshot, worker, output).generate_public_verification(
        "Verify value", acceptance_criteria=(CRITERION,)))
    assert value.status == "ready"
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    receipt = receipt_for(output)
    assert [step["status"] for step in synthesis_steps(receipt)] == ["rejected", "accepted"]
    assert receipt["supplement_used"] is False


def test_optional_stop_is_not_swallowed_as_a_quiet_skip(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()],
                            supplement_reads=["tests/other.py"])

    class Ticket:
        token = "ticket"
        timeout_seconds = 30.0

    class StoppingAdmission:
        # Deliberately uncapped; the stop is injected after admission.
        role_call_limit_known = True
        role_call_limit = None

        def __init__(self):
            self.refused = None
            self.admitted: list[str] = []

        def admit(self, stage):
            self.admitted.append(stage)
            return Ticket()

        def finish(self, ticket, *, status, detail=""):
            return None

        def try_admit_optional(self, stage):
            stop = RuntimeError("invocation stopped before optional call")
            stop.optional_stop = True
            raise stop

    admission = StoppingAdmission()
    output = tmp_path / "model"
    with pytest.raises(RuntimeError) as raised:
        asyncio.run(model_for(snapshot, worker, output, admission=admission)
                    .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert getattr(raised.value, "optional_stop", False) is True
    assert len(worker.calls) == 2
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)


def test_repair_cap_without_inner_optional_support_does_not_consume_marker(frozen, tmp_path):
    _, snapshot = frozen
    workspace = snapshot_workspace(snapshot)
    worker = ScriptedWorker(workspace, synthesis=[unavailable()],
                            supplement_reads=["tests/other.py"])

    class Ticket:
        token = "ticket"
        timeout_seconds = 30.0

    class MandatoryOnlyAdmission:
        def __init__(self):
            self.refused = None
            self.admitted: list[str] = []

        def admit(self, stage):
            self.admitted.append(stage)
            return Ticket()

        def finish(self, ticket, *, status, detail=""):
            return None

    inner = MandatoryOnlyAdmission()
    admission = PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)
    consumption = tmp_path / "consumption"
    output = tmp_path / "model"
    with pytest.raises(PublicEvidenceUnavailable):
        asyncio.run(model_for(snapshot, worker, output, admission=admission,
                              consumption_root=consumption)
                    .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert not any("targeted evidence supplement" in call["prompt"] for call in worker.calls)
    assert not list(consumption.glob("public-supplement-*.json"))
    receipt = receipt_for(output)
    assert receipt["supplement_used"] is False
    assert any(step.get("reason") == "optional_admission_unsupported"
               for step in supplement_steps(receipt))
