"""Feed the reviewed checks of an incomplete public review back to the draft author.

A mandatory full public review is all-or-nothing: when one criterion cannot be
reviewed, the Work returns to ``p0_saved`` and the saved draft is what the
invocation delivers. The criteria reviewed before that point already left
executable checks. This stage runs exactly those checks on the saved draft
and, when one fails in every run, gives the author a bounded turn to repair it.

What it uses, and what it leaves alone:

* only this Work's own reviewed criterion checkpoints, registered and executed
  through Core exactly like the checks of a completed review;
* the ordinary implementation admission, deadline and candidate save;
* nothing of the review itself: it stays incomplete, an unreviewed criterion
  stays unverified, and binding, P1, acceptance and delivery do not start.

A reviewed criterion can name two conditions and promise what holds when they
meet. A command that enters the interface with one of them unsatisfied asserts
a real obligation and still passes on a draft that is wrong exactly there, so
every check of the subset passing is not the same as the criterion being met.
Neither is it the same as the requirement being met: a criterion this review
left without any public method is observed by no command here at all. The
first time every check passes on the draft this invocation would deliver --
the saved draft, or the one a feedback turn repaired -- the side that wrote
those commands is asked once, from the public contract and the frozen
baseline, for an observation they do not make (see
``coverage_counterexample``). Quoting the requirement is not what admits such a
command: a command can cite a real obligation and assert the opposite of what
it promises, failing on every correct draft. So a side that did not propose it
audits exactly those bytes and that expected result against the original public
requirement, and only an approved command is registered. It is registered
under a name no generated method of its criterion can carry, so the method a
review publishes when it completes later keeps every name and command of its
own. It is then run like every other check of the subset: it hands a failure to
the author only by failing in every run, and it decides nothing by being
proposed. A proposal nobody approved leaves the draft and the evidence already
observed as they were. Everything else about the review is unchanged -- it
stays incomplete, an unreviewed criterion stays unverified and keeps being
counted as unverified, and no criterion of this task gains or loses a
requirement.

A later draft replaces the saved one only when a check that failed in every
run now passes and every check that passed keeps passing. In every other case
the earlier draft is what the invocation exports. The measurements are kept in
their own record; they are not a public pass and do not rename why the
invocation ends.

Which draft is delivered and whether another turn is worth it are two
decisions. A rejected draft that repaired a check its turn was handed, and
whose own runs show checks failing in every run that no turn was handed
before, gets one more turn: from that exact draft, with that record of its
runs, while the selected draft stays what is delivered. A turn that repairs
nothing it was handed, the same failures again, a draft whose checks cannot be
judged or whose remaining failures no turn can act on, and a stop, a deadline
or a refused admission end the stage as before.

Core has no operation that makes an earlier draft the current candidate again.
A draft that was saved and not selected therefore stays Core's candidate, and
this stage's record in the Work says which draft is delivered. A later
invocation of the same Work reads that record before it starts a review (see
``resume``), so nothing is ever bound to, or built on, the unselected draft.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from jiuwenswarm.pact_core.adapters.base import TurnRequest
from jiuwenswarm.pact_core.artifacts import write_json_atomic
from jiuwenswarm.pact_core.prompts import build_runtime_handoff_instructions
from jiuwenswarm.pact_core.runtime import RuntimeContractError, RuntimeStateError
from jiuwenswarm.pact_core.runtime.export import verify_export
from jiuwenswarm.pact_core.runtime.types import CandidateRef

from . import baseline_check
from . import verification_diagnosis as diagnosis
from .budget_boundary import BudgetedAdapter
from .dependency_environment import DependencyIntegrityError, dependency_scope_for
from .method_routing import method_diagnosis
from .public_review import _PUBLIC_CRITERION_ID as _CRITERION_ID
from .research_export import emit as emit_research
from .reviewer_execution import NonDegradableIntegrityError, release_recovered_views
from .worker_evidence import worker_evidence_guidance

SCHEMA = "long-horizon/partial-review-feedback/v1"
PROJECTION_SCHEMA = "jiuwenswarm/partial-review-feedback/v1"
ARTIFACT = "partial-review-feedback.json"
# A failure is acted on only when a second run of the same checks on the same
# candidate fails again, and a repair counts only when both runs pass.
OBSERVATION_RUNS = 2
# Failing checks quoted with their output in one feedback turn; the rest are named.
MAX_QUOTED_FAILURES = 6
OUTPUT_TAIL_CHARS = 3000

# What the runs of one check on one candidate showed:
#   passed        every run passed with executable assertion evidence
#   reproduced    every run failed, and failed the same way
#   inconsistent  every run failed, but not the same way
#   unreliable    passing and failing runs of the same candidate
#   environment   a prerequisite of the command was missing, or it never started
#   unknown       the run left no evidence that a test or an assertion executed
#   method_pending the command fails every run and asserts more than the
#                  requirement states: the method is what has to change
#   not_run       the observation ended before the check had its runs
CHECK_CLASSES = (
    "passed", "reproduced", "inconsistent", "unreliable", "environment", "unknown", "method_pending", "not_run",
)
# Classes no receipt written before them carries; an older one stays readable.
_ADDED_CLASSES = ("unknown", "method_pending")
# Paths of the captured dependencies one restoration record names.
_RESTORED_ENTRIES = 20
# The command fails on this candidate every time: the two classes an author's turn can act on.
REPEATED_FAILURES = ("reproduced", "inconsistent")
# No draft can be called verified while one of these remains.
UNVERIFIED_CLASSES = ("environment", "unknown", "method_pending", "not_run", "unreliable")
# A draft that passes most of its reviewed checks, has no failure a turn can act
# on and leaves only a few checks without test evidence gets one self-check turn
# per Work. Its draft is taken only when it passes a check the kept draft could
# not verify and loses no check that passes.
SELF_CHECK = "self_check"
SELF_CHECK_MIN_PASSED_SHARE = 0.75
SELF_CHECK_MAX_UNVERIFIED = 4
SELF_CHECK_CLASSES = ("environment", "unknown")
# Closed reasons a self-check that was asked for, or refused admission, records.
SELF_CHECK_REASONS = (
    "resolved", "not_resolved", "regressed", "not_comparable", "observation_incomplete", "unchanged_draft",
    "round_not_started", "insufficient_time", "invocation_stopped", "window_budget_exhausted", "cutoff_reached",
    "turn_window_spent", "trial_budget_exhausted", "role_budget_exhausted", "candidate_reserved",
    "review_reserved",
)
STOPS = frozenset(
    {
        "all_reviewed_checks_passed",
        "no_repeated_failure",
        "verification_blocked",
        "observation_unavailable",
        "registration_unavailable",
        "not_repaired",
        "regressed",
        "unchanged_draft",
        "observation_incomplete",
        "not_comparable",
        "same_feedback_repeated",
        "previous_draft_retained",
        "insufficient_time",
        "cutoff_reached",
        "invocation_stopped",
        "window_budget_exhausted",
        "trial_budget_exhausted",
        "role_budget_exhausted",
        "review_reserved",
        "candidate_reserved",
        "turn_window_spent",
        "round_not_started",
        "stage_error",
        "unknown",
    }
)
_CHECK_ID = re.compile(r"ac[1-9][0-9]{0,4}-check[1-9][0-9]{0,2}\Z")
_MAX_COUNT = 1_000_000
# The Goal Contract bounds one criterion's text; a carriage may not exceed it.
_MAX_CRITERION_CHARS = 2000
# P0 outcomes whose turn ran and ended without a completed native result. A
# stop, a refusal or an unknown label keeps the stage closed.
_ENDED_DRAFT_STATUSES = ("spawn_failed", "output_missing", "timeout")
# Native failure codes that only say the author's process ended before its own
# result: it was killed (for example by the kernel OOM killer) or stopped for
# memory pressure. Integrity, interruption, cancellation, timeout and unknown
# codes keep their own outcome.
_KILLED_AUTHOR_CODES = ("MISSING_OR_INCONSISTENT_RESULT", "MEMORY_PRESSURE")


def p0_draft_judgeable(p0: Any) -> bool:
    """Whether the P0 outcome lets its sealed draft be judged after a closed review.

    A completed, unstopped P0 always does. Otherwise only an executed turn whose
    author process was proven killed before its own result qualifies; the caller
    still requires the sealed draft to differ from S0.
    """
    if not isinstance(p0, dict) or p0.get("executed") is not True or p0.get("stopped") is not None:
        return False
    status = p0.get("status")
    if status == "completed":
        return True
    return status in _ENDED_DRAFT_STATUSES and p0.get("native_failure_code") in _KILLED_AUTHOR_CODES
# Checks one generated criterion reply may carry, so the ids a complete review
# publishes for a criterion are ``check1`` .. ``check100``.
MAX_GENERATED_CHECKS_PER_CRITERION = 100


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode()
    ).hexdigest()


def reviewed_checks(controller: Any, state: Any) -> list[dict[str, Any]] | None:
    """Return this invocation's reviewed checks when the stage applies, else ``None``.

    The stage is limited to the path that otherwise stops with a saved draft
    and unused time: a hosted run-json, legacy suite whose native plugin
    requires the complete review, right after that review closed incomplete in
    this invocation. Everything else keeps its behavior.
    """
    args = controller._args
    if not getattr(args, "partial_review_feedback", True):
        return None
    if args.workflow != "suite" or args.control_profile != "legacy" or not args.hosted_run_json:
        return None
    if args.external_live_workdir is not None or args.verify_command is not None:
        return None
    if controller._gate is not None or controller._rpc_public_check:
        return None
    if not bool(getattr(controller._plugin, "requires_complete_public_review", False)):
        return None
    invocation = controller._invocation
    if controller._abort.is_set() or invocation.failure is not None:
        return None
    if state.status != "active" or state.acceptance is not None or state.delivery is not None:
        return None
    if controller._phase(state) != "p0_saved":
        return None
    review = invocation.public_review
    if review is None or not review.started or review.reason in (None, "storage_capacity"):
        return None
    if invocation.stop_reason != review.reason:
        # The invocation is ending for another reason (for example a stop
        # request); the closed review is not what left the time unused.
        return None
    progress = controller._progress(state)
    p0 = progress.get("p0")
    if not isinstance(p0, dict) or p0.get("executed") is not True:
        return None
    if p0.get("stopped") is not None:
        return None
    stages = controller._stages(state)
    sealed = stages.get("p0")
    candidate = state.candidate
    if (
        not isinstance(sealed, dict)
        or sealed.get("candidate_tree") != candidate.tree
        or sealed.get("candidate_checkpoint") != candidate.checkpoint
    ):
        return None
    if not p0_draft_judgeable(p0):
        return None
    if p0.get("status") != "completed":
        # The author's process ended without its own terminal result (for
        # example it was killed while running the project's tests), yet the
        # sealed draft already moved away from the frozen S0 tree. That draft
        # is what would be delivered anyway; the reviewed checks may still
        # judge later turns. A draft that never changed has nothing to judge.
        s0 = stages.get("s0")
        s0_tree = s0.get("candidate_tree") if isinstance(s0, dict) else None
        if type(s0_tree) is not str or not s0_tree or s0_tree == candidate.tree:
            return None
    checks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in getattr(review, "reviewed_checks", ()) or ():
        if not isinstance(row, dict):
            return None
        name, command = row.get("id"), row.get("command")
        criterion, index = row.get("criterion_id"), row.get("criterion_index")
        # The wording the check was reviewed against. A carriage written before
        # it was carried simply states no obligation of its own.
        text = row.get("criterion_text")
        if (
            type(name) is not str
            or _CHECK_ID.fullmatch(name) is None
            or name in seen
            or type(command) is not str
            or not command.strip()
            or type(criterion) is not str
            or _CRITERION_ID.fullmatch(criterion) is None
            or type(index) is not int
            or (text is not None and (type(text) is not str or not text.strip() or len(text) > _MAX_CRITERION_CHARS))
        ):
            # A malformed carriage is not partially trusted.
            return None
        seen.add(name)
        checks.append(
            {
                "id": name,
                "command": command,
                "criterion_id": criterion,
                "criterion_index": index,
                **({"criterion_text": text} if type(text) is str else {}),
            }
        )
    return checks or None


def pending_criteria(controller: Any, checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The criteria this Work's own review left without any public method.

    Each row carries the original wording of one criterion and the reason that
    review recorded for finding no public check for it -- a durable record of
    this Work, read without a native call. A criterion a reviewed check already
    covers, one the review does not require, one whose row is malformed and one
    whose position collides with another criterion's is dropped: the rows only
    say which obligations no command of this subset observes, and none of them
    verifies anything.
    """
    review = controller._invocation.public_review
    covered = {check["criterion_id"] for check in checks}
    positions = {check["criterion_index"] for check in checks}
    required = [value for value in getattr(review, "required_criteria", ()) or () if isinstance(value, str)]
    rows: list[dict[str, Any]] = []
    for row in getattr(review, "unreviewed_criteria", ()) or ():
        if not isinstance(row, dict):
            continue
        criterion = row.get("criterion") if isinstance(row.get("criterion"), dict) else {}
        name, index = criterion.get("id"), row.get("criterion_index")
        text, reason = criterion.get("text"), row.get("reason")
        if (
            type(name) is not str
            or _CRITERION_ID.fullmatch(name) is None
            or name in covered
            # A criterion the review does not require is not this task's.
            or (required and name not in required)
            or type(index) is not int
            or index < 1
            # The position decides the names its checks are registered under,
            # so a position another criterion already holds is not usable.
            or index in positions
            or type(text) is not str
            or not text.strip()
            or len(text) > _MAX_CRITERION_CHARS
            or type(reason) is not str
            or not reason.strip()
        ):
            continue
        covered.add(name)
        positions.add(index)
        rows.append(
            {
                "criterion_id": name,
                "criterion_index": index,
                "criterion_text": text,
                "reason": reason[:_MAX_CRITERION_CHARS],
            }
        )
    return rows


def _coverage_command_forms(source: str, definition: dict[str, Any], goal: str) -> tuple[str, ...]:
    """Spellings of the current method for this Work's goal, including legitimate shell wrapping."""
    from .suite import _suite_shell_command

    if definition.get("disposition") not in ("pending", "admitted") or definition.get("requirement") != goal:
        return ()
    registered = definition["command"]
    if registered != source and _suite_shell_command(source) == registered:
        return source, registered
    return (registered,)


def _composition_scope(row: dict[str, Any], checks: list[dict[str, Any]], state: Any) -> str | None:
    """Bind a composition audit to this Work, its public clause and both sides' reviewed methods."""
    from .failure_routing import grounds

    peers = row.get("uses_criterion_ids")
    owner = row.get("criterion_id")
    if state is None or not isinstance(peers, list) or not peers or not all(type(peer) is str for peer in peers):
        return None
    participants = {owner, *peers}
    if len(participants) != len(peers) + 1:
        return None
    definitions = {definition["name"]: definition for definition in state.checks}
    methods = {}
    for check in checks:
        criterion, text = check["criterion_id"], check.get("criterion_text")
        if criterion not in participants or check.get("supplied") or type(text) is not str or not text.strip():
            continue
        definition = definitions.get("suite-" + check["id"], {})
        forms = _coverage_command_forms(check["command"], definition, state.contract["goal"])
        if forms:
            methods.setdefault(criterion, {})[check["id"]] = [
                text, forms[0], definition["fingerprint"],
            ]
    if methods.keys() != participants:
        return None
    return _digest([
        state.work_id, state.contract_revision, grounds(state.contract, state.constraints),
        row["id"], owner, peers, row.get("observation"), row["command"], methods,
    ])


def recorded_coverage(
    marker: dict[str, Any], checks: list[dict[str, Any]], pending: list[dict[str, Any]] | None = None,
    *, state: Any = None,
) -> list[dict[str, Any]]:
    """Observations an earlier observation of this Work added, in carriage shape.

    Only a well-formed row of a criterion this Work still carries -- with a
    reviewed check of its own, or as one its review left without any method --
    under an id no carried check uses, and carrying an approval of exactly its
    own command bytes, is adopted. The command is registered and run again like
    every other check of the subset; nothing is trusted because it was
    recorded, and a row whose audit no longer binds its command is simply not
    part of the subset.
    """
    from . import coverage_counterexample as counterexample
    from .suite import _suite_shell_command

    record = marker.get("coverage")
    rows = record.get("checks") if isinstance(record, dict) else None
    if not isinstance(rows, list):
        return []
    definitions = {item["name"]: item for item in state.checks} if state is not None else {}
    index_of = {check["criterion_id"]: check["criterion_index"] for check in checks}
    texts = {check["criterion_id"]: check.get("criterion_text") for check in checks}
    for row in pending or ():
        index_of.setdefault(row["criterion_id"], row["criterion_index"])
        texts.setdefault(row["criterion_id"], row["criterion_text"])
    taken = {check["id"] for check in checks}
    adopted: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name, command = row.get("id"), row.get("command")
        criterion = row.get("criterion_id")
        if (
            type(name) is not str
            or _CHECK_ID.fullmatch(name) is None
            or name in taken
            or type(command) is not str
            or not command.strip()
            or type(criterion) is not str
            or index_of.get(criterion) != row.get("criterion_index")
            or not name.startswith(f"ac{index_of.get(criterion)}-check")
            # The criterion must still be carried with the same wording the
            # observation was grounded in.
            or type(texts.get(criterion)) is not str
            or texts[criterion] != row.get("criterion_text")
            # And the audit that admitted it must bind these exact bytes.
            or not counterexample.binds(row.get("approval"), command)
        ):
            continue
        if state is not None:
            # A recorded addition was already registered. Its name may since
            # have been revised, including on Works with command-only approvals.
            definition = definitions.get("suite-" + name)
            if (not definition or definition["disposition"] not in ("pending", "admitted")
                    or definition["command"] != _suite_shell_command(command)
                    or definition["requirement"] != state.contract["goal"] or definition["files"]):
                continue
        approval = row["approval"]
        if "uses_criterion_ids" in row or "composition_sha256" in approval:
            scope = _composition_scope(row, checks, state)
            if scope is None or scope != approval.get("composition_sha256"):
                continue
        taken.add(name)
        adopted.append(
            {
                "id": name,
                "command": command,
                "criterion_id": criterion,
                "criterion_index": index_of[criterion],
                "criterion_text": texts[criterion],
                **({"uses_criterion_ids": row["uses_criterion_ids"], "observation": row["observation"]}
                   if "uses_criterion_ids" in row else {}),
                "approval": dict(row["approval"]),
                "supplied": True,
            }
        )
    return adopted


def interrupted_round(progress: dict[str, Any]) -> bool:
    """Whether a feedback turn was admitted and its candidate never saved."""
    marker = progress.get("partial_review_feedback")
    rounds = marker.get("rounds") if isinstance(marker, dict) else None
    return bool(isinstance(rounds, list) and rounds and isinstance(rounds[-1], dict)
                and rounds[-1].get("status") == "admitted")


# Core's check runner keeps this many trailing characters of each stream.
_RUNNER_TAIL_CHARS = 12000
# How long something took, in the units test runners print.
_DURATION = r"\d+(?:[.,]\d+)?\s?(?:ns|\u00b5s|\u03bcs|us|ms|s|secs?|seconds?|m|mins?|minutes?)"
# Whole lines in which a test runner reports how long a run or a test took.
# Only the named times of such a line are masked, and nothing else is: the
# product cannot tell other text that differs between two runs from what a
# check asserted (a duration, a time of day or a hexadecimal value in a line
# of a diff, quoted or not). Two runs that differ there are two different
# failures, and the author is shown both.
_RUNNER_TIMING = tuple(
    re.compile(pattern)
    for pattern in (
        # pytest: "==== 1 failed, 2 passed in 0.12s (0:00:00) ====", also without the rules (-q)
        rf"=* ?(?:\d+ [a-z]+(?:, )?)+ in (?P<t1>{_DURATION})(?: \((?P<t2>\d+:\d\d:\d\d)\))? ?=*",
        # pytest --durations: "0.01s call     tests/test_a.py::test_b"
        rf"(?P<t1>{_DURATION}) +(?:setup|call|teardown) +\S+",
        # unittest: "Ran 3 tests in 0.002s"
        rf"Ran \d+ tests? in (?P<t1>{_DURATION})",
        # node:test: "# duration_ms 65.2" (TAP), "ℹ duration_ms 65.2" (spec), "duration_ms: 3.19" (one test)
        r"(?:[#\u2139] )?duration_ms:? (?P<t1>\d+(?:\.\d+)?)",
        # Jest: "Time:        1.234 s, estimated 2 s"
        rf"Time: +(?P<t1>{_DURATION})(?:, estimated (?P<t2>{_DURATION}))?",
        # Vitest: "Duration  312ms (transform 25ms, setup 0ms, ...)" and "Start at  22:01:30"
        rf"Duration +(?P<t1>{_DURATION})(?P<t2> \((?:[a-z]+ {_DURATION}(?:, )?)+\))?",
        r"Start at +(?P<t1>\d{1,2}:\d\d:\d\d)",
        # A status mark, the test or file it names and how long it took: "✓ adds (3 ms)",
        # "FAIL src/a.test.js (5.1 s)", "--- FAIL: TestX (0.00s)", "2 passing (12ms)"
        rf"(?:[\u2713\u2714\u2715\u2716\u00d7\u221a] |(?:PASS|FAIL) |--- (?:PASS|FAIL|SKIP): "
        rf"|\d+ (?:passing|failing|pending) ).*\((?P<t1>{_DURATION})\)",
        # Vitest: "× adds 5ms", "❯ src/a.test.ts (1 test | 1 failed) 5ms"
        rf"[\u2713\u00d7\u276f\u2193] .* (?P<t1>{_DURATION})",
        # go test: "ok  \texample.com/pkg\t0.012s", "FAIL\texample.com/pkg\t0.012s"
        rf"(?:ok|FAIL)\s+\S+\s+(?P<t1>{_DURATION})(?:\s+coverage: .*)?",
        # cargo test: "test result: FAILED. 1 passed; 1 failed; ...; finished in 0.01s"
        rf"test result: .*; finished in (?P<t1>{_DURATION})",
        # TAP time directive: "ok 1 - adds # time=1.23ms"
        rf"(?:not )?ok \d+ .*# time=(?P<t1>{_DURATION})",
    )
)


def _temporary_paths() -> re.Pattern[str]:
    roots = {"/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp"}
    base = tempfile.gettempdir()
    roots.update((base, os.path.realpath(base)))
    ordered = sorted((root for root in roots if len(root) > 3), key=len, reverse=True)
    return re.compile(
        "(?:" + "|".join(re.escape(root) for root in ordered) + r")(?![\w.-])((?:[/\\][^\s'\"`:;,()\[\]{}<>|]*)?)"
    )


def _temporary_name(match: re.Match[str]) -> str:
    # Directories below a temporary root are named per run; a file in them keeps its name.
    parts = [part for part in re.split(r"[/\\]", match.group(1)) if part]
    return "<temp>/" + parts[-1] if len(parts) > 1 else "<temp>"


def _stable(text: object, run_id: str) -> str:
    """One output stream without the text that is known to differ between runs of one failure."""
    value = text if isinstance(text, str) else ""
    if len(value) >= _RUNNER_TAIL_CHARS and "\n" in value:
        # A cut tail starts in the middle of a line, at a place that moves between
        # runs; the complete lines after it are compared. A cut single line is
        # compared as it is: dropping it would leave nothing to tell runs apart.
        value = value.partition("\n")[2]
    if run_id:
        # Every verification has its own checkout, named after its operation.
        value = value.replace(run_id, "<run>")
    # Directories below a temporary root are created for each run.
    value = _temporary_paths().sub(_temporary_name, value)
    return "\n".join(_runner_time(line) for line in value.split("\n"))


def _runner_time(line: str) -> str:
    """The line with the times masked that a test runner reports in it, or the line as it is."""
    text = line.strip()
    for pattern in _RUNNER_TIMING:
        match = pattern.fullmatch(text)
        if match is None:
            continue
        offset = len(line) - len(line.lstrip())
        spans = sorted((match.span(name) for name in match.groupdict() if match.group(name)), reverse=True)
        for start, end in spans:
            line = line[: offset + start] + "<runner-time>" + line[offset + end:]
        return line
    return line


def symptom(row: dict[str, Any], run_id: str) -> str:
    """Identify what one failed run showed, so that two runs can be told apart or not.

    Raw output is no identity: the same assertion runs in another checkout,
    in other temporary directories, and its runner reports another elapsed
    time on every run. The exit code and both streams are compared after
    exactly that text is masked: the name of the run's checkout, directory
    names below a temporary root, and the times in a line that, as a whole,
    is a test runner's report of how long a run or a test took. Everything
    else is compared as it is, quoted or not: text the product cannot
    attribute to the runner may be what was asserted, so two runs that
    differ there are reported as failing differently, each run shown.
    """
    return _digest(
        [row.get("exit_code"), _stable(row.get("stdout_tail"), run_id), _stable(row.get("stderr_tail"), run_id)]
    )


def _run_result(
    row: dict[str, Any] | None, witnessed: bool, *, command: str = "",
    baseline: dict[str, Any] | None = None,
) -> str:
    if row is None:
        return "not_run"
    if witnessed or isinstance(row.get("method_prerequisite"), dict):
        # A command its shell could not read, or one that never started.
        return "environment"
    parked = diagnosis.evidence(row, command)
    result = diagnosis.result_for(row, command)
    attribution = baseline.get("attribution") if isinstance(baseline, dict) else None
    if attribution in ("candidate_startup", "candidate_assertion") and result != "passed":
        # The same command reached tests on the frozen baseline and does not on
        # this candidate, or the candidate reached its own assertion and failed.
        return "failed"
    if attribution in ("method", "environment", "preexisting") and result == "failed":
        if attribution != "preexisting" and parked.get("startup_evidence") and parked.get("prerequisite") is None:
            # Both sides stopped before the tests for the same reason, and this
            # run's own evidence says what stopped it is in the tree under test:
            # a file the candidate was to deliver and did not, or one its own
            # code cannot load. A frozen baseline that never had that file is
            # not evidence that the environment or the method is at fault; a
            # missing project tool or an unreadable command is a different row,
            # and the shared runner entry witnesses those as prerequisites.
            return "failed"
        # Both sides stopped before the tests, or the baseline has the same old
        # assertion failure: this is not the candidate's behavior to repair.
        return "environment"
    if attribution == "unknown" and result in ("failed", "unknown"):
        # Without an equivalent baseline, a run that reached its own assertion
        # and failed is still evidence about this candidate: the author is
        # handed it without waiting for a baseline that could not be related.
        # A row with no executed assertion stays unverified.
        return "unknown" if result == "unknown" else "failed"
    if result == "failed" and not parked.get("test_evidence") and parked.get("stage") in ("shell", "unknown"):
        # A shell status alone is no evidence that a test or an assertion ran.
        return "unknown"
    return result


def _classify(runs: list[dict[str, Any]], required: int) -> str:
    results = [run["result"] for run in runs]
    if any(result == "environment" for result in results):
        return "environment"
    if any(result == "unknown" for result in results):
        return "unknown"
    if len(results) < required or any(result == "not_run" for result in results):
        return "not_run"
    if all(result == "passed" for result in results):
        return "passed"
    if all(result == "failed" for result in results):
        # The command fails every time. Only an identical symptom is the same
        # failure seen again; an equal exit code alone says nothing about it.
        return "reproduced" if len({run.get("symptom_sha256") for run in runs}) == 1 else "inconsistent"
    # Passing and failing runs of the same candidate.
    return "unreliable"


def counts(observation: dict[str, Any] | None) -> dict[str, int]:
    value = dict.fromkeys(CHECK_CLASSES, 0)
    checks = observation.get("checks") if isinstance(observation, dict) else None
    if isinstance(checks, dict):
        for row in checks.values():
            label = row.get("class") if isinstance(row, dict) else None
            if label in value:
                value[label] += 1
    return value


def _relative(value: object) -> str:
    text = str(value or "").strip().replace("\\", "/")
    return text[2:] if text.startswith("./") else text


def restores(entry: object, wanted: object) -> str | None:
    """How a restored capture entry is the very file a witness names, or ``None``.

    Only the path itself. A witness that names a file of the capture is repaired
    by that file being put back under that name, and by nothing that merely
    reads like it: ``alpha-helper``, a log named ``alpha.txt`` kept elsewhere, a
    file a check added, another file of the tool's own package, and another
    package's ``bin/alpha.js`` are all different files. Whether the *tool* a
    witness names can be started now is not a question a path answers at all:
    the run that put the copy back resolves the name in the checkout and records
    what it found, and ``repaired_prerequisites`` reads that record.
    """
    path, name = _relative(entry), _relative(wanted)
    if not path or not name:
        return None
    return "same_path" if path == name else None


def restoration_record(value: dict[str, Any]) -> dict[str, Any]:
    """One hand-over record of the captured dependencies, as this stage keeps it.

    Only the capture's own entries that were put back are listed -- what a check
    changed and what it removed. A file a check added is not an entry of the
    capture: the cleanup deletes it, which restores nothing, so those are only
    counted. The paths are checkout-relative, bounded, and carry no content.

    ``tools`` is what the run itself resolved in the checkout after putting the
    copy back: the project's own declared tools it can start now. Nothing here
    is inferred from a path; a record written without that measurement attests
    no tool.
    """
    return {
        "restored": value.get("restored"),
        "removed_extras": len(value.get("added") or ()),
        "entries": [
            str(path)[:300] for field in ("changed", "removed") for path in (value.get(field) or ())
        ][:_RESTORED_ENTRIES],
        "tools": [str(name)[:100] for name in (value.get("tools") or ())][:_RESTORED_ENTRIES],
    }


def repaired_prerequisites(observation: dict[str, Any] | None) -> list[list[Any]]:
    """Checks whose own missing condition this observation itself put back.

    The shared runner entry records, on each check's own result, what it did
    with the dependencies the controller captured for this Work: the copy it
    restored before that check started (``dependency_restored_before_start``),
    what that check left behind (``dependency_residue``) and whether its
    hand-over materialized. A check that was not run, or ran without the
    project's tools, has a missing condition; a record that the capture was put
    back is evidence that the condition is there now.

    Three things have to hold, or nothing is retried:

    * the records are the same check's own: another check's restoration says
      nothing about this one;
    * the restoration put the very thing this check lacked back in reach. For a
      witness that names a file of the capture, that is the same path restored.
      For one that names a tool, it is that run's own measurement in the
      checkout -- the name resolved to a program it can start (``tools``) -- and
      never a path that reads like the tool: another file of its package,
      another package's file of the same name and a log named after it leave the
      name as unstartable as it was;
    * the restoration came after the failure. What a check left behind is put
      back when it ends, so its own run counts for that; a copy put back before
      a run started was already in place for that run, and only a *later* run's
      record of it is evidence of anything new.

    Only checks with no executable verdict are listed: a repeated failure is the
    author's to repair and is never traded for another observation.
    """
    checks = (observation or {}).get("checks")
    if not isinstance(checks, dict):
        return []
    found: list[list[Any]] = []
    for name in sorted(checks):
        row = checks[name]
        if not isinstance(row, dict) or row.get("class") not in ("environment", "unknown"):
            continue
        runs = [run for run in row.get("runs", ()) if isinstance(run, dict)]
        missing = next(
            (
                run
                for run in runs
                if isinstance(run.get("dependency_prerequisite"), dict)
                and run["dependency_prerequisite"].get("kind")
                in ("dependency_integrity", "project_tool")
            ),
            None,
        )
        if missing is None:
            continue
        witness = missing["dependency_prerequisite"]
        wanted = [
            str(value)
            for value in [witness.get("value"), *(witness.get("tools") or ())]
            if isinstance(value, str) and value.strip()
        ]
        number = missing.get("run") if isinstance(missing.get("run"), int) else 0
        if not wanted or not number:
            # Without the name of what was missing, or of the run that lacked
            # it, no restoration can be shown to be about this check.
            continue
        repaired: list[list[Any]] = []
        for run in runs:
            if not isinstance(run.get("run"), int):
                continue
            # Its own run's residue is put back after it ended; a restoration
            # before a start has to be a later run's.
            for key, first in (("dependency_residue", number), ("dependency_restored_before_start", number + 1)):
                record = run.get(key)
                if run["run"] < first or not isinstance(record, dict) or record.get("restored") is not True:
                    continue
                # What the restoring run itself resolved in the checkout: the
                # tool this check lacked can be started there now.
                attested = {str(tool) for tool in (record.get("tools") or ())}
                for item in wanted:
                    if item in attested:
                        repaired.append([key, run["run"], item, "tool_executable"])
                for path in record.get("entries") or ():
                    rules = [restores(path, item) for item in wanted]
                    rule = next((item for item in rules if item is not None), None)
                    if rule is not None:
                        repaired.append([key, run["run"], str(path)[:300], rule])
        if repaired:
            found.append([name, str(row.get("class")), str(witness.get("kind")), number, repaired[0]])
    return found


def _changed_existing_behavior(row: dict[str, Any] | None) -> str | None:
    """What a comparison proved about a behaviour the Work started with.

    Only a run establishes it: the same registered command on the frozen
    baseline was satisfied, this candidate does not satisfy it, and the two runs
    were equivalent. ``"startup"`` when the candidate stopped before its tests,
    ``"behavior"`` when it reached its own assertion, ``None`` when nothing of
    the kind was shown.

    A difference of this kind witnesses that the candidate changed something --
    not that the change is wrong. A requirement may well ask for it. So it is an
    obligation a reading may cite, and on its own it decides only the case where
    nothing was tested at all: a command the project satisfied before and that
    now stops before its tests is a startup regression, and no reading of a
    requirement is needed to see that the candidate has to build and start.
    """
    if not isinstance(row, dict):
        return None
    for run in row.get("runs", ()):
        found = run.get("diagnosis") if isinstance(run, dict) else None
        if (
            isinstance(found, dict)
            and found.get("comparable") is True
            and found.get("baseline_passed") is True
            and found.get("attribution") in ("candidate_startup", "candidate_assertion")
        ):
            return "startup" if found["attribution"] == "candidate_startup" else "behavior"
    return None


def _improved(before: dict[str, int], after: dict[str, int]) -> bool:
    """Whether a second observation decided a check the first one could not.

    A decided check is one with an executable verdict: it passed, or it failed
    in every run. Time, a re-entry or the same evidence again decide nothing.
    """
    def decided(tally: dict[str, int]) -> int:
        return tally["passed"] + sum(tally[label] for label in REPEATED_FAILURES)

    return decided(after) > decided(before)


def _environment_key(runtime: Any) -> str:
    """The controlled launch and captured dependency binding of one observation.

    This is not a hash of the controller's process environment: it names the
    Core launch contract and the captured dependency manifest, so a re-entry
    with a different capture is not mistaken for the same evidence.
    """
    return baseline_check.execution_key(getattr(runtime, "verification_dependency_input", None))


def decide(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Compare two observations of the same registered checks.

    The later draft is chosen only when a check that failed in every run before
    now passes in every run and no check that passed before does anything else.
    """
    earlier, later = before.get("checks", {}), after.get("checks", {})
    if before.get("check_scope") != after.get("check_scope") or set(earlier) != set(later):
        return {"selected": False, "reason": "not_comparable", "fixed": [], "lost": []}
    lost = sorted(
        name for name, row in earlier.items() if row.get("class") == "passed" and later[name].get("class") != "passed"
    )
    fixed = sorted(
        name
        for name, row in earlier.items()
        if row.get("class") in REPEATED_FAILURES and later[name].get("class") == "passed"
    )
    if after.get("unavailable"):
        return {"selected": False, "reason": "observation_incomplete", "fixed": fixed, "lost": lost}
    if lost:
        return {"selected": False, "reason": "regressed", "fixed": fixed, "lost": lost}
    broken = sorted(
        name for name, row in later.items()
        if (row.get("class") in REPEATED_FAILURES or row.get("observed_class") in REPEATED_FAILURES)
        and earlier[name].get("class") not in REPEATED_FAILURES
        and earlier[name].get("observed_class") not in REPEATED_FAILURES
    )
    if broken:
        # A check that newly fails on every run outweighs another one repaired.
        return {"selected": False, "reason": "regressed", "fixed": fixed, "lost": broken}
    if not fixed:
        return {"selected": False, "reason": "not_repaired", "fixed": fixed, "lost": lost}
    return {"selected": True, "reason": "repaired", "fixed": fixed, "lost": lost}


def decide_self_check(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Judge the draft of a self-check turn against the kept draft.

    It is chosen only when a check the kept draft could not verify now passes
    in every run and no check that passed before does anything else.
    """
    earlier, later = before.get("checks", {}), after.get("checks", {})
    if before.get("check_scope") != after.get("check_scope") or set(earlier) != set(later):
        return {"selected": False, "reason": "not_comparable", "fixed": [], "lost": []}
    lost = sorted(
        name for name, row in earlier.items() if row.get("class") == "passed" and later[name].get("class") != "passed"
    )
    fixed = sorted(
        name
        for name, row in earlier.items()
        if row.get("class") in SELF_CHECK_CLASSES and later[name].get("class") == "passed"
    )
    if after.get("unavailable"):
        return {"selected": False, "reason": "observation_incomplete", "fixed": fixed, "lost": lost}
    if lost:
        return {"selected": False, "reason": "regressed", "fixed": fixed, "lost": lost}
    broken = sorted(
        name for name, row in later.items()
        if row.get("class") in REPEATED_FAILURES or row.get("observed_class") in REPEATED_FAILURES
    )
    if broken:
        # A draft that fails a check on every run is not more verified than one
        # that could not show a result for it.
        return {"selected": False, "reason": "regressed", "fixed": fixed, "lost": broken}
    if not fixed:
        return {"selected": False, "reason": "not_resolved", "fixed": fixed, "lost": lost}
    return {"selected": True, "reason": "resolved", "fixed": fixed, "lost": lost}


# Why a draft blocked by unverified checks got no self-check turn: closed labels
# a terminal block may carry.
SELF_CHECK_STATUSES = ("selected", "kept", "not_attempted", "ineligible")
SELF_CHECK_INELIGIBLE = (
    "already_used", "observation_unavailable", "repeated_failure", "other_unverified", "over_limit",
    "below_share", "environment_only", "routed_failure",
)


def unattributed_failure(row: object) -> bool:
    """A check whose own runs failed and that no reading could place.

    Its runs executed and failed, but the reading asked where the failure
    belongs returned no route, so the stage left it ``unknown``. A failure a
    reading did place keeps that answer and is not one of these.
    """
    if not isinstance(row, dict) or row.get("class") != "unknown":
        return False
    failed = row.get("observed_class") in REPEATED_FAILURES or any(
        isinstance(run, dict) and run.get("observed_result") == "failed" for run in row.get("runs", ())
    )
    routing = row.get("routing")
    return failed and isinstance(routing, dict) and routing.get("route") is None


def self_check_refusal(marker: dict[str, Any], observation: dict[str, Any], names: list[str]) -> str | None:
    """Why a draft blocked only by a few unverified checks does not earn its one self-check turn, or None."""
    if any(isinstance(row, dict) and row.get("kind") == SELF_CHECK for row in marker.get("rounds", ())):
        return "already_used"
    if observation.get("unavailable") or not names:
        return "observation_unavailable"
    tally = counts(observation)
    if any(tally[label] for label in REPEATED_FAILURES):
        return "repeated_failure"
    if any(tally[label] for label in UNVERIFIED_CLASSES if label not in SELF_CHECK_CLASSES):
        return "other_unverified"
    unverified = sum(tally[label] for label in SELF_CHECK_CLASSES)
    if not 0 < unverified <= SELF_CHECK_MAX_UNVERIFIED:
        return "over_limit"
    if tally["passed"] < SELF_CHECK_MIN_PASSED_SHARE * len(names):
        return "below_share"
    rows = [row for row in observation.get("checks", {}).values() if isinstance(row, dict)]
    if any(
        row.get("class") in SELF_CHECK_CLASSES
        and not unattributed_failure(row)
        and (
            row.get("observed_class") in REPEATED_FAILURES
            or any(isinstance(run, dict) and run.get("observed_result") == "failed" for run in row.get("runs", ()))
        )
        for row in rows
    ):
        # A failure a reading placed keeps that answer; a self-check turn is
        # not a second way to hand it on.
        return "routed_failure"
    # A command whose tool this environment lacks says nothing a draft can change.
    actionable = [
        row for row in rows
        if row.get("class") in SELF_CHECK_CLASSES
        and not any(
            isinstance(run, dict)
            and (isinstance(run.get("method_prerequisite"), dict) or isinstance(run.get("dependency_prerequisite"), dict))
            for run in row.get("runs", ())
        )
    ]
    if not actionable:
        return "environment_only"
    return None


def self_check_eligible(marker: dict[str, Any], observation: dict[str, Any], names: list[str]) -> bool:
    """Whether a draft blocked only by a few unverified checks earns its one self-check turn."""
    return self_check_refusal(marker, observation, names) is None


def self_check_prompt(state: Any, marker: dict[str, Any], observation: dict[str, Any]) -> str:
    """The self-check turn: the original task, the passing checks, and what the unverified ones printed."""
    review = marker.get("review", {})
    checks = observation.get("checks", {})
    definitions = {row["name"]: row for row in state.checks}

    def command_of(name: str) -> object:
        command = definitions.get(name, {}).get("command")
        return diagnosis.redact(command) if isinstance(command, str) else command

    passed = sorted(name for name, row in checks.items() if row.get("class") == "passed")
    unverified, unattributed = [], []
    for name, row in sorted(checks.items()):
        if row.get("class") not in SELF_CHECK_CLASSES:
            continue
        target = unattributed if unattributed_failure(row) else unverified
        runs = row.get("runs", [])
        last = next((run for run in reversed(runs) if "stdout_tail" in run or "stderr_tail" in run), None)
        evidence = next((run.get("evidence") for run in runs if isinstance(run.get("evidence"), dict)), {})
        target.append(
            {
                "name": name,
                "command": command_of(name),
                "class": row.get("class"),
                "runs": [run.get("result") for run in runs],
                **({"exit_code": last.get("exit_code")} if last is not None else {}),
                **({"stdout_tail": last.get("stdout_tail", "")} if last is not None else {}),
                **({"stderr_tail": last.get("stderr_tail", "")} if last is not None else {}),
                **({"first_cause": evidence.get("first_cause")} if evidence.get("first_cause") else {}),
            }
        )
    lines = [
        "Continue the fixed benchmark task in this isolated checkout. Preserve the useful work of your saved draft.",
        "The public review of this task closed before every acceptance criterion had been reviewed, so the "
        f"registered checks below cover only {review.get('reviewed_count')} of {review.get('required_count')} "
        "criteria. No registered check fails on your saved draft in a way that repeats, but the checks listed as "
        "unverified ran without evidence that a test or an assertion executed, so the behavior they cover is not "
        "known to work.",
        "Self-check your draft against the original requirement. For each unverified check, run its command in "
        "this checkout, establish why it shows no executed test (a test file or export your draft does not "
        "provide, a runner that does not find the tests, a module that fails to load, or a missing tool), and "
        "complete or repair what your implementation is responsible for. Re-read the original requirement and "
        "complete any part of it your draft does not yet implement.",
        "A check listed as an unattributed failure executed its assertion and failed on every run, but it was not "
        "established whether the original requirement promises what it asserts. Change the implementation for it "
        "only when the original requirement really requires that behavior. If you judge that the check asserts "
        "more than the requirement states, say so and why in your final message, and do not change behavior for it.",
        "Keep every check that passes passing: a draft that breaks one of them is not delivered. Do not edit or "
        "remove a registered check, do not weaken the task, and do not change working behavior on account of a "
        "missing tool alone. No interactive user is available. Keep all changes in this checkout.",
        "",
        f"Original requirement:\n{json.dumps(state.contract, ensure_ascii=False, indent=2)}",
        f"Explicit constraints:\n{json.dumps(list(state.constraints), ensure_ascii=False)}",
        f"Registered checks that passed in every run:\n{json.dumps(passed, ensure_ascii=False)}",
        f"Unverified checks:\n{json.dumps(unverified, ensure_ascii=False, indent=2)}",
        f"Unattributed failures:\n{json.dumps(unattributed, ensure_ascii=False, indent=2)}",
        "",
        build_runtime_handoff_instructions(),
    ]
    return "\n".join(lines) + worker_evidence_guidance()


def follow_up(record: dict[str, Any], scope: str, candidate: Any) -> dict[str, Any] | None:
    """The rejected draft of a finished turn, when it has earned one more turn from there.

    It has when its own repeated runs show that it repaired a check its turn
    was handed, still fail in a way a turn can act on, and are a complete
    observation of exactly the draft Core holds now. Whether those failures
    were handed before, and whether there is time and a restorable kept draft,
    is decided like for any turn.
    """
    observation = record.get("observation")
    if (
        record.get("decision") != "previous_draft_kept"
        or record.get("reason") not in ("regressed", "not_repaired")
        or not record.get("progress")
        or not isinstance(observation, dict)
        or observation.get("unavailable")
        or observation.get("check_scope") != scope
        or observation.get("candidate_tree") != candidate.tree
        or observation.get("candidate_checkpoint") != candidate.checkpoint
        # A draft whose remaining failures no turn can act on ends the stage as before.
        or not any(counts(observation)[label] for label in REPEATED_FAILURES)
    ):
        return None
    return {
        "round": record["round"],
        "observation": observation,
        "progress": list(record["progress"]),
        "lost": list(record.get("lost") or ()),
    }


def _tail(value: object) -> str:
    text = value if isinstance(value, str) else ""
    return text[-OUTPUT_TAIL_CHARS:]


def feedback_prompt(
    state: Any, marker: dict[str, Any], observation: dict[str, Any], follow: dict[str, Any] | None = None,
) -> str:
    """The author's turn: the original task, the reviewed checks and what every run of them recorded.

    ``follow`` is the rejected revision a further turn continues from: what it
    repaired, and which checks that pass on the delivered draft do not pass on it.
    """
    review = marker.get("review", {})
    checks = observation.get("checks", {})
    definitions = {row["name"]: row for row in state.checks}

    def named(name: str) -> dict[str, Any]:
        # The command exactly as it is registered, with credential-shaped text
        # removed: what the author is handed is what the record keeps.
        command = definitions.get(name, {}).get("command")
        return {
            "name": name,
            "command": diagnosis.redact(command) if isinstance(command, str) else command,
        }

    failing = [name for name, row in checks.items() if row.get("class") in REPEATED_FAILURES]
    passed = [name for name, row in checks.items() if row.get("class") == "passed"]
    inconclusive = [name for name in checks if name not in failing and name not in passed]
    quoted, unquoted = [], []
    for name in failing:
        runs = checks[name].get("runs", [])
        observed = [
            {key: run.get(key) for key in ("run", "exit_code", "stdout_tail", "stderr_tail", "evidence", "diagnosis")}
            for run in runs
            if "stdout_tail" in run
        ]
        evidence = next(
            (
                {
                    key: run.get("evidence", {}).get(key)
                    for key in (
                        "stage", "framework_started", "collection", "tests_reported",
                        "tests_executed", "tests_skipped", "assertion_executed", "first_cause",
                        "final_summary", "observed_difference", "cwd_sealed",
                    )
                }
                for run in runs
                if isinstance(run.get("evidence"), dict)
            ),
            None,
        )
        comparison = next(
            (
                {
                    key: run.get("diagnosis", {}).get(key)
                    for key in ("attribution", "reason", "comparable", "baseline_tree")
                }
                for run in runs
                if isinstance(run.get("diagnosis"), dict)
            ),
            None,
        )
        reading = checks[name].get("routing") if isinstance(checks[name].get("routing"), dict) else None
        read_as = (
            {key: reading.get(key) for key in ("route", "requirement", "suggestion") if reading.get(key)}
            if reading is not None
            else None
        )
        if not observed:
            unquoted.append(named(name))
        elif checks[name].get("class") == "reproduced":
            # The runs agree, so one of them speaks for all.
            quoted.append(
                {
                    **named(name),
                    "observed": f"the same failure in each of {len(runs)} runs",
                    **{key: observed[-1][key] for key in ("exit_code", "stdout_tail", "stderr_tail")},
                    **({"evidence": evidence} if evidence is not None else {}),
                    **({"baseline": comparison} if comparison is not None else {}),
                    **({"read_as": read_as} if read_as else {}),
                }
            )
        else:
            quoted.append(
                {
                    **named(name),
                    "observed": f"a failure in each of {len(runs)} runs, but not the same one: every run is "
                    "quoted and none of them is known to be the cause",
                    "runs": observed,
                    **({"baseline": comparison} if comparison is not None else {}),
                    **({"read_as": read_as} if read_as else {}),
                }
            )
    lines = [
        "Continue the fixed benchmark task in this isolated checkout. Preserve the useful work of your saved draft.",
        "The public review of this task closed before every acceptance criterion had been reviewed, so the "
        f"registered checks below cover only {review.get('reviewed_count')} of {review.get('required_count')} "
        "criteria. They were generated from the unmodified baseline and independently reviewed, and each ran "
        f"{observation.get('runs_required')} times on your saved draft.",
        "A failure below is attributed by running exactly the same command on the frozen baseline in an equivalent "
        "isolated workspace. A check that reached its tests on the baseline and fails before them here is a startup "
        "regression in your draft. A check that reached its own assertion and failed is a product failure even when "
        "the feature is new and the baseline is red. A check that failed before its tests on both sides, or shows "
        "the same existing assertion failure on both, is a method or environment problem and is not a reason to "
        "change behavior. A check with no evidence that a test or an assertion executed is unverified, not passed.",
        "Repair every public failure listed below and rerun its command in this checkout until it passes on "
        "repeated runs. Keep every check that passes passing. Where the runs of one command did not fail the "
        "same way, all of them are quoted: do not take one of them for the cause, and establish what the command "
        "does in this checkout before you change behavior for it. A check listed as not conclusive passed in one "
        "run and failed in another, could not establish that its tests ran, or could not be executed here: "
        "investigate it, and do not change behavior on its account alone.",
        "The original requirement below stays authoritative and complete. Criteria without a registered check "
        "are still required and still unverified: do not narrow the implementation to these checks, do not "
        "edit or remove a check, and do not weaken the task. Behavior that is already correct needs no change. "
        "No interactive user is available. Keep all changes in this checkout.",
        "",
        f"Original requirement:\n{json.dumps(state.contract, ensure_ascii=False, indent=2)}",
        f"Explicit constraints:\n{json.dumps(list(state.constraints), ensure_ascii=False)}",
        f"Public failures in every run:\n{json.dumps(quoted, ensure_ascii=False, indent=2)}",
    ]
    coverage = marker.get("coverage") if isinstance(marker.get("coverage"), dict) else {}
    added = [name for name in (coverage.get("registered") or ()) if name in checks]
    if added:
        # The subset is not all one kind of check any more; say which is which,
        # and say of the added ones only what was actually done to them.
        lines[2:2] = [
            f"These of them were added after that review closed: {json.dumps(sorted(added), ensure_ascii=False)}. "
            "The side that wrote the others proposed each of them from the original requirement and the unmodified "
            "baseline, as entering an obligation of this task that no registered command enters -- of a criterion "
            "whose own earlier commands do not enter it, or of one this review left without any check. Each was "
            "then audited on its own against the original requirement, by a side that did not "
            "propose it and cannot see your draft, and is registered only because that audit returned its command "
            "unchanged, byte for byte. Judge such a check against the original requirement below like every other "
            "one, and say so if it asserts something the requirement does not state instead of changing working "
            "behavior for it.",
        ]
    if follow is not None:
        lines[1:1] = [
            "Your previous revision in this checkout was not delivered. In repeated runs on it, these checks "
            f"that failed before passed: {json.dumps(follow.get('progress') or [])}. These checks pass in every "
            "run on the draft that is delivered and did not pass in every run on your revision: "
            f"{json.dumps(follow.get('lost') or [])}. The delivered draft has not changed. This checkout holds "
            "your previous revision: keep what it repaired, and make the failures listed below pass without "
            "breaking a check that passes.",
        ]
    if unquoted:
        lines.append(
            "More public failures in every run (run the registered command to see the output):\n"
            + json.dumps(unquoted, ensure_ascii=False)
        )
    lines.extend(
        [
            "Registered checks that passed in every run:\n"
            + json.dumps([named(name) for name in passed], ensure_ascii=False),
            "Not conclusive in this environment:\n"
            + json.dumps(
                [{"name": name, "class": checks[name].get("class"),
                  "runs": [run.get("result") for run in checks[name].get("runs", [])]} for name in inconclusive],
                ensure_ascii=False,
            ),
            "",
            build_runtime_handoff_instructions(),
        ]
    )
    return "\n".join(lines) + worker_evidence_guidance()


class _Stage:
    def __init__(
        self, controller: Any, runtime: Any, output: Path, turn_root: Path, budget: Any, window: Any,
        checks: list[dict[str, Any]], resolved: Any = None, pending: list[dict[str, Any]] | None = None,
    ) -> None:
        self.controller, self.runtime, self.output, self.turn_root = controller, runtime, output, turn_root
        self.budget, self.window, self.checks = budget, window, checks
        # The execution binding a side call to the check-method side needs; the
        # stage asks nothing without it.
        self.resolved = resolved
        # The criteria of the same requirement this review left without any
        # public method: obligations no command of this subset observes.
        self.pending = list(pending or ())
        self.names: list[str] = []
        self.scope = ""
        self.marker: dict[str, Any] | None = None
        # The same command on the frozen baseline, once per candidate tree.
        self._baseline: dict[str, dict[str, Any]] = {}
        self._baseline_tree: str | None = None
        self._baseline_scope: str | None = None
        self._baseline_status: str | None = None

    # -- records -------------------------------------------------------

    def _marker(self, state: Any) -> dict[str, Any]:
        saved = self.controller._progress(state).get("partial_review_feedback")
        if isinstance(saved, dict) and saved.get("schema") == SCHEMA and isinstance(saved.get("rounds"), list):
            return saved
        return {"schema": SCHEMA, "status": "observing", "rounds": [], "consecutive_stalls": 0}

    def _persist(self, state: Any, marker: dict[str, Any]) -> Any:
        return self.controller._advance(
            self.runtime, state, self.controller._phase(state), partial_review_feedback=marker
        )

    def _describe(self, state: Any, marker: dict[str, Any]) -> None:
        review = self.controller._invocation.public_review
        # What this review itself reviewed. An observation this stage added is
        # not one of those, whichever criterion it was proposed for: a
        # criterion without an independently reviewed method of its own stays
        # unverified and stays counted as unverified.
        reviewed = sorted({check["criterion_id"] for check in self.checks if not check.get("supplied")})
        required = [value for value in review.required_criteria if isinstance(value, str)]
        marker["review"] = {
            "reason": review.reason,
            "reviewed_count": len(reviewed),
            "required_count": len(required) or review.required_count,
            "criterion_index": review.criterion_index,
            "reviewed_criteria": reviewed,
            # Still required by the task and still unverified.
            "unverified_criteria": [value for value in required if value not in reviewed],
        }
        marker.update(complete_review=False, p1_admitted=False, accepted=False, delivered=False)
        definitions = {row["name"]: row for row in state.checks}
        marker["checks"] = [
            {
                "name": "suite-" + check["id"],
                "criterion_id": check["criterion_id"],
                "criterion_index": check["criterion_index"],
                "version": definitions["suite-" + check["id"]].get("version"),
                "fingerprint": definitions["suite-" + check["id"]].get("fingerprint"),
            }
            for check in self.checks
            if "suite-" + check["id"] in self.names
        ]

    # -- registration and observation ----------------------------------

    def _register(self, state: Any) -> Any:
        from .suite import register_reviewed_checks

        state = register_reviewed_checks(self.runtime, state, self.checks)
        self.controller._invocation.state = state
        definitions = {row["name"]: row for row in state.checks}
        self.names = [
            "suite-" + check["id"]
            for check in self.checks
            if definitions.get("suite-" + check["id"], {}).get("disposition") in ("pending", "admitted")
        ]
        # The comparison is valid only between observations of the same contract and definitions.
        self.scope = _digest(
            [state.contract_revision, [[name, definitions[name].get("fingerprint")] for name in self.names]]
        )
        return state

    def _deadline(self) -> float:
        deadline = float(self.budget.purpose_deadline(self.window, "implementation"))
        soft = self.controller._soft_deadline
        return deadline if soft is None else min(deadline, float(soft))

    @staticmethod
    def _rows(state: Any) -> dict[str, dict]:
        """Results of the current candidate's last run, bound to the registered definitions."""
        verification = state.verification
        if verification is None or verification.candidate != state.candidate:
            return {}
        definitions = {row["name"]: row for row in state.checks}
        rows: dict[str, dict] = {}
        for row in verification.check_results or ():
            definition = definitions.get(row.get("name"))
            if (
                definition is not None
                and row.get("source") == "derived"
                and row.get("fingerprint") == definition.get("fingerprint")
                and row.get("command") == definition.get("command")
            ):
                rows[row["name"]] = row
        return rows

    @staticmethod
    def _normalized_tails(row: dict[str, Any], root: str) -> dict[str, Any]:
        """A copy of the row whose workspace paths are the same placeholder on both sides."""
        value = dict(row)
        for key in ("stdout_tail", "stderr_tail"):
            text = value.get(key)
            if isinstance(text, str) and root:
                value[key] = text.replace(root, "<workspace>")
        return value

    @staticmethod
    def _definition_changed(row: dict[str, Any]) -> bool:
        """Whether a run ended because the check's own definition files differ here.

        Core's runner stops before such a command without an exit status.  On
        the frozen baseline it means the file that defines the check is not the
        one it was registered for, so the two runs are not the same method.
        """
        return row.get("exit_code") is None and "definition_changed" in str(row.get("stderr_tail") or "")

    def _baseline_for(
        self, state: Any, verification: Any, rows: dict[str, dict], needed: list[str],
    ) -> dict[str, dict[str, Any]]:
        """Run the same registered checks once on the frozen baseline checkpoint.

        Only a candidate row that did not pass needs attribution.  The baseline
        is this Work's sealed initialization checkpoint, checked out by Core's
        own verification worktree in the original workspace repository and run
        through Core's verification entry with the candidate's own observed
        command and the candidate manifest's own ``checks`` array, in its order:
        every upstream supplied check and every other registered method stays
        ahead of the compared one on both sides.

        Both sides are then identified from their own receipts -- the registered
        definitions, the command words, the shared runner entry's start-directory
        witness and delivered-configuration digest, the program bytes and the
        captured dependency binding.  A missing checkpoint, an unreadable
        candidate observation, a changed definition file or any difference in
        those facts is recorded as not comparable instead of being treated as a
        product failure.
        """
        tree = state.candidate.tree
        if self._baseline_tree != tree or self._baseline_scope != self.scope:
            self._baseline, self._baseline_tree, self._baseline_status = {}, tree, None
            self._baseline_scope = self.scope
        pending = [name for name in needed if name in rows and name not in self._baseline]
        if not pending:
            return {name: self._baseline[name] for name in needed if name in self._baseline}
        definitions = {row["name"]: row for row in state.checks}

        def unavailable(reason: str) -> dict[str, dict[str, Any]]:
            for name in pending:
                self._baseline[name] = {
                    "comparable": False,
                    "attribution": "unknown",
                    "reason": reason,
                }
            self._baseline_status = "unavailable"
            return {name: self._baseline[name] for name in needed if name in self._baseline}

        record = self.controller._stages(state).get("s0")
        checkpoint = record.get("candidate_checkpoint") if isinstance(record, dict) else None
        frozen = record.get("candidate_tree") if isinstance(record, dict) else None
        if not isinstance(checkpoint, str) or not isinstance(frozen, str):
            return unavailable("baseline_checkpoint_unavailable")
        selected = [definitions[name] for name in pending if name in definitions]
        dependency = getattr(self.runtime, "verification_dependency_input", None)
        try:
            candidate = baseline_check.candidate_observation(verification, selected, dependency)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            return unavailable(str(exc)[:200] or "candidate_observation_unavailable")
        destination = self.output / "baseline-checks" / uuid.uuid4().hex
        try:
            observed = baseline_check.run(
                workspace=Path(self.runtime.workspace),
                worktree_root=getattr(self.runtime, "worktree_root", None),
                baseline_commit=checkpoint,
                expected_tree=frozen,
                candidate=candidate,
                dependency_input=dependency,
                destination=destination,
                deadline=self._deadline(),
            )
        except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            observed = {"status": "unavailable", "reason": f"baseline_run_failed: {type(exc).__name__}"}
        emit_research("baseline", observed)
        self._baseline_status = observed.get("status")
        for definition in selected:
            name = definition["name"]
            baseline_row = (observed.get("rows") or {}).get(name)
            if not isinstance(baseline_row, dict):
                self._baseline[name] = {
                    "comparable": False,
                    "attribution": "unknown",
                    "reason": observed.get("reason") or "baseline_unavailable",
                }
                continue
            if self._definition_changed(baseline_row):
                self._baseline[name] = {
                    "comparable": False,
                    "attribution": "unknown",
                    "reason": "baseline_check_definition_changed",
                }
                continue
            # This check's own identity on each side, and its own start
            # directory as the entry that launched it recorded it.
            mine = baseline_check.check_identity(candidate, name)
            theirs = baseline_check.check_identity(observed.get("identity"), name)
            equivalent = diagnosis.comparison_inputs_equal(mine, theirs)
            candidate_row = self._normalized_tails(rows[name], baseline_check.started_in(rows[name]))
            baseline_row = self._normalized_tails(baseline_row, baseline_check.started_in(baseline_row))
            comparison = diagnosis.compare(
                candidate_row,
                diagnosis.evidence(candidate_row, definition["command"]),
                baseline_row,
                diagnosis.evidence(baseline_row, definition["command"]),
                command=definition["command"],
                command_equal=equivalent["command"],
                cwd_equal=equivalent["cwd"],
                environment_equal=equivalent["environment"],
                runner_equal=equivalent["runner"],
                dependency_equal=equivalent["dependency"],
                provenance=diagnosis.check_provenance(definitions.get(name)),
                run_id="",
            )
            comparison["baseline_tree"] = frozen
            comparison["baseline_checkpoint"] = checkpoint
            comparison["candidate_identity_sha256"] = _digest(mine)
            comparison["baseline_identity_sha256"] = _digest(theirs)
            logs = (observed.get("logs") or {}).get(name)
            comparison["evidence_ref"] = {
                "check": name,
                "result": observed.get("result"),
                "verification": observed.get("verification"),
                **({"logs": logs} if isinstance(logs, dict) else {}),
                "candidate_logs": (candidate.get("logs") or {}).get(name),
            }
            self._baseline[name] = comparison
        return {name: self._baseline[name] for name in needed if name in self._baseline}

    def _observe(self, state: Any, *, confirm_passes: bool, executions: int | None = None) -> tuple[Any, dict[str, Any]]:
        """Run the registered reviewed checks on the current candidate with Core's verifier.

        The first run decides whether a second is needed, except after a
        feedback turn, where a pass also has to be seen twice. ``executions``
        bounds how often the registered commands may be run here: one repaired
        condition buys exactly one more execution of them, not another pair.
        """
        controller, budget = self.controller, self.budget
        per_check: dict[str, list[dict[str, Any]]] = {name: [] for name in self.names}
        row_of: dict[tuple[str, int], dict[str, Any]] = {}
        meta_of: dict[tuple[str, int], Any] = {}
        run_id_of: dict[int, str] = {}
        runs: list[dict[str, Any]] = []
        required = 1
        unavailable: str | None = None
        number = 0
        last_methods: dict[str, Any] = {}
        while number < required:
            number += 1
            deadline = self._deadline()
            stop = "invocation_stopped" if controller._abort.is_set() else budget.stop_reason(deadline)
            if stop is not None and stop != "role_budget_exhausted":
                unavailable = stop
                break
            started = budget.clock()
            state = self.runtime.verify_candidate(state.work_id, expected_revision=state.revision, deadline=deadline)
            controller._invocation.state = state
            finished = budget.clock()
            verification = state.verification
            if verification is None or verification.candidate != state.candidate:
                unavailable = "observation_unavailable"
                break
            methods, _ = method_diagnosis(state)
            rows = self._rows(state)
            definitions = {row["name"]: row for row in state.checks}
            command_of = {name: definitions.get(name, {}).get("command", "") for name in self.names}
            run_id = Path(str(verification.artifact)).parent.name
            run_id_of[number] = run_id
            runs.append(
                {
                    "run": number,
                    "status": verification.status,
                    "verification": str(verification.artifact),
                    "duration_seconds": round(max(0.0, finished - started), 3),
                }
            )
            last_methods = methods
            for name in self.names:
                row = rows.get(name)
                command = command_of[name]
                observed_result = _run_result(row, name in methods, command=command)
                entry: dict[str, Any] = {
                    "run": number,
                    "result": observed_result,
                    # What this run showed on its own, kept whatever a
                    # comparison or a reading later says about it.
                    "observed_result": observed_result,
                }
                if row is not None:
                    entry["exit_code"] = row.get("exit_code")
                    entry["output_sha256"] = _digest([row.get("stdout_tail"), row.get("stderr_tail")])
                    observed = diagnosis.evidence(row, command)
                    # The command as it was registered, and where the entry that
                    # launched it says it ran, so a reader of this record can go
                    # back to the exact run.
                    observed["command"] = diagnosis.redact(command)
                    observed["command_sha256"] = _digest(command)
                    launch = row.get("launch") if isinstance(row.get("launch"), dict) else None
                    if launch is not None:
                        observed["cwd"] = launch.get("cwd")
                        observed["cwd_sealed"] = launch.get("cwd_sealed")
                        observed["environment_sha256"] = launch.get("environment_sha256")
                    entry["evidence"] = observed
                    if isinstance(row.get("duration_seconds"), (int, float)):
                        entry["duration_seconds"] = round(float(row["duration_seconds"]), 3)
                    row_of[(name, number)] = row
                    meta_of[(name, number)] = verification
                if name in methods:
                    entry["method_prerequisite"] = methods[name]
                if row is not None and isinstance(row.get("dependency_prerequisite"), dict):
                    entry["dependency_prerequisite"] = row["dependency_prerequisite"]
                if row is not None and isinstance(row.get("dependency_handoff"), dict):
                    handoff = row["dependency_handoff"]
                    entry["dependency_handoff"] = {
                        key: handoff.get(key) for key in ("status", "reason", "roots")
                    }
                    # The detailed hand-over state (and, once a capture names one,
                    # its basis) when the wrapper recorded them; older rows keep
                    # their three fields.
                    for key in ("state", "basis"):
                        if isinstance(handoff.get(key), str):
                            entry["dependency_handoff"][key] = handoff[key]
                for key in ("dependency_restored_before_start", "dependency_residue"):
                    # What the shared runner entry put back of the captured
                    # dependencies, which is the only evidence this stage has
                    # that a missing condition of a command was repaired.
                    value = row.get(key) if row is not None else None
                    if isinstance(value, dict):
                        entry[key] = restoration_record(value)
                per_check[name].append(entry)
            if verification.status not in ("passed", "failed"):
                # A run that was cut short says nothing a second run could confirm.
                unavailable = "observation_unavailable"
                break
            first_run_all_passed = all(entries[0]["result"] == "passed" for entries in per_check.values())
            if number == 1 and (confirm_passes or not first_run_all_passed) and executions is None:
                required = OBSERVATION_RUNS
        # The baseline is diagnostic and must not perturb a command that keeps
        # state outside its checkout, so it runs after every candidate run.
        diagnose_rows: dict[str, dict[str, Any]] = {}
        diagnose_verification = None
        for name in self.names:
            if any(entry["result"] == "passed" for entry in per_check[name]):
                # A check that passed once already executed on this candidate.
                # Its runs disagree, which is what the record says; a baseline
                # cannot make a passing run and a failing one one result.
                continue
            for entry in per_check[name]:
                if entry["result"] != "passed" and (name, entry["run"]) in row_of:
                    diagnose_rows[name] = row_of[(name, entry["run"])]
                    # Identify the baseline from the same run whose row is
                    # compared, not from whichever run happened last.
                    diagnose_verification = meta_of.get((name, entry["run"]))
                    break
        needed = list(diagnose_rows)
        baselines: dict[str, dict[str, Any]] = {}
        if needed and diagnose_verification is not None:
            baselines = self._baseline_for(state, diagnose_verification, diagnose_rows, needed)
        for name in self.names:
            command = next(
                (row["command"] for row in state.checks if row["name"] == name),
                "",
            )
            baseline = baselines.get(name)
            mixed = any(entry["result"] == "passed" for entry in per_check[name])
            for entry in per_check[name]:
                run_number = entry["run"]
                row = row_of.get((name, run_number))
                verification = meta_of.get((name, run_number))
                if entry["result"] != "passed" and not mixed:
                    entry["result"] = _run_result(
                        row, name in last_methods, command=command, baseline=baseline
                    )
                if baseline is not None:
                    entry["diagnosis"] = baseline
                    entry["attribution"] = baseline.get("attribution")
                # The run's own red light, before any comparison was related to
                # it: what this check did here stays readable either way. A run
                # whose own evidence could not attribute its failure is kept
                # too when the comparison did -- that output is exactly what the
                # author is handed for it.
                if row is not None and "failed" in (entry.get("observed_result"), entry.get("result")):
                    entry["symptom_sha256"] = symptom(row, run_id_of.get(run_number, ""))
                    entry["stdout_tail"] = _tail(diagnosis.redact(row.get("stdout_tail")))
                    entry["stderr_tail"] = _tail(diagnosis.redact(row.get("stderr_tail")))
                    index = next(
                        (
                            position
                            for position, result_row in enumerate(
                                (verification.check_results if verification is not None else None) or (), 1
                            )
                            if isinstance(result_row, dict) and result_row.get("name") == name
                        ),
                        None,
                    )
                    entry["evidence_ref"] = {
                        "verification": str(verification.artifact) if verification is not None else "",
                        **(
                            {
                                "stdout": f"check-{index:03d}-stdout.log",
                                "stderr": f"check-{index:03d}-stderr.log",
                            }
                            if index is not None
                            else {}
                        ),
                    }
        checks = {}
        quoted = unverified_quoted = 0
        for name in self.names:
            entries = per_check[name]
            label = _classify(entries, required)
            # The class the runs alone give this check, which no comparison and
            # no reading rewrites.
            observed_label = _classify(
                [
                    {
                        "result": entry.get("observed_result", entry["result"]),
                        # Two runs are the same failure only by their symptom,
                        # here as well: without it every repeated failure would
                        # read as one, and runs that failed differently would
                        # lose what tells them apart.
                        "symptom_sha256": entry.get("symptom_sha256"),
                    }
                    for entry in entries
                ],
                required,
            )
            # The record keeps the output an author's turn may quote: one run
            # of a failure that repeated itself, every run of one that did not.
            kept: list[dict[str, Any]] = []
            if label in REPEATED_FAILURES and quoted < MAX_QUOTED_FAILURES:
                quoted += 1
                kept = entries[-1:] if label == "reproduced" else entries
            elif label in SELF_CHECK_CLASSES and unverified_quoted < SELF_CHECK_MAX_UNVERIFIED:
                # What an unverified check printed is what a self-check turn is shown.
                last = entries[-1] if entries else None
                row = row_of.get((name, last["run"])) if last is not None else None
                if row is not None:
                    unverified_quoted += 1
                    last.setdefault("stdout_tail", _tail(diagnosis.redact(row.get("stdout_tail"))))
                    last.setdefault("stderr_tail", _tail(diagnosis.redact(row.get("stderr_tail"))))
                    kept = [last]
            for entry in entries:
                if not any(entry is row for row in kept):
                    entry.pop("stdout_tail", None)
                    entry.pop("stderr_tail", None)
            checks[name] = {"class": label, "observed_class": observed_label, "runs": entries}
        observation = {
            "candidate_tree": state.candidate.tree,
            "candidate_checkpoint": state.candidate.checkpoint,
            "check_scope": self.scope,
            "runs_required": required,
            "runs": runs,
            "checks": checks,
            "observed_seconds": round(sum(run["duration_seconds"] for run in runs), 3),
        }
        if unavailable is not None:
            observation["unavailable"] = unavailable
        if self._baseline_status is not None:
            observation["baseline"] = {
                "status": self._baseline_status,
                "tree": self._baseline_tree,
                # A baseline that could not be established is never a pass.
                **({"not_comparable": True} if self._baseline_status != "completed" else {}),
            }
        observation["environment_sha256"] = _environment_key(self.runtime)
        return state, observation

    # -- one question to the side that wrote the checks ---------------------

    def _coverage_admission(self, observation: dict[str, Any]) -> tuple[str | None, float]:
        """The remaining admission of one read-only side call, not of an author turn.

        The question is worth asking only while the draft can still be observed
        again afterwards: a registered observation nobody can run would turn a
        finished subset into an unavailable one.
        """
        controller, budget, args = self.controller, self.budget, self.controller._args
        deadline = self._deadline()
        if controller._abort.is_set():
            return "invocation_stopped", deadline
        if controller._model_window_closed():
            return "window_budget_exhausted", deadline
        if args.cutoff_at_unix is not None and budget.clock() >= args.cutoff_at_unix:
            return "cutoff_reached", deadline
        stop = budget.stop_reason(deadline)
        if stop is not None:
            return stop, deadline
        observed = float(observation.get("observed_seconds") or 0.0)
        per_run = observed / max(1, len(observation.get("runs") or ()))
        if deadline - budget.clock() < OBSERVATION_RUNS * per_run:
            return "insufficient_time", deadline
        return None, deadline

    def _coverage_inputs(self, state: Any, observation: dict[str, Any]) -> tuple[dict, dict, dict, dict]:
        """The reviewed criteria, their registered commands, their passing runs, and the open ones.

        Only a criterion whose wording the carriage states can be re-checked:
        the obligation has to come from the contract the method was reviewed
        against, never from this stage. An observation this stage itself added
        is not one of the commands the method wrote. A command the registration
        path hands to another shell is listed as its review returned it and as
        it is registered, so repeating it in either form is no new observation.

        The fourth value is the criteria this review left without any public
        method and that no check of this subset -- reviewed or already added --
        observes, each with its own wording and the reason its review gave.
        """
        definitions = {row["name"]: row for row in state.checks}
        criteria: dict[str, str] = {}
        commands: dict[str, list[str]] = {}
        passes: dict[str, int] = {}
        observed: set[str] = set()
        for check in self.checks:
            name = "suite-" + check["id"]
            criterion, text = check["criterion_id"], check.get("criterion_text")
            if name not in self.names:
                continue
            observed.add(criterion)
            if check.get("supplied") or type(text) is not str or not text.strip():
                continue
            forms = _coverage_command_forms(check["command"], definitions[name], state.contract["goal"])
            if not forms:
                continue
            criteria[criterion] = text
            known = commands.setdefault(criterion, [])
            for form in forms:
                if form not in known:
                    known.append(form)
            runs = observation["checks"].get(name, {}).get("runs", ())
            passes[criterion] = passes.get(criterion, 0) + sum(1 for run in runs if run.get("result") == "passed")
        pending = {
            row["criterion_id"]: row for row in self.pending if row["criterion_id"] not in observed
        }
        return criteria, commands, passes, pending

    def _audit(
        self, state: Any, observation: dict[str, Any], row: dict[str, Any], reason: str | None = None,
    ) -> str:
        """What a side that did not propose this command established about it.

        A command this stage asked for is not the independently reviewed method
        of its criterion: the side whose own coverage was in question wrote it,
        quoting the requirement proves nothing about what it asserts, and a
        failure of it would reach the implementer as a defect of the product.
        So exactly these bytes and this expected result are audited against the
        original public requirement, from the frozen baseline and without the
        candidate, before the command can enter the subset.

        ``reason`` is the reason this criterion's own review gave for leaving it
        without any public method. The audit is then also what decides whether
        the quoted obligation has a public observation at all.
        """
        from . import coverage_counterexample as counterexample

        refusal, deadline = self._coverage_admission(observation)
        if refusal is not None:
            return "not_admitted"
        criteria, commands, _, _ = self._coverage_inputs(state, observation)
        producers = [
            {"criterion_id": peer, "criterion": criteria[peer], "registered_commands": commands[peer]}
            for peer in row.get("uses_criterion_ids", ())
        ]
        text, failure = counterexample.ask(
            self.controller, self.output, self.budget, state, self.resolved, counterexample.review_prompt(
                state.contract,
                state.constraints,
                row["criterion_id"],
                row["criterion_text"],
                commands.get(row["criterion_id"], []),
                row["command"],
                row["observation"],
                reason,
                producers=producers,
            ), deadline, stage=counterexample.REVIEW_STAGE,
        )
        if failure is not None:
            return failure
        return counterexample.approval(text, criterion_id=row["criterion_id"], command=row["command"])

    def _coverage(self, state: Any, marker: dict[str, Any], observation: dict[str, Any]) -> tuple[Any, bool]:
        """Ask once for an observation no registered command of this subset makes.

        Returns the state and whether a new check was registered. Every other
        outcome -- nothing to ask about, no admission left, a failed call, an
        answer that proposes nothing usable, a proposal no independent audit
        approved, a registration that does not take -- is recorded and leaves
        the registered subset, the draft and the evidence already observed
        exactly as they were. The reply is never believed twice: a proposal
        becomes a Core check only once an audit independent of its proposer
        stood behind exactly its bytes, and only running it says anything
        about the candidate.

        The same question covers the criteria of this requirement that the
        review left without any public method, in the same admission: the
        obligation of such a criterion has to be stated by the original
        requirement or an explicit constraint itself, and the audit decides
        whether there is a public observation of it at all. Whatever comes
        back, the criterion stays unverified; what the record then says is
        which of those criteria still have no check (``uncovered_criteria``).
        """
        from . import coverage_counterexample as counterexample
        from . import failure_routing as routing

        criteria, commands, passes, pending = self._coverage_inputs(state, observation)
        reviewed = sorted(criteria)
        open_criteria = sorted(pending)

        def recorded(
            status: str, registered: list[str], refusals: list[dict[str, Any]], asked: bool,
            reviews: list[dict[str, Any]] | None = None,
        ) -> Any:
            # Nothing was registered on any of these paths, so every criterion
            # the question could have covered still has no check of its own.
            marker["coverage"] = counterexample.record(
                status=status, reviewed=reviewed, registered=registered, refusals=refusals, asked=asked,
                reviews=reviews, pending=open_criteria, uncovered=open_criteria,
            )
            return self._persist(state, marker)

        if not criteria and not pending:
            # No carried criterion states the wording a method could be held to.
            return recorded("unavailable", [], [], False), False
        refusal, deadline = self._coverage_admission(observation)
        if refusal is not None:
            return recorded("not_admitted", [], [], False), False
        text, failure = counterexample.ask(
            self.controller, self.output, self.budget, state, self.resolved, counterexample.prompt(
                state.contract, state.constraints, criteria, commands, passes, pending
            ), deadline,
        )
        if failure is not None:
            return recorded(failure, [], [], failure == "call_failed"), False
        accepted, refusals = counterexample.proposals(
            text,
            criteria=criteria,
            commands=commands,
            pending=pending,
            grounds=routing.grounds(state.contract, state.constraints),
        )
        if not accepted:
            status = "no_usable_proposal" if refusals else "sound"
            return recorded(status, [], refusals, True), False
        taken = {check["id"] for check in self.checks}
        taken.update(row["name"].removeprefix("suite-") for row in state.checks)
        index_of = {check["criterion_id"]: check["criterion_index"] for check in self.checks}
        index_of.update({name: row["criterion_index"] for name, row in pending.items()})
        added: list[dict[str, Any]] = []
        reviews: list[dict[str, Any]] = []
        for row in accepted:
            ordinal = index_of[row["criterion_id"]]
            # Above every number a generated criterion reply can carry, so a
            # review that completes later still registers its own checks under
            # their own names.
            number = MAX_GENERATED_CHECKS_PER_CRITERION + 1
            while f"ac{ordinal}-check{number}" in taken:
                number += 1
            identity = f"ac{ordinal}-check{number}"
            taken.add(identity)
            open_row = pending.get(row["criterion_id"])
            candidate = {
                "id": identity,
                "command": row["command"],
                "criterion_id": row["criterion_id"],
                "criterion_index": ordinal,
                "criterion_text": (
                    criteria[row["criterion_id"]] if open_row is None else open_row["criterion_text"]
                ),
                "observation": row["observation"],
                **({"uses_criterion_ids": row["uses_criterion_ids"]} if row.get("uses_criterion_ids") else {}),
            }
            composition_scope = None
            if candidate.get("uses_criterion_ids"):
                composition_scope = _composition_scope(candidate, self.checks, state)
                if composition_scope is None:
                    refusals.append({"criterion_id": row["criterion_id"], "reason": "unreviewed_criterion"})
                    continue
            approval = counterexample.approval_record(
                self._audit(state, observation, candidate, None if open_row is None else open_row["reason"]),
                row["command"],
            )
            reviews.append({"criterion_id": row["criterion_id"], **approval})
            if approval["status"] == "approved":
                if composition_scope is not None:
                    approval["composition_sha256"] = composition_scope
                added.append({**candidate, "approval": approval, "supplied": True})
        if not added:
            # The proposals were wrong, ambiguous, or got no usable audit. The
            # draft and the evidence that were already there are what stands.
            return recorded("not_approved", [], refusals, True, reviews), False
        before = list(self.checks)
        self.checks = [*before, *added]
        try:
            state = self._register(state)
        except (RuntimeContractError, RuntimeStateError, KeyError, TypeError, ValueError):
            self.checks = before
            state = self._register(state)
            return recorded("registration_failed", [], refusals, True, reviews), False
        registered = [name for name in self.names if name in {"suite-" + row["id"] for row in added}]
        if not registered:
            # Nothing was registered; keep the subset that was observed.
            self.checks = before
            state = self._register(state)
            return recorded("registration_failed", [], refusals, True, reviews), False
        covered = {row["criterion_id"] for row in added if "suite-" + row["id"] in registered}
        marker["coverage"] = {
            **counterexample.record(
                status="registered", reviewed=reviewed, registered=registered, refusals=refusals, asked=True,
                reviews=reviews, pending=open_criteria,
                uncovered=[name for name in open_criteria if name not in covered],
            ),
            "checks": [row for row in added if "suite-" + row["id"] in registered],
        }
        self._describe(state, marker)
        return self._persist(state, marker), True

    # -- where one recorded failure belongs --------------------------------

    def _routing_inputs(self, state: Any) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
        """The registered definitions, the carried criterion wording and their checks."""
        definitions = {row["name"]: row for row in state.checks}
        criteria: dict[str, str] = {}
        criterion_of: dict[str, str] = {}
        for check in self.checks:
            name = "suite-" + check["id"]
            text = check.get("criterion_text")
            if name not in self.names or type(text) is not str or not text.strip():
                continue
            criteria[check["criterion_id"]] = text
            criterion_of[name] = check["criterion_id"]
        return definitions, criteria, criterion_of

    def _route(self, state: Any, marker: dict[str, Any], observation: dict[str, Any]) -> Any:
        """Ask once where this candidate's real failures belong, and apply the answer.

        The facts are already recorded and stay as they are. What a run cannot
        say is whether the assertion that failed is an obligation of the public
        requirement, so the Work's own read-only review side is asked -- through
        the existing side call, its admission and its budget, from the public
        contract and the frozen baseline. Only a failure that executed an
        assertion is asked about: nothing that was never observed can become a
        change of the product on a reading.

        One question covers every such failure of this candidate, and its record
        is kept with the evidence it was asked about, so the same facts are never
        asked about twice and a reply cannot be collected a second time. A
        missing, late, unusable or ungrounded answer leaves the recorded failure
        exactly where the program's own evidence put it; it is never a pass.
        """
        from . import coverage_counterexample as counterexample
        from . import failure_routing as routing

        definitions, criteria, criterion_of = self._routing_inputs(state)
        rows, deferred = routing.askable(observation, definitions, criteria, criterion_of)
        if not rows and not deferred:
            return state
        evidence = _digest(
            [
                observation.get("candidate_tree"),
                self.scope,
                [[row["check"], row["observed"]] for row in rows],
                deferred,
            ]
        )
        records = marker.setdefault("routing", [])
        found = next(
            (item for item in records if isinstance(item, dict) and item.get("evidence_sha256") == evidence),
            None,
        )
        if found is None:
            question = routing.prompt(state.contract, state.constraints, rows)
            digest = _digest(question)
            refusal, deadline = self._coverage_admission(observation) if rows else ("not_asked", 0.0)
            if refusal is not None:
                found = routing.record(
                    status="not_admitted" if rows else "not_asked", asked=rows, routes={}, refusals=[],
                    prompt_sha256=digest, deferred=deferred, failure=refusal,
                )
            else:
                text, failure = counterexample.ask(
                    self.controller, self.output, self.budget, state, self.resolved, question, deadline,
                    stage=routing.STAGE,
                )
                if failure is not None:
                    found = routing.record(
                        status=failure, asked=rows, routes={}, refusals=[], prompt_sha256=digest,
                        deferred=deferred, failure=failure,
                    )
                else:
                    kept, refusals = routing.decisions(
                        text, rows, routing.grounds(state.contract, state.constraints)
                    )
                    found = routing.record(
                        status="answered" if kept else "no_usable_answer",
                        asked=rows, routes=kept, refusals=refusals, prompt_sha256=digest, deferred=deferred,
                    )
            found = {
                **found,
                "candidate_tree": observation.get("candidate_tree"),
                "check_scope": observation.get("check_scope"),
                "evidence_sha256": evidence,
            }
            records.append(found)
            state = self._persist(state, marker)
        self._apply_routes(observation, found)
        pending = [
            row
            for row in routing.pending_methods(found)
            if (observation.get("checks") or {}).get(row["check"], {}).get("class") == "method_pending"
        ]
        if pending:
            # The methods this Work has to fix, named with the obligation they
            # were read against. They are not passes and not failures of the
            # product, and the stage never asks the author to accommodate them.
            marker["method_pending"] = pending
        first = marker.get("first_draft")
        if isinstance(first, dict) and first.get("candidate_tree") == observation.get("candidate_tree"):
            # The public counts of this draft say where its failures went, so a
            # reader of the summary is not told a repair was handed over when it
            # was not. What the runs showed stays in the record either way.
            first["counts"] = counts(observation)
        return state

    @staticmethod
    def _apply_routes(observation: dict[str, Any], record: dict[str, Any]) -> None:
        """Put each read failure where the reading placed it, keeping its red light.

        The runs, their exit status and their output are untouched: a check that
        failed in every run still did, and its record says so. What a reading
        decides is who the failure is for, and only a route this stage could
        establish decides anything:

        * ``author_defect``: the requirement promises what the run asserted, so
          the failure is handed to the author exactly as it was recorded -- also
          when the frozen baseline fails the same way or no comparison was
          possible. The obligation has to be the original task, an explicit
          constraint, or a behaviour of the project a run established (see
          below): a criterion generated from the requirement is a clue to it,
          and on its own it authorizes no change of the product;
        * ``check_beyond_requirement``: the method is what has to change. The
          command stays registered and the draft stays unverified; the author is
          not asked to accommodate a check;
        * every other outcome -- no judgement, a reply about another check, a
          quote that is in neither the requirement nor the recorded output, a
          route of another shape, a failure beyond this batch: the red light is
          kept and attributed to no one. It is never a pass, and never a reason
          to send a draft back for repair.

        A comparison that shows the same registered command was satisfied before
        this Work started and is not satisfied now witnesses that the candidate
        changed a behaviour -- not that the change is wrong, since a requirement
        may ask for exactly that. So it is an obligation a reading may rely on,
        and it decides on its own only where nothing was tested at all: a
        command the project started before and cannot start now is a startup
        regression, and no reading is needed to see that a candidate has to
        build and start.
        """
        checks = observation.get("checks") or {}
        routes = {
            str(row.get("check")): row
            for row in record.get("routes") or ()
            if isinstance(row, dict) and isinstance(row.get("check"), str)
        }
        read = [str(row.get("check")) for row in record.get("asked") or () if isinstance(row, dict)]
        for name in read + [str(item) for item in record.get("deferred") or ()]:
            check = checks.get(name)
            if not isinstance(check, dict):
                continue
            row = routes.get(name)
            route = row.get("route") if row is not None else None
            origin = row.get("requirement_source") if row is not None else None
            changed = _changed_existing_behavior(check)
            check["routing"] = {
                "route": route,
                "status": record.get("status"),
                "changed_existing_behavior": changed,
                **(
                    {
                        key: row.get(key)
                        for key in ("criterion_id", "requirement", "requirement_source", "observation",
                                    "suggestion", "rationale", "command_sha256")
                    }
                    if row is not None
                    else {"reason": "no_established_route"}
                ),
            }
            if route == "check_beyond_requirement":
                check["class"] = "method_pending"
            elif route == "author_defect" and (origin == "original_task" or changed is not None):
                # The runs decide how it is handed over, not the comparison that
                # could not relate them.
                check["class"] = check.get("observed_class") or check.get("class")
            elif changed == "startup":
                # Nothing was tested: the project started this command before
                # and cannot start it now. A reading of the requirement is not
                # what establishes that a candidate has to build and start.
                check["routing"]["reason"] = "startup_regression_proved_by_the_baseline"
                check["class"] = check.get("observed_class") or check.get("class")
            else:
                if route == "author_defect":
                    check["routing"]["reason"] = "derived_criterion_authorizes_no_product_change"
                # A reading that established nothing leaves the check where the
                # runs and the comparison already put it: a row the program
                # itself attributed to the environment or never ran keeps that
                # class, and only a failure of this candidate that no reading
                # could place becomes unattributed.
                prior = check.get("class")
                check["class"] = prior if prior in ("environment", "not_run") else "unknown"

    def _refresh_first(self, marker: dict[str, Any], state: Any, observation: dict[str, Any]) -> None:
        """Keep the first draft's counts over the subset that answered for it.

        An observation registered while Core still holds the first draft runs
        on that same draft, so its result belongs to those counts. One
        registered after a later draft was selected never ran on the first
        draft, and its counts stay what they were. So does a run of the grown
        subset that could not be completed: it measured nothing.
        """
        first = marker.get("first_draft")
        if (
            isinstance(first, dict)
            and not observation.get("unavailable")
            and first.get("candidate_tree") == state.candidate.tree
        ):
            first["counts"] = counts(observation)

    # -- the publishable draft -------------------------------------------

    def _selected(self, state: Any, observation: dict[str, Any]) -> dict[str, Any]:
        sealed = self.controller._stages(state).get("p0")
        sealed = sealed if isinstance(sealed, dict) else {}
        candidate = state.candidate
        value: dict[str, Any] = {
            "candidate_tree": candidate.tree,
            "candidate_checkpoint": candidate.checkpoint,
            "candidate_artifact": str(candidate.artifact),
            "observation": observation,
        }
        if (
            sealed.get("candidate_checkpoint") == candidate.checkpoint
            and sealed.get("candidate_tree") == candidate.tree
            and sealed.get("export_root") == "output"
            and isinstance(sealed.get("export"), str)
            and isinstance(sealed.get("export_sha256"), str)
        ):
            # The sealed stage export is the receipt this draft is delivered from.
            value.update(export=sealed["export"], export_sha256=sealed["export_sha256"])
        return value

    def _sealed_receipt(self, selected: dict[str, Any]) -> Any | None:
        from .harbor_unified.delivery import receipt_from_artifact

        export, expected = selected.get("export"), selected.get("export_sha256")
        if not isinstance(export, str) or not isinstance(expected, str):
            return None
        try:
            artifact = (self.output / export).resolve(strict=True)
            if not artifact.is_relative_to(self.output.resolve()):
                return None
            receipt = receipt_from_artifact(artifact)
            if (
                receipt.artifact_sha256 != expected
                or receipt.candidate.tree != selected.get("candidate_tree")
                or receipt.candidate.checkpoint != selected.get("candidate_checkpoint")
            ):
                return None
            verify_export(receipt)
        except NonDegradableIntegrityError:
            raise
        except (OSError, KeyError, TypeError, ValueError, RuntimeContractError, RuntimeStateError):
            return None
        return receipt

    def _retain(self, state: Any, selected: dict[str, Any]) -> bool:
        """Make the selected draft's sealed export the delivery authority of this invocation.

        The sealed stage export is preferred; when it is not usable the same
        Core candidate is exported again, as the review-quota repair does.
        """
        receipt = self._sealed_receipt(selected)
        if receipt is None:
            artifact = selected.get("candidate_artifact")
            if not isinstance(artifact, str) or not artifact:
                return False
            try:
                receipt = self.runtime.export_candidate(
                    CandidateRef(
                        state.work_id,
                        Path(artifact),
                        str(selected.get("candidate_checkpoint")),
                        str(selected.get("candidate_tree")),
                    ),
                    self.output / "exports" / f"partial-review-feedback-{uuid.uuid4().hex}",
                )
            except NonDegradableIntegrityError:
                raise
            except (OSError, KeyError, TypeError, ValueError, RuntimeContractError, RuntimeStateError):
                return False
        self.controller._partial_review_receipt = receipt
        return True

    # -- one feedback turn -------------------------------------------------

    def _admission(self, observation: dict[str, Any]) -> tuple[str | None, float]:
        from .suite import MIN_RECOVERY_TURN_SECONDS

        controller, budget, args = self.controller, self.budget, self.controller._args
        deadline = self._deadline()
        if controller._abort.is_set():
            return "invocation_stopped", deadline
        if controller._model_window_closed():
            return "window_budget_exhausted", deadline
        if args.cutoff_at_unix is not None and budget.clock() >= args.cutoff_at_unix:
            return "cutoff_reached", deadline
        stop = budget.stop_reason(deadline, purpose="implementation")
        if stop is not None:
            return stop, deadline
        # The author's turn ends early enough for its draft to be observed twice
        # before the same deadline; a draft nobody can judge is never selected.
        minimum = min(MIN_RECOVERY_TURN_SECONDS, max(1.0, float(args.turn_timeout_seconds)))
        observed = float(observation.get("observed_seconds") or 0.0)
        per_run = observed / max(1, len(observation.get("runs") or ()))
        turn_deadline = deadline - OBSERVATION_RUNS * per_run
        if turn_deadline - budget.clock() < minimum:
            return "insufficient_time", deadline
        return None, turn_deadline

    def _environment_retest(
        self, state: Any, marker: dict[str, Any], observation: dict[str, Any],
    ) -> tuple[Any, bool]:
        """Run the same reviewed commands once more, only after a repaired condition.

        A check that was not run, or ran without the project's captured tools,
        has no verdict this stage may act on. Nothing about that changes by
        looking again -- unless the run itself put the missing condition back
        (``repaired_prerequisites``). Then exactly the same registered commands,
        with their original definitions, assertions and review chain, are
        observed once more, and the new observation is kept only when it decided
        a check the first one could not.

        Every other case is reported, not retried: no repaired condition, no
        time to prepare one safely, the same evidence again, and a re-entry of
        an invocation that already had its retest. The record says which, so a
        reader can tell an unverified check from a repaired one, and the generic
        path that confirms a failure twice never turns this into a second
        diagnosis of the same evidence.
        """
        repaired = repaired_prerequisites(observation)
        recovery: dict[str, Any] = {
            "candidate_tree": observation.get("candidate_tree"),
            "check_scope": observation.get("check_scope"),
            "environment_sha256": observation.get("environment_sha256"),
            "before": counts(observation),
            "repaired": repaired,
            "evidence_sha256": _digest([self.scope, repaired]),
            # An attempt that actually ran the commands again. A refusal spends
            # nothing and leaves the evidence for a later invocation.
            "consumed": False,
        }
        recorded = marker.get("environment_recovery")
        if isinstance(recorded, dict) and recorded.get("consumed") is True:
            # These commands were already run again for this evidence. Time, a
            # re-entry and another look buy nothing, and the receipt of the one
            # attempt that ran stays what it was; only the count of later
            # requests for it grows.
            asked = recorded.get("later_requests")
            marker["environment_recovery"] = {
                **recorded, "later_requests": (asked if isinstance(asked, int) else 0) + 1,
            }
            return state, False
        if not repaired:
            marker["environment_recovery"] = {**recovery, "status": "not_attempted", "reason": "no_repaired_condition"}
            return state, False
        stop = self.budget.stop_reason(self._deadline())
        if self.controller._abort.is_set() or stop is not None:
            marker["environment_recovery"] = {
                **recovery, "status": "not_attempted", "reason": stop or "invocation_stopped",
            }
            return state, False
        # Recorded as consumed before it runs: an interrupted retest is never
        # replayed, and the one re-run of these commands is spent here.
        marker["environment_recovery"] = {**recovery, "status": "attempted", "consumed": True}
        state = self._persist(state, marker)
        state, retested = self._observe(state, confirm_passes=False, executions=1)
        after = counts(retested)
        recovery.update(after=after, consumed=True)
        if retested.get("unavailable"):
            marker["environment_recovery"] = {**recovery, "status": "unavailable", "reason": retested["unavailable"]}
            return state, False
        if not _improved(recovery["before"], after):
            marker["environment_recovery"] = {**recovery, "status": "unchanged"}
            return state, False
        marker["environment_recovery"] = {**recovery, "status": "retested"}
        marker["selected"] = self._selected(state, retested)
        self._refresh_first(marker, state, retested)
        return self._persist(state, marker), True

    def _round(
        self, state: Any, marker: dict[str, Any], basis: str, observation: dict[str, Any], deadline: float,
        *, evidence: str, follow: dict[str, Any] | None = None, kind: str | None = None,
    ) -> tuple[Any, bool, str | None]:
        controller, runtime, budget = self.controller, self.runtime, self.budget
        if kind == SELF_CHECK:
            prompt = self_check_prompt(state, marker, observation)
            handed_classes: tuple[str, ...] = SELF_CHECK_CLASSES
        else:
            prompt = feedback_prompt(state, marker, observation, follow)
            handed_classes = REPEATED_FAILURES
        record: dict[str, Any] = {
            "round": len(marker["rounds"]) + 1,
            "admission_id": uuid.uuid4().hex,
            "admitted_at": budget.clock(),
            "status": "admitted",
            "basis_sha256": basis,
            # The failures handed to this turn, whatever draft showed them.
            "evidence_sha256": evidence,
            # The rejected draft this turn continues from (None: the selected draft).
            "from_round": None if follow is None else follow["round"],
            "from_tree": state.candidate.tree,
            "from_checkpoint": state.candidate.checkpoint,
            "feedback_checks": {
                name: row.get("class")
                for name, row in sorted(observation["checks"].items())
                if row.get("class") in handed_classes
            },
            **({"kind": kind} if kind is not None else {}),
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "deadline_unix": deadline,
        }
        marker["rounds"].append(record)
        marker["status"] = "admitted"
        # Persist the admission before the external call. A crash after this
        # point resumes fail-closed through the existing p0_started path.
        state = controller._advance(runtime, state, "p0_started", partial_review_feedback=marker)
        release_recovered_views((runtime.workspace,))
        handle = runtime.begin_execution(state.work_id, expected_revision=state.revision, context=prompt, draft=True)
        author = controller._adapters[0]
        # The adapter keeps a failure once it has one; only what this turn adds is this turn's.
        latched = {name: getattr(author, name, None) for name in ("budget_failure", "configuration_failure")}
        wrapped = BudgetedAdapter(author, budget, purpose="implementation", deadline=deadline)
        try:
            dependency = dependency_scope_for(
                controller, runtime, handle, role="P0", deadline=deadline, clock=budget.clock
            )
            try:
                with dependency:
                    result = wrapped.run_turn(
                        TurnRequest(
                            role="worker",
                            prompt=prompt,
                            workdir=handle.workdir,
                            timeout_seconds=controller._args.turn_timeout_seconds,
                            artifact_dir=handle.artifact_dir,
                        )
                    )
            except DependencyIntegrityError as exc:
                controller._reset_dependency_failure(runtime, state, handle, role="P0", exc=exc)
                raise
            dependency_report = dependency.report()
            if dependency_report is not None:
                record["dependency_environment"] = dependency_report
            refusal = wrapped.stopped
            if refusal is None and author.budget_failure == "TurnBudgetExhausted":
                refusal = "turn_window_spent"
            if refusal is not None:
                # No native turn ran. Release the staged handle and close the
                # unstarted Core operation; never save it over the saved draft.
                handle.close()
                try:
                    state = runtime.reset_operation(
                        state.work_id,
                        expected_revision=state.revision,
                        reason=f"partial-review feedback refused before native invocation: {refusal}",
                        executor_stopped=True,
                    )
                except (RuntimeContractError, RuntimeStateError) as exc:
                    raise RuntimeStateError(
                        f"not_auto_resumable: refused partial-review feedback turn could not be closed: {exc}"
                    ) from exc
                record.update(status="refused", ran=False, refused_reason=refusal, finished_at=budget.clock())
                state = controller._advance(runtime, state, "p0_saved", partial_review_feedback=marker)
                return state, False, refusal
            bench = dict(state.advisory["benchmark"])
            bench.update(
                worker_turns=int(bench.get("worker_turns", 0)) + len(wrapped.results),
                ready=result.status == "completed"
                and re.search(r"(?im)^\s*PACT_REVIEW_READY\s*$", result.final_text) is not None,
                milestone_ready=result.status == "completed"
                and re.search(r"(?im)^\s*PACT_MILESTONE_READY\s*$", result.final_text) is not None,
                last_worker_status=result.status,
            )
            progress = controller._progress(state)
            # The new draft is sealed right after the save. A crash in between
            # must not leave the active stage pointing at its predecessor.
            progress["stages"] = {key: row for key, row in controller._stages(state).items() if key != "p0"}
            progress["phase"] = "p0_saved"
            record.update(status="saved", ran=True, saved_at=budget.clock(), worker_status=result.status)
            marker["status"] = "saved"
            progress["partial_review_feedback"] = marker
            summary = result.final_text or result.stderr_tail or f"Worker {result.status}; partial files retained."
            state = runtime.save_candidate(
                handle,
                summary=summary,
                advisory={**state.advisory, "benchmark": bench, controller._plugin.spec.progress_key: progress},
            )
        finally:
            handle.close()
        controller._invocation.state = state
        # A turn that timed out is judged like any other draft: its failure is
        # recorded with the turn and does not rename why the invocation ends.
        failures = {
            name: str(getattr(author, name))[:200]
            for name, earlier in latched.items()
            if getattr(author, name, None) and getattr(author, name) != earlier
        }
        if failures:
            record["worker_failure"] = failures
        if "configuration_failure" in failures:
            # A drifted worker configuration is named by the result record of
            # every invocation; the outcome says the same, as after any turn.
            controller._note_role_failures()
        return state, True, None

    def _settle(self, state: Any, marker: dict[str, Any]) -> tuple[Any, bool]:
        """Seal, observe and judge the draft of the last saved turn; never call the author again."""
        controller, budget = self.controller, self.budget
        record = marker["rounds"][-1]
        selected = marker["selected"]
        if "p0" not in controller._stages(state):
            state = controller._seal_p0(self.runtime, self.output, self.turn_root, state)
        record.update(candidate_tree=state.candidate.tree, candidate_checkpoint=state.candidate.checkpoint)
        before = selected["observation"]
        unchanged = state.candidate.tree == selected["candidate_tree"]
        if unchanged or state.candidate.tree == record.get("from_tree"):
            # A new checkpoint of the same tree is no new evidence.
            decision = {"selected": False, "reason": "unchanged_draft", "fixed": [], "lost": []}
            observation = None
        else:
            state, observation = self._observe(state, confirm_passes=True)
            judge = decide_self_check if record.get("kind") == SELF_CHECK else decide
            decision = judge(before, observation)
        # The delivery is judged against the selected draft. Progress is a check
        # this turn was handed, failing in every run of the draft it started
        # from, that passes in every run now.
        handed = record.get("feedback_checks")
        after = observation.get("checks") if observation and decision["reason"] != "not_comparable" else None
        progress = sorted(
            name
            for name in (handed if isinstance(handed, dict) else ())
            if isinstance(after, dict) and isinstance(after.get(name), dict) and after[name].get("class") == "passed"
        )
        record.update(
            status="finished",
            finished_at=budget.clock(),
            decision="later_draft_selected" if decision["selected"] else "previous_draft_kept",
            reason=decision["reason"],
            fixed=decision["fixed"],
            lost=decision["lost"],
            progress=progress,
            observation=observation,
        )
        if decision["selected"]:
            marker["selected"] = self._selected(state, observation)
            marker["consecutive_stalls"] = 0
            # The current Core candidate is the selected draft again.
            controller._partial_review_receipt = None
        else:
            # A rejected draft that still repaired what its turn was handed
            # resumes progress; only a turn that repaired nothing is a stall.
            marker["consecutive_stalls"] = 0 if progress else int(marker.get("consecutive_stalls", 0)) + 1
            if unchanged:
                # Core's candidate is the kept tree under another checkpoint. It
                # stands for the draft it repeats, with the observation that tree
                # already has, so the Work is not left on an unselected draft.
                marker["selected"] = self._selected(state, before)
                controller._partial_review_receipt = None
        marker["status"] = "observing"
        return self._persist(state, marker), bool(decision["selected"])

    # -- the stage ---------------------------------------------------------

    def run(self, state: Any) -> tuple[Any, int]:
        controller, budget = self.controller, self.budget
        marker = self.marker = self._marker(state)
        turns = 0
        # An observation an earlier invocation of this Work added belongs to the
        # subset as much as the carried reviewed checks do.
        self.checks = [*self.checks, *recorded_coverage(marker, self.checks, self.pending, state=state)]
        if interrupted_round({"partial_review_feedback": marker}):
            raise RuntimeStateError(
                "not_auto_resumable: partial-review feedback turn was admitted but its candidate was not saved"
            )
        try:
            state = self._register(state)
        except (RuntimeContractError, RuntimeStateError, KeyError, TypeError, ValueError) as exc:
            marker["registration_error"] = f"{type(exc).__name__}: {exc}"[:500]
            return self._finish(state, marker, "registration_unavailable"), turns
        if not self.names:
            return self._finish(state, marker, "registration_unavailable"), turns
        self._describe(state, marker)
        selected = marker.get("selected")
        selected = selected if isinstance(selected, dict) and isinstance(selected.get("observation"), dict) else None
        if _unsettled(marker, state):
            # ``resume`` settles an earlier invocation before a review can start.
            # Reaching this point with one unsettled is no state to act on.
            raise RuntimeStateError(
                "not_auto_resumable: partial-review feedback of an earlier invocation was not settled"
            )
        blocked = marker.get("blocked")
        if (
            selected is not None
            and isinstance(blocked, dict)
            and blocked.get("candidate_tree") == state.candidate.tree
            and blocked.get("check_scope") == self.scope
            and blocked.get("environment_sha256") == _environment_key(self.runtime)
            and not any(counts(selected["observation"])[label] for label in REPEATED_FAILURES)
        ):
            # The same candidate, commands and captured environment were already
            # observed and left no executable test evidence.  Time or a re-entry
            # alone is no new evidence and buys no second diagnosis.
            return self._finish(state, marker, "verification_blocked"), turns
        if (
            selected is None
            or selected["observation"].get("check_scope") != self.scope
            # An observation that could not be made earlier is made now; it never had a turn.
            or selected["observation"].get("unavailable")
        ):
            state, observation = self._observe(state, confirm_passes=False)
            marker["selected"] = self._selected(state, observation)
            if "first_draft" not in marker:
                marker["first_draft"] = {
                    "candidate_tree": state.candidate.tree,
                    "candidate_checkpoint": state.candidate.checkpoint,
                    "counts": counts(observation),
                }
            state = self._persist(state, marker)
        # The rejected draft a further turn continues from, when one has earned it.
        follow: dict[str, Any] | None = None
        while True:
            selected = marker["selected"]
            observation = selected["observation"] if follow is None else follow["observation"]
            if observation.get("unavailable"):
                return self._finish(state, marker, "observation_unavailable"), turns
            # Between the runs Core recorded and the author's turn: where each
            # real failure belongs, read once from the public requirement.
            state = self._route(state, marker, observation)
            tally = counts(observation)
            if not any(tally[label] for label in REPEATED_FAILURES):
                if follow is None and marker.get("coverage") is None and tally["passed"] == len(self.names):
                    # Every check of this subset passes on the draft this
                    # invocation would deliver. That is the decision point,
                    # whether it is the saved draft or one a feedback turn
                    # repaired: before the subset reports that it found
                    # nothing, the side that wrote those commands re-checks
                    # them against the public contract once, and an approved
                    # observation of its own is then run on this draft like
                    # any other check. It is asked once per Work, so a
                    # recorded answer, a repeated recovery and an exhausted
                    # admission all come back here and stop.
                    state, added = self._coverage(state, marker, observation)
                    if added:
                        state, observation = self._observe(state, confirm_passes=False)
                        marker["selected"] = self._selected(state, observation)
                        self._refresh_first(marker, state, observation)
                        state = self._persist(state, marker)
                    continue
                stop = (
                    "all_reviewed_checks_passed"
                    if tally["passed"] == len(self.names)
                    else "verification_blocked"
                    if any(tally[label] for label in UNVERIFIED_CLASSES)
                    else "no_repeated_failure"
                )
                if stop == "verification_blocked" and follow is None:
                    # A command whose missing condition this run repaired gets
                    # exactly one more observation of the same definitions.
                    state, retested = self._environment_retest(state, marker, observation)
                    if retested:
                        continue
                    refusal = self_check_refusal(marker, observation, self.names)
                    if refusal is None:
                        state, ran, chosen = self._self_check(state, marker, observation)
                        if ran:
                            turns += 1
                        if chosen:
                            continue
                    elif not isinstance(marker.get("self_check"), dict):
                        marker["self_check"] = {"status": "ineligible", "reason": refusal}
                return self._finish(state, marker, stop), turns
            failures = sorted(
                # A failure that repeats itself is identified by what it
                # showed; one that does not, by the check alone.
                [
                    name,
                    row["class"],
                    row["runs"][0].get("symptom_sha256") if row["class"] == "reproduced" else "",
                ]
                for name, row in observation["checks"].items()
                if row.get("class") in REPEATED_FAILURES
            )
            tree = selected["candidate_tree"] if follow is None else observation["candidate_tree"]
            basis = _digest([state.work_id, tree, self.scope, failures])
            evidence = _digest([self.scope, failures])
            if any(row.get("basis_sha256") == basis and row.get("ran") is True for row in marker["rounds"]) or (
                follow is not None
                and any(row.get("evidence_sha256") == evidence and row.get("ran") is True for row in marker["rounds"])
            ):
                # The same failures of the same draft already had their turn. A
                # further turn needs failures that no turn was handed before.
                return self._finish(state, marker, "same_feedback_repeated"), turns
            refusal, deadline = self._admission(observation)
            if refusal is not None:
                return self._finish(state, marker, refusal), turns
            if not self._retain(state, selected):
                # Without a sealed receipt of the current draft a later draft could not be undone.
                return self._finish(state, marker, "round_not_started"), turns
            state, ran, refusal = self._round(
                state, marker, basis, observation, deadline, evidence=evidence, follow=follow
            )
            if not ran:
                return self._finish(state, marker, refusal or "round_not_started"), turns
            turns += 1
            state, chosen = self._settle(state, marker)
            follow = None if chosen else follow_up(marker["rounds"][-1], self.scope, state.candidate)
            if not chosen and follow is None:
                return self._finish(state, marker, marker["rounds"][-1].get("reason", "unknown")), turns

    def _self_check(
        self, state: Any, marker: dict[str, Any], observation: dict[str, Any],
    ) -> tuple[Any, bool, bool]:
        """One self-check turn on a draft blocked only by a few unverified checks.

        Returns the state, whether the turn ran and whether its draft was chosen.
        A refused or rejected turn leaves the kept draft selected, and the stage
        ends the way it would have without the turn.
        """
        selected = marker["selected"]
        refusal, deadline = self._admission(observation)
        if refusal is not None or not self._retain(state, selected):
            marker["self_check"] = {"status": "not_attempted", "reason": refusal or "round_not_started"}
            return state, False, False
        basis = _digest([state.work_id, selected["candidate_tree"], self.scope, SELF_CHECK])
        state, ran, refusal = self._round(
            state, marker, basis, observation, deadline, evidence=_digest([self.scope, SELF_CHECK]), kind=SELF_CHECK
        )
        if not ran:
            marker["self_check"] = {"status": "not_attempted", "reason": refusal or "round_not_started"}
            return state, False, False
        state, chosen = self._settle(state, marker)
        marker["self_check"] = {"status": "selected" if chosen else "kept", "reason": marker["rounds"][-1].get("reason")}
        return state, True, chosen

    def resume(self, state: Any) -> tuple[Any, bool]:
        """Settle what an earlier invocation left; no review and no author is needed for it."""
        marker = self.marker
        selected = marker.get("selected")
        if (
            not isinstance(selected, dict)
            or not isinstance(selected.get("observation"), dict)
            or not self._retain(state, selected)
        ):
            raise RuntimeStateError(
                "not_auto_resumable: the draft kept by partial-review feedback can no longer be exported"
            )
        rounds = marker["rounds"]
        if rounds and isinstance(rounds[-1], dict) and rounds[-1].get("status") == "saved":
            # A saved turn whose draft was never judged. Its checks are the
            # registered ones the record names, as long as their definitions stand.
            definitions = {row["name"]: row for row in state.checks}
            self.names = [
                row["name"]
                for row in marker.get("checks", ())
                if isinstance(row, dict)
                and row.get("name") in definitions
                and definitions[row["name"]].get("fingerprint") == row.get("fingerprint")
                and definitions[row["name"]].get("disposition") in ("pending", "admitted")
            ]
            self.scope = _digest(
                [state.contract_revision, [[name, definitions[name].get("fingerprint")] for name in self.names]]
            )
            state, chosen = self._settle(state, marker)
            if chosen:
                # The saved draft is the selected one now: the Work continues like any other.
                return state, False
            if rounds[-1].get("kind") == SELF_CHECK:
                return self._finish(state, marker, "verification_blocked"), True
            return self._finish(state, marker, rounds[-1].get("reason", "unknown")), True
        # An earlier invocation kept the draft before the current one. The
        # current candidate is not judged again and nothing is built on it.
        return self._finish(state, marker, "previous_draft_retained"), True

    def _finish(self, state: Any, marker: dict[str, Any], stop: str) -> Any:
        marker["status"] = "finished"
        marker["stop"] = stop if stop in STOPS else "unknown"
        if marker["stop"] == "verification_blocked":
            selected = marker.get("selected") if isinstance(marker.get("selected"), dict) else {}
            observation = selected.get("observation") if isinstance(selected.get("observation"), dict) else {}
            recovery = marker.get("environment_recovery")
            marker["blocked"] = {
                "candidate_tree": selected.get("candidate_tree"),
                "check_scope": observation.get("check_scope"),
                "environment_sha256": observation.get("environment_sha256"),
                "counts": counts(observation),
                # Whether a repaired condition already bought this evidence one
                # more observation, so a re-entry does not buy another.
                "recovery": recovery.get("status") if isinstance(recovery, dict) else None,
                "baseline": observation.get("baseline"),
            }
        if self.controller._progress(state).get("partial_review_feedback") != marker:
            # A resumed invocation that finds nothing new to do records nothing new.
            marker["finished_at"] = self.budget.clock()
            state = self._persist(state, marker)
        self.controller._invocation.partial_review_feedback = projection(marker)
        try:
            write_json_atomic(
                self.output / ARTIFACT, json.loads(json.dumps(marker, ensure_ascii=True, default=str, sort_keys=True))
            )
        except OSError:
            pass  # The Work advisory keeps the same record.
        return state


def _record(progress: dict[str, Any]) -> dict[str, Any] | None:
    marker = progress.get("partial_review_feedback")
    if isinstance(marker, dict) and marker.get("schema") == SCHEMA and isinstance(marker.get("rounds"), list):
        return marker
    return None


def _unsettled(marker: dict[str, Any], state: Any) -> bool:
    """Whether Core's current candidate is a draft this stage saved and did not select."""
    rounds = [row for row in marker["rounds"] if isinstance(row, dict)]
    if rounds and rounds[-1].get("status") in ("admitted", "saved"):
        return True
    selected = marker.get("selected")
    return isinstance(selected, dict) and selected.get("candidate_checkpoint") != state.candidate.checkpoint


def measures_only(progress: dict[str, Any]) -> bool:
    """Whether the Work's registered checks are still only the reviewed part of an incomplete review.

    Core's verification of them is then a measurement of this stage. It is not
    the public verification of the invocation: only a complete review registers
    the checks that one is made of. The phases are the ones before a review
    completes and binds; the stage's record decides nothing after them.
    """
    return _record(progress) is not None and progress.get("phase") in (
        "p0_started",
        "p0_saved",
        "clarification_started",
    )


def _verified(receipt: Any) -> bool:
    try:
        verify_export(receipt)
    except NonDegradableIntegrityError:
        raise
    except (OSError, KeyError, TypeError, ValueError, RuntimeContractError, RuntimeStateError):
        return False
    return True


def kept_draft(controller: Any, runtime: Any, output: Path, state: Any) -> Any | None:
    """The receipt to deliver while Core's current candidate is a draft this stage did not select.

    The record decides, not the process that wrote it: an invocation that
    resumes the Work and stops before the stage runs again still delivers the
    selected draft. ``None`` means the current candidate is the one to export.
    """
    progress = controller._progress(state)
    marker = _record(progress)
    if marker is None or not measures_only(progress):
        return None
    selected = marker.get("selected")
    if not isinstance(selected, dict) or selected.get("candidate_checkpoint") == state.candidate.checkpoint:
        return None
    receipt = controller._partial_review_receipt
    if (
        receipt is None
        or receipt.candidate.checkpoint != selected.get("candidate_checkpoint")
        # A receipt taken before a later turn is delivered only while its export still verifies.
        or not _verified(receipt)
    ):
        if not _Stage(controller, runtime, output, output, None, None, [])._retain(state, selected):
            raise RuntimeStateError(
                "not_auto_resumable: the draft kept by partial-review feedback can no longer be exported"
            )
        receipt = controller._partial_review_receipt
    return receipt


def projection(marker: dict[str, Any] | None) -> dict[str, Any] | None:
    """Counts and closed labels only: no ids, commands, paths, output or model text."""
    if not isinstance(marker, dict) or marker.get("schema") != SCHEMA:
        return None
    rounds = [row for row in marker.get("rounds", []) if isinstance(row, dict)]
    ran = [row for row in rounds if row.get("ran") is True]
    chosen = [row for row in ran if row.get("decision") == "later_draft_selected"]
    selected = marker.get("selected") if isinstance(marker.get("selected"), dict) else {}
    first = marker.get("first_draft") if isinstance(marker.get("first_draft"), dict) else {}
    checks = marker.get("checks")
    coverage = marker.get("coverage") if isinstance(marker.get("coverage"), dict) else {}
    registered = coverage.get("registered")
    added = 0
    if isinstance(checks, list) and isinstance(registered, list):
        added = sum(1 for row in checks if isinstance(row, dict) and row.get("name") in registered)
    from . import failure_routing

    readings = [row for row in marker.get("routing", []) if isinstance(row, dict)]
    routed = failure_routing.summary(readings[-1]) if readings else None
    return {
        "schema": PROJECTION_SCHEMA,
        "status": marker.get("status"),
        "stop": marker.get("stop"),
        "reviewed_checks": len(checks) if isinstance(checks, list) else 0,
        "first_draft": first.get("counts"),
        "selected_draft": counts(selected.get("observation")),
        "rounds": len(ran),
        "rounds_selected": len(chosen),
        "selected": "later_draft" if chosen else "first_draft",
        # Only a question that actually added an observation is reported.
        **({"coverage_checks": added} if added else {}),
        # How many failures a reading was asked about and where they went; the
        # quotes, commands and output of that reading stay in the private record.
        **({"failure_routing": routed} if routed is not None else {}),
        **({"self_check": _self_check_label(marker.get("self_check"))} if marker.get("self_check") else {}),
    }


def _self_check_label(value: Any) -> dict[str, str] | None:
    """The self-check outcome as a status and one closed reason label."""
    if type(value) is not dict or value.get("status") not in SELF_CHECK_STATUSES:
        return None
    reason = value.get("reason")
    allowed = SELF_CHECK_INELIGIBLE if value["status"] == "ineligible" else SELF_CHECK_REASONS
    return {"status": value["status"], "reason": reason if reason in allowed else "other"}


def sanitize_projection(value: Any) -> dict[str, Any] | None:
    """Whitelist the terminal block; anything malformed is dropped as a whole."""
    if type(value) is not dict or value.get("schema") != PROJECTION_SCHEMA:
        return None

    def count(raw: Any) -> int | None:
        return raw if type(raw) is int and 0 <= raw <= _MAX_COUNT else None

    def tally(raw: Any) -> dict[str, int] | None:
        if type(raw) is not dict:
            return None
        result = {}
        for label in CHECK_CLASSES:
            number = count(raw.get(label))
            if number is None:
                if label in _ADDED_CLASSES and label not in raw:
                    # A receipt written before this class existed stays readable.
                    result[label] = 0
                    continue
                return None
            result[label] = number
        return result

    status, stop, selected = value.get("status"), value.get("stop"), value.get("selected")
    if type(status) is not str or status not in ("finished", "observing", "admitted", "saved"):
        return None
    if type(selected) is not str or selected not in ("first_draft", "later_draft"):
        return None
    reviewed, rounds, chosen = count(value.get("reviewed_checks")), count(value.get("rounds")), count(
        value.get("rounds_selected")
    )
    if reviewed is None or rounds is None or chosen is None or chosen > rounds:
        return None
    result: dict[str, Any] = {
        "schema": PROJECTION_SCHEMA,
        "status": status,
        "stop": stop if type(stop) is str and stop in STOPS else "unknown",
        "reviewed_checks": reviewed,
        "rounds": rounds,
        "rounds_selected": chosen,
        "selected": selected,
    }
    for key in ("first_draft", "selected_draft"):
        numbers = tally(value.get(key))
        if numbers is not None:
            result[key] = numbers
    added = count(value.get("coverage_checks"))
    if added:
        result["coverage_checks"] = added
    routed = _sanitized_routing(value.get("failure_routing"), count)
    if routed is not None:
        result["failure_routing"] = routed
    checked = _self_check_label(value.get("self_check"))
    if checked is not None:
        result["self_check"] = checked
    return result


def _sanitized_routing(value: Any, count: Any) -> dict[str, Any] | None:
    """The routing summary of the terminal block: closed labels and counts only."""
    from . import failure_routing

    if type(value) is not dict or value.get("schema") != failure_routing.SCHEMA:
        return None
    status, asked = value.get("status"), count(value.get("asked"))
    refused, routes = count(value.get("refused")), value.get("routes")
    if status not in failure_routing.STATUSES or asked is None or refused is None or type(routes) is not dict:
        return None
    tally: dict[str, int] = {}
    for label in sorted(failure_routing.ROUTES):
        number = count(routes.get(label))
        if number is None:
            return None
        tally[label] = number
    return {
        "schema": failure_routing.SCHEMA,
        "status": status,
        "asked": asked,
        "routes": tally,
        "refused": refused,
    }


def _stage_fault(controller: Any, runtime: Any, output: Path, stage: _Stage, state: Any, exc: Exception) -> Any:
    """Record a fault of the optional stage; the draft its record names is still what is delivered."""
    summary = projection(stage.marker) or {
        "schema": PROJECTION_SCHEMA,
        "reviewed_checks": len(stage.names),
        "rounds": 0,
        "rounds_selected": 0,
        "selected": "first_draft",
    }
    controller._invocation.partial_review_feedback = {**summary, "status": "observing", "stop": "stage_error"}
    try:
        write_json_atomic(
            output / ARTIFACT,
            {"schema": SCHEMA, "status": "stage_error", "error": f"{type(exc).__name__}: {exc}"[:2000]},
        )
    except OSError:
        pass
    current = runtime.read_work(state.work_id)
    controller._invocation.state = current
    return current


def resume(
    controller: Any, runtime: Any, output: Path, turn_root: Path, budget: Any, window: Any, state: Any
) -> tuple[Any, bool]:
    """Settle the stage of an earlier invocation of this Work before a review can start.

    Returns the state and whether the invocation ends here. Core has no
    operation that makes an earlier draft the current candidate again, so a
    draft this stage saved and did not select stays Core's candidate. A review
    must not bind that draft and no later stage may build on it: a saved draft
    that was never judged is judged now, without another author turn, and a
    Work whose earlier draft was kept delivers that draft and goes no further.
    """
    marker = _record(controller._progress(state))
    if marker is None or state.status != "active" or state.acceptance is not None or state.delivery is not None:
        return state, False
    if interrupted_round({"partial_review_feedback": marker}):
        raise RuntimeStateError(
            "not_auto_resumable: partial-review feedback turn was admitted but its candidate was not saved"
        )
    if not _unsettled(marker, state):
        return state, False
    stage = _Stage(controller, runtime, output, turn_root, budget, window, [])
    stage.marker = marker
    review = marker.get("review")
    reason = review.get("reason") if isinstance(review, dict) else None
    try:
        state, ended = stage.resume(state)
    except (NonDegradableIntegrityError, RuntimeStateError):
        raise
    except (RuntimeContractError, OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        state, ended = _stage_fault(controller, runtime, output, stage, state, exc), True
    if ended and controller._invocation.stop_reason == "not_started" and type(reason) is str and reason:
        # The Work stops where its review stopped; this invocation started nothing new.
        controller._invocation.stop_reason = reason
    return state, ended


def run(
    controller: Any, runtime: Any, output: Path, turn_root: Path, budget: Any, window: Any, state: Any,
    resolved: Any = None,
):
    """Entry from the bootstrap: returns the state and the number of author turns that ran.

    ``resolved`` is the execution binding of this invocation. Without it the
    stage asks the check-method side nothing and behaves exactly as before.
    """
    checks = reviewed_checks(controller, state)
    if checks is None:
        return state, 0
    stage = _Stage(
        controller, runtime, output, turn_root, budget, window, checks, resolved,
        pending_criteria(controller, checks),
    )
    try:
        return stage.run(state)
    except (NonDegradableIntegrityError, RuntimeStateError):
        # Integrity and ownership failures stay failures of the invocation.
        raise
    except (RuntimeContractError, OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        # The stage is optional. A fault in it must not turn a saved draft into
        # an internal failure; the draft retained at admission is still delivered.
        return _stage_fault(controller, runtime, output, stage, state, exc), 0


__all__ = [
    "ARTIFACT",
    "OBSERVATION_RUNS",
    "PROJECTION_SCHEMA",
    "SCHEMA",
    "REPEATED_FAILURES",
    "decide",
    "feedback_prompt",
    "follow_up",
    "interrupted_round",
    "kept_draft",
    "measures_only",
    "pending_criteria",
    "projection",
    "recorded_coverage",
    "resume",
    "reviewed_checks",
    "run",
    "sanitize_projection",
    "symptom",
]
