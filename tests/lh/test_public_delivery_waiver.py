# Copyright (c) 2026 Chrys. All rights reserved.

"""A delivery-workflow criterion without a public check no longer blocks the full review.

The Goal Contract classifies each criterion before any candidate exists. Only a
``delivery_workflow`` criterion whose own review proves, with a typed
``unavailable`` result, that no public check can be written is waived; the
review is complete once every other criterion has its reviewed check. A
behavior criterion keeps the all-or-nothing rule, and a contract written before
the classification existed is all behavior.

The runner cases use the real plugin, admission, native model, stage receipts
and checkpoints with a scripted worker (see ``test_public_independent_criteria``).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip(
    "jiuwenswarm",
    reason="native Jiuwen tests require the reviewed Jiuwen source on PYTHONPATH",
)

from jiuwenswarm.long_horizon.clarification import prompts, types
from jiuwenswarm.long_horizon.clarification.model import PublicEvidenceUnavailable
from jiuwenswarm.pact_core.runtime import RuntimeContractError

from jiuwenswarm.lh.public_review import (
    PublicReviewProgress,
    current_public_review,
    public_failure_metadata,
    public_review_failure,
    review_diagnostics,
    sanitize_review_diagnostics,
)
from jiuwenswarm.lh.suite import validate_pair, waived_public_review
from test_public_independent_criteria import (
    EventWorker,
    ORDINARY,
    failed_call_event,
    failed_review,
    reason_for,
    resumed,
    reviewed_keys,
    stages,
    started,
    unavailable_rows,
)
from test_public_pending_sibling import PROMPT, Arm, _assert_joined


@pytest.fixture(autouse=True)
def _single_candidate_supplement(monkeypatch):
    from jiuwenswarm.long_horizon.clarification import model as clarification_model

    monkeypatch.setattr(clarification_model, "_PUBLIC_SUPPLEMENT_FANOUT", 1)


def criteria(count: int, *, delivery: tuple[int, ...] = (), kind: bool = True) -> tuple:
    """``ac1``..``acN``; the positions in ``delivery`` are delivery-workflow criteria."""
    return tuple(
        types.PactAcceptanceCriterion(
            id=f"ac{index}",
            text=f"Criterion {index}",
            **({"kind": "delivery_workflow"} if kind and index in delivery else {}),
        )
        for index in range(1, count + 1)
    )


async def prepared(tmp_path, git_repo_factory, worker, count, *, delivery=(), limit=None, kind=True) -> Arm:
    arm = await Arm(tmp_path, git_repo_factory, count=count, limit=limit, worker=worker).prepare()
    arm.criteria = criteria(count, delivery=delivery, kind=kind)
    return arm


def pair_of(arm: Arm) -> SimpleNamespace:
    goal = types.PactGoalContract(
        schema="pact-runtime/goal-contract/v1", goal=PROMPT, acceptance_criteria=list(arm.criteria), non_goals=[],
    )
    plan = types.PactInitialPlan(
        schema="pact-runtime/initial-plan/v1",
        constraints=[],
        missions=[{
            "id": "m1", "objective": PROMPT, "target_ac_ids": [criterion.id for criterion in arm.criteria],
            "dependencies": [], "verification_intent": "Check every criterion",
        }],
    )
    return SimpleNamespace(goal_contract=goal, initial_plan=plan)


async def bounded_review(arm: Arm):
    return await asyncio.wait_for(
        arm.plugin._bounded_public_verification(
            arm.runner, arm.context, arm.admission, SimpleNamespace(rendered=PROMPT), SimpleNamespace(delta=""),
            pair_of(arm),
        ),
        20,
    )


# -- the Goal Contract classification ----------------------------------------------------------------


def test_kind_defaults_to_behavior_and_only_a_delivery_kind_is_written():
    old = {"id": "ac1", "text": "Criterion 1"}
    criterion = types.PactAcceptanceCriterion.model_validate(old, strict=True)
    assert criterion.kind == "behavior"
    # A contract written before the field existed keeps its exact bytes, so its
    # prompts, public identities and checkpoint keys are unchanged.
    assert criterion.model_dump(mode="json") == old
    assert criterion.model_dump_json() == json.dumps(old, separators=(",", ":"))
    explicit = types.PactAcceptanceCriterion(id="ac1", text="Criterion 1", kind="behavior")
    assert explicit.model_dump(mode="json") == old
    delivery = types.PactAcceptanceCriterion(id="ac2", text="Commit on a new branch", kind="delivery_workflow")
    assert delivery.model_dump(mode="json") == {"id": "ac2", "text": "Commit on a new branch", "kind": "delivery_workflow"}
    goal = types.PactGoalContract.model_validate(
        {"schema": "pact-runtime/goal-contract/v1", "goal": "g", "acceptance_criteria": [old, delivery.model_dump()],
         "non_goals": []},
        strict=True,
    )
    assert [item.kind for item in goal.acceptance_criteria] == ["behavior", "delivery_workflow"]
    with pytest.raises(ValueError):
        types.PactAcceptanceCriterion.model_validate({"id": "ac1", "text": "t", "kind": "unverifiable"})


BASELINE_DELIVERY_SENTENCES = (
    "Preserve explicit delivery obligations and restrictions on the final\n"
    "artifact even when a long feature specification follows them. Do not silently replace artifact delivery with code\n"
    "changes or tests."
)
# Wording that would promise that someone performs the delivery action.
PROMISES = (
    "carried out by the delivery step", "carried out after acceptance", "after acceptance", "delivery step will",
    "the controller commits", "the harness commits", "will be committed", "will be pushed", "is performed by",
    "will create the branch", "handled by the delivery",
)


@pytest.mark.parametrize(
    "text",
    [prompts.pact_goal_contract_instructions(),
     types.PactAcceptanceCriterion.model_fields["kind"].description],
    ids=["goal-contract-instructions", "kind-field-description"],
)
def test_both_classification_texts_draw_the_git_feature_boundary_and_promise_nothing(text):
    assert types.CRITERION_KIND_RULE in text
    for phrase in (
        "Use delivery_workflow only for a version-control action the user asks to be taken while delivering this work",
        "which no public check of the candidate can observe",
        "Git functionality the task asks the product itself to implement is behavior",
        "creating a commit at runtime", "listing or querying branches", "generating a commit message", "parsing refs",
        "a file that must be added, must not be modified, or no new dependency",
    ):
        assert phrase in text
    lowered = text.lower()
    assert not [phrase for phrase in PROMISES if phrase in lowered]


def test_goal_contract_instructions_keep_the_delivery_obligation_verbatim():
    text = prompts.pact_goal_contract_instructions()
    # Plan 1 drops delivery requirements from the contract; this plan keeps them as criteria.
    assert BASELINE_DELIVERY_SENTENCES in text
    schema = types.PactGoalContract.model_json_schema()
    kind = schema["$defs"]["PactAcceptanceCriterion"]["properties"]["kind"]
    assert kind["enum"] == ["behavior", "delivery_workflow"] and kind["default"] == "behavior"
    assert kind["description"] == types.CRITERION_KIND_RULE
    assert "kind" not in schema["$defs"]["PactAcceptanceCriterion"]["required"]


# -- the suite boundary ------------------------------------------------------------------------------


def suite_value(*, delivery_kind: str | None = "delivery_workflow", waived=None, status="ready", checks=None,
                complete=True) -> dict:
    behavior = {"id": "behavior", "text": "The greeting is hello."}
    branch = {"id": "branch", "text": "Commit everything on a new branch from main."}
    if delivery_kind is not None:
        branch["kind"] = delivery_kind
    verification = {
        "status": status,
        "reason": "reviewed",
        "checks": [{"id": "ac1-check1", "command": "python3 -c 'assert 1'", "target_ac_ids": ["behavior"],
                    "rationale": "r"}] if checks is None else checks,
    }
    if complete:
        verification["requires_complete_review"] = True
    if waived is not None:
        verification["waived_criteria"] = waived
    return {
        "goal_contract": {"schema": "pact-runtime/goal-contract/v1", "goal": "g",
                          "acceptance_criteria": [behavior, branch], "non_goals": []},
        "initial_plan": {"schema": "pact-runtime/initial-plan/v1", "constraints": [], "missions": [
            {"id": "m1", "objective": "o", "target_ac_ids": ["behavior", "branch"], "dependencies": [],
             "verification_intent": "v"}]},
        "public_verification": verification,
    }


WAIVED_BRANCH = [{"criterion_index": 2, "criterion_id": "branch", "phase": "generation", "reason": "detached"}]


def test_bound_pair_keeps_the_delivery_kind_and_accepts_its_waiver():
    pair = validate_pair(suite_value(waived=WAIVED_BRANCH))
    assert pair["goal_contract"]["acceptance_criteria"] == [
        {"id": "behavior", "text": "The greeting is hello."},
        {"id": "branch", "text": "Commit everything on a new branch from main.", "kind": "delivery_workflow"},
    ]
    # Validating the normalized pair again (the generic plugin, binding) is stable.
    assert validate_pair(pair) == pair
    assert waived_public_review({**pair, "public_verification": pair["public_verification"]}) == PublicReviewProgress(
        started=True, completed_criteria=("behavior",), required_criteria=("behavior", "branch"),
        waived_criteria=("branch",),
    )


def test_payload_without_waivers_still_needs_every_criterion():
    with pytest.raises(RuntimeContractError, match="cover exactly"):
        validate_pair(suite_value())
    assert waived_public_review(validate_pair(suite_value(checks=[
        {"id": f"ac{i}-check1", "command": "python3 -c 'assert 1'", "target_ac_ids": [name], "rationale": "r"}
        for i, name in ((1, "behavior"), (2, "branch"))
    ]))) is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        # Only the Goal Contract's own classification makes a criterion waivable.
        ({"delivery_kind": "behavior"}, "only a delivery_workflow"),
        ({"delivery_kind": None}, "only a delivery_workflow"),
        ({"waived": [{"criterion_index": 1, "criterion_id": "behavior"}]}, "only a delivery_workflow"),
        ({"waived": [{"criterion_index": 2, "criterion_id": "behavior"}]}, "only a delivery_workflow"),
        ({"waived": [{"criterion_index": 3, "criterion_id": "branch"}]}, "invalid waived"),
        ({"waived": [{"criterion_index": True, "criterion_id": "branch"}]}, "invalid waived"),
        ({"waived": [WAIVED_BRANCH[0], WAIVED_BRANCH[0]]}, "invalid waived"),
        ({"waived": []}, "invalid waived"),
        ({"waived": "branch"}, "invalid waived"),
        # Only a complete mandatory review waives.
        ({"complete": False}, "only a complete"),
        ({"status": "unavailable", "checks": []}, "only a complete"),
        ({"delivery_kind": "unverifiable"}, "kind must be"),
    ],
)
def test_a_waiver_the_contract_does_not_support_is_refused(changes, message):
    value = suite_value(**{"waived": WAIVED_BRANCH, **changes})
    with pytest.raises(RuntimeContractError, match=message):
        validate_pair(value)


def test_at_least_one_criterion_stays_reviewed():
    value = suite_value(checks=[], waived=WAIVED_BRANCH)
    value["goal_contract"]["acceptance_criteria"] = value["goal_contract"]["acceptance_criteria"][1:]
    value["initial_plan"]["missions"][0]["target_ac_ids"] = ["branch"]
    value["public_verification"]["waived_criteria"] = [{"criterion_index": 1, "criterion_id": "branch"}]
    with pytest.raises(RuntimeContractError, match="invalid waived"):
        validate_pair(value)


# -- the closed lh.finished block and the recovery receipt ------------------------------------------


def test_finished_block_counts_waived_criteria_apart_and_keeps_original_ordinals():
    progress = PublicReviewProgress(
        started=True, reason="public_evidence_unavailable", phase="generation", stop_class="evidence_unavailable",
        completed_criteria=("ac1", "ac3"), required_criteria=("ac1", "ac2", "ac3", "ac4", "ac5"),
        waived_criteria=("ac5",), criterion_index=4, supplement_decision="unavailable",
    )
    block = review_diagnostics(progress)
    assert (block["completed_count"], block["required_count"]) == (2, 4)
    assert (block["waived_count"], block["waived_criteria"], block["criterion_index"]) == (1, [5], 4)
    assert sanitize_review_diagnostics(block) == block
    receipt = progress.receipt()
    assert (receipt["completed_count"], receipt["required_count"]) == (2, 4)
    assert (receipt["waived_criteria"], receipt["waived_count"]) == (["ac5"], 1)
    # A waived ordinal is never the failing criterion.
    assert "criterion_index" not in review_diagnostics(PublicReviewProgress(
        started=True, required_criteria=("ac1", "ac2"), waived_criteria=("ac2",), criterion_index=2,
    ))


def test_finished_block_and_receipt_keep_their_shape_without_a_waiver():
    progress = PublicReviewProgress(
        started=True, reason="public_evidence_unavailable", completed_criteria=("ac1",),
        required_criteria=("ac1", "ac2"), criterion_index=2,
    )
    block = review_diagnostics(progress)
    assert "waived_count" not in block and "waived_criteria" not in block
    assert (block["completed_count"], block["required_count"], block["criterion_index"]) == (1, 2, 2)
    receipt = progress.receipt()
    assert "waived_count" not in receipt and "waived_criteria" not in receipt
    assert (receipt["completed_count"], receipt["required_count"]) == (1, 2)


@pytest.mark.parametrize(
    "waived",
    [
        {"waived_count": 2, "waived_criteria": [5]},
        {"waived_count": 1, "waived_criteria": [9]},
        {"waived_count": 2, "waived_criteria": [5, 5]},
        {"waived_count": 2, "waived_criteria": [5, 3]},
        {"waived_count": 1, "waived_criteria": [True]},
        {"waived_count": 1, "waived_criteria": "5"},
        {"waived_count": 0, "waived_criteria": []},
    ],
)
def test_untrusted_waived_ordinals_are_dropped_unless_well_formed(waived):
    block = {"schema": "jiuwenswarm/public-review-diagnostics/v1", "available": True, "required_count": 4,
             "completed_count": 4, **waived}
    sanitized = sanitize_review_diagnostics(block)
    assert "waived_count" not in sanitized and "waived_criteria" not in sanitized


# -- the review --------------------------------------------------------------------------------------


@pytest.mark.parametrize("lanes", [1, 4])
@pytest.mark.parametrize("phase", ["generation", "review"])
def test_unavailable_delivery_criterion_is_waived_and_the_review_completes(tmp_path, git_repo_factory, lanes, phase):
    async def main():
        worker = EventWorker(tmp_path, gaps={"ac4": phase})
        arm = await prepared(tmp_path, git_repo_factory, worker, 4, delivery=(4,))
        arm.runner.public_concurrency = lanes
        value, _ = await asyncio.wait_for(arm.run(), 20)
        assert value.status == "ready"
        assert sorted({check.target_ac_ids[0] for check in value.checks}) == ["ac1", "ac2", "ac3"]
        assert all(not check.id.startswith("ac4-") for check in value.checks)
        assert arm.runner.public_review_waived == (
            {"criterion_index": 4, "criterion_id": "ac4", "phase": phase, "reason": reason_for("ac4")},
        )
        assert arm.runner.public_review_completed == {"ac1", "ac2", "ac3"}
        # The closed gap is recorded like any other, for a later invocation.
        assert set(unavailable_rows(arm)) == {4}
        assert {row["stage"] for row in arm.outer_rows()} == reviewed_keys(arm, (1, 2, 3))
        assert worker.cancelled == []
        _assert_joined(arm, arm.budget.snapshot())

    asyncio.run(main())


def test_behavior_criterion_without_a_check_still_ends_the_review(tmp_path, git_repo_factory):
    async def main():
        # The reply's prose may say anything; only the contract's kind decides.
        worker = EventWorker(tmp_path, gaps={"ac2": "generation", "ac4": "generation"})
        arm = await prepared(tmp_path, git_repo_factory, worker, 4, delivery=(4,))
        failure = await failed_review(arm)
        assert public_failure_metadata(failure) == ("generation", "evidence_unavailable", 2)
        assert [row["criterion_index"] for row in arm.runner.public_review_waived] == [4]
        assert arm.runner.public_review_completed == {"ac1", "ac3"}

    asyncio.run(main())


def test_delivery_criterion_with_a_public_check_is_reviewed_as_usual(tmp_path, git_repo_factory):
    async def main():
        worker = EventWorker(tmp_path)
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(3,))
        value, _ = await asyncio.wait_for(arm.run(), 20)
        assert {check.target_ac_ids[0] for check in value.checks} == {"ac1", "ac2", "ac3"}
        assert arm.runner.public_review_waived == ()
        assert stages(worker, "ac3") == ORDINARY

    asyncio.run(main())


def test_contract_without_kinds_keeps_the_delivery_gap_blocking(tmp_path, git_repo_factory):
    async def main():
        worker = EventWorker(tmp_path, gaps={"ac3": "generation"})
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(3,), kind=False)
        failure = await failed_review(arm)
        assert public_failure_metadata(failure) == ("generation", "evidence_unavailable", 3)
        assert arm.runner.public_review_waived == ()

    asyncio.run(main())


def test_a_review_of_only_waivable_criteria_stays_incomplete(tmp_path, git_repo_factory):
    async def main():
        worker = EventWorker(tmp_path, gaps={"ac1": "generation", "ac2": "generation"})
        arm = await prepared(tmp_path, git_repo_factory, worker, 2, delivery=(1, 2))
        failure = await failed_review(arm)
        assert public_failure_metadata(failure) == ("generation", "evidence_unavailable", 1)
        assert arm.runner.public_review_waived == ()

    asyncio.run(main())


def test_resume_restores_the_waiver_without_a_call(tmp_path, git_repo_factory):
    async def main():
        worker = EventWorker(tmp_path, gaps={"ac3": "generation"})
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(3,))
        await asyncio.wait_for(arm.run(), 20)
        ledger = len(arm.budget.snapshot()["calls"])
        worker.calls.clear()
        await resumed(arm)
        value, _ = await asyncio.wait_for(arm.run(), 20)
        assert value.status == "ready"
        assert [row["criterion_index"] for row in arm.runner.public_review_waived] == [3]
        assert worker.calls == []
        assert len(arm.budget.snapshot()["calls"]) == ledger

    asyncio.run(main())


@pytest.mark.parametrize("spent", [True, False])
def test_deferred_delivery_criterion_gets_its_replay_then_is_waived_or_reviewed(
    tmp_path, git_repo_factory, monkeypatch, spent,
):
    """Under a finite call limit the sibling gate defers the supplement; the replay decides."""

    async def main():
        hold = {("ac1", "generation-investigation"), ("ac2", "generation-investigation")}
        worker = EventWorker(
            tmp_path, gaps={"ac3": "generation"}, candidates={"ac3": 1},
            spent={"ac3"} if spent else set(), hold=hold,
        )
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(3,), limit=40)
        failed = failed_call_event(monkeypatch)
        async with started(arm) as task:
            await asyncio.wait_for(failed.wait(), 20)
            worker.release_all()
            value, _ = await asyncio.wait_for(task, 20)
        assert value.status == "ready"
        # The deferred supplement was spent in the one replay.
        assert stages(worker, "ac3", supplement=True) == ["generation-investigation"]
        targets = {check.target_ac_ids[0] for check in value.checks}
        if spent:
            assert targets == {"ac1", "ac2"}
            assert [row["criterion_index"] for row in arm.runner.public_review_waived] == [3]
            assert set(unavailable_rows(arm)) == {3}
        else:
            assert targets == {"ac1", "ac2", "ac3"}
            assert arm.runner.public_review_waived == ()
        assert worker.cancelled == []

    asyncio.run(main())


# -- the boundary, with the wording of real criteria ------------------------------------------------
#
# The kind is what the Goal Contract generation wrote, following CRITERION_KIND_RULE (here written as a
# scripted contract would). The waiver reads that kind and nothing else: neither the text nor a reply.

DELIVERY_TEXT = "Work on a new branch from main and commit everything when you are done."
GIT_FEATURES = {
    "runtime-commit": "Implement a function that creates a commit at runtime.",
    "list-branches": "Add an API that lists branches.",
    "commit-message": "Generate a commit message from the staged diff.",
}
FILE_CONSTRAINTS = {
    "keep-legacy": "The file src/legacy.py must not be modified.",
    "add-changelog": "The file docs/CHANGELOG.md must be added.",
}


def contract_rows(rows: list[tuple[str, str, str | None]]) -> tuple:
    """Criteria as a Goal Contract states them: (id, text, kind as written, None when omitted)."""
    return tuple(
        types.PactAcceptanceCriterion.model_validate(
            {"id": name, "text": text, **({"kind": kind} if kind is not None else {})}, strict=True,
        )
        for name, text, kind in rows
    )


async def semantic(tmp_path, git_repo_factory, rows, gaps) -> tuple[Arm, EventWorker]:
    worker = EventWorker(tmp_path, gaps={name: "generation" for name in gaps})
    arm = await Arm(tmp_path, git_repo_factory, count=len(rows), limit=None, worker=worker).prepare()
    arm.criteria = contract_rows(rows)
    return arm, worker


@pytest.mark.parametrize("feature", sorted(GIT_FEATURES))
@pytest.mark.parametrize("kind", [None, "behavior"], ids=["kind-omitted", "kind-behavior"])
def test_git_functionality_of_the_product_is_behavior_and_still_blocks(tmp_path, git_repo_factory, feature, kind):
    async def main():
        rows = [
            *((name, text, kind) for name, text in GIT_FEATURES.items()),
            ("branch-delivery", DELIVERY_TEXT, "delivery_workflow"),
        ]
        arm, _ = await semantic(tmp_path, git_repo_factory, rows, {feature, "branch-delivery"})
        # How the contract states them: a behavior kind is never written, a delivery kind always is.
        assert [criterion.model_dump(mode="json") for criterion in arm.criteria] == [
            *({"id": name, "text": text} for name, text in GIT_FEATURES.items()),
            {"id": "branch-delivery", "text": DELIVERY_TEXT, "kind": "delivery_workflow"},
        ]
        failure = await failed_review(arm)
        position = list(GIT_FEATURES).index(feature) + 1
        assert public_failure_metadata(failure) == ("generation", "evidence_unavailable", position)
        assert [row["criterion_id"] for row in arm.runner.public_review_waived] == ["branch-delivery"]

    asyncio.run(main())


@pytest.mark.parametrize("constraint", sorted(FILE_CONSTRAINTS))
def test_a_constraint_on_the_artifact_files_is_behavior_and_still_blocks(tmp_path, git_repo_factory, constraint):
    async def main():
        rows = [*((name, text, None) for name, text in FILE_CONSTRAINTS.items()),
                ("branch-delivery", DELIVERY_TEXT, "delivery_workflow")]
        arm, _ = await semantic(tmp_path, git_repo_factory, rows, {constraint})
        failure = await failed_review(arm)
        assert public_failure_metadata(failure) == (
            "generation", "evidence_unavailable", list(FILE_CONSTRAINTS).index(constraint) + 1,
        )
        assert arm.runner.public_review_waived == ()

    asyncio.run(main())


def test_the_branch_and_commit_request_of_the_task_is_waived(tmp_path, git_repo_factory):
    async def main():
        rows = [("runtime-commit", GIT_FEATURES["runtime-commit"], None),
                ("keep-legacy", FILE_CONSTRAINTS["keep-legacy"], None),
                ("branch-delivery", DELIVERY_TEXT, "delivery_workflow")]
        arm, _ = await semantic(tmp_path, git_repo_factory, rows, {"branch-delivery"})
        value, _ = await asyncio.wait_for(arm.run(), 20)
        assert {check.target_ac_ids[0] for check in value.checks} == {"runtime-commit", "keep-legacy"}
        assert [row["criterion_id"] for row in arm.runner.public_review_waived] == ["branch-delivery"]

    asyncio.run(main())


@pytest.mark.parametrize(
    ("text", "kind", "waived"),
    [
        (DELIVERY_TEXT, None, False),
        (DELIVERY_TEXT, "behavior", False),
        # The boundary lives in the classification: the waiver itself never reads the text.
        (GIT_FEATURES["runtime-commit"], "delivery_workflow", True),
    ],
    ids=["delivery-text-kind-omitted", "delivery-text-kind-behavior", "git-text-kind-delivery"],
)
def test_only_the_written_kind_decides_the_waiver(tmp_path, git_repo_factory, text, kind, waived):
    async def main():
        rows = [("export", "The helper is exported.", None), ("subject", text, kind)]
        arm, _ = await semantic(tmp_path, git_repo_factory, rows, {"subject"})
        if waived:
            value, _ = await asyncio.wait_for(arm.run(), 20)
            assert value.status == "ready"
            assert [row["criterion_id"] for row in arm.runner.public_review_waived] == ["subject"]
        else:
            failure = await failed_review(arm)
            assert public_failure_metadata(failure) == ("generation", "evidence_unavailable", 2)

    asyncio.run(main())


def failures_event(monkeypatch, count: int) -> asyncio.Event:
    """Set once PlanningCalls has published ``count`` public criterion calls as failed."""
    from jiuwenswarm.lh.planning_calls import PlanningCalls

    original = PlanningCalls._state
    fired = asyncio.Event()
    seen: list[str] = []

    async def state(self, call, value):
        result = await original(self, call, value)
        if value == "failed" and call.stage == "public-criterion":
            seen.append(call.call_id)
            if len(seen) >= count:
                fired.set()
        return result

    monkeypatch.setattr(PlanningCalls, "_state", state)
    return fired


async def held_review(arm: Arm, worker: EventWorker, fired: asyncio.Event):
    """Run the review, release the held siblings once the gaps have failed, and return its outcome."""
    async with started(arm) as task:
        await asyncio.wait_for(fired.wait(), 20)
        worker.release_all()
        done, _ = await asyncio.wait({task}, timeout=20)
        assert done
        return task


def test_two_deferred_delivery_criteria_are_both_waived(tmp_path, git_repo_factory, monkeypatch):
    """The second deferral closes the one replay; both original delivery gaps are waived."""

    async def main():
        worker = EventWorker(
            tmp_path, gaps={"ac2": "generation", "ac3": "generation"}, candidates={"ac2": 1, "ac3": 1},
            hold={("ac1", "generation-investigation")},
        )
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(2, 3), limit=40)
        task = await held_review(arm, worker, failures_event(monkeypatch, 2))
        value, _ = task.result()
        assert {check.target_ac_ids[0] for check in value.checks} == {"ac1"}
        assert [row["criterion_index"] for row in arm.runner.public_review_waived] == [2, 3]
        for name in ("ac2", "ac3"):
            assert stages(worker, name, supplement=True) == []
        assert worker.cancelled == []

    asyncio.run(main())


def test_a_deferred_delivery_criterion_beside_a_parked_one_is_waived_not_replayed(
    tmp_path, git_repo_factory, monkeypatch,
):
    async def main():
        worker = EventWorker(
            tmp_path, gaps={"ac1": "generation", "ac3": "generation"}, candidates={"ac1": 0, "ac3": 1},
            hold={("ac2", "generation-investigation")},
        )
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(3,), limit=40)
        task = await held_review(arm, worker, failures_event(monkeypatch, 2))
        with pytest.raises(PublicEvidenceUnavailable) as raised:
            task.result()
        # The behavior gap decides the outcome; the delivery gap is waived, not replayed.
        assert public_failure_metadata(raised.value) == ("generation", "evidence_unavailable", 1)
        assert [row["criterion_index"] for row in arm.runner.public_review_waived] == [3]
        assert stages(worker, "ac3", supplement=True) == []
        assert arm.runner.public_review_completed == {"ac2"}

    asyncio.run(main())


def test_a_waived_sibling_does_not_block_a_deferred_replay(tmp_path, git_repo_factory, monkeypatch):
    async def main():
        worker = EventWorker(
            tmp_path, gaps={"ac2": "generation", "ac3": "generation"}, candidates={"ac2": 0, "ac3": 1},
            hold={("ac1", "generation-investigation")},
        )
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(2,), limit=40)
        task = await held_review(arm, worker, failures_event(monkeypatch, 2))
        value, _ = task.result()
        # The behavior criterion's deferred supplement was replayed and its check reviewed.
        assert stages(worker, "ac3", supplement=True) == ["generation-investigation"]
        assert {check.target_ac_ids[0] for check in value.checks} == {"ac1", "ac3"}
        assert [row["criterion_index"] for row in arm.runner.public_review_waived] == [2]

    asyncio.run(main())


# -- the plugin's mandatory review -------------------------------------------------------------------


def test_complete_review_publishes_its_waiver_and_counts_it_apart(tmp_path, git_repo_factory):
    async def main():
        worker = EventWorker(tmp_path, gaps={"ac3": "generation"})
        arm = await prepared(tmp_path, git_repo_factory, worker, 3, delivery=(3,))
        payload = await bounded_review(arm)
        assert payload["status"] == "ready" and payload["requires_complete_review"] is True
        assert payload["waived_criteria"] == [
            {"criterion_index": 3, "criterion_id": "ac3", "phase": "generation", "reason": reason_for("ac3")},
        ]
        assert {check["target_ac_ids"][0] for check in payload["checks"]} == {"ac1", "ac2"}
        progress = current_public_review()
        assert progress.completed_criteria == ("ac1", "ac2")
        assert progress.waived_criteria == ("ac3",)
        block = review_diagnostics(progress)
        assert (block["completed_count"], block["required_count"], block["waived_criteria"]) == (2, 2, [3])

    asyncio.run(main())


def test_incomplete_review_counts_its_waived_criterion_apart(tmp_path, git_repo_factory):
    async def main():
        worker = EventWorker(tmp_path, gaps={"ac2": "generation", "ac4": "generation"})
        arm = await prepared(tmp_path, git_repo_factory, worker, 4, delivery=(4,))
        with pytest.raises(arm.plugin.artifacts.exhausted) as failure:
            await bounded_review(arm)
        progress = public_review_failure(failure.value)
        assert progress.reason == "public_evidence_unavailable"
        assert (progress.criterion_index, progress.criterion_id) == (2, "ac2")
        assert (progress.completed_count, progress.required_count) == (2, 3)
        assert progress.waived_criteria == ("ac4",)
        assert progress.degradation["waived_count"] == 1
        block = review_diagnostics(progress)
        assert (block["completed_count"], block["required_count"], block["criterion_index"]) == (2, 3, 2)
        assert (block["waived_count"], block["waived_criteria"]) == (1, [4])

    asyncio.run(main())


def test_waiver_is_only_honoured_for_a_delivery_criterion_of_the_contract(tmp_path, git_repo_factory):
    """A stale or forged runner row cannot excuse a behavior criterion."""
    plugin = SimpleNamespace()
    from jiuwenswarm.lh.plugins.native import NativeClarification

    contract = criteria(3, delivery=(3,))
    rows = (
        {"criterion_index": 2, "criterion_id": "ac2", "phase": "generation", "reason": "r"},
        {"criterion_index": 3, "criterion_id": "ac1", "phase": "generation", "reason": "r"},
        {"criterion_index": 9, "criterion_id": "ac3"},
        {"criterion_index": 3, "criterion_id": "ac3", "phase": ["x"], "reason": 5},
        {"criterion_index": 3, "criterion_id": "ac3", "phase": "review", "reason": "again"},
    )
    plugin.public_review_waived = rows
    assert NativeClarification._waived_public_criteria(plugin, contract) == (
        {"criterion_index": 3, "criterion_id": "ac3", "phase": "unknown", "reason": None},
    )
    plugin.public_review_waived = list(rows)
    assert NativeClarification._waived_public_criteria(plugin, contract) == ()


# -- end to end: the hosted suite entry with the real native plugin ----------------------------------

# The scripted reviewer never accepts, so a run that reaches the repair loop is bounded by a stall.
BOUNDED = ("--max-stalled-turns", "1", "--max-role-calls", "30")


@pytest.mark.asyncio
async def test_hosted_run_with_a_waived_delivery_criterion_repairs_its_draft(tmp_path):
    from partial_review_support import COMPLETE, Script, run_hosted

    diagnostics = tmp_path / "diagnostics"
    run = await run_hosted(
        tmp_path, Script(branch_kind="delivery_workflow", later_drafts=(COMPLETE,)),
        "--lh-diagnostics-dir", str(diagnostics), *BOUNDED,
    )

    outcome = run.finished["outcome"]
    assert run.exit_code == 0 and outcome["internal_failure"] is False
    assert outcome["stop_reason"] != "public_evidence_unavailable"
    # The review closed complete, P1 ran and its repaired draft reached the caller.
    assert run.report["long_horizon"]["phase"] not in ("p0_saved", "clarification")
    assert len(run.worker.author_prompts) == 2
    assert run.delivered_words() == COMPLETE
    assert [row["name"] for row in run.state.checks] == ["suite-ac1-check1", "suite-ac2-check1", "suite-ac3-check1"]
    suite = run.report["long_horizon"]["suite"]
    assert suite["goal_contract"]["acceptance_criteria"][3] == {
        "id": "branch", "text": run.project.criteria["branch"], "kind": "delivery_workflow",
    }
    assert [row["criterion_index"] for row in suite["public_verification"]["waived_criteria"]] == [4]
    assert run.finished["public_review"] == {
        "schema": "jiuwenswarm/public-review-diagnostics/v1", "available": True, "phase": "unknown",
        "stop_class": "unknown", "completed_count": 3, "required_count": 3, "supplement_attempts": 0,
        "supplement_new_files": 0, "waived_count": 1, "waived_criteria": [4],
    }
    exported = json.loads((diagnostics / "lh-public-review.json").read_text())
    assert [(row["kind"], row["outcome"]) for row in exported["criteria"]] == [
        ("behavior", "completed"), ("behavior", "completed"), ("behavior", "completed"),
        ("delivery_workflow", "waived"),
    ]


@pytest.mark.asyncio
async def test_hosted_run_without_the_kind_still_stops_on_the_delivery_criterion(tmp_path):
    from partial_review_support import COMPLETE, Script, run_hosted

    run = await run_hosted(tmp_path, Script(later_drafts=(COMPLETE,)), "--no-partial-review-feedback", *BOUNDED)

    assert run.finished["outcome"]["stop_reason"] == "public_evidence_unavailable"
    assert run.report["long_horizon"]["phase"] == "p0_saved"
    review = run.finished["public_review"]
    assert (review["completed_count"], review["required_count"], review["criterion_index"]) == (3, 4, 4)
    assert "waived_count" not in review


# -- criterion ids as long as the contract allows ----------------------------------------------------


@pytest.mark.parametrize("length", [64, 65, 120])
def test_a_waived_criterion_with_a_long_valid_id_is_counted_apart(length):
    key = "a" * length
    waived = PublicReviewProgress(
        started=True, required_criteria=("normal", key), completed_criteria=("normal",), waived_criteria=(key,),
    )
    block = review_diagnostics(waived)
    assert (block["completed_count"], block["required_count"]) == (1, 1)
    assert (block["waived_count"], block["waived_criteria"]) == (1, [2])
    assert key not in repr(block)
    assert sanitize_review_diagnostics(block) == block
    receipt = waived.receipt()
    assert (receipt["completed_count"], receipt["required_count"]) == (1, 1)
    assert (receipt["waived_criteria"], receipt["waived_count"]) == ([key], 1)
    # Not waived and completed: an ordinary 2/2 without waiver fields.
    reviewed = review_diagnostics(PublicReviewProgress(
        started=True, required_criteria=("normal", key), completed_criteria=("normal", key),
    ))
    assert (reviewed["completed_count"], reviewed["required_count"]) == (2, 2)
    assert "waived_count" not in reviewed


@pytest.mark.parametrize("key", ["a" * 121, "a b", "a/b", "-a", ""], ids=["121-chars", "space", "slash", "dash", "empty"])
def test_an_invalid_id_is_never_waived_and_keeps_its_required_slot(key):
    progress = PublicReviewProgress(
        started=True, required_criteria=("normal", key), completed_criteria=("normal",), waived_criteria=(key,),
    )
    block = review_diagnostics(progress)
    assert (block["completed_count"], block["required_count"]) == (1, 2)
    assert "waived_count" not in block and "waived_criteria" not in block
    receipt = progress.receipt()
    assert (receipt["completed_count"], receipt["required_count"]) == (1, 2)
    assert "waived_criteria" not in receipt


def test_a_review_with_a_120_character_delivery_id_reports_its_waiver(tmp_path, git_repo_factory):
    async def main():
        long_behavior, long_delivery = "b" * 120, "d" * 120
        rows = [(long_behavior, "The helper is exported.", None), (long_delivery, DELIVERY_TEXT, "delivery_workflow")]
        arm, _ = await semantic(tmp_path, git_repo_factory, rows, {long_delivery})
        payload = await bounded_review(arm)
        assert [row["criterion_id"] for row in payload["waived_criteria"]] == [long_delivery]
        block = review_diagnostics(current_public_review())
        assert (block["completed_count"], block["required_count"], block["waived_criteria"]) == (1, 1, [2])

    asyncio.run(main())


# -- bounded hosted controls with a scripted model that follows the side-call protocols --------------
#
# The default fixture answers the planner with prose and the acceptance verdict with "continue", and
# writes nothing after its last scripted draft, so an uncapped hosted job repeats one candidate until
# its deadline. These controls answer the planner with a plan and bound every run.


def _patch_digests(root) -> set[str]:
    import hashlib

    return {hashlib.sha256(path.read_bytes()).hexdigest() for path in (root / "output").rglob("candidate.patch")}


@pytest.mark.asyncio
async def test_hosted_waiver_with_a_complete_verdict_is_accepted_and_delivered(tmp_path):
    """A scripted reviewer that answers complete: the waived criterion is no gap that keeps the Work open."""
    from partial_review_support import COMPLETE, Script, run_hosted

    run = await run_hosted(
        tmp_path,
        Script(branch_kind="delivery_workflow", later_drafts=(COMPLETE,), planner_replies_plan=True,
               acceptance_verdict="complete"),
        *BOUNDED,
    )

    assert run.finished["outcome"]["stop_reason"] == "accepted"
    assert run.report["internal_accepted"] is True and run.report["delivered"] is True
    assert run.delivered_words() == COMPLETE
    assert len(run.worker.author_prompts) <= 3
    assert [kind for kind, _ in run.worker.side_prompts].count("verdict") >= 1
    # The empty S0 patch, the first draft and the repaired draft; nothing else.
    assert len(_patch_digests(tmp_path)) == 3
    assert run.finished["public_review"]["waived_criteria"] == [4]


@pytest.mark.asyncio
@pytest.mark.parametrize(("planner_replies_plan", "status"), [(False, "invalid_plan_retained_initial"),
                                                               (True, "replanned")])
async def test_hosted_repair_rounds_after_a_waiver_stop_on_the_stall_limit(tmp_path, planner_replies_plan, status):
    """A verdict that never completes and a draft that never changes end on the stall limit, not in a loop."""
    from partial_review_support import COMPLETE, Script, run_hosted

    run = await run_hosted(
        tmp_path,
        Script(branch_kind="delivery_workflow", later_drafts=(COMPLETE,), planner_replies_plan=planner_replies_plan),
        "--max-stalled-turns", "3", "--max-role-calls", "60",
    )

    assert run.finished["outcome"]["stop_reason"] == "implementation_stalled"
    assert len(run.worker.author_prompts) == 4
    planning = [json.loads(path.read_text()) for path in (tmp_path / "output" / "planning").glob("*.json")]
    assert [row["status"] for row in planning] == [status] * 2
    assert [kind for kind, _ in run.worker.side_prompts].count("planner") == 2
    assert len(_patch_digests(tmp_path)) == 3
