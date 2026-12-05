# Copyright (c) 2026 Chrys. All rights reserved.

"""Reviewed checks of an incomplete public review reach the author of the saved draft.

The scenario tests enter through the hosted run-json suite entry with the real
native plugin; only the model is scripted (see ``partial_review_support``).
What they assert is what a caller gets: the files in its workspace, the
``lh.finished`` event and the private report.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import replace
from types import SimpleNamespace

import pytest
from jiuwenswarm.pact_core.runtime import RuntimeContractError, RuntimeStateError

from jiuwenswarm.lh import LongHorizonBenchmark
from jiuwenswarm.lh import partial_review_feedback as feedback
from jiuwenswarm.lh.cli import arguments_from_namespace, build_parser
from jiuwenswarm.lh.planning_checkpoint import PlanningCheckpointError
from jiuwenswarm.lh.plugins.native import NativeClarification
from partial_review_support import (
    BENCHMARK_JOB,
    COMMENTED,
    COMPLETE,
    DRAFT,
    NOISY_EMPTY_CHECK,
    REGRESSED,
    SUFFIX_REPAIRED,
    Script,
    intermittent_check,
    jump_clock,
    run_hosted,
    two_assertions_check,
)
from test_public_criterion_lanes import ArtifactRunner, criterion_set, lane_cache
from test_unchanged_draft_retry import plugin as generic_plugin
from test_unchanged_draft_retry import trial

REVIEW_REASON = "public_evidence_unavailable"
ALL_PASSED = {"passed": 3, "reproduced": 0, "inconsistent": 0, "unreliable": 0, "environment": 0, "not_run": 0}
SUFFIX_FAILS = {**ALL_PASSED, "passed": 2, "reproduced": 1}
SUFFIX_CHECK = "suite-ac3-check1"


def check_of(ordinal: int) -> str:
    """The published name of the check of the criterion at this position of the contract."""
    return f"suite-ac{ordinal}-check1"


def summary(run) -> dict:
    """The terminal block of the stage: counts and closed labels only."""
    return run.finished["partial_review_feedback"]


def public_failures(prompt: str) -> list[dict]:
    """The failures an author's turn was shown, as its prompt lists them."""
    return json.JSONDecoder().raw_decode(prompt.split("Public failures in every run:\n", 1)[1])[0]


def assert_review_still_incomplete(run, *, reviewed: int = 3) -> None:
    """Feedback changes neither why the invocation ends nor what the review established."""
    assert run.exit_code == 0
    assert run.finished["outcome"]["stop_reason"] == REVIEW_REASON
    assert run.finished["outcome"]["internal_failure"] is False
    review = run.finished["public_review"]
    assert (review["completed_count"], review["required_count"]) == (reviewed, reviewed + 1)
    assert run.report["long_horizon"]["phase"] == "p0_saved"
    assert run.report["internal_accepted"] is False and run.report["delivered"] is False
    # A measurement of the reviewed checks is not the public verification of the candidate.
    assert run.report["public_verification"] is None
    assert run.state.acceptance is None and run.state.delivery is None
    record = run.feedback
    if record is not None:
        assert (record["complete_review"], record["p1_admitted"], record["accepted"], record["delivered"]) == (
            False, False, False, False,
        )
        assert record["review"]["unverified_criteria"] == ["branch"]


# -- from a failing first draft to a patch the caller can collect -------------


@pytest.mark.asyncio
async def test_reproduced_failure_reaches_the_caller_as_a_repaired_patch(tmp_path):
    run = await run_hosted(tmp_path, Script(later_drafts=(SUFFIX_REPAIRED,)))

    assert_review_still_incomplete(run)
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert run.collectable() == ["textkit/__init__.py", "textkit/words.py"]
    assert summary(run) == {
        "schema": "jiuwenswarm/partial-review-feedback/v1",
        "status": "finished",
        "stop": "all_reviewed_checks_passed",
        "reviewed_checks": 3,
        "rounds": 1,
        "rounds_selected": 1,
        "selected": "later_draft",
        "first_draft": SUFFIX_FAILS,
        "selected_draft": ALL_PASSED,
    }
    # The checks are this Work's own reviewed ones, registered like those of a complete review.
    assert [(row["name"], row["source"], row["disposition"]) for row in run.state.checks] == [
        (check_of(1), "derived", "pending"),
        (check_of(2), "derived", "pending"),
        (SUFFIX_CHECK, "derived", "pending"),
    ]
    assert run.feedback["review"]["reviewed_criteria"] == ["export", "suffix", "unchanged"]
    # The author was told what failed, and that the task is larger than the checks.
    assert len(run.worker.author_prompts) == 2
    prompt = run.worker.author_prompts[1]
    (shown,) = public_failures(prompt)
    assert (shown["name"], shown["exit_code"]) == (SUFFIX_CHECK, 1)
    assert shown["observed"] == "the same failure in each of 2 runs"
    assert "custom suffix ignored" in shown["stderr_tail"]
    assert "cover only 3 of 4 criteria" in prompt
    assert "still required and still unverified" in prompt
    assert "textkit has no way to shorten text to a word budget" in prompt
    turn = run.feedback["rounds"][0]
    assert (turn["decision"], turn["reason"], turn["fixed"], turn["lost"]) == (
        "later_draft_selected", "repaired", [SUFFIX_CHECK], [],
    )
    assert run.feedback["consecutive_stalls"] == 0


@pytest.mark.asyncio
async def test_first_draft_that_passes_is_not_handed_back(tmp_path):
    run = await run_hosted(tmp_path, Script(first_draft=SUFFIX_REPAIRED, later_drafts=(COMPLETE,)))

    assert_review_still_incomplete(run)
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert summary(run)["stop"] == "all_reviewed_checks_passed"
    assert (summary(run)["rounds"], summary(run)["selected"]) == (0, "first_draft")
    assert summary(run)["first_draft"] == ALL_PASSED
    # One passing run is enough when nothing has to be decided.
    assert run.feedback["selected"]["observation"]["runs_required"] == 1


@pytest.mark.asyncio
async def test_draft_that_breaks_a_passing_check_is_not_delivered_now_or_after_a_restart(tmp_path):
    run = await run_hosted(tmp_path, Script(later_drafts=(REGRESSED, SUFFIX_REPAIRED)), invocations=2)

    first, second = run.reports
    kept = first["long_horizon"]["partial_review_feedback"]
    assert (first["stop_reason"], kept["stop"]) == (REVIEW_REASON, "regressed")
    turn = kept["rounds"][0]
    assert (turn["decision"], turn["fixed"], turn["lost"]) == ("previous_draft_kept", [SUFFIX_CHECK], [check_of(2)])
    # Core's candidate is the later draft; the export is the sealed first one.
    assert first["export_status"] == "exported_from_partial_review_feedback"
    assert first["core_candidate"]["tree"] != first["candidate"]["tree"] == kept["first_draft"]["candidate_tree"]
    assert first["public_verification"] is None
    # The restarted invocation builds nothing on the draft that was not selected: no review, no author.
    assert run.dispatches[1] == []
    assert len(run.worker.author_prompts) == 2
    assert (run.exit_code, run.finished["outcome"]["stop_reason"]) == (0, REVIEW_REASON)
    assert (summary(run)["stop"], summary(run)["rounds"], summary(run)["rounds_selected"]) == (
        "previous_draft_retained", 1, 0,
    )
    assert second["export_status"] == "exported_from_partial_review_feedback"
    assert second["candidate"]["tree"] == first["candidate"]["tree"]
    assert run.report["long_horizon"]["phase"] == "p0_saved"
    assert run.delivered_words() == DRAFT


# -- the same result does not buy another turn ---------------------------------


@pytest.mark.asyncio
async def test_same_assertion_after_a_turn_ends_the_stage_whatever_else_the_output_says(tmp_path):
    # Every run of this check prints another path, time and duration. A third turn would repair
    # the failure; it is never asked for.
    script = Script(
        reviewed=("export", "unchanged", "empty"),
        later_drafts=(COMMENTED, COMPLETE),
        checks={"empty": NOISY_EMPTY_CHECK},
    )
    run = await run_hosted(tmp_path, script)

    assert_review_still_incomplete(run)
    assert len(run.worker.author_prompts) == 2
    assert run.delivered_words() == DRAFT
    assert (summary(run)["stop"], summary(run)["rounds"], summary(run)["rounds_selected"]) == ("not_repaired", 1, 0)
    assert run.feedback["consecutive_stalls"] == 1
    noisy = run.feedback["selected"]["observation"]["checks"][check_of(3)]
    first, second = noisy["runs"]
    assert noisy["class"] == "reproduced"
    assert first["output_sha256"] != second["output_sha256"]
    assert first["symptom_sha256"] == second["symptom_sha256"]
    # One run speaks for both, in the author's turn and in the record.
    (shown,) = public_failures(run.worker.author_prompts[1])
    assert shown["observed"] == "the same failure in each of 2 runs"
    assert "whitespace-only text was kept" in shown["stderr_tail"]
    assert "stderr_tail" not in first and second["stderr_tail"] == shown["stderr_tail"]


@pytest.mark.asyncio
async def test_same_failures_of_the_same_tree_get_one_turn_even_across_a_restart(tmp_path):
    # The author's later turn changes nothing: a new checkpoint of the same tree.
    run = await run_hosted(tmp_path, Script(), invocations=2)

    first, second = run.reports
    kept = first["long_horizon"]["partial_review_feedback"]
    turn = kept["rounds"][0]
    assert kept["stop"] == "unchanged_draft"
    assert turn["candidate_tree"] == turn["from_tree"] and turn["candidate_checkpoint"] != turn["from_checkpoint"]
    assert turn["observation"] is None
    # The restarted invocation reviews again, finds the same failure of the same tree and asks nobody.
    assert_review_still_incomplete(run)
    assert "benchmark-worker" not in run.dispatches[1] and run.dispatches[1]
    assert len(run.worker.author_prompts) == 2
    assert (summary(run)["stop"], summary(run)["rounds"], summary(run)["rounds_selected"]) == (
        "same_feedback_repeated", 1, 0,
    )
    assert summary(run)["selected_draft"] == SUFFIX_FAILS
    assert second["candidate"]["tree"] == first["candidate"]["tree"] == kept["first_draft"]["candidate_tree"]
    assert run.delivered_words() == DRAFT


@pytest.mark.asyncio
async def test_two_improvements_in_a_row_are_both_delivered(tmp_path):
    script = Script(reviewed=("export", "unchanged", "suffix", "empty"), later_drafts=(SUFFIX_REPAIRED, COMPLETE))
    run = await run_hosted(tmp_path, script)

    assert_review_still_incomplete(run, reviewed=4)
    assert run.delivered_words() == COMPLETE
    assert (summary(run)["rounds"], summary(run)["rounds_selected"], summary(run)["selected"]) == (2, 2, "later_draft")
    assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 2, "reproduced": 2}
    assert summary(run)["selected_draft"] == {**ALL_PASSED, "passed": 4}
    first, second = run.feedback["rounds"]
    assert first["fixed"] == [SUFFIX_CHECK] and second["fixed"] == [check_of(4)]
    assert first["basis_sha256"] != second["basis_sha256"]
    assert run.feedback["consecutive_stalls"] == 0
    # The second turn is about the failure that is left, not about the repaired one.
    assert len(run.worker.author_prompts) == 3
    assert [row["name"] for row in public_failures(run.worker.author_prompts[1])] == [SUFFIX_CHECK, check_of(4)]
    assert [row["name"] for row in public_failures(run.worker.author_prompts[2])] == [check_of(4)]


# -- what the runs of one check may claim --------------------------------------


@pytest.mark.asyncio
async def test_runs_that_fail_differently_are_quoted_one_by_one(tmp_path):
    script = Script(
        reviewed=("export", "unchanged", "suffix", "empty"),
        later_drafts=(COMPLETE,),
        checks={"suffix": two_assertions_check(tmp_path / "runs.count"), "empty": NOISY_EMPTY_CHECK},
    )
    run = await run_hosted(tmp_path, script)

    assert_review_still_incomplete(run, reviewed=4)
    assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 2, "reproduced": 1, "inconsistent": 1}
    turn = run.feedback["rounds"][0]
    assert turn["feedback_checks"] == {SUFFIX_CHECK: "inconsistent", check_of(4): "reproduced"}
    shown = {row["name"]: row for row in public_failures(run.worker.author_prompts[1])}
    # Two assertions with one exit status: both are shown, neither is called the cause.
    differing = shown[SUFFIX_CHECK]
    assert differing["observed"].startswith("a failure in each of 2 runs, but not the same one")
    assert [(row["exit_code"], row["stderr_tail"].strip().splitlines()[-1]) for row in differing["runs"]] == [
        (1, "AssertionError: length should be four"),
        (1, "AssertionError: order should be stable"),
    ]
    # One assertion whose output differs on every run is one failure, quoted once.
    repeated = shown[check_of(4)]
    assert repeated["observed"] == "the same failure in each of 2 runs" and "runs" not in repeated
    assert "whitespace-only text was kept" in repeated["stderr_tail"]
    # A check that fails on every run can be repaired, whatever its runs said.
    assert turn["decision"] == "later_draft_selected"
    assert sorted(turn["fixed"]) == [SUFFIX_CHECK, check_of(4)]
    assert run.delivered_words() == COMPLETE


def path_without_a_runtime_tool() -> tuple[str, str] | None:
    """A search path on which the commands these runs need resolve and one runtime tool does not."""
    entries = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    for tool in ("chromium", "cargo", "rustc", "cmake"):
        kept = os.pathsep.join(entry for entry in entries if not os.path.exists(os.path.join(entry, tool)))
        if shutil.which(tool, path=kept) is None and all(
            shutil.which(needed, path=kept) for needed in ("git", "sh", "python3")
        ):
            return tool, kept
    return None


@pytest.mark.asyncio
async def test_intermittent_and_missing_tool_results_never_reach_the_author(tmp_path, monkeypatch):
    # A tool the runtime supplies; the check runner records a lookup that fails before the command starts.
    narrowed = path_without_a_runtime_tool()
    if narrowed is None:
        pytest.skip("no search path here lacks a runtime tool and keeps git, sh and python3")
    missing, search_path = narrowed
    monkeypatch.setenv("PATH", search_path)
    script = Script(
        first_draft=SUFFIX_REPAIRED,
        later_drafts=(COMPLETE,),
        checks={"export": missing + " --version", "unchanged": intermittent_check(tmp_path / "runs.count")},
    )
    run = await run_hosted(tmp_path, script)

    assert_review_still_incomplete(run)
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert summary(run)["stop"] == "no_repeated_failure"
    assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 1, "unreliable": 1, "environment": 1}
    checks = run.feedback["selected"]["observation"]["checks"]
    assert [entry["result"] for entry in checks[check_of(2)]["runs"]] == ["failed", "passed"]
    assert checks[check_of(1)]["runs"][0]["method_prerequisite"] == {"kind": "tool_lookup", "value": missing}


# -- the original deadline --------------------------------------------------------


@pytest.mark.asyncio
async def test_deadline_reached_when_the_review_closes_leaves_the_draft_alone(tmp_path):
    holder = {}
    script = Script(later_drafts=(SUFFIX_REPAIRED,))
    script.on_review_closing = lambda: jump_clock(holder["controller"], 20_000.0)
    run = await run_hosted(
        tmp_path, script, before_invocation=lambda number, controller: holder.update(controller=controller)
    )

    assert run.exit_code == 0 and run.finished["outcome"]["stop_reason"] == REVIEW_REASON
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == DRAFT
    assert summary(run)["stop"] == "observation_unavailable"
    assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 0, "not_run": 3}


@pytest.mark.asyncio
async def test_draft_that_cannot_be_judged_before_the_deadline_is_not_delivered(tmp_path):
    holder = {}
    script = Script(later_drafts=(SUFFIX_REPAIRED,))
    script.on_later_turn = lambda turn: jump_clock(holder["controller"], 20_000.0)
    run = await run_hosted(
        tmp_path, script, before_invocation=lambda number, controller: holder.update(controller=controller)
    )

    assert run.exit_code == 0 and run.finished["outcome"]["stop_reason"] == REVIEW_REASON
    assert len(run.worker.author_prompts) == 2
    # The later draft would pass, but nobody could establish that in time.
    assert run.delivered_words() == DRAFT
    assert (summary(run)["stop"], summary(run)["rounds_selected"]) == ("observation_incomplete", 0)


# -- opting out, and the other workflow -----------------------------------------


@pytest.mark.asyncio
async def test_opt_out_leaves_the_draft_as_the_review_left_it(tmp_path):
    run = await run_hosted(tmp_path, Script(later_drafts=(SUFFIX_REPAIRED,)), "--no-partial-review-feedback")

    assert run.exit_code == 0 and run.finished["outcome"]["stop_reason"] == REVIEW_REASON
    assert "partial_review_feedback" not in run.finished
    assert run.feedback is None
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == DRAFT
    assert not run.state.checks and run.state.verification is None
    assert run.report["export_status"] == "exported"


@pytest.mark.asyncio
async def test_benchmark_workflow_has_no_feedback_stage(tmp_path):
    run = await run_hosted(tmp_path, Script(later_drafts=(SUFFIX_REPAIRED,)), job=BENCHMARK_JOB)

    assert run.exit_code == 0
    assert "partial_review_feedback" not in run.finished and run.feedback is None
    assert run.finished.get("public_review") is None
    assert not run.state.checks


# -- an interrupted invocation, and the one that follows it on the same Work --------


@pytest.mark.asyncio
async def test_stop_request_at_a_restart_still_delivers_the_kept_draft(tmp_path):
    def stop_as_the_second_starts(number, controller):
        if number == 2:
            bootstrap = controller._bootstrap

            def stopped(*args, **kwargs):
                controller._abort.set()
                return bootstrap(*args, **kwargs)

            controller._bootstrap = stopped

    run = await run_hosted(
        tmp_path,
        Script(later_drafts=(REGRESSED, SUFFIX_REPAIRED)),
        invocations=2,
        before_invocation=stop_as_the_second_starts,
    )

    first, second = run.reports
    assert run.dispatches[1] == [] and len(run.worker.author_prompts) == 2
    # Nothing of the stage ran in the stopped invocation; its record still decides what is delivered.
    assert second["stop_reason"] == "invocation_stopped" and "partial_review_feedback" not in run.finished
    assert second["export_status"] == "exported_from_partial_review_feedback"
    assert second["candidate"]["tree"] == first["candidate"]["tree"] != second["core_candidate"]["tree"]
    assert run.delivered_words() == DRAFT


@pytest.mark.parametrize(
    ("interrupted_call", "refusal"),
    [
        # Before Core started the author's operation: the stage's own admission record refuses.
        ("release_recovered_views", "partial-review feedback turn was admitted but its candidate was not saved"),
        # After it started: Core finds its operation without a result and refuses first.
        ("dependency_scope_for", "not_auto_resumable"),
    ],
)
@pytest.mark.asyncio
async def test_turn_interrupted_before_its_save_is_never_replayed(tmp_path, monkeypatch, interrupted_call, refusal):
    real = getattr(feedback, interrupted_call)
    interrupted = []

    def interrupt_once(*args, **kwargs):
        if not interrupted:
            interrupted.append(True)
            raise RuntimeStateError("scripted interruption after the turn was admitted")
        return real(*args, **kwargs)

    monkeypatch.setattr(feedback, interrupted_call, interrupt_once)
    run = await run_hosted(tmp_path, Script(later_drafts=(SUFFIX_REPAIRED,)), invocations=2)

    first, second = run.reports
    assert interrupted and len(run.worker.author_prompts) == 1
    assert first["long_horizon"]["partial_review_feedback"]["rounds"][-1]["status"] == "admitted"
    assert run.dispatches[1] == []
    assert second["stop_reason"] == "not_auto_resumable"
    assert refusal in second["internal_failure"]["detail"]
    assert run.finished["outcome"]["internal_failure"] is True
    assert run.delivered_words() == DRAFT


@pytest.mark.asyncio
async def test_saved_draft_that_was_never_judged_is_settled_without_another_turn(tmp_path, monkeypatch):
    real = feedback._Stage._observe
    observations = []

    def stop_at_second(self, state, *, confirm_passes):
        observations.append(confirm_passes)
        if len(observations) == 2:
            raise RuntimeStateError("scripted interruption after the draft was saved")
        return real(self, state, confirm_passes=confirm_passes)

    monkeypatch.setattr(feedback._Stage, "_observe", stop_at_second)
    run = await run_hosted(tmp_path, Script(later_drafts=(SUFFIX_REPAIRED, COMPLETE)), invocations=2)

    first, second = run.reports
    unjudged = first["long_horizon"]["partial_review_feedback"]
    # The interrupted invocation delivers the draft it could vouch for.
    assert unjudged["rounds"][-1]["status"] == "saved"
    assert first["export_status"] == "exported_from_partial_review_feedback"
    assert first["candidate"]["tree"] == unjudged["first_draft"]["candidate_tree"]
    # The restarted one judges the saved draft before any review, then goes on as any Work
    # would: the review closes incomplete again and no failure is left to hand to anybody.
    assert_review_still_incomplete(run)
    assert len(run.worker.author_prompts) == 2 and "benchmark-worker" not in run.dispatches[1]
    assert (summary(run)["stop"], summary(run)["rounds"], summary(run)["rounds_selected"]) == (
        "all_reviewed_checks_passed", 1, 1,
    )
    assert second["export_status"] == "exported"
    assert run.delivered_words() == SUFFIX_REPAIRED


# -- the parts that decide, without a run -------------------------------------------


@pytest.mark.asyncio
async def test_only_checkpoints_that_still_prove_themselves_yield_checks(tmp_path):
    base = tmp_path / "review"
    criteria = criterion_set(3)
    # A reviewed criterion is read back only from inside the session of its own Work.
    children = [ArtifactRunner(base / "session" / f"child-{index}", tag=f"r{index}") for index in (1, 2, 3)]
    reviewer = lane_cache(base, children, concurrency=3)
    await reviewer.generate_public_verification("full prompt", acceptance_criteria=criteria)

    rows = reviewer.reviewed_public_checks("full prompt", criteria)
    assert rows == tuple(
        {
            "id": f"ac{index}-check1",
            "command": "python3 -m pytest tests/test_api.py",
            "criterion_index": index,
            "criterion_id": f"ac{index}",
        }
        for index in (1, 2, 3)
    )
    assert NativeClarification._reviewed_public_checks(reviewer, "full prompt", criteria) == rows
    # Another contract or another prompt is another input: nothing was reviewed for it.
    assert reviewer.reviewed_public_checks("full prompt", criterion_set(4)) == ()
    assert reviewer.reviewed_public_checks("another prompt", criteria) == ()
    # A runner that cannot read reviewed checkpoints carries nothing.
    assert NativeClarification._reviewed_public_checks(SimpleNamespace(), "full prompt", criteria) == ()

    # A receipt changed after the review: the store is not trusted for any criterion.
    (receipt,) = (base / "session" / "child-2").glob("public-stage-public-verification-review-*.json")
    receipt.write_text(receipt.read_text() + " ")
    with pytest.raises(PlanningCheckpointError):
        reviewer.reviewed_public_checks("full prompt", criteria)
    assert NativeClarification._reviewed_public_checks(reviewer, "full prompt", criteria) == ()


def test_only_an_opt_out_changes_the_frozen_input(tmp_path, git_repo_factory):
    args = trial(tmp_path, git_repo_factory)
    default = LongHorizonBenchmark(args, plugin=generic_plugin([]))._frozen_input(b"task", args.output)
    # Default-on: a Work frozen before this option existed resumes with the same input.
    assert "partial_review_feedback" not in default
    opted_out = LongHorizonBenchmark(
        replace(args, partial_review_feedback=False), plugin=generic_plugin([])
    )._frozen_input(b"task", args.output)
    assert opted_out == {**default, "partial_review_feedback": False}
    with pytest.raises(RuntimeContractError, match="partial_review_feedback must be boolean"):
        replace(args, partial_review_feedback="no")


def test_command_line_switch_turns_the_stage_off():
    common = ["--task", "t.md", "--workdir", ".", "--output", "/tmp/output", "--task-id", "a", "--trial-id", "b"]
    assert arguments_from_namespace(build_parser().parse_args(common)).partial_review_feedback is True
    switched = build_parser().parse_args([*common, "--no-partial-review-feedback"])
    assert arguments_from_namespace(switched).partial_review_feedback is False


def failed(text: str, code: int = 1, *, run_id: str = "work-verify-1") -> dict:
    row = {"exit_code": code, "stdout_tail": "", "stderr_tail": text}
    return {"result": "failed", "exit_code": code, "symptom_sha256": feedback.symptom(row, run_id)}


PASSED = {"result": "passed", "exit_code": 0}


@pytest.mark.parametrize(
    ("runs", "required", "expected"),
    [
        ([PASSED, PASSED], 2, "passed"),
        ([PASSED], 1, "passed"),
        ([failed("AssertionError: a"), failed("AssertionError: a")], 2, "reproduced"),
        # One exit status, two assertions: the command fails, the failure is not the same.
        ([failed("AssertionError: length should be four"), failed("AssertionError: order should be stable")], 2,
         "inconsistent"),
        ([failed("AssertionError: a", 1), failed("AssertionError: a", 2)], 2, "inconsistent"),
        ([failed("AssertionError: a"), PASSED], 2, "unreliable"),
        ([PASSED, failed("AssertionError: a")], 2, "unreliable"),
        ([failed("AssertionError: a"), {"result": "environment", "exit_code": 127}], 2, "environment"),
        ([failed("AssertionError: a")], 2, "not_run"),
        ([failed("AssertionError: a"), {"result": "not_run"}], 2, "not_run"),
    ],
)
def test_classification_of_the_runs_of_one_check(runs, required, expected):
    assert feedback._classify(runs, required) == expected


def test_symptom_masks_what_belongs_to_the_run_and_nothing_else():
    def shown(text: str, run_id: str = "work-verify-20261205T010203Z-aaaa1111", code: int = 1) -> str:
        return feedback.symptom({"exit_code": code, "stdout_tail": text, "stderr_tail": ""}, run_id)

    scratch = tempfile.gettempdir()
    first = shown(
        "rootdir: /worktrees/repo/work-verify-20261205T010203Z-aaaa1111/verification-round-01\n"
        f"E   AssertionError: kept 5 of 4 words, see {scratch}/run-a1/observed.txt\n"
        "<Parser object at 0x10ab3c9d0> started 2026-12-05T01:02:03.456789\n"
        "=== 1 failed in 0.12s ===\n"
    )
    second = shown(
        "rootdir: /worktrees/repo/work-verify-20261205T010207Z-bbbb2222/verification-round-01\n"
        f"E   AssertionError: kept 5 of 4 words, see {scratch}/run-b2/observed.txt\n"
        "<Parser object at 0x7f00c0ffee10> started 2026-12-05T01:02:07.000001\n"
        "=== 1 failed in 1.03s ===\n",
        run_id="work-verify-20261205T010207Z-bbbb2222",
    )
    assert first == second
    # A number that is not a duration, another message or another exit status is another failure.
    assert first != shown("E   AssertionError: kept 6 of 4 words\n=== 1 failed in 0.12s ===\n")
    assert shown("AssertionError: expected 4, got 5") != shown("AssertionError: expected 4, got 6")
    assert shown("AssertionError: length should be four") != shown("AssertionError: order should be stable")
    assert shown("AssertionError: a") != shown("AssertionError: a", code=2)
    assert shown("took 3 ms") == shown("took 250 ms") and shown("retry 3") != shown("retry 4")


def observation(scope: str = "scope", unavailable: str | None = None, **classes: str) -> dict:
    value = {"check_scope": scope, "checks": {name: {"class": label} for name, label in classes.items()}}
    if unavailable is not None:
        value["unavailable"] = unavailable
    return value


@pytest.mark.parametrize(
    ("before", "after", "selected", "reason"),
    [
        (observation(a="passed", b="reproduced"), observation(a="passed", b="passed"), True, "repaired"),
        (observation(a="passed", b="inconsistent"), observation(a="passed", b="passed"), True, "repaired"),
        (observation(a="passed", b="reproduced"), observation(a="passed", b="reproduced"), False, "not_repaired"),
        (observation(a="passed", b="reproduced"), observation(a="passed", b="inconsistent"), False, "not_repaired"),
        (observation(a="passed", b="reproduced"), observation(a="passed", b="unreliable"), False, "not_repaired"),
        # A repair never pays for a check that used to pass, whatever it does now.
        (observation(a="passed", b="reproduced"), observation(a="reproduced", b="passed"), False, "regressed"),
        (observation(a="passed", b="reproduced"), observation(a="unreliable", b="passed"), False, "regressed"),
        (observation(a="passed", b="reproduced"), observation(a="environment", b="passed"), False, "regressed"),
        # A check that was not reliable before is neither a repair nor a loss.
        (observation(a="unreliable", b="passed"), observation(a="passed", b="passed"), False, "not_repaired"),
        (observation(a="passed", b="reproduced"), observation("other", a="passed", b="passed"), False,
         "not_comparable"),
        (observation(a="passed", b="reproduced"), observation(a="passed"), False, "not_comparable"),
        (observation(a="passed", b="reproduced"), observation(unavailable="cutoff_reached", a="passed", b="passed"),
         False, "observation_incomplete"),
    ],
)
def test_later_draft_is_selected_only_for_a_repair_without_a_loss(before, after, selected, reason):
    decision = feedback.decide(before, after)
    assert (decision["selected"], decision["reason"]) == (selected, reason)


def test_terminal_block_carries_counts_and_closed_labels_only():
    block = {
        "schema": feedback.PROJECTION_SCHEMA,
        "status": "finished",
        "stop": "regressed",
        "reviewed_checks": 3,
        "rounds": 1,
        "rounds_selected": 0,
        "selected": "first_draft",
        "first_draft": SUFFIX_FAILS,
        "selected_draft": SUFFIX_FAILS,
    }
    assert feedback.sanitize_projection(dict(block)) == block
    leaking = {**block, "command": "python3 secret.py", "stop": "see /private/path", "first_draft": {"passed": "3"}}
    assert feedback.sanitize_projection(leaking) == {
        key: value for key, value in block.items() if key != "first_draft"
    } | {"stop": "unknown"}
    for malformed in (None, [], {**block, "schema": "other"}, {**block, "rounds": -1}, {**block, "rounds": True},
                      {**block, "rounds_selected": 2}, {**block, "selected": "newest"}, {**block, "status": "done"}):
        assert feedback.sanitize_projection(malformed) is None


def gate_controller(**changes):
    check = {"id": "ac1-check1", "command": "python3 -c 'assert 1'", "criterion_id": "export", "criterion_index": 1}
    args = {
        "partial_review_feedback": True, "workflow": "suite", "control_profile": "legacy", "hosted_run_json": True,
        "external_live_workdir": None, "verify_command": None,
    }
    review = {"started": True, "reason": REVIEW_REASON, "reviewed_checks": (check,)}
    invocation = {"failure": None, "stop_reason": REVIEW_REASON}
    progress = {"phase": "p0_saved", "p0": {"executed": True, "status": "completed", "stopped": None}}
    plugin = {"requires_complete_public_review": True}
    extra = {"_gate": None, "_rpc_public_check": False, "aborted": False}
    sealed = changes.pop("sealed", "checkpoint")
    for key, value in changes.items():
        next(group for group in (args, review, invocation, progress, plugin, extra) if key in group)[key] = value
    candidate = SimpleNamespace(tree="tree", checkpoint="checkpoint")
    stages = {"p0": {"candidate_tree": "tree", "candidate_checkpoint": sealed}}
    controller = SimpleNamespace(
        _args=SimpleNamespace(**args),
        _gate=extra["_gate"],
        _rpc_public_check=extra["_rpc_public_check"],
        _plugin=SimpleNamespace(**plugin),
        _invocation=SimpleNamespace(public_review=SimpleNamespace(**review), **invocation),
        _abort=SimpleNamespace(is_set=lambda: extra["aborted"]),
        _phase=lambda state: progress["phase"],
        _progress=lambda state: progress,
        _stages=lambda state: stages,
    )
    state = SimpleNamespace(status="active", acceptance=None, delivery=None, candidate=candidate)
    return controller, state, check


def test_stage_applies_to_the_closed_review_of_a_hosted_suite_only():
    controller, state, check = gate_controller()
    assert feedback.reviewed_checks(controller, state) == [check]


@pytest.mark.parametrize(
    "change",
    [
        {"partial_review_feedback": False},
        {"workflow": "benchmark"},
        {"control_profile": "unified"},
        {"hosted_run_json": False},
        {"verify_command": "make test"},
        {"external_live_workdir": "/somewhere"},
        {"_gate": object()},
        {"_rpc_public_check": True},
        {"requires_complete_public_review": False},
        {"aborted": True},
        {"failure": {"reason": "runtime_error"}},
        # The invocation is ending for another reason than the review.
        {"stop_reason": "cutoff_reached"},
        {"started": False},
        {"reason": "storage_capacity"},
        {"phase": "brief_bound"},
        {"p0": {"executed": True, "status": "failed", "stopped": None}},
        {"p0": {"executed": True, "status": "completed", "stopped": "cutoff_reached"}},
        {"sealed": "another checkpoint"},
        {"reviewed_checks": ()},
        # A malformed carriage is not partially trusted.
        {"reviewed_checks": ({"id": "ac1-check1", "command": " ", "criterion_id": "export", "criterion_index": 1},)},
        {"reviewed_checks": ({"id": "../x", "command": "true", "criterion_id": "export", "criterion_index": 1},)},
    ],
)
def test_stage_stays_out_of_every_other_path(change):
    controller, state, _check = gate_controller(**change)
    assert feedback.reviewed_checks(controller, state) is None


def test_measurement_is_the_invocations_public_verification_only_after_a_complete_review():
    marker = {"schema": feedback.SCHEMA, "rounds": []}
    assert feedback.measures_only({"phase": "p0_saved", "partial_review_feedback": marker})
    assert feedback.measures_only({"phase": "p0_started", "partial_review_feedback": marker})
    assert feedback.measures_only({"phase": "clarification_started", "partial_review_feedback": marker})
    # Once the review completed and the brief is bound, Core's verification covers every criterion.
    assert not feedback.measures_only({"phase": "brief_bound", "partial_review_feedback": marker})
    assert not feedback.measures_only({"phase": "p0_saved"})
    assert not feedback.measures_only({"phase": "p0_saved", "partial_review_feedback": {"schema": "other"}})
