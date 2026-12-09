# Copyright (c) 2026 Chrys. All rights reserved.

"""Where a recorded public failure goes, and what decides it.

These scenarios enter through the hosted run-json suite entry with the real
native plugin, the real registration path and the real check commands; only the
model's answers are scripted (see ``partial_review_support``). The same
recorded red light is routed to the author, to the method, or to no one, and
what decides that is the reading of the public requirement -- never the name of
the task, the name of the check or the text of a prompt.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace

import pytest

from jiuwenswarm.lh import failure_routing as routing
from jiuwenswarm.lh import partial_review_feedback as feedback
from partial_review_support import (
    COMPLETE,
    Script,
    TEXTKIT,
    probe,
    run_hosted,
    wordtools,
)

ALL_PASSED = {
    "passed": 3, "reproduced": 0, "inconsistent": 0, "unreliable": 0, "environment": 0, "unknown": 0,
    "method_pending": 0, "not_run": 0,
}
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="the npm project's tool needs node")

# One public behaviour, one public test, two public contracts. The draft keeps
# the original spelling; the test asserts the uppercase one.
KEPT = "def render_label(value):\n    return value\n"
UPPER = "def render_label(value):\n    return value.upper()\n"
LABEL_TEST = (
    "from unittest import TestCase\n"
    "from textkit.words import render_label\n\n\n"
    "class LabelCheck(TestCase):\n"
    "    def test_public_example(self):\n"
    '        self.assertEqual(render_label("news"), "NEWS")\n'
)
LABEL_COMMAND = "python3 -m unittest discover -s tests -p test_render_label.py -v"
REQUIREMENTS = {
    "the_requirement_asks_for_it": (
        "Also update render_label(value) so it returns the uppercase label; "
        "render_label('news') must return 'NEWS'."
    ),
    "the_requirement_forbids_it": (
        "Keep render_label(value) backwards compatible, including the spelling of its result. "
        "Only the word-truncation behavior should change."
    ),
}
LABEL_CHECK = "suite-ac3-check1"


def label_script(requirement: str, **changes) -> Script:
    """The same code, the same public test and one of the two public contracts."""
    project = replace(
        TEXTKIT,
        task=TEXTKIT.task + "\n" + requirement + "\n",
        criteria={**TEXTKIT.criteria, "label": requirement},
        files={**TEXTKIT.files, "textkit/words.py": KEPT, "tests/test_render_label.py": LABEL_TEST},
    )
    values = {
        "project": project,
        "first_draft": COMPLETE + "\n" + KEPT,
        "later_drafts": (COMPLETE + "\n" + UPPER,),
        "reviewed": ("export", "unchanged", "label"),
        "checks": {"label": LABEL_COMMAND},
    }
    values.update(changes)
    return Script(**values)


def summary(run) -> dict:
    return run.finished["partial_review_feedback"]


def reading(run) -> dict:
    (record,) = run.feedback["routing"]
    return record


def observed(run, name: str = LABEL_CHECK) -> dict:
    """The check as the selected observation recorded it.

    With no feedback turn that is the saved draft's own observation. After a
    turn it is the draft the turn produced; what the first draft showed is in
    the reading's own record, which is bound to the facts it was asked about.
    """
    return run.feedback["selected"]["observation"]["checks"][name]


def facts_read(run, name: str = LABEL_CHECK) -> dict:
    """The facts the reading was given for one check, as the record kept them."""
    (asked,) = [row for row in reading(run)["asked"] if row["check"] == name]
    return asked


def quoted(prompt: str) -> list[dict]:
    """The failures an author's turn was handed, as its prompt lists them."""
    return json.JSONDecoder().raw_decode(prompt.split("Public failures in every run:\n", 1)[1])[0]


@pytest.mark.parametrize("contract", sorted(REQUIREMENTS))
@pytest.mark.asyncio
async def test_one_recorded_red_line_two_public_contracts(tmp_path, contract):
    requirement = REQUIREMENTS[contract]
    run = await run_hosted(tmp_path, label_script(requirement))

    # The program observed the same thing either way: one test ran, it
    # asserted, and it failed with the same recorded difference.
    facts = facts_read(run)["observed"]
    assert facts["assertion_executed"] is True
    assert (facts["tests_reported"], facts["tests_executed"], facts["exit_code"]) == (1, 1, 1)
    assert facts["observed_difference"].startswith("AssertionError: 'news' != 'NEWS'")
    assert facts_read(run)["comparison"]["attribution"] == "candidate_assertion"
    # The reading was a real native call that saw the task, the command and the failure.
    (asked,) = run.worker.routing_prompts
    assert requirement in asked and LABEL_COMMAND in asked
    assert "AssertionError: 'news' != 'NEWS'" in asked
    assert reading(run)["status"] == "answered"
    (route,) = reading(run)["routes"]

    if contract == "the_requirement_asks_for_it":
        # The requirement promises what the run asserted: the author's.
        assert route["route"] == "author_defect"
        assert len(run.worker.author_prompts) == 2
        (handed,) = quoted(run.worker.author_prompts[1])
        assert handed["name"] == LABEL_CHECK and handed["command"] == LABEL_COMMAND
        assert "AssertionError: 'news' != 'NEWS'" in handed["stderr_tail"]
        assert handed["read_as"]["route"] == "author_defect"
        assert run.delivered_words() == COMPLETE + "\n" + UPPER
        assert summary(run)["stop"] == "all_reviewed_checks_passed"
    else:
        # The same run, and a requirement that promises the opposite: the
        # method is what has to change, and the draft is kept as it is.
        row = observed(run)
        assert len(row["runs"]) == 2 and row["observed_class"] == "reproduced"
        assert all(entry["evidence"]["assertion_executed"] is True for entry in row["runs"])
        assert row["class"] == "method_pending"
        assert row["routing"]["route"] == "check_beyond_requirement"
        assert row["routing"]["suggestion"]
        assert len(run.worker.author_prompts) == 1
        assert run.delivered_words() == COMPLETE + "\n" + KEPT
        assert summary(run)["stop"] == "verification_blocked"
        assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 2, "method_pending": 1}
        # The method to fix is named in the record, with the obligation it was
        # read against and no instruction for the author.
        (pending,) = run.feedback["method_pending"]
        assert pending["check"] == LABEL_CHECK and pending["criterion_id"] == "label"
        assert pending["requirement"] in requirement and pending["suggestion"]


@pytest.mark.asyncio
async def test_a_reading_that_quotes_no_recorded_output_hands_nobody_a_repair(tmp_path):
    invented = json.dumps(
        [
            {
                "check": LABEL_CHECK,
                "route": "author_defect",
                "requirement": REQUIREMENTS["the_requirement_asks_for_it"],
                "observation": "No public run produced this made-up diagnostic.",
                "suggestion": "Return the cited failing behavior.",
                "rationale": "Invented.",
            }
        ]
    )
    run = await run_hosted(
        tmp_path,
        label_script(
            REQUIREMENTS["the_requirement_asks_for_it"],
            routing_reply="<pact-public-failure-routing>" + invented + "</pact-public-failure-routing>",
        ),
    )

    # The red light is kept exactly as it was recorded, and belongs to no one.
    row = observed(run)
    assert row["observed_class"] == "reproduced" and row["class"] == "unknown"
    assert all(entry["observed_result"] == "failed" for entry in row["runs"])
    assert row["routing"]["route"] is None
    assert row["routing"]["status"] == "no_usable_answer"
    assert row["routing"]["reason"] == "no_established_route"
    assert reading(run)["refusals"] == [{"check": LABEL_CHECK, "reason": "observation_not_grounded"}]
    # No business repair, no pass, and the saved draft is what the caller gets.
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == COMPLETE + "\n" + KEPT
    assert summary(run)["stop"] == "verification_blocked"
    assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 2, "unknown": 1}


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        ("Nothing to report.", "no_usable_answer"),
        ("<pact-public-failure-routing>[{\"check\": \"suite-ac3-check1\", \"route\": [], "
         "\"requirement\": \"x\", \"observation\": \"y\"}]</pact-public-failure-routing>", "no_usable_answer"),
        ("<pact-public-failure-routing>[{\"check\": \"suite-ac9-check9\", \"route\": \"author_defect\", "
         "\"requirement\": \"x\", \"observation\": \"y\"}]</pact-public-failure-routing>", "no_usable_answer"),
        ("<pact-public-failure-routing>[{\"check\": \"suite-ac3-check1\", \"route\": \"passed\", "
         "\"requirement\": \"x\", \"observation\": \"y\"}]</pact-public-failure-routing>", "no_usable_answer"),
    ],
    ids=["no_block", "route_of_another_shape", "another_check", "a_route_that_would_pass_it"],
)
@pytest.mark.asyncio
async def test_a_reading_that_establishes_nothing_leaves_the_failure_unattributed(tmp_path, reply, status):
    run = await run_hosted(
        tmp_path, label_script(REQUIREMENTS["the_requirement_asks_for_it"], routing_reply=reply)
    )

    assert reading(run)["status"] == status
    row = observed(run)
    assert (row["observed_class"], row["class"]) == ("reproduced", "unknown")
    assert len(run.worker.author_prompts) == 1
    assert run.delivered_words() == COMPLETE + "\n" + KEPT
    assert summary(run)["stop"] == "verification_blocked"


@pytest.mark.asyncio
async def test_a_real_assertion_is_not_swallowed_when_no_baseline_can_be_established(tmp_path, monkeypatch):
    from jiuwenswarm.lh import baseline_check

    monkeypatch.setattr(
        baseline_check,
        "run",
        lambda **kwargs: {"status": "unavailable", "reason": "baseline_unavailable", "rows": {}},
    )
    run = await run_hosted(tmp_path, label_script(REQUIREMENTS["the_requirement_asks_for_it"]))

    # Nothing could be compared, and the recorded assertion is still read and
    # handed over with its own command and output.
    comparison = facts_read(run)["comparison"]
    assert comparison["comparable"] is False and comparison["reason"] == "baseline_unavailable"
    (route,) = reading(run)["routes"]
    assert route["route"] == "author_defect"
    (handed,) = quoted(run.worker.author_prompts[1])
    assert handed["command"] == LABEL_COMMAND
    assert "AssertionError: 'news' != 'NEWS'" in handed["stderr_tail"]
    assert handed["baseline"]["comparable"] is False
    assert len(run.worker.author_prompts) == 2
    assert run.delivered_words() == COMPLETE + "\n" + UPPER


@pytest.mark.asyncio
async def test_a_failure_beyond_one_batch_is_recorded_as_read_by_no_one(tmp_path):
    # Nine registered checks of three criteria all fail on the first draft; one
    # question covers six of them and the rest are read by no one.
    failing = probe("import textkit\nassert textkit.truncate_words('a b c', 1) == 'nope'\n")
    script = label_script(
        REQUIREMENTS["the_requirement_asks_for_it"],
        checks={"export": failing, "unchanged": failing, "label": failing},
        extra_checks={name: (failing, failing) for name in ("export", "unchanged", "label")},
    )
    run = await run_hosted(tmp_path, script)

    record = reading(run)
    assert len(record["asked"]) == routing.MAX_ROWS
    assert len(record["deferred"]) == 9 - routing.MAX_ROWS
    checks = run.feedback["selected"]["observation"]["checks"]
    # Every one of the nine failed in every run; none of them is called passed.
    assert all(row["observed_class"] == "reproduced" for row in checks.values())
    for name in record["deferred"]:
        assert checks[name]["class"] == "unknown"
        assert checks[name]["routing"]["reason"] == "no_established_route"
    assert summary(run)["first_draft"]["passed"] == 0


@pytest.mark.asyncio
async def test_a_run_that_tested_nothing_is_never_read_and_never_passed(tmp_path):
    def unittest_check(body: str) -> str:
        """The project's own runner on a file this check writes into the checkout."""
        return (
            "mkdir -p untested && cat > untested/test_case.py <<'CASE'\n"
            + body
            + "CASE\npython3 -m unittest discover -s untested -p 'test_*.py' -v"
        )

    empty = unittest_check("# the file this check runs has no test at all\n")
    skipped = unittest_check(
        "import unittest\n\n\n"
        "class Later(unittest.TestCase):\n"
        "    @unittest.skip('later')\n"
        "    def test_value(self):\n"
        "        self.assertEqual(1, 2)\n"
    )
    run = await run_hosted(
        tmp_path,
        label_script(
            REQUIREMENTS["the_requirement_asks_for_it"],
            reviewed=("export", "unchanged"),
            checks={"export": empty, "unchanged": skipped},
            later_drafts=(),
        ),
    )

    # Neither check executed an assertion, so no reading was asked for either.
    assert run.worker.routing_prompts == []
    assert run.feedback.get("routing") is None
    assert len(run.worker.author_prompts) == 1
    assert summary(run)["stop"] == "verification_blocked"
    assert summary(run)["first_draft"] == {**ALL_PASSED, "passed": 0, "unknown": 2}
    assert summary(run).get("failure_routing") is None


@pytest.mark.asyncio
async def test_a_missing_runtime_tool_is_read_by_no_one_however_often_it_is_seen(tmp_path, monkeypatch):
    from test_partial_review_feedback import path_without_a_runtime_tool

    missing = path_without_a_runtime_tool()
    if missing is None:
        pytest.skip("no controlled missing tool on this search path")
    tool, path = missing
    monkeypatch.setenv("PATH", path)
    command = tool + " --version"
    run = await run_hosted(
        tmp_path,
        label_script(
            REQUIREMENTS["the_requirement_asks_for_it"],
            reviewed=("export",),
            checks={"export": command},
            later_drafts=(),
        ),
        invocations=3,
    )

    # The tool is missing, so nothing about the product was observed: no
    # reading, no author turn, and no new verification on the later entries.
    assert run.worker.routing_prompts == []
    assert len(run.worker.author_prompts) == 1
    assert [report["long_horizon"]["partial_review_feedback"]["stop"] for report in run.reports] == [
        "verification_blocked"
    ] * 3
    assert all(not any(stage.startswith("public-verification") for stage in calls) for calls in run.dispatches[1:])
    assert run.feedback["blocked"]["recovery"] == "not_attempted"
    assert run.delivered_words() == COMPLETE + "\n" + KEPT


@pytest.mark.asyncio
async def test_the_private_reading_is_replayable_and_the_public_summary_is_counts_only(tmp_path):
    run = await run_hosted(tmp_path, label_script(REQUIREMENTS["the_requirement_forbids_it"]))

    record = reading(run)
    assert record["stage"] == routing.STAGE and len(record["prompt_sha256"]) == 64
    (asked,) = record["asked"]
    # What the reading was given, bound to this check and this command.
    assert asked["check"] == LABEL_CHECK and asked["criterion_id"] == "label"
    assert asked["command_sha256"] == routing.command_digest(LABEL_COMMAND)
    assert asked["observed"]["assertion_detail"].startswith("AssertionError: 'news' != 'NEWS'")
    assert asked["comparison"]["comparable"] is True
    (route,) = record["routes"]
    assert route["route"] == "check_beyond_requirement"
    assert route["requirement"] in REQUIREMENTS["the_requirement_forbids_it"]
    assert route["observation"].startswith("AssertionError: 'news' != 'NEWS'")
    assert route["rationale"] and route["suggestion"]
    # The public block carries counts and closed labels, and none of that text.
    public = summary(run)["failure_routing"]
    assert public == {
        "schema": routing.SCHEMA,
        "status": "answered",
        "asked": 1,
        "routes": {"author_defect": 0, "check_beyond_requirement": 1, "insufficient_evidence": 0, "not_observed": 0},
        "refused": 0,
    }
    assert "news" not in json.dumps(public) and "NEWS" not in json.dumps(public)
    assert feedback.sanitize_projection(summary(run)) == summary(run)


@pytest.mark.asyncio
async def test_the_same_reading_is_not_asked_twice_for_the_same_evidence(tmp_path):
    run = await run_hosted(
        tmp_path, label_script(REQUIREMENTS["the_requirement_forbids_it"]), invocations=2
    )

    # The second entry reads the record of the first: one question in all.
    assert len(run.worker.routing_prompts) == 1
    assert len(run.feedback["routing"]) == 1
    assert [report["long_horizon"]["partial_review_feedback"]["stop"] for report in run.reports] == [
        "verification_blocked"
    ] * 2
    assert run.delivered_words() == COMPLETE + "\n" + KEPT


def test_a_reading_cannot_add_a_run_fact_or_a_requirement():
    rows = [
        {
            "check": "suite-ac1-check1",
            "criterion_id": "export",
            "criterion": "Text with at most limit words is returned unchanged.",
            "command": "python3 -m pytest",
            "runs": 2,
            "observed": {"first_cause": "AssertionError: 'a' != 'b'", "final_summary": "1 failed"},
        }
    ]
    public = routing.grounds({"goal": "Shorten text to a word budget."}, ["No new dependencies."])

    def reply(**changes) -> str:
        row = {
            "check": "suite-ac1-check1",
            "route": "author_defect",
            "requirement": "Text with at most limit words is returned unchanged.",
            "observation": "AssertionError: 'a' != 'b'",
            "suggestion": "Return the text unchanged for that input.",
            "rationale": "The quoted wording promises exactly the compared result.",
            **changes,
        }
        return "<pact-public-failure-routing>" + json.dumps([row]) + "</pact-public-failure-routing>"

    kept, refused = routing.decisions(reply(), rows, public)
    # A criterion written from the requirement grounds a reading, and says so.
    assert list(kept) == ["suite-ac1-check1"] and refused == []
    assert kept["suite-ac1-check1"]["requirement_source"] == "derived_criterion"
    # A quote of the original task or an explicit constraint is the requirement itself.
    for quote in ("Shorten text to a word budget.", "No new dependencies."):
        kept, refused = routing.decisions(reply(requirement=quote), rows, public)
        assert kept["suite-ac1-check1"]["requirement_source"] == "original_task"
    # Wording that is in neither, a fragment that names no obligation, and
    # output no run produced establish nothing.
    for change, reason in (
        ({"requirement": "The label must be uppercase."}, "requirement_not_grounded"),
        ({"requirement": "a"}, "requirement_not_grounded"),
        ({"requirement": "at most limit words"}, "requirement_not_grounded"),
        ({"observation": "AssertionError: 'a' != 'c'"}, "observation_not_grounded"),
        ({"route": "accepted"}, "malformed"),
        ({"route": {"name": "author_defect"}}, "malformed"),
        ({"check": 7}, "malformed"),
        # A recommendation nobody can replay: a fragment of the output, or no
        # reason for the route at all.
        ({"observation": "a"}, "observation_not_grounded"),
        ({"rationale": ""}, "no_rationale"),
        ({"rationale": None}, "no_rationale"),
        ({"suggestion": " "}, "no_rationale"),
    ):
        kept, refused = routing.decisions(reply(**change), rows, public)
        assert kept == {} and refused == [{"check": refused[0]["check"], "reason": reason}]


def test_a_citation_has_to_carry_a_whole_obligation():
    # One clause of a public text, however short, and one of several.
    assert routing.cites("Keep the API stable.", "Keep the API stable. Add a helper.") is True
    assert routing.cites("Keep the API stable. Add a helper.", "Keep the API stable. Add a helper.") is True
    assert routing.cites("保留返回值的大小写。", "保留返回值的大小写。只改截断行为。") is True
    # A character or a few words out of a sentence name no obligation.
    assert routing.cites("K", "Keep the API stable.") is False
    assert routing.cites("the API", "Keep the API stable.") is False
    assert routing.cites("", "Keep the API stable.") is False
    # Text that is not in the source at all is no citation of it.
    assert routing.cites("Rename the helper.", "Keep the API stable.") is False


def test_one_malformed_row_never_costs_a_reply_its_valid_rows():
    rows = [
        {
            "check": name,
            "criterion_id": "export",
            "criterion": "Text with at most limit words is returned unchanged.",
            "command": "python3 -m pytest",
            "runs": 2,
            "observed": {"first_cause": "AssertionError: 'a' != 'b'"},
        }
        for name in ("suite-ac1-check1", "suite-ac2-check1")
    ]
    reply = (
        "<pact-public-failure-routing>"
        + json.dumps(
            [
                {"check": "suite-ac1-check1", "route": [], "requirement": "x", "observation": "y"},
                {
                    "check": "suite-ac2-check1",
                    "route": "check_beyond_requirement",
                    "requirement": "Text with at most limit words is returned unchanged.",
                    "observation": "AssertionError: 'a' != 'b'",
                    "suggestion": "Narrow the check to the quoted wording.",
                    "rationale": "The wording says nothing about the compared value.",
                },
            ]
        )
        + "</pact-public-failure-routing>"
    )
    kept, refused = routing.decisions(reply, rows, ("Shorten text to a word budget.",))
    assert list(kept) == ["suite-ac2-check1"]
    assert kept["suite-ac2-check1"]["route"] == "check_beyond_requirement"
    assert refused == [{"check": "suite-ac1-check1", "reason": "malformed"}]


def self_damaging_check(counter, *, always: bool) -> str:
    """The project's own tool on a probe, with the tool taken away first.

    The check removes the file an install put in place and then runs it, so the
    run ends on a dependency it changed itself. The guard of the shared runner
    entry puts the capture back when the check ends and records which entries it
    restored -- the only evidence this stage accepts that the condition a check
    lacked is there now. With ``always`` false the file is removed on the first
    run only, so a later run of the same command reaches the assertion.
    """
    from npm_project_support import TOOL, probe as npm_probe

    name = json.dumps(str(counter))
    damage = (
        f"count=$(cat {name} 2>/dev/null || echo 0); echo $((count + 1)) > {name}; "
        + ("" if always else 'if [ "$count" -eq 0 ]; then ')
        + f"rm -f node_modules/{TOOL}/bin/tinytest.js; "
        + ("" if always else "fi; ")
        + "echo took the installed tool away"
    )
    return damage + "\n" + npm_probe(
        "suffix",
        "exports['a caller suffix replaces the default'] = () =>\n"
        "  assert.strictEqual(truncateWords('one two three', 1, ' [more]'), 'one [more]');\n",
    )


def npm_retest_script(tmp_path, *, always: bool) -> Script:
    from npm_project_support import DRAFT as NPM_DRAFT, REPAIRED as NPM_REPAIRED

    return Script(
        project=wordtools(),
        first_draft=NPM_DRAFT,
        later_drafts=(NPM_REPAIRED,),
        reviewed=("export", "suffix"),
        checks={"suffix": self_damaging_check(tmp_path / "damage.count", always=always)},
        # This scenario is about the one re-run a repaired condition buys. Where
        # the failure it then shows belongs is the reading's own question, and
        # these tests give that answer instead of leaving it to the double.
        routes={"suite-ac2-check1": "author_defect"},
    )


@needs_node
@pytest.mark.asyncio
async def test_one_repaired_condition_buys_one_more_run_of_the_same_commands(tmp_path):
    from npm_project_support import REPAIRED as NPM_REPAIRED

    run = await run_hosted(tmp_path, npm_retest_script(tmp_path, always=False))

    recovery = run.feedback["environment_recovery"]
    assert recovery["status"] == "retested" and recovery["consumed"] is True
    # The repair witness is this check's own: it ran without the tool it had
    # removed, and the capture was put back when that run ended.
    assert [row[0] for row in recovery["repaired"]] == ["suite-ac2-check1"]
    assert "tinytest" in str(recovery["repaired"][0][-1])
    # Before: no executable verdict for it. After: one, and it is the author's.
    assert recovery["after"]["reproduced"] == recovery["before"]["reproduced"] + 1
    assert len(run.worker.author_prompts) == 2
    assert run.delivered_words() == NPM_REPAIRED


@needs_node
@pytest.mark.asyncio
async def test_a_repair_that_changes_nothing_is_not_tried_twice(tmp_path):
    run = await run_hosted(tmp_path, npm_retest_script(tmp_path, always=True), invocations=2)

    recovery = run.feedback["environment_recovery"]
    # One attempt, consumed, and the same evidence again: reported, not retried.
    assert recovery["status"] == "unchanged" and recovery["consumed"] is True
    # The receipt of the one attempt that ran is what both entries report.
    first = run.reports[0]["long_horizon"]["partial_review_feedback"]
    assert first["stop"] == "verification_blocked"
    assert not feedback._improved(recovery["before"], recovery.get("after", recovery["before"]))
    assert len(run.worker.author_prompts) == 1
    stops = [report["long_horizon"]["partial_review_feedback"]["stop"] for report in run.reports]
    assert stops == ["verification_blocked"] * 2
    # The re-entry made no new public verification and no second recovery.
    assert not any(stage.startswith("public-verification") for stage in run.dispatches[1])


ALPHA = "node_modules/alpha/bin/alpha.js"
BETA = "node_modules/beta/bin/beta.js"


def test_only_this_checks_own_later_restoration_of_this_tool_is_its_repair():
    def row(cls: str, *runs: dict) -> dict:
        return {"class": cls, "runs": [{"run": number, **entry} for number, entry in enumerate(runs, 1)]}

    missing = {"dependency_prerequisite": {"kind": "project_tool", "value": "alpha", "tools": ["alpha"]}}
    def restored(*entries: str, before: bool = False, tools: tuple[str, ...] = ("alpha",)) -> dict:
        """What a restoring run recorded: the entries it put back and the tools it then resolved."""
        key = "dependency_restored_before_start" if before else "dependency_residue"
        return {key: {"restored": True, "entries": list(entries), "tools": list(tools)}}

    # The same check lacked alpha, that run put the capture back, and the run
    # itself resolved alpha to a program the checkout can start.
    found = feedback.repaired_prerequisites({"checks": {"a": row("environment", {**missing, **restored(ALPHA)})}})
    assert [entry[0] for entry in found] == ["a"] and entry_paths(found) == ["alpha"]
    assert entry_rules(found) == ["tool_executable"]
    # A later run's restoration of it counts too.
    found = feedback.repaired_prerequisites({"checks": {"a": row("environment", missing, restored(ALPHA))}})
    assert [entry[0] for entry in found] == ["a"]
    # Resolving something else is no repair of this check's condition.
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", {**missing, **restored(BETA, tools=("beta",))})}}
    ) == []
    # Another check's restoration says nothing about this one.
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", missing), "b": row("passed", restored(ALPHA))}}
    ) == []
    # A copy put back before this run started was already in place for it.
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", {**missing, **restored(ALPHA, before=True)})}}
    ) == []
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", restored(ALPHA), missing)}}
    ) == []
    # A later run's before-start restoration is evidence of something new.
    found = feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", missing, restored(ALPHA, before=True))}}
    )
    assert [entry[0] for entry in found] == ["a"]
    # Without what it put back and what it then resolved, no restoration is
    # bound to this condition.
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", {**missing, "dependency_residue": {"restored": True}})}}
    ) == []
    # A check with a verdict of its own is never traded for another observation.
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("reproduced", {**missing, **restored(ALPHA)})}}
    ) == []
    # No path makes the tool startable, and a record that resolved nothing
    # attests nothing: a package whose name starts with the tool's, a log named
    # after it, the tool's name in a directory the project does not install
    # from, the other files of its own package -- its description, its
    # documentation, its sources -- its own launcher file, and another package's
    # file of that name all leave the name as unstartable as it was.
    for unresolved in (
        "node_modules/alpha-helper/bin/alpha-helper.js",
        "logs/alpha.txt",
        "node_modules/.cache/alpha.txt",
        "tmp/alpha",
        "node_modules/alpha/package.json",
        "node_modules/alpha/README.md",
        "node_modules/alpha/src/alpha.js",
        "node_modules/.bin/alpha",
        ALPHA,
        "node_modules/other/bin/alpha.js",
    ):
        assert feedback.repaired_prerequisites(
            {"checks": {"a": row("environment", {**missing, **restored(unresolved, tools=())})}}
        ) == [], unresolved
    # A witness that names a path is repaired by that path, not by its name
    # appearing somewhere else, and not by a tool of that name being startable.
    integrity = {
        "dependency_prerequisite": {"kind": "dependency_integrity", "value": "node_modules/alpha/bin/alpha.js"}
    }
    found = feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", {**integrity, **restored(ALPHA, tools=())})}}
    )
    assert ([entry[0] for entry in found], entry_rules(found)) == (["a"], ["same_path"])
    assert feedback.repaired_prerequisites(
        {"checks": {"a": row("environment", {**integrity, **restored("node_modules/alpha/bin/alpha.js.bak")})}}
    ) == []


def test_a_restoration_is_bound_to_the_tool_the_checkout_can_start_afterwards(tmp_path):
    # The project's own lookup, on a real checkout: the link an install leaves
    # is there and its target is gone, so the tool is missing. Restoring another
    # package's file of the same name changes nothing the shell can run; putting
    # the link's own target back does, and only then is one more run authorized.
    from jiuwenswarm.lh import check_prerequisites as prerequisites

    directories = ("node_modules/.bin",)
    launcher = tmp_path / "node_modules/.bin/alpha"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to("../alpha/bin/alpha.js")
    other = tmp_path / "node_modules/other/bin/alpha.js"
    other.parent.mkdir(parents=True)
    other.write_text("console.log('another package')\n")
    other.chmod(0o755)

    assert prerequisites._missing_tools(str(tmp_path), ["alpha"], directories) == ["alpha"]
    assert prerequisites._usable_tools(str(tmp_path), ["alpha"], directories) == []

    def attempt(*entries: str) -> list:
        record = feedback.restoration_record(
            {
                "restored": True,
                "changed": list(entries),
                "removed": [],
                "added": [],
                "tools": prerequisites._usable_tools(str(tmp_path), ["alpha"], directories),
            }
        )
        missing = {"kind": "project_tool", "value": "alpha", "tools": ["alpha"]}
        return feedback.repaired_prerequisites(
            {
                "checks": {
                    "a": {
                        "class": "environment",
                        "runs": [{"run": 1, "dependency_prerequisite": missing, "dependency_residue": record}],
                    }
                }
            }
        )

    assert attempt("node_modules/other/bin/alpha.js") == []

    target = tmp_path / "node_modules/alpha/bin/alpha.js"
    target.parent.mkdir(parents=True)
    target.write_text("console.log('the tool')\n")
    target.chmod(0o755)
    assert prerequisites._missing_tools(str(tmp_path), ["alpha"], directories) == []
    assert prerequisites._usable_tools(str(tmp_path), ["alpha"], directories) == ["alpha"]
    found = attempt("node_modules/alpha/bin/alpha.js")
    assert [entry[0] for entry in found] == ["a"]
    assert (entry_paths(found), entry_rules(found)) == (["alpha"], ["tool_executable"])

    # A target that is there but cannot be executed starts nothing either.
    target.chmod(0o644)
    assert prerequisites._usable_tools(str(tmp_path), ["alpha"], directories) == []
    assert attempt("node_modules/alpha/bin/alpha.js") == []


def test_a_file_a_check_added_is_not_a_restoration_of_anything():
    # ``added`` entries are what the cleanup removed, so they are counted and
    # never listed as something the capture put back.
    record = feedback.restoration_record(
        {"restored": True, "changed": ["node_modules/alpha/bin/alpha.js"], "removed": ["node_modules/.bin/alpha"],
         "added": ["node_modules/alpha/extra.log", "node_modules/beta/scratch"], "tools": ["alpha"]}
    )
    assert record == {
        "restored": True,
        "removed_extras": 2,
        "entries": ["node_modules/alpha/bin/alpha.js", "node_modules/.bin/alpha"],
        "tools": ["alpha"],
    }
    missing = {"dependency_prerequisite": {"kind": "project_tool", "value": "alpha", "tools": ["alpha"]}}
    added_only = {"restored": True, "added": ["node_modules/alpha/extra.log"]}
    observation = {
        "checks": {
            "a": {
                "class": "environment",
                "runs": [{"run": 1, **missing, "dependency_residue": feedback.restoration_record(added_only)}],
            }
        }
    }
    # Nothing of the capture was put back and no tool was resolved.
    assert feedback.restoration_record(added_only)["tools"] == []
    assert feedback.repaired_prerequisites(observation) == []


def entry_paths(found: list) -> list[str]:
    """The restored path of each repair: [record, run, path, rule]."""
    return [str(entry[-1][2]) for entry in found]


def entry_rules(found: list) -> list[str]:
    return [str(entry[-1][3]) for entry in found]


def test_only_a_run_that_asserted_and_never_passed_is_read():
    def rows(*results: str, assertion: bool = True) -> dict:
        return {
            "class": "reproduced",
            "runs": [
                {"result": result, "observed_result": result, "evidence": {"assertion_executed": assertion}}
                for result in results
            ],
        }

    assert routing.assertion_failure(rows("failed", "failed")) is True
    # A comparison that called it the environment's does not unsee the assertion.
    assert routing.assertion_failure({**rows("environment", "environment")}) is True
    assert routing.assertion_failure(rows("failed", "passed")) is False
    assert routing.assertion_failure(rows("failed", "failed", assertion=False)) is False
    assert routing.assertion_failure({"class": "reproduced", "runs": []}) is False
    assert routing.assertion_failure(None) is False
