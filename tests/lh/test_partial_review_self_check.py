"""A draft blocked only by a few unverified checks gets one self-check turn.

The turn's draft is delivered only when a check the kept draft could not verify
now passes and no passing check is lost; otherwise the kept draft stays.
"""

from __future__ import annotations

import pytest

from jiuwenswarm.lh import partial_review_feedback as feedback
from partial_review_support import COMPLETE, REGRESSED, SUFFIX_REPAIRED, Script, probe, run_hosted

# Python's own runner skips the test until whitespace-only text gives an empty
# string: on such a draft the check runs no assertion and stays unverified.
EMPTY_WHEN_READY = probe(
    "import unittest\n"
    "from textkit import truncate_words\n"
    "class WhitespaceOnly(unittest.TestCase):\n"
    "    @unittest.skipUnless(truncate_words('   ', 0) == '', 'not implemented yet')\n"
    "    def test_gives_an_empty_string(self):\n"
    "        self.assertEqual(truncate_words('one two', 0), '...')\n"
    "unittest.main(argv=['x'])\n"
)
REVIEWED = ("export", "unchanged", "suffix", "empty")
BLOCKED = {
    "passed": 3, "reproduced": 0, "inconsistent": 0, "unreliable": 0, "environment": 0, "unknown": 1,
    "method_pending": 0, "not_run": 0,
}
UNVERIFIED = "suite-ac4-check1"


def script(*later: str | None) -> Script:
    return Script(
        first_draft=SUFFIX_REPAIRED, reviewed=REVIEWED, checks={"empty": EMPTY_WHEN_READY}, later_drafts=later,
    )


def summary(run) -> dict:
    return run.finished["partial_review_feedback"]


@pytest.mark.asyncio
async def test_self_check_draft_that_verifies_a_check_is_delivered(tmp_path):
    run = await run_hosted(tmp_path, script(COMPLETE))

    assert summary(run)["first_draft"] == BLOCKED
    assert (summary(run)["rounds"], summary(run)["rounds_selected"]) == (1, 1)
    assert summary(run)["stop"] == "all_reviewed_checks_passed"
    assert run.delivered_words() == COMPLETE
    turn = run.feedback["rounds"][0]
    assert (turn["kind"], turn["decision"], turn["fixed"], turn["lost"]) == (
        "self_check", "later_draft_selected", [UNVERIFIED], [],
    )
    prompt = run.worker.author_prompts[1]
    assert "Self-check your draft" in prompt and "Unverified checks:" in prompt
    assert "not implemented yet" in prompt or "skipped=1" in prompt
    assert run.feedback["self_check"]["status"] == "selected"


@pytest.mark.asyncio
async def test_self_check_draft_that_verifies_nothing_is_not_delivered(tmp_path):
    run = await run_hosted(tmp_path, script("# reread\n" + SUFFIX_REPAIRED))

    assert (summary(run)["stop"], summary(run)["rounds"], summary(run)["rounds_selected"]) == (
        "verification_blocked", 1, 0,
    )
    assert summary(run)["selected_draft"] == BLOCKED
    assert run.delivered_words() == SUFFIX_REPAIRED
    assert run.feedback["rounds"][0]["reason"] == "not_resolved"
    assert len(run.worker.author_prompts) == 2


@pytest.mark.asyncio
async def test_self_check_draft_that_loses_a_passing_check_is_not_delivered(tmp_path):
    # The regressed draft gives an empty string for whitespace-only text, so the
    # unverified check now passes, but short text is no longer returned unchanged.
    run = await run_hosted(tmp_path, script(REGRESSED))

    turn = run.feedback["rounds"][0]
    assert (turn["reason"], turn["fixed"], turn["lost"]) == ("regressed", [UNVERIFIED], ["suite-ac2-check1"])
    assert (summary(run)["stop"], summary(run)["rounds_selected"]) == ("verification_blocked", 0)
    assert run.delivered_words() == SUFFIX_REPAIRED


@pytest.mark.asyncio
async def test_self_check_is_asked_once_per_work_even_across_a_restart(tmp_path):
    run = await run_hosted(tmp_path, script("# reread\n" + SUFFIX_REPAIRED, COMPLETE), invocations=2)

    assert len(run.worker.author_prompts) == 2
    assert summary(run)["rounds"] == 1 and summary(run)["rounds_selected"] == 0
    assert summary(run)["stop"] in ("verification_blocked", "previous_draft_retained")
    assert run.delivered_words() == SUFFIX_REPAIRED


@pytest.mark.asyncio
async def test_too_few_passing_checks_get_no_self_check(tmp_path):
    run = await run_hosted(
        tmp_path,
        Script(first_draft=SUFFIX_REPAIRED, reviewed=("export", "empty"), checks={"empty": EMPTY_WHEN_READY},
               later_drafts=(COMPLETE,)),
    )

    assert len(run.worker.author_prompts) == 1
    assert (summary(run)["stop"], summary(run)["rounds"]) == ("verification_blocked", 0)
    assert summary(run)["self_check"] == {"status": "ineligible", "reason": "below_share"}


def _observation(**classes: str) -> dict:
    return {"check_scope": "s", "checks": {name: {"class": label} for name, label in classes.items()}}


def test_eligibility_and_decision_rules():
    names = ["a", "b", "c", "d", "e"]
    marker = {"rounds": []}
    ok = _observation(a="passed", b="passed", c="passed", d="passed", e="unknown")
    assert feedback.self_check_eligible(marker, ok, names)
    assert not feedback.self_check_eligible({"rounds": [{"kind": "self_check"}]}, ok, names)
    assert not feedback.self_check_eligible(marker, _observation(a="passed", b="passed", c="passed", d="unknown",
                                                                 e="unknown"), names)
    assert not feedback.self_check_eligible(marker, _observation(a="passed", b="passed", c="passed", d="passed",
                                                                 e="unreliable"), names)
    assert not feedback.self_check_eligible(marker, _observation(a="passed", b="passed", c="passed", d="reproduced",
                                                                 e="unknown"), names)
    many = [f"p{i}" for i in range(20)] + [f"u{i}" for i in range(5)]
    five = _observation(**{n: ("unknown" if n.startswith("u") else "passed") for n in many})
    assert not feedback.self_check_eligible(marker, five, many)
    after = _observation(a="passed", b="passed", c="passed", d="passed", e="passed")
    assert feedback.decide_self_check(ok, after)["selected"] is True
    lost = _observation(a="unknown", b="passed", c="passed", d="passed", e="passed")
    assert feedback.decide_self_check(ok, lost)["reason"] == "regressed"
    assert feedback.decide_self_check(ok, ok)["reason"] == "not_resolved"


def test_a_missing_tool_alone_earns_no_self_check():
    names = ["a", "b", "c", "d"]
    witnessed = _observation(a="passed", b="passed", c="passed", d="environment")
    witnessed["checks"]["d"]["runs"] = [{"method_prerequisite": {"kind": "tool_lookup", "value": "x"}}]
    assert not feedback.self_check_eligible({"rounds": []}, witnessed, names)
    witnessed["checks"]["d"]["runs"] = [{"result": "environment"}]
    assert feedback.self_check_eligible({"rounds": []}, witnessed, names)


def test_a_failure_without_a_failed_reading_earns_no_self_check():
    names = ["a", "b", "c", "d"]
    routed = _observation(a="passed", b="passed", c="passed", d="unknown")
    routed["checks"]["d"]["observed_class"] = "reproduced"
    assert not feedback.self_check_eligible({"rounds": []}, routed, names)
    routed["checks"]["d"]["observed_class"] = "unknown"
    routed["checks"]["d"]["runs"] = [{"observed_result": "failed"}]
    assert not feedback.self_check_eligible({"rounds": []}, routed, names)


def test_a_new_repeated_failure_rejects_the_self_check_draft():
    before = _observation(a="passed", b="passed", c="unknown", d="unknown")
    after = _observation(a="passed", b="passed", c="passed", d="reproduced")
    decision = feedback.decide_self_check(before, after)
    assert (decision["selected"], decision["reason"], decision["lost"]) == (False, "regressed", ["d"])


def _unattributed(observation: dict, name: str) -> None:
    row = observation["checks"][name]
    row.update({"class": "unknown", "observed_class": "reproduced",
                "routing": {"route": None, "status": "no_usable_answer"}})
    row["runs"] = [{"observed_result": "failed", "result": "unknown"}] * 2


def test_an_unattributed_failure_among_passing_checks_earns_a_self_check():
    names = [f"p{i}" for i in range(13)] + ["u1", "u2"]
    observation = _observation(**{name: ("unknown" if name.startswith("u") else "passed") for name in names})
    _unattributed(observation, "u1")
    _unattributed(observation, "u2")
    assert feedback.self_check_refusal({"rounds": []}, observation, names) is None
    # A failure a reading placed is not reopened by a self-check.
    observation["checks"]["u2"]["routing"] = {"route": "insufficient_evidence"}
    assert feedback.self_check_refusal({"rounds": []}, observation, names) == "routed_failure"


def test_refusal_labels():
    names = ["a", "b", "c", "d"]
    assert feedback.self_check_refusal({"rounds": [{"kind": "self_check"}]}, {}, names) == "already_used"
    assert feedback.self_check_refusal({"rounds": []}, _observation(a="passed", b="passed", c="passed",
                                                                     d="reproduced"), names) == "repeated_failure"
    assert feedback.self_check_refusal({"rounds": []}, _observation(a="passed", b="passed", c="passed",
                                                                     d="method_pending"), names) == "other_unverified"
    assert feedback.self_check_refusal({"rounds": []}, _observation(a="passed", b="passed", c="unknown",
                                                                     d="unknown"), names) == "below_share"
    tool = _observation(a="passed", b="passed", c="passed", d="environment")
    tool["checks"]["d"]["runs"] = [{"dependency_prerequisite": {"kind": "project_tool"}}]
    assert feedback.self_check_refusal({"rounds": []}, tool, names) == "environment_only"


def test_unattributed_failures_are_listed_apart_in_the_prompt():
    from types import SimpleNamespace

    observation = _observation(a="passed", b="unknown")
    _unattributed(observation, "b")
    observation["checks"]["b"]["runs"] = [{"observed_result": "failed", "stdout_tail": "expected 1 got 2"}]
    state = SimpleNamespace(checks=[{"name": "b", "command": "npm test"}], contract={}, constraints=())
    prompt = feedback.self_check_prompt(state, {"review": {}}, observation)
    listed = prompt.split("Unattributed failures:\n", 1)[1]
    assert '"name": "b"' in listed and "expected 1 got 2" in listed
    assert "only when the original requirement really requires that behavior" in prompt


def test_projection_carries_the_self_check_outcome_as_closed_labels():
    marker = {"schema": feedback.SCHEMA, "status": "finished", "stop": "verification_blocked", "rounds": [],
              "self_check": {"status": "ineligible", "reason": "over_limit"}}
    shown = feedback.projection(marker)
    assert shown["self_check"] == {"status": "ineligible", "reason": "over_limit"}
    assert feedback.sanitize_projection(shown)["self_check"] == {"status": "ineligible", "reason": "over_limit"}
    marker["self_check"] = {"status": "kept", "reason": "free text from somewhere"}
    assert feedback.projection(marker)["self_check"] == {"status": "kept", "reason": "other"}
    forged = {**shown, "self_check": {"status": "bogus", "reason": "x"}}
    assert "self_check" not in feedback.sanitize_projection(forged)
