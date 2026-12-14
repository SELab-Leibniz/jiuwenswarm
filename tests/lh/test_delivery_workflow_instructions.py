# Copyright (c) 2026 Chrys. All rights reserved.

"""Version-control workflow of doing the work is outside the candidate's acceptance scope.

DeepSWE ends every task with "work on this in a new branch from main and commit
everything when you are done". No public check of a detached candidate can show
a branch or a commit; in #49 such a criterion stopped 105 of 117 public reviews.
The instructions that produce criteria, plans, public checks, the task brief and
the review addendum now leave that workflow out of the acceptance scope. They
promise nothing about who performs it: LH's delivery path exports the candidate
and applies its files, and creates no branch, delivery commit, push or pull
request. Git behavior the software itself must have, and restrictions on the
delivered content, stay criteria.
"""

from __future__ import annotations

import json
import re

import pytest

from jiuwenswarm.lh import LongHorizonBenchmark
from jiuwenswarm.lh.suite import task_brief
from jiuwenswarm.long_horizon.clarification.prompts import (
    pact_goal_contract_instructions,
    pact_initial_plan_instructions,
)
from jiuwenswarm.long_horizon.clarification.verification import PUBLIC_VERIFICATION_INSTRUCTIONS
from test_suite_flow import TASK, plugin, trial

DEEPSWE_TAIL = "\nIMPORTANT: Please work on this in a new branch from main and commit everything when you are done.\n"
# Wording that would promise someone performs the workflow later.
PROMISES = (
    re.compile(r"(carried out|performed|completed|done|handled|executed|made)\s+(by|in|during)\s+the\s+delivery"),
    re.compile(r"\bdelivery step\b"),
    re.compile(r"after\s+(acceptance|verified promotion|promotion|the checks)"),
    re.compile(r"primary agent performs"),
    re.compile(r"(will|is going to)\s+(create|commit|push|open)"),
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _brief() -> str:
    return task_brief(
        "Fix the parser." + DEEPSWE_TAIL, "",
        {"memory": {"text": ""}, "localization": {"text": ""}, "goal_contract": {}, "initial_plan": {}},
    )


STATIC = {
    "goal-contract": pact_goal_contract_instructions,
    "initial-plan": pact_initial_plan_instructions,
    "public-verification": lambda: PUBLIC_VERIFICATION_INSTRUCTIONS,
    "task-brief": _brief,
}


def _promises(text: str) -> list[str]:
    lowered = _flat(text).lower()
    return [pattern.pattern for pattern in PROMISES if pattern.search(lowered)]


@pytest.mark.parametrize("name", sorted(STATIC))
def test_no_instruction_promises_that_anyone_performs_the_workflow(name):
    assert _promises(STATIC[name]()) == []


def test_the_goal_contract_excludes_the_workflow_of_doing_the_work():
    text = _flat(pact_goal_contract_instructions())

    assert "version-control workflow of doing this work is outside the candidate's acceptance scope" in text
    # DeepSWE's own sentence: a new branch from main, committing everything.
    for action in ("new branch from main", "committing everything", "pushing", "pull request"):
        assert action in text, action
    assert "Never make such a request a criterion or part of one" in text
    assert "up to the caller or host" in text


def test_git_behavior_the_software_must_have_stays_a_criterion():
    text = _flat(pact_goal_contract_instructions())

    assert "Git behavior the software itself must have stays a criterion" in text
    assert "implementing an API that lists branches" in text
    assert "making the program create a commit at run time" in text
    assert "Git behavior the software itself must have is ordinary mission work" in _flat(pact_initial_plan_instructions())
    assert "A criterion about Git behavior the software must have is checked like any other behavior" in _flat(
        PUBLIC_VERIFICATION_INSTRUCTIONS)
    assert "Git behavior the software must have" in _flat(_brief())


def test_restrictions_on_the_delivered_content_stay_criteria():
    text = _flat(pact_goal_contract_instructions())

    assert "A restriction on the delivered content itself also stays a criterion" in text
    for restriction in ("files that must or must not change", "files or tests that must be added",
                        "dependencies that must not be introduced"):
        assert restriction in text, restriction
    assert "Preserve the user's restrictions on files in that artifact" in _flat(pact_initial_plan_instructions())
    assert "restrictions on the delivered content itself, still apply" in _flat(_brief())


def test_plans_and_public_checks_keep_no_branch_or_commit_obligation():
    plan = _flat(pact_initial_plan_instructions())
    checks = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert "never a mission, an objective or a verification intent" in plan
    assert "source branch obligation" not in plan and "committed source branch" not in plan
    assert "Never require a named branch, ref or particular commit layout for the work itself" in checks
    assert "only when the task specifies one" not in checks
    assert "Branch membership needs authoritative refs" not in checks


@pytest.mark.asyncio
async def test_a_task_ending_with_the_deepswe_sentence_runs_unchanged_and_no_prompt_promises_delivery(
    tmp_path, git_repo_factory,
):
    args = trial(tmp_path, git_repo_factory)
    args.task.write_text(TASK + DEEPSWE_TAIL)
    calls: list = []

    outcome = await LongHorizonBenchmark(args, plugin=plugin(calls)).run()

    report = json.loads(outcome.selection.read_text())
    assert not outcome.internal_failure, report["internal_failure"]
    assert report["internal_accepted"] and report["delivered"], report
    prompts: dict[str, list[str]] = {}
    for label, _workdir, prompt in calls:
        prompts.setdefault(label, []).append(prompt)
    contract = prompts["[SUITE_GOAL_CONTRACT]"][0]
    assert "new branch from main" in contract and "never make them a criterion" in contract
    assert "Git behavior the software must have" in contract
    assert "outside the candidate's acceptance scope" in prompts["[SUITE_P1_REPAIR]"][0]
    assert all("never propose a check for them or report them as a gap" in prompt for prompt in prompts["reviewer"])
    # Every instruction the run actually sent: Goal Contract, P1 repair, manager, reviewer and worker turns.
    for label in ("[SUITE_GOAL_CONTRACT]", "[SUITE_P1_REPAIR]", "[SUITE_MANAGER]", "reviewer", "worker"):
        assert label in prompts, label
        for prompt in prompts[label]:
            assert _promises(prompt) == [], (label, _promises(prompt))
