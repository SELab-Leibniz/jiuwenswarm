# Copyright (c) 2026 Chrys. All rights reserved.

"""Version-control workflow requests are delivery, not acceptance criteria.

DeepSWE ends every task with "work on this in a new branch from main and commit
everything when you are done". The hosted harness collects and commits the
patch itself, and no public check of a detached candidate can show a branch or
commit; in #49 such a criterion stopped 105 of 117 public reviews. The
instructions that produce criteria, plans, public checks and the task brief
now say so, while restrictions on the delivered content stay criteria.
"""

from __future__ import annotations

import json
from dataclasses import replace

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


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_goal_contract_excludes_version_control_workflow_and_keeps_content_restrictions():
    text = _flat(pact_goal_contract_instructions())

    assert "Version-control workflow is not an acceptance criterion" in text
    for action in ("new branch from main", "committing everything", "pushing", "pull request"):
        assert action in text, action
    assert "carried out by the delivery step" in text
    # The boundary: what the delivered content must or must not contain stays a criterion.
    assert "a restriction on the delivered content itself stays a criterion" in text
    for restriction in ("files that must or must not change", "files or tests that must be added",
                        "dependencies that must not be introduced"):
        assert restriction in text, restriction


def test_the_initial_plan_makes_no_mission_of_version_control_workflow():
    text = _flat(pact_initial_plan_instructions())

    assert "never a mission, an objective or a verification intent" in text
    assert "source branch obligation" not in text
    assert "committed source branch" not in text
    # Content restrictions on the final artifact are still preserved by the plan.
    assert "Preserve the user's restrictions on files in that artifact" in text


def test_public_checks_never_require_a_branch_or_commit_layout():
    text = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert "Never require a named branch, ref or particular commit layout" in text
    assert "only when the task specifies one" not in text
    assert "Branch membership needs authoritative refs" not in text


def test_the_task_brief_leaves_version_control_workflow_to_delivery():
    brief = _flat(task_brief(
        "Fix the parser." + DEEPSWE_TAIL, "",
        {"memory": {"text": ""}, "localization": {"text": ""}, "goal_contract": {}, "initial_plan": {}},
    ))

    assert "carried out by the delivery step after acceptance" in brief
    assert "do not judge it on them" in brief
    assert "Restrictions on the delivered content itself still apply" in brief


@pytest.mark.asyncio
async def test_a_task_ending_with_the_deepswe_delivery_sentence_runs_the_suite_unchanged(tmp_path, git_repo_factory):
    args = trial(tmp_path, git_repo_factory)
    args.task.write_text(TASK + DEEPSWE_TAIL)
    calls: list = []

    outcome = await LongHorizonBenchmark(replace(args), plugin=plugin(calls)).run()

    report = json.loads(outcome.selection.read_text())
    assert not outcome.internal_failure, report["internal_failure"]
    assert report["internal_accepted"] and report["delivered"], report
    contract_prompt = next(prompt for label, _workdir, prompt in calls if label == "[SUITE_GOAL_CONTRACT]")
    assert "new branch from main" in contract_prompt
    assert "never make them a criterion" in contract_prompt
    repair_prompt = next(prompt for label, _workdir, prompt in calls if label == "[SUITE_P1_REPAIR]")
    assert "carried out by the delivery step after acceptance" in repair_prompt
    review_prompts = [prompt for label, _workdir, prompt in calls if label == "reviewer"]
    assert review_prompts and all("never propose a check for them or report them as a gap" in prompt
                                  for prompt in review_prompts)
