# Copyright (c) 2026 Chrys. All rights reserved.

"""A public obligation whose own review left no method at all reaches its author.

The runs enter through the hosted ``--run-json --lh`` suite entry with the real
native plugin; only the model is scripted (see ``partial_review_support`` and
``roster_project_support``). The task promises two independent public
behaviours. The first is reviewed strictly and its registered method passes on
every draft that honors it. The review of the second returns no method at all,
so no registered check observes it: every registered check passes on a draft
that is wrong exactly there, and the invocation delivers it.

The same question that re-checks the registered methods therefore also carries
the criteria this review left without any method, with the reason that review
gave. For such a criterion there is no reviewed wording to hold a command to,
so the obligation has to be a whole clause of the original requirement or of an
explicit constraint, and a side that did not propose the command audits exactly
its bytes against that requirement -- including whether the obligation has a
public observation here at all. Only an approved command becomes a check, and
only running it says anything about the draft.

Nothing about the review changes: the criterion stays unverified and keeps
being counted as unverified, and the record names the criteria that still have
no check, so a gap that stayed open is readable instead of being reported as a
defect of the product.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from partial_review_support import Script, run_hosted
from roster_project_support import (
    ALTERNATIVE,
    BRANCH_METHOD,
    BRANCH_TASK_CLAUSE,
    COMPLETE,
    EVERY_OBLIGATION,
    IGNORES_TEMPLATE,
    OVERFLOW_COMBINATION,
    OVERFLOW_COMBINATION_INVERTED,
    OVERFLOW_TASK_CLAUSE,
    PRIVATE_DETAIL,
    RESTATED_OVERFLOW,
    TASK,
    caller_results,
    rosterkit,
)

REVIEW_REASON = "public_evidence_unavailable"
# The criteria whose methods are generated and independently reviewed, and the
# one whose own review returns no method for it. ``branch`` is always
# unavailable as well, and is a requirement about the work rather than about
# the delivered package: no check of a candidate checkout observes it.
REVIEWED = ("export", "joined")
WITHOUT_METHOD = ("overflow",)
REGISTERED_CHECKS = ["suite-ac1-check1", "suite-ac2-check1"]
# The name an observation of the third criterion is registered under: no
# generated method of that criterion could carry it.
ADDED_CHECK = "suite-ac3-check101"
# What the review of the overflow criterion says about itself.
NO_METHOD_REASON = (
    "No generated method of this criterion survived its independent review: each proposal "
    "asserted an internal helper the requirement does not name, so this criterion has no "
    "public check."
)


def script(**extra) -> Script:
    return Script(
        project=rosterkit(),
        first_draft=extra.pop("first_draft", IGNORES_TEMPLATE),
        reviewed=REVIEWED,
        without_method=WITHOUT_METHOD,
        **extra,
    )


def summary(run) -> dict:
    return run.finished["partial_review_feedback"]


def coverage(run) -> dict:
    return run.feedback["coverage"]


def registered(run) -> list[str]:
    return [row["name"] for row in run.state.checks]


def public_failures(prompt: str) -> list[dict]:
    return json.JSONDecoder().raw_decode(prompt.split("Public failures in every run:\n", 1)[1])[0]


def open_criteria(prompt: str) -> list[dict]:
    """The criteria the question showed as having no registered check."""
    return json.JSONDecoder().raw_decode(
        prompt.split("Criteria with no registered check, and the reason their own review gave:\n", 1)[1]
    )[0]


def reviewed_commands(prompt: str) -> dict[str, list[str]]:
    """The commands the question showed as registered, per reviewed criterion.

    The question embeds a command with ``json.dumps``, so a multi-line command
    is not a substring of the prompt: this reads the question's own JSON.
    """
    rows = json.JSONDecoder().raw_decode(
        prompt.split("Independently reviewed criteria and their registered commands:\n", 1)[1]
    )[0]
    return {row["criterion_id"]: row["registered_commands"] for row in rows}


def assert_review_still_incomplete(run) -> None:
    """The review closed incomplete and nothing here moved it, or the Work, on."""
    assert run.exit_code == 0
    assert run.finished["outcome"]["stop_reason"] == REVIEW_REASON
    assert run.finished["outcome"]["internal_failure"] is False
    assert run.report["long_horizon"]["phase"] == "p0_saved"
    assert run.report["internal_accepted"] is False and run.report["delivered"] is False
    assert run.report["public_verification"] is None
    assert run.state.acceptance is None and run.state.delivery is None
    # A criterion without an independently reviewed method of its own stays
    # unverified and stays counted as unverified, with or without an added check.
    review = run.feedback["review"]
    assert review["reviewed_criteria"] == ["export", "joined"]
    assert review["unverified_criteria"] == ["overflow", "branch"]
    assert (review["reviewed_count"], review["required_count"]) == (2, 4)


# -- the obligation no method observes --------------------------------------


@pytest.mark.asyncio
async def test_a_criterion_left_without_a_method_still_reaches_its_author(tmp_path):
    # Both registered methods pass on the first draft, which is wrong only for
    # the behaviour the third criterion promises and nothing checks.
    run = await run_hosted(
        tmp_path,
        script(
            later_drafts=(COMPLETE,),
            counterexamples={"overflow": OVERFLOW_COMBINATION},
            counterexample_quotes={"overflow": OVERFLOW_TASK_CLAUSE},
        ),
    )

    assert_review_still_incomplete(run)
    # What the caller collects answers every public obligation of the task.
    assert run.delivered_words() == COMPLETE
    assert caller_results(run.repository) == EVERY_OBLIGATION
    # The observation is a registered check of the criterion it was proposed
    # for, under a name no generated method of that criterion could carry.
    assert registered(run) == [*REGISTERED_CHECKS, ADDED_CHECK]
    assert coverage(run)["status"] == "registered"
    assert coverage(run)["registered"] == [ADDED_CHECK]
    # The record says which criteria the question could cover and which of them
    # still have no check at all.
    assert coverage(run)["pending_criteria"] == ["branch", "overflow"]
    assert coverage(run)["uncovered_criteria"] == ["branch"]
    assert [row["status"] for row in coverage(run)["reviews"]] == ["approved"]
    # The author was handed that failure, not a claim about coverage.
    assert len(run.worker.author_prompts) == 2
    (shown,) = public_failures(run.worker.author_prompts[1])
    assert (shown["name"], shown["exit_code"]) == (ADDED_CHECK, 1)
    assert "caller overflow text ignored" in shown["stderr_tail"]
    assert "added after that review" in run.worker.author_prompts[1]
    assert (summary(run)["rounds"], summary(run)["rounds_selected"]) == (1, 1)
    assert (summary(run)["stop"], summary(run)["selected"]) == ("all_reviewed_checks_passed", "later_draft")
    assert summary(run)["coverage_checks"] == 1


@pytest.mark.asyncio
async def test_the_question_carries_the_open_criterion_its_wording_and_its_own_reason(tmp_path):
    run = await run_hosted(
        tmp_path,
        script(
            counterexamples={"overflow": OVERFLOW_COMBINATION},
            counterexample_quotes={"overflow": OVERFLOW_TASK_CLAUSE},
        ),
    )

    criteria = rosterkit().criteria
    (asked,) = run.worker.coverage_prompts
    # Every criterion with no registered check is listed with its own original
    # wording and the reason its own review gave -- including the one about the
    # work itself, which no check of a candidate checkout can observe.
    assert open_criteria(asked) == [
        {
            "criterion_id": "branch",
            "criterion": criteria["branch"],
            "its_own_review_found_no_public_check_because": (
                "Registered checks run in a detached candidate checkout: no branch ref or reflog is supplied, "
                "so the branch the commits were made on cannot be observed."
            ),
        },
        {
            "criterion_id": "overflow",
            "criterion": criteria["overflow"],
            "its_own_review_found_no_public_check_because": NO_METHOD_REASON,
        },
    ]
    # The reviewed criteria and their commands are in the same question, and the
    # draft being judged is in neither.
    assert criteria["joined"] in asked
    assert reviewed_commands(asked) == {name: [rosterkit().checks[name]] for name in REVIEWED}
    assert IGNORES_TEMPLATE not in asked and "names[:limit]" not in asked
    # The audit of the proposal is told that this criterion has no method, with
    # the same reason, and reads the requirement and the command, not the draft.
    (audited,) = run.worker.coverage_review_prompts
    assert NO_METHOD_REASON in audited
    assert "Obligation the proposal quotes from that criterion:\n" + OVERFLOW_TASK_CLAUSE + "\n" in audited
    assert "more='+{n}') == 'ada, bo +1'" in audited
    assert IGNORES_TEMPLATE not in audited and "names[:limit]" not in audited
    # The side that proposed the command did not answer its own audit.
    (asked_root,), (audit_root,) = run.worker.coverage_roots, run.worker.coverage_review_roots
    assert asked_root != audit_root
    assert "public-coverage-counterexample-review" in audit_root
    assert "public-coverage-counterexample-review" not in asked_root


@pytest.mark.asyncio
async def test_the_observation_of_an_open_criterion_is_asked_once_across_a_restart(tmp_path):
    # The author's turn changes nothing, so the restarted invocation finds the
    # same registered observation failing on the same tree and asks nobody.
    run = await run_hosted(
        tmp_path,
        script(
            counterexamples={"overflow": OVERFLOW_COMBINATION},
            counterexample_quotes={"overflow": OVERFLOW_TASK_CLAUSE},
        ),
        invocations=2,
    )

    assert len(run.worker.coverage_prompts) == 1
    # The approval the record carries binds these exact bytes, so the second
    # invocation registers the same observation without auditing it again.
    assert len(run.worker.coverage_review_prompts) == 1
    assert len(run.worker.author_prompts) == 2
    assert "benchmark-worker" not in run.dispatches[1]
    assert registered(run) == [*REGISTERED_CHECKS, ADDED_CHECK]
    assert run.delivered_words() == IGNORES_TEMPLATE
    assert summary(run)["stop"] == "same_feedback_repeated"
    assert (summary(run)["reviewed_checks"], summary(run)["coverage_checks"]) == (3, 1)
    # Still unverified on the second invocation, with the check in the subset.
    assert run.feedback["review"]["unverified_criteria"] == ["overflow", "branch"]


# -- the good first draft, and the gaps that stay gaps ------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("draft", [COMPLETE, ALTERNATIVE], ids=["correct", "another-implementation"])
async def test_a_draft_that_honors_the_open_obligation_keeps_its_delivery(tmp_path, draft):
    run = await run_hosted(
        tmp_path,
        script(
            first_draft=draft,
            later_drafts=(IGNORES_TEMPLATE,),
            counterexamples={"overflow": OVERFLOW_COMBINATION},
            counterexample_quotes={"overflow": OVERFLOW_TASK_CLAUSE},
        ),
    )

    assert_review_still_incomplete(run)
    # The added observation passes, so nothing was handed over and no draft was
    # asked for: what the caller collects is the first draft.
    assert run.delivered_words() == draft
    assert caller_results(run.repository) == EVERY_OBLIGATION
    assert len(run.worker.author_prompts) == 1
    assert run.feedback["rounds"] == []
    assert coverage(run)["registered"] == [ADDED_CHECK]
    assert (summary(run)["stop"], summary(run)["selected"]) == ("all_reviewed_checks_passed", "first_draft")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quote", "reason"),
    [
        (RESTATED_OVERFLOW, "not_grounded"),
        (rosterkit().criteria["overflow"], "not_grounded"),
        ("a caller-supplied `more`", "not_grounded"),
    ],
    ids=["restated-in-other-words", "the-criterion-written-from-it", "a-fragment-of-the-clause"],
)
async def test_an_obligation_the_requirement_does_not_state_itself_is_refused(tmp_path, quote, reason):
    # A criterion left without a method has no reviewed wording of its own, so
    # a quote that is not the requirement's own whole clause admits nothing.
    # The draft the invocation would deliver, and the recorded gap, stay as they
    # were: a proposal nobody could ground is not a defect of the product.
    run = await run_hosted(
        tmp_path,
        script(
            later_drafts=(COMPLETE,),
            counterexamples={"overflow": OVERFLOW_COMBINATION},
            counterexample_quotes={"overflow": quote},
        ),
    )

    assert_review_still_incomplete(run)
    assert coverage(run)["status"] == "no_usable_proposal"
    assert coverage(run)["refusals"] == [{"criterion_id": "overflow", "reason": reason}]
    assert coverage(run)["registered"] == [] and coverage(run)["reviews"] == []
    assert coverage(run)["uncovered_criteria"] == ["branch", "overflow"]
    # Nothing was audited, nothing was registered, nothing was handed over.
    assert run.worker.coverage_review_prompts == []
    assert registered(run) == REGISTERED_CHECKS
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == IGNORES_TEMPLATE
    assert caller_results(run.repository) == {**EVERY_OBLIGATION, "custom": False}
    assert summary(run)["stop"] == "all_reviewed_checks_passed"
    assert "coverage_checks" not in summary(run)


@pytest.mark.asyncio
async def test_a_requirement_about_the_work_itself_is_left_to_its_audit(tmp_path):
    # The quoted clause is the requirement's own, and the obligation is still
    # not one a check of a candidate checkout observes. The audit says so, and
    # the correct first draft is delivered unchanged.
    run = await run_hosted(
        tmp_path,
        script(
            first_draft=COMPLETE,
            later_drafts=(IGNORES_TEMPLATE,),
            counterexamples={"branch": BRANCH_METHOD},
            counterexample_quotes={"branch": BRANCH_TASK_CLAUSE},
            counterexample_reviews={"branch": None},
        ),
    )

    assert_review_still_incomplete(run)
    assert run.delivered_words() == COMPLETE
    assert caller_results(run.repository) == EVERY_OBLIGATION
    assert len(run.worker.author_prompts) == 1
    # The audit was paid for once, for exactly that one command, and found no
    # observable public check for the obligation it quotes.
    assert len(run.worker.coverage_review_prompts) == 1
    assert coverage(run)["status"] == "not_approved"
    assert [row["status"] for row in coverage(run)["reviews"]] == ["unavailable"]
    assert coverage(run)["registered"] == []
    assert coverage(run)["uncovered_criteria"] == ["branch", "overflow"]
    assert registered(run) == REGISTERED_CHECKS
    assert summary(run)["stop"] == "all_reviewed_checks_passed"


@pytest.mark.asyncio
async def test_a_proposal_the_audit_corrects_cannot_take_the_correct_draft_away(tmp_path):
    # The proposal quotes the requirement's own clause and asserts the opposite
    # of what it promises. It runs, it fails on every correct draft, and an
    # implementer following it would return the default overflow text. The
    # audit stands behind the obligation's own expectation instead, so the
    # proposal never becomes a check.
    run = await run_hosted(
        tmp_path,
        script(
            first_draft=COMPLETE,
            later_drafts=(IGNORES_TEMPLATE,),
            counterexamples={"overflow": OVERFLOW_COMBINATION_INVERTED},
            counterexample_quotes={"overflow": OVERFLOW_TASK_CLAUSE},
            counterexample_reviews={"overflow": OVERFLOW_COMBINATION},
        ),
    )

    assert_review_still_incomplete(run)
    assert run.delivered_words() == COMPLETE
    assert caller_results(run.repository) == EVERY_OBLIGATION
    assert len(run.worker.author_prompts) == 1
    assert run.feedback["rounds"] == []
    assert [row["status"] for row in coverage(run)["reviews"]] == ["other_command"]
    assert coverage(run)["status"] == "not_approved"
    assert coverage(run)["uncovered_criteria"] == ["branch", "overflow"]
    assert registered(run) == REGISTERED_CHECKS


@pytest.mark.asyncio
async def test_a_reply_that_proposes_nothing_records_every_gap_it_left(tmp_path):
    # The side that wrote the registered methods adds nothing. Two criteria of
    # the task still have no check, and that is what the record says; the draft
    # and the stop are what they were.
    run = await run_hosted(tmp_path, script(first_draft=COMPLETE))

    assert_review_still_incomplete(run)
    assert len(run.worker.coverage_prompts) == 1
    assert run.worker.coverage_review_prompts == []
    assert coverage(run)["asked"] is True
    assert coverage(run)["status"] == "sound"
    assert coverage(run)["pending_criteria"] == ["branch", "overflow"]
    assert coverage(run)["uncovered_criteria"] == ["branch", "overflow"]
    assert registered(run) == REGISTERED_CHECKS
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == COMPLETE
    assert summary(run)["stop"] == "all_reviewed_checks_passed"


@pytest.mark.asyncio
async def test_an_observation_that_asserts_an_unpromised_detail_is_not_registered(tmp_path):
    # The command quotes the requirement's own clause and asserts an internal
    # structure instead of the result that clause promises. The audit returns
    # the obligation's own expectation, so nothing is registered.
    run = await run_hosted(
        tmp_path,
        script(
            first_draft=ALTERNATIVE,
            counterexamples={"overflow": PRIVATE_DETAIL},
            counterexample_quotes={"overflow": OVERFLOW_TASK_CLAUSE},
            counterexample_reviews={"overflow": OVERFLOW_COMBINATION},
        ),
    )

    assert run.delivered_words() == ALTERNATIVE
    assert caller_results(run.repository) == EVERY_OBLIGATION
    assert [row["status"] for row in coverage(run)["reviews"]] == ["other_command"]
    assert coverage(run)["registered"] == []
    assert len(run.worker.author_prompts) == 1


# -- what the carriage and the record admit, without a run --------------------


CRITERION = rosterkit().criteria["overflow"]
OPEN_ROW = {
    "criterion_index": 3,
    "criterion_id": "overflow",
    "criterion": {"id": "overflow", "text": CRITERION},
    "phase": "generation",
    "stop_class": "evidence_unavailable",
    "reason": NO_METHOD_REASON,
}
CARRIED = [
    {"id": "ac1-check1", "command": "registered", "criterion_id": "export", "criterion_index": 1,
     "criterion_text": rosterkit().criteria["export"]},
]


def controller_with(rows, required=("export", "overflow", "branch")) -> SimpleNamespace:
    review = SimpleNamespace(required_criteria=tuple(required), unreviewed_criteria=tuple(rows))
    return SimpleNamespace(_invocation=SimpleNamespace(public_review=review))


@pytest.mark.parametrize(
    ("row", "kept"),
    [
        (OPEN_ROW, True),
        ({**OPEN_ROW, "criterion": {"id": "overflow", "text": "   "}}, False),
        ({**OPEN_ROW, "criterion": {"id": "overflow"}}, False),
        ({**OPEN_ROW, "criterion": {"id": "overflow", "text": "x" * 2001}}, False),
        ({**OPEN_ROW, "criterion": {"id": "export", "text": CRITERION}}, False),
        ({**OPEN_ROW, "criterion_index": 1}, False),
        ({**OPEN_ROW, "criterion_index": "3"}, False),
        ({**OPEN_ROW, "criterion_index": 0}, False),
        ({**OPEN_ROW, "reason": ""}, False),
        ({**OPEN_ROW, "reason": None}, False),
        ({**OPEN_ROW, "criterion": {"id": "not a criterion id", "text": CRITERION}}, False),
        ({**OPEN_ROW, "criterion": {"id": "unasked", "text": CRITERION}}, False),
        ("not a row", False),
    ],
    ids=["an-open-criterion", "blank-wording", "no-wording", "wording-beyond-the-contract", "already-reviewed",
         "position-of-a-reviewed-criterion", "position-not-a-number", "position-out-of-range", "no-reason",
         "reason-not-text", "foreign-id", "not-required-by-this-task", "not-an-object"],
)
def test_only_a_criterion_this_review_left_open_is_carried(row, kept):
    from jiuwenswarm.lh.partial_review_feedback import pending_criteria

    rows = pending_criteria(controller_with([row]), CARRIED)
    assert len(rows) == int(kept)
    if kept:
        assert rows == [
            {
                "criterion_id": "overflow",
                "criterion_index": 3,
                "criterion_text": CRITERION,
                "reason": NO_METHOD_REASON,
            }
        ]


def test_two_open_criteria_cannot_claim_the_same_position():
    from jiuwenswarm.lh.partial_review_feedback import pending_criteria

    other = {**OPEN_ROW, "criterion": {"id": "branch", "text": "The work is done in a new branch."}}
    rows = pending_criteria(controller_with([OPEN_ROW, other]), CARRIED)
    assert [row["criterion_id"] for row in rows] == ["overflow"]


def test_a_review_without_the_carriage_leaves_no_open_criterion():
    from jiuwenswarm.lh.partial_review_feedback import pending_criteria

    assert pending_criteria(controller_with([]), CARRIED) == []
    assert pending_criteria(SimpleNamespace(_invocation=SimpleNamespace(public_review=SimpleNamespace())), []) == []


def block(rows) -> str:
    return "text\n<pact-coverage-counterexample>" + json.dumps(rows) + "</pact-coverage-counterexample>\ntext"


def one(criterion="overflow", command=OVERFLOW_COMBINATION, quote=OVERFLOW_TASK_CLAUSE) -> dict:
    return {"criterion_id": criterion, "command": command, "observation": quote, "rationale": "r"}


PENDING = {"overflow": {"criterion_index": 3, "criterion_text": CRITERION, "reason": NO_METHOD_REASON}}
# Two whole sentences of the task, as they stand in it.
TWO_CLAUSES = TASK[TASK.index("Otherwise the first") : TASK.index(OVERFLOW_TASK_CLAUSE) + len(OVERFLOW_TASK_CLAUSE)]


@pytest.mark.parametrize(
    ("row", "admitted", "reasons"),
    [
        (one(), 1, []),
        (one(quote=TWO_CLAUSES), 1, []),
        (one(quote=CRITERION), 0, ["not_grounded"]),
        (one(quote=RESTATED_OVERFLOW), 0, ["not_grounded"]),
        (one(quote="`more` is what the overflow text uses"), 0, ["not_grounded"]),
        (one(criterion="joined"), 0, ["not_grounded"]),
        (one(criterion="joined", quote=rosterkit().criteria["joined"]), 1, []),
        (one(criterion="invented"), 0, ["unreviewed_criterion"]),
        (one(command="true"), 0, ["unusable_command"]),
    ],
    ids=["a-whole-clause-of-the-task", "two-whole-clauses-of-the-task", "the-criterion-written-from-it",
         "restated-in-other-words", "a-fragment-of-the-clause",
         "the-tasks-clause-does-not-admit-a-reviewed-criterion", "a-reviewed-criterions-own-wording",
         "a-criterion-of-no-review", "a-command-that-asserts-nothing"],
)
def test_an_open_criterion_admits_only_the_requirements_own_clause(row, admitted, reasons):
    from jiuwenswarm.lh import coverage_counterexample as counterexample

    # One criterion with an independently reviewed method of its own, and one
    # the review left without any: each is held to its own source of wording.
    accepted, refusals = counterexample.proposals(
        block([row]),
        criteria={"joined": rosterkit().criteria["joined"]},
        commands={"joined": [rosterkit().checks["joined"]]},
        pending=PENDING,
        grounds=(TASK,),
    )
    assert [item["reason"] for item in refusals] == reasons
    assert len(accepted) == admitted


def test_without_the_requirements_text_an_open_criterion_admits_nothing():
    from jiuwenswarm.lh import coverage_counterexample as counterexample

    accepted, refusals = counterexample.proposals(block([one()]), criteria={}, commands={}, pending=PENDING)
    assert accepted == [] and [row["reason"] for row in refusals] == ["not_grounded"]


def test_the_record_names_the_open_criteria_and_the_ones_still_without_a_check():
    from jiuwenswarm.lh import coverage_counterexample as counterexample

    value = counterexample.record(
        status="registered", reviewed=["export"], registered=["suite-ac3-check101"], refusals=[], asked=True,
        pending=["branch", "overflow"], uncovered=["branch"],
    )
    assert value["pending_criteria"] == ["branch", "overflow"]
    assert value["uncovered_criteria"] == ["branch"]
    # A question with no open criterion carries neither key, so a record written
    # before them stays readable.
    plain = counterexample.record(status="sound", reviewed=["export"], registered=[], refusals=[], asked=True)
    assert "pending_criteria" not in plain and "uncovered_criteria" not in plain


def approved(command=OVERFLOW_COMBINATION) -> dict:
    from jiuwenswarm.lh import coverage_counterexample as counterexample

    return {"status": "approved", "command_sha256": counterexample.command_digest(command)}


def test_an_observation_of_an_open_criterion_is_adopted_only_while_it_is_carried():
    from jiuwenswarm.lh.partial_review_feedback import recorded_coverage

    row = {
        "id": "ac3-check101",
        "command": OVERFLOW_COMBINATION,
        "criterion_id": "overflow",
        "criterion_index": 3,
        "criterion_text": CRITERION,
        "approval": approved(),
    }
    marker = {"coverage": {"checks": [row]}}
    pending = [
        {"criterion_id": "overflow", "criterion_index": 3, "criterion_text": CRITERION, "reason": NO_METHOD_REASON},
    ]
    adopted = recorded_coverage(marker, CARRIED, pending)
    assert [item["id"] for item in adopted] == ["ac3-check101"]
    assert adopted[0]["supplied"] is True
    # Without the open criterion in the carriage, and with other wording for it,
    # the row is simply not part of the subset.
    assert recorded_coverage(marker, CARRIED) == []
    assert recorded_coverage(marker, CARRIED, [{**pending[0], "criterion_text": "other wording"}]) == []
    assert recorded_coverage(marker, CARRIED, [{**pending[0], "criterion_index": 4}]) == []
