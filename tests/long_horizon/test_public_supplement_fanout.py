"""Parallel supplement lanes: offline scripted transport only.

Each case drives the real native model loop, stage receipts, consumption
markers and (where named) the real trial budget. Only the native worker and,
for the stop cases, a minimal admission are scripted.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from jiuwenswarm.long_horizon.clarification import capture_workspace, snapshot_workspace
from jiuwenswarm.long_horizon.clarification import model as clarification_model
from jiuwenswarm.long_horizon.clarification.budget import SideCallBudgetExhausted, SideCallIntegrityError
from jiuwenswarm.long_horizon.clarification.model import PublicEvidenceUnavailable, PublicSupplementGate
from jiuwenswarm.long_horizon.clarification.public_checkpoint import PublicCriterionStore
from jiuwenswarm.long_horizon.pact.long_horizon_evidence import BenchSideCallAdmission
from jiuwenswarm.lh.plugins.native import PublicRepairCap
from jiuwenswarm.lh.plugins.native_checkpoint import (
    NativeStageRunner,
    PlanningCheckpointError,
    _DeferredPublicCriterion,
    legacy_lane_proof,
    proof_matches,
    reviewed_origin,
)
from jiuwenswarm.pact_core.benchmark.budget import BenchBudget
from jiuwenswarm.pact_core.benchmark.types import BenchConfig
from test_public_typed_reference import (
    CRITERION,
    INVESTIGATION,
    ScriptedWorker,
    evidence,
    git,
    model_for,
    payload,
    receipt_for,
    supplement_steps,
    unavailable,
)

LANE_FILES = ("tests/a.py", "tests/b.py", "tests/c.py")


@pytest.fixture
def triple(tmp_path):
    """Three unread public candidates after a two-file investigation."""
    repo = tmp_path / "triple"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.name", "Fan-out Test")
    git(repo, "config", "user.email", "test@localhost")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/api.py").write_text("def value():\n    return 1\n")
    (repo / "tests/test_api.py").write_text("def test_value():\n    assert True\n")
    for path in LANE_FILES:
        name = Path(path).stem
        (repo / path).write_text(f"def test_{name}():\n    assert True\n" + "# pad\n" * 400)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "triple")
    return repo, capture_workspace(repo, tmp_path / "triple-s0")


class FanWorker(ScriptedWorker):
    """A lane reads the one file its prompt names; ``lane_hook`` may intervene."""

    def __init__(self, workspace, *, lane_files=LANE_FILES, lane_session=None, **kwargs):
        kwargs.setdefault("investigation_grep", ["src/api.py", "tests/test_api.py", *lane_files])
        kwargs.setdefault("investigation_reads", ["src/api.py", "tests/test_api.py"])
        super().__init__(workspace, **kwargs)
        self.lane_files = lane_files
        self.lane_session = lane_session
        self.lane_hook = None
        self.lane_calls: list[str] = []
        self.cancelled: list[str] = []

    async def run(self, *, stage, prompt, workspace, output_dir, **kwargs):
        if stage != INVESTIGATION or "parallel lane" not in prompt:
            return await super().run(stage=stage, prompt=prompt, workspace=workspace,
                                     output_dir=output_dir, **kwargs)
        target = next(path for path in self.lane_files if json.dumps([path]) in prompt)
        self.lane_calls.append(target)
        self.calls.append({"stage": stage, "prompt": prompt, "session_id": kwargs.get("session_id"),
                           "tool_policy": kwargs.get("tool_policy", "configured")})
        session = self.lane_session or f"lane-{target}"
        record = Path(output_dir)
        record.mkdir(parents=True, exist_ok=True)
        (record / "metadata.json").write_text(json.dumps({
            "stage": stage, "status": "completed", "session_id": session,
            "read_only": True, "tool_policy": "configured",
        }))
        (record / "terminal-result.json").write_text(json.dumps({"status": "completed", "session_id": session}))
        result = SimpleNamespace(
            final_text=f"lane notes for {target}",
            events=evidence(workspace, grep_paths=[], read_paths=[target],
                            tag=f"lane-{Path(target).stem}", session=session, request=session),
            session_id=session, usage={"input_tokens": 100, "output_tokens": 1},
            status="completed", exit_code=0,
        )
        if self.lane_hook is not None:
            try:
                await self.lane_hook(target, result)
            except asyncio.CancelledError:
                self.cancelled.append(target)
                raise
        return result


def run_model(snapshot, worker, output, admission=None):
    return asyncio.run(model_for(snapshot, worker, output, admission=admission)
                       .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))


def lane_turns(receipt):
    return receipt.get("supplement_lane_turns", [])


# -- r2 item 1: gather exception cleanup ---------------------------------------


def test_fatal_lane_cancels_siblings_and_keeps_finished_lane_usage(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    first_done = asyncio.Event()
    never = asyncio.Event()

    async def hook(target, result):
        if target == "tests/a.py":
            first_done.set()
            return
        if target == "tests/b.py":
            await first_done.wait()
            await asyncio.sleep(0)
            raise SideCallIntegrityError("frozen source changed during lane")
        await never.wait()

    worker.lane_hook = hook
    output = tmp_path / "model"
    with pytest.raises(SideCallIntegrityError) as raised:
        run_model(snapshot, worker, output)
    # The blocked sibling was cancelled and joined before the stage left.
    assert worker.cancelled == ["tests/c.py"]
    # The finished lane's real turn is in the failure usage and the receipt.
    lane_usage = [item for item in raised.value.usage_details if item.get("input_tokens") == 100]
    assert len(lane_usage) == 1
    receipt = receipt_for(output)
    assert receipt["status"] == "failed"
    assert [turn["sequence"] for turn in lane_turns(receipt)] == [
        turn["sequence"] for turn in lane_turns(receipt) if turn["status"] == "completed"
    ]
    assert len(lane_turns(receipt)) == 1


# -- r2 item 2: hard-stop classification ---------------------------------------


class Ticket:
    token = "ticket"
    timeout_seconds = 30.0


class WindowStopAdmission:
    """Uncapped admission whose window closes once a lane asks for a ticket."""

    role_call_limit_known = True
    role_call_limit = None

    def __init__(self):
        self.refused = None
        self.closed = False

    def admit(self, stage):
        return Ticket()

    def finish(self, ticket, *, status, detail=""):
        return None

    def try_admit_optional(self, stage):
        if "investigation" in stage:
            self.closed = True
            return None
        return Ticket()

    def raise_if_optional_stopped(self, stage):
        if self.closed:
            stop = SideCallBudgetExhausted(f"optional {stage} refused: window_budget_exhausted")
            stop.hard_deadline = True
            stop.stop_reason = "window_budget_exhausted"
            raise stop


def test_admission_window_stop_after_lanes_is_not_a_local_no_progress(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    output = tmp_path / "model"
    with pytest.raises(SideCallBudgetExhausted) as raised:
        run_model(snapshot, worker, output, admission=WindowStopAdmission())
    assert getattr(raised.value, "stop_reason", None) == "window_budget_exhausted"
    receipt = receipt_for(output)
    assert receipt["status"] == "suspended"
    assert receipt["supplement"]["reason"] == "hard_stop"


# -- r2 item 3: admission projection by actual lane count ----------------------


def budget_admission(tmp_path, limit):
    budget = BenchBudget(
        tmp_path / "budget",
        BenchConfig(task_id="fan", trial_id="t", budget_seconds=600, max_role_calls=limit),
        "work",
    )
    inner = BenchSideCallAdmission(
        budget, deadline=time.time() + 500, workdir=tmp_path,
        adapter_id="fan", stop_requested=lambda: False,
    )
    return budget, PublicRepairCap(inner, SideCallBudgetExhausted, attempts=3)


def fitting_limit(lanes: int, scratch: Path) -> int:
    """Smallest role limit whose projection fits ``lanes`` lanes, found on a fresh ledger."""
    for limit in range(4, 30):
        budget = BenchBudget(
            scratch / f"probe-{limit}",
            BenchConfig(task_id="fan", trial_id="t", budget_seconds=600, max_role_calls=limit),
            "work",
        )
        plan = ("clarification:public-verification-ac1-investigation",) * (2 + lanes) + (
            "clarification:public-verification-ac1-synthesis",
            "clarification:public-verification-review-ac1-investigation",
            "clarification:public-verification-review-ac1-synthesis",
        )
        projected = 0
        stop = None
        for purpose in plan:
            stop = budget._stop_reason(budget._read(), time.time() + 500, purpose=purpose,
                                       projected_calls=projected)
            if stop is not None:
                break
            projected += 1
        if stop is None:
            return limit
    raise AssertionError("no fitting limit")


def test_projection_narrows_width_so_the_synthesis_keeps_its_slot(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])
    limit = fitting_limit(2, tmp_path)
    _budget, admission = budget_admission(tmp_path, limit)
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output, admission=admission)
    assert value.status == "ready"
    # Width 3 does not fit; two lanes plus synthesis and both reviews do.
    assert sorted(worker.lane_calls) == ["tests/a.py", "tests/b.py"]
    receipt = receipt_for(output)
    assert [row["status"] for row in receipt["supplement"]["lanes"]] == ["captured", "captured"]


# -- r2 item 4: commit_delivery merges lane events -----------------------------


def test_delivered_lane_reads_are_backed_by_tool_calls(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/b.py")])
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output)
    assert value.status == "ready"
    receipt = receipt_for(output)
    read_paths = {call["path"] for call in receipt["tool_calls"] if call["name"] == "read_file"}
    assert set(LANE_FILES) <= set(receipt["inspected_paths"])
    assert set(LANE_FILES) <= read_paths
    delivered = receipt["supplement"]["delivered"]
    assert {row["session_id"] for row in delivered} == {f"lane-{path}" for path in LANE_FILES}


# -- r2 item 5: reason serialization and lane outcome classification ----------


def test_transport_error_reason_object_is_serialized_as_failed(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    async def hook(target, result):
        raise URLError(ConnectionResetError("reset by peer"))

    worker.lane_hook = hook
    output = tmp_path / "model"
    with pytest.raises(PublicEvidenceUnavailable):
        run_model(snapshot, worker, output)
    receipt = receipt_for(output)
    assert receipt["supplement"]["status"] == "failed"
    assert receipt["supplement"]["reason"] == "failed"
    rows = receipt["supplement"]["lanes"]
    assert {row["reason"] for row in rows} == {"failed"}
    assert {row["error_type"] for row in rows} == {"URLError"}


def test_all_capacity_refused_lanes_are_capacity_not_no_progress(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    class RefuseLanes(WindowStopAdmission):
        def try_admit_optional(self, stage):
            return None

    output = tmp_path / "model"
    with pytest.raises(PublicEvidenceUnavailable):
        run_model(snapshot, worker, output, admission=RefuseLanes())
    receipt = receipt_for(output)
    assert receipt["supplement"]["status"] == "skipped"
    assert receipt["supplement"]["reason"] == "capacity"
    assert worker.lane_calls == []


def test_marker_failure_after_capture_closes_as_skipped(triple, tmp_path, monkeypatch):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    real = clarification_model.atomic_write_owner_only_text

    def failing(path, text):
        if Path(path).name.startswith("public-supplement-") and '"status": "captured"' in text:
            raise OSError(28, "No space left on device")
        return real(path, text)

    monkeypatch.setattr(clarification_model, "atomic_write_owner_only_text", failing)
    output = tmp_path / "model"
    with pytest.raises(PublicEvidenceUnavailable):
        run_model(snapshot, worker, output)
    receipt = receipt_for(output)
    assert receipt["supplement"]["status"] == "skipped"
    assert receipt["supplement"]["new_file_count"] == 0
    assert receipt["supplement"]["delivered_reads"] == 0


# -- r2 item 6: multi-candidate PublicSupplementGate ---------------------------


def test_sibling_gated_multi_candidate_unavailable_carries_a_lane_gate(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    model = model_for(snapshot, worker, tmp_path / "model")
    model.bind_optional_supplement_guard(lambda: False)
    with pytest.raises(PublicEvidenceUnavailable) as raised:
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    gate = raised.value.public_supplement_gate
    assert type(gate) is PublicSupplementGate
    assert gate.lane_count == 3
    assert worker.lane_calls == []


def pending_gate_runner(snapshot):
    return SimpleNamespace(context=SimpleNamespace(snapshot=snapshot))


@pytest.mark.parametrize("lanes, accepted", [(1, True), (4, True), (0, False), (9, False), (True, False)])
def test_pending_gate_bounds_the_lane_count(triple, lanes, accepted):
    _, snapshot = triple
    child = object()
    criterion = SimpleNamespace(id="ac1")
    exc = PublicEvidenceUnavailable("x", stage="public-verification-ac1")
    exc.public_review_phase = "generation"
    exc.public_review_stop_class = "evidence_unavailable"
    exc.public_supplement_gate = PublicSupplementGate(
        criterion_id="ac1", phase="generation", stage="public-verification-ac1",
        snapshot_id=snapshot.snapshot_id, manifest_hash=snapshot.manifest_hash,
        child_token=id(child), lane_count=lanes,
    )
    phase = NativeStageRunner._public_pending_gate(pending_gate_runner(snapshot), exc, child, criterion)
    assert (phase == "generation") is accepted


def test_replay_projection_prices_the_gate_width(triple):
    _, snapshot = triple
    plans: list[tuple[str, ...]] = []

    class Admission:
        supports_following_optional_projection = True

        def optional_pair_stop(self, first, second, *, following_stages=()):
            plans.append((first, second, *following_stages))
            return None if len(plans[-1]) <= 8 else "role_budget_exhausted"

    class Runner(NativeStageRunner):
        def __init__(self):
            self.clock = time.time

        def guard(self):
            return None

        @property
        def active_deadline(self):
            return time.time() + 10_000

    exc = PublicEvidenceUnavailable("x")
    exc.public_supplement_gate = SimpleNamespace(lane_count=3)
    record = _DeferredPublicCriterion(
        criterion=None, child=SimpleNamespace(side_call_admission=Admission(), _deadline=time.monotonic() + 10_000),
        phase="generation", error=exc, epoch=0,
    )
    assert Runner()._replay_allowed(record) is True
    # 2 generation + 3 lanes + synthesis + 2 review = 8 fits on the first try.
    assert len(plans) == 1
    assert plans[0].count("public-verification-ac1-investigation") == 4
    plans.clear()
    exc.public_supplement_gate = SimpleNamespace(lane_count=4)
    assert Runner()._replay_allowed(record) is True
    assert [plan.count("public-verification-ac1-investigation") for plan in plans] == [5, 4]


# -- r2 item 7: per-candidate evidence trimming --------------------------------


def test_oversize_combination_keeps_the_lanes_that_fit(triple, tmp_path, monkeypatch):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    one_lane = len((workspace / "tests/a.py").read_text())
    # One lane's block fits; two together do not.
    monkeypatch.setattr(clarification_model, "_PUBLIC_SUPPLEMENT_EVIDENCE_LIMIT", one_lane * 3 // 2 + 1500)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output)
    assert value.status == "ready"
    receipt = receipt_for(output)
    rows = receipt["supplement"]["lanes"]
    assert [row["status"] for row in rows] == ["captured", "not_deliverable", "not_deliverable"]
    assert list(receipt["supplement"]["new_files"]) == ["tests/a.py"]


# -- r2 P1: lane provenance is independently verified -------------------------


def test_reviewed_origin_pins_the_delivered_lane_and_its_session(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/c.py")])
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output)
    (record,) = (output / "public-verification-checkpoints").rglob("*.json")
    identity = json.loads(record.read_text())["identity"]
    origin = reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)
    assert set(origin["lane_sessions"]) == {f"lane-{path}" for path in LANE_FILES}
    assert set(origin["lane_sessions"]) <= set(origin["sessions"])
    lane_paths = {ref["path"] for ref in origin["lane_references"]}
    assert len(lane_paths) == 6 and lane_paths <= {ref["path"] for ref in origin["references"]}

    # The lane's own call record is checked, not only the stage receipt's SHA.
    receipt = receipt_for(output)
    lane_dir = Path(lane_turns(receipt)[0]["output_dir"])
    metadata = json.loads((lane_dir / "metadata.json").read_text())
    metadata["read_only"] = False
    (lane_dir / "metadata.json").write_text(json.dumps(metadata))
    with pytest.raises(PlanningCheckpointError):
        reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)


def test_lane_reusing_a_stage_session_is_rejected(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    # Every lane claims the generation investigation's session id.
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")],
                       lane_session="native-1")
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output)
    (record,) = (output / "public-verification-checkpoints").rglob("*.json")
    identity = json.loads(record.read_text())["identity"]
    with pytest.raises(PlanningCheckpointError, match="not independent"):
        reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)


def test_pre_pinning_proof_still_matches_after_lane_reverification(triple, tmp_path):
    """A checkpoint proof saved by d9a52c065 had no lane keys; resume accepts it."""
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output)
    (record,) = (output / "public-verification-checkpoints").rglob("*.json")
    identity = json.loads(record.read_text())["identity"]
    current = reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)
    legacy = legacy_lane_proof(current)
    assert set(legacy) == {"native_root", "references", "sessions"}
    assert not set(current["lane_sessions"]) & set(legacy["sessions"])
    assert len(legacy["references"]) == len(current["references"]) - len(current["lane_references"])
    # A proof without lanes is unchanged by the projection.
    assert legacy_lane_proof(legacy) == legacy
    # Every reader accepts the legacy shape, never a lane proof that differs.
    assert proof_matches(current, legacy)
    tampered = {**current, "lane_sessions": ["other"]}
    assert not proof_matches(current, tampered)


def test_partial_reviewed_checks_apply_cross_criterion_separation(monkeypatch):
    criteria = (SimpleNamespace(id="ac1", text="a", model_dump=lambda mode: {"id": "ac1"}),
                SimpleNamespace(id="ac2", text="b", model_dump=lambda mode: {"id": "ac2"}))
    shared = {"native_root": "/r1", "references": [{"path": "/r1/x"}], "sessions": ["lane-s"]}
    other = {"native_root": "/r2", "references": [{"path": "/r2/x"}], "sessions": ["lane-s"]}

    class Runner(NativeStageRunner):
        def __init__(self):
            self.public_runner_factory = object()

        def _validated_public_value(self, prompt, full, criterion, proofs=None):
            proofs.append(shared if criterion.id == "ac1" else other)
            return SimpleNamespace(checks=[SimpleNamespace(command="true")])

    with pytest.raises(PlanningCheckpointError, match="share a native session"):
        Runner().reviewed_public_checks("p", criteria)


# -- r3 follow-ups -------------------------------------------------------------


def test_retry_with_spent_marker_does_not_claim_historical_lanes(triple, tmp_path):
    """A second attempt on a consumed marker completes from its own chain only."""
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    consumption = tmp_path / "consumption"
    first = FanWorker(workspace, synthesis=[unavailable(), "not json", "not json", "not json",
                                            "not json", "not json"])
    with pytest.raises(Exception):
        asyncio.run(model_for(snapshot, first, tmp_path / "first", consumption_root=consumption)
                    .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert first.lane_calls
    second = FanWorker(workspace, synthesis=[payload("python3 -m pytest tests/test_api.py")])
    output = tmp_path / "second"
    value, _usage = asyncio.run(model_for(snapshot, second, output, consumption_root=consumption)
                                .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert second.lane_calls == []
    receipt = receipt_for(output)
    assert not any(row.get("delivered") for row in receipt["supplement"].get("lanes", []))
    (record,) = (output / "public-verification-checkpoints").rglob("*.json")
    identity = json.loads(record.read_text())["identity"]
    assert reviewed_origin(output, CRITERION, value, PublicCriterionStore, identity)


def test_parent_cancellation_settles_lane_usage_in_the_receipt(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    started = asyncio.Event()
    never = asyncio.Event()

    async def hook(target, result):
        if target == "tests/a.py":
            return
        started.set()
        await never.wait()

    worker.lane_hook = hook
    output = tmp_path / "model"

    async def main():
        task = asyncio.create_task(model_for(snapshot, worker, output)
                                   .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
        await started.wait()
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as raised:
            await task
        return raised.value

    error = asyncio.run(main())
    assert sorted(worker.cancelled) == ["tests/b.py", "tests/c.py"]
    assert len([item for item in error.usage_details if item.get("input_tokens") == 100]) == 1
    receipt = receipt_for(output)
    assert receipt["status"] == "cancelled"
    assert len(lane_turns(receipt)) == 1


def test_ticketed_hard_deadline_keeps_its_type_through_the_call_wrapper(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    async def hook(target, result):
        stop = SideCallBudgetExhausted("window closed while the lane ran")
        stop.hard_deadline = True
        stop.stop_reason = "window_budget_exhausted"
        raise stop

    worker.lane_hook = hook

    class Uncapped(WindowStopAdmission):
        def try_admit_optional(self, stage):
            return Ticket()

    output = tmp_path / "model"
    with pytest.raises(SideCallBudgetExhausted) as raised:
        run_model(snapshot, worker, output, admission=Uncapped())
    assert getattr(raised.value, "stop_reason", None) == "window_budget_exhausted"


def test_projection_hard_deadline_is_not_a_capacity_skip(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    class Projecting(WindowStopAdmission):
        supports_following_optional_projection = True

        def optional_pair_stop(self, first, second, *, following_stages=()):
            return "window_budget_exhausted"

    output = tmp_path / "model"
    with pytest.raises(SideCallBudgetExhausted) as raised:
        run_model(snapshot, worker, output, admission=Projecting())
    assert raised.value.stop_reason == "window_budget_exhausted"
    assert worker.lane_calls == []


def test_replay_projection_hard_deadline_propagates():
    class Admission:
        supports_following_optional_projection = True

        def optional_pair_stop(self, first, second, *, following_stages=()):
            return "trial_budget_exhausted"

    class Runner(NativeStageRunner):
        def __init__(self):
            self.clock = time.time

        def guard(self):
            return None

        @property
        def active_deadline(self):
            return time.time() + 10_000

    exc = PublicEvidenceUnavailable("x")
    exc.public_supplement_gate = SimpleNamespace(lane_count=2)
    record = _DeferredPublicCriterion(
        criterion=None, child=SimpleNamespace(side_call_admission=Admission(), _deadline=time.monotonic() + 10_000),
        phase="review", error=exc, epoch=0,
    )
    with pytest.raises(SideCallBudgetExhausted):
        Runner()._replay_allowed(record)


def test_delivered_lane_read_survives_the_tool_call_window(triple, tmp_path, monkeypatch):
    monkeypatch.setattr(clarification_model, "_PUBLIC_SUPPLEMENT_EVIDENCE_LIMIT", 10_000_000)
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])

    async def hook(target, result):
        if target == "tests/b.py":
            # 110 extra reads of the lane's own file push a.py past 100 calls.
            for index in range(110):
                result.events += evidence(workspace, grep_paths=[], read_paths=[target],
                                          tag=f"extra-{index}", session=result.session_id,
                                          request=result.session_id)[2:]

    worker.lane_hook = hook
    output = tmp_path / "model"
    value, _usage = run_model(snapshot, worker, output)
    receipt = receipt_for(output)
    assert [row["status"] for row in receipt["supplement"]["lanes"]] == ["captured"] * 3
    read_paths = {call["path"] for call in receipt["tool_calls"] if call["name"] == "read_file"}
    assert "tests/a.py" in read_paths


def test_integrity_error_outranks_a_budget_stop_seen_first(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    gate = asyncio.Event()

    async def hook(target, result):
        if target == "tests/a.py":
            stop = SideCallBudgetExhausted("window closed")
            stop.hard_deadline = True
            stop.stop_reason = "window_budget_exhausted"
            gate.set()
            raise stop
        if target == "tests/b.py":
            await gate.wait()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                pass
            raise SideCallIntegrityError("frozen source changed")
        await asyncio.Event().wait()

    worker.lane_hook = hook
    output = tmp_path / "model"
    with pytest.raises(SideCallIntegrityError):
        run_model(snapshot, worker, output)


def test_ledger_finish_failure_keeps_the_lane_turn_in_usage(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    class FinishFails(WindowStopAdmission):
        def try_admit_optional(self, stage):
            return Ticket()

        def finish(self, ticket, *, status, detail=""):
            if status == "completed" and getattr(ticket, "lane", False):
                raise OSError("ledger write failed")

        def raise_if_optional_stopped(self, stage):
            return None

    class LaneTicket(Ticket):
        lane = True

    admission = FinishFails()
    admission.try_admit_optional = lambda stage: LaneTicket() if "investigation" in stage else Ticket()
    output = tmp_path / "model"
    with pytest.raises(PublicEvidenceUnavailable):
        run_model(snapshot, worker, output, admission=admission)
    receipt = receipt_for(output)
    # Each lane's real turn is still counted although its ledger close failed.
    assert len(lane_turns(receipt)) == 3
    assert receipt["usage"]["input_tokens"] >= 300


# -- r5 follow-ups -------------------------------------------------------------


def test_owner_stop_outranks_a_sibling_native_interrupt(triple, tmp_path):
    from jiuwenswarm.long_horizon.clarification.budget import SideCallInterrupted
    from jiuwenswarm.long_horizon.pact.long_horizon_evidence import ClarificationStopped

    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    gate = asyncio.Event()

    async def hook(target, result):
        if target == "tests/a.py":
            stop = ClarificationStopped("owner stop")
            stop.optional_stop = True
            gate.set()
            raise stop
        await gate.wait()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            pass
        raise SideCallInterrupted("native turn cancelled")

    worker.lane_hook = hook

    class Uncapped(WindowStopAdmission):
        def try_admit_optional(self, stage):
            return Ticket()

        def raise_if_optional_stopped(self, stage):
            return None

    with pytest.raises(ClarificationStopped):
        run_model(snapshot, worker, tmp_path / "model", admission=Uncapped())


def test_ledger_failure_never_masks_a_lane_integrity_error(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])

    async def hook(target, result):
        if target == "tests/b.py":
            raise SideCallIntegrityError("tool event session mismatch")

    worker.lane_hook = hook

    class FinishFails(WindowStopAdmission):
        def try_admit_optional(self, stage):
            return Ticket()

        def raise_if_optional_stopped(self, stage):
            return None

        def finish(self, ticket, *, status, detail=""):
            if detail == "SideCallIntegrityError":
                raise OSError("ledger write failed")

    with pytest.raises(SideCallIntegrityError):
        run_model(snapshot, worker, tmp_path / "model", admission=FinishFails())


def test_second_cancellation_during_the_join_still_settles(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])
    failed = asyncio.Event()
    draining = asyncio.Event()
    release = asyncio.Event()

    async def hook(target, result):
        if target == "tests/a.py":
            return
        if target == "tests/b.py":
            await asyncio.sleep(0.01)
            failed.set()
            raise SideCallIntegrityError("lane failed")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # A slow cleanup keeps the join open while the parent is cancelled.
            draining.set()
            await release.wait()
            raise

    worker.lane_hook = hook
    output = tmp_path / "model"

    async def main():
        task = asyncio.create_task(model_for(snapshot, worker, output)
                                   .generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
        await draining.wait()
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError) as raised:
            await task
        return raised.value

    error = asyncio.run(main())
    assert len([item for item in error.usage_details if item.get("input_tokens") == 100]) == 1
    receipt = receipt_for(output)
    assert receipt["status"] == "cancelled"


@pytest.mark.parametrize("pair_only", [False, True])
def test_single_lane_projection_hard_deadline_propagates(triple, tmp_path, pair_only):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    files = ("tests/a.py",) if not pair_only else LANE_FILES
    worker = FanWorker(workspace, synthesis=[unavailable()], lane_files=files,
                       supplement_reads=["tests/a.py"])

    class Projecting(WindowStopAdmission):
        supports_following_optional_projection = not pair_only

        def optional_pair_stop(self, first, second, *, following_stages=()):
            return "window_budget_exhausted"

        def raise_if_optional_stopped(self, stage):
            return None

    with pytest.raises(SideCallBudgetExhausted) as raised:
        run_model(snapshot, worker, tmp_path / "model", admission=Projecting())
    assert raised.value.stop_reason == "window_budget_exhausted"


# -- r6 follow-ups -------------------------------------------------------------


class _UncappedTickets(WindowStopAdmission):
    def try_admit_optional(self, stage):
        return Ticket()

    def raise_if_optional_stopped(self, stage):
        return None


def test_ledger_failure_after_a_successful_call_is_not_swallowed(triple, tmp_path):
    """A ledger error whose own context is internal still fails a completed call."""
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[payload()])

    class FinishFails(_UncappedTickets):
        def finish(self, ticket, *, status, detail=""):
            try:
                raise BlockingIOError("ledger lock busy")
            except BlockingIOError:
                raise RuntimeError("ledger state is inconsistent")

    with pytest.raises(RuntimeError, match="ledger state"):
        run_model(snapshot, worker, tmp_path / "model", admission=FinishFails())


def test_contract_error_from_finish_is_not_hidden_by_a_local_lane_timeout(triple, tmp_path):
    from jiuwenswarm.long_horizon.clarification.model import RuntimeContractError

    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])

    async def hook(target, result):
        if target == "tests/b.py":
            raise TimeoutError("lane turn timed out")

    worker.lane_hook = hook

    class FinishFails(_UncappedTickets):
        def finish(self, ticket, *, status, detail=""):
            if status == "timeout":
                raise RuntimeContractError("ledger contract broken")

    with pytest.raises(RuntimeContractError):
        run_model(snapshot, worker, tmp_path / "model", admission=FinishFails())


@pytest.mark.parametrize("lanes", [("tests/a.py",), LANE_FILES])
def test_unhashable_projection_value_keeps_the_old_capacity_path(triple, tmp_path, lanes):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()], lane_files=lanes)

    class Odd(_UncappedTickets):
        supports_following_optional_projection = True

        def optional_pair_stop(self, first, second, *, following_stages=()):
            return ["review_reserved"]

    with pytest.raises(PublicEvidenceUnavailable):
        run_model(snapshot, worker, tmp_path / "model", admission=Odd())
    assert worker.lane_calls == []


# -- r7 follow-ups -------------------------------------------------------------


class _FinishOSError(_UncappedTickets):
    """Every ledger close after a failed lane call fails with OSError."""

    def finish(self, ticket, *, status, detail=""):
        if status != "completed":
            raise OSError("ledger write failed")


def test_lane_contract_error_is_not_masked_by_a_ledger_failure(triple, tmp_path):
    from jiuwenswarm.long_horizon.clarification.model import RuntimeContractError

    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])

    async def hook(target, result):
        if target == "tests/b.py":
            raise RuntimeContractError("lane broke the runtime contract")

    worker.lane_hook = hook
    with pytest.raises(RuntimeContractError):
        run_model(snapshot, worker, tmp_path / "model", admission=_FinishOSError())


def test_model_deadline_without_a_flag_is_not_masked_by_a_ledger_failure(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    async def hook(target, result):
        # An unflagged budget stop, as the model's own deadline path raises.
        raise SideCallBudgetExhausted("public-verification-ac1-investigation phase deadline exhausted")

    worker.lane_hook = hook
    model = model_for(snapshot, worker, tmp_path / "model", admission=_FinishOSError())
    model._deadline = time.monotonic() + 10_000
    original = model._call_unbudgeted

    async def expiring(stage, prompt, **kwargs):
        if "parallel lane" in prompt:
            # The lane returns only after the model's absolute deadline.
            model._deadline = time.monotonic() - 1
        return await original(stage, prompt, **kwargs)

    model._call_unbudgeted = expiring
    with pytest.raises(SideCallBudgetExhausted):
        asyncio.run(model.generate_public_verification("Verify value", acceptance_criteria=(CRITERION,)))
    assert receipt_for(tmp_path / "model")["status"] == "suspended"


def test_timed_out_lane_usage_is_kept_when_the_ledger_fails(triple, tmp_path):
    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable(), payload("python3 -m pytest tests/a.py")])

    async def hook(target, result):
        if target == "tests/b.py":
            timeout = TimeoutError("lane turn timed out")
            timeout.result = result
            raise timeout

    worker.lane_hook = hook
    # The ledger failure is local to that optional lane; the stage goes on.
    value, usage = run_model(snapshot, worker, tmp_path / "model", admission=_FinishOSError())
    assert value.status == "ready"
    receipt = receipt_for(tmp_path / "model")
    # All three lane turns, including the timed-out one, are in usage.
    assert len(lane_turns(receipt)) == 3
    assert sum(turn["usage"]["input_tokens"] for turn in lane_turns(receipt)) == 300
    assert receipt["usage"]["input_tokens"] >= 300


def test_str_enum_hard_deadline_propagates_from_both_projections(triple, tmp_path):
    from enum import Enum

    class Stop(str, Enum):
        WINDOW = "window_budget_exhausted"

    _, snapshot = triple
    workspace = snapshot_workspace(snapshot)
    worker = FanWorker(workspace, synthesis=[unavailable()])

    class Projecting(_UncappedTickets):
        supports_following_optional_projection = True

        def optional_pair_stop(self, first, second, *, following_stages=()):
            return Stop.WINDOW

    with pytest.raises(SideCallBudgetExhausted):
        run_model(snapshot, worker, tmp_path / "model", admission=Projecting())

    class Runner(NativeStageRunner):
        def __init__(self):
            self.clock = time.time

        def guard(self):
            return None

        @property
        def active_deadline(self):
            return time.time() + 10_000

    exc = PublicEvidenceUnavailable("x")
    exc.public_supplement_gate = SimpleNamespace(lane_count=2)
    record = _DeferredPublicCriterion(
        criterion=None, child=SimpleNamespace(side_call_admission=Projecting(), _deadline=time.monotonic() + 10_000),
        phase="generation", error=exc, epoch=0,
    )
    with pytest.raises(SideCallBudgetExhausted):
        Runner()._replay_allowed(record)
