# Copyright (c) 2026 Chrys. All rights reserved.

"""Where one recorded public failure belongs: the product, or the check itself.

The facts of a failure are collected by the program and never by a model: the
check's id, the command as it was registered, the directory it started in, its
exit status, how far it got, whether a test and an assertion executed, the
first error and the final summary, and the private references to the complete
output (``verification_diagnosis``). Those facts, and the red light they
record, stay exactly as they were observed.

What the facts cannot say is whether the assertion that failed is an obligation
of the *public requirement*. The same command, the same output and the same
exit status are a defect of the product when the requirement promises what was
asserted, and a defect of the check when it asserts more than the requirement
states. That reading is a semantic judgement about the original task, so it is
asked of the Work's own read-only review side through the existing side-call
and admission machinery (``coverage_counterexample.ask``), from the public
contract and the frozen baseline -- never derived from a string heuristic, the
wording of a prompt, or a stand-in for that side.

What comes back decides only where a failure is routed, and only within what it
is allowed to establish:

* a route from a closed set; there is no route that passes a check, admits a
  draft or ends the review;
* the obligation it relies on, quoted from the criterion's own wording: a reply
  that restates the requirement in its own words establishes nothing;
* the observation it relies on, quoted from the failure the program recorded: a
  reply cannot introduce a run fact, a count or an output of its own;
* one question per candidate for every failure worth asking about, so a draft
  is never re-judged by asking again, and an answer that is missing, late,
  unusable or about another check leaves the recorded failure unattributed.

``author_defect`` keeps the failure on its way to the author, with the exact
command and the recorded expected and actual output, whether or not the frozen
baseline fails the same way: the baseline answers whether this version
introduced the failure, not whether the requirement holds.
``check_beyond_requirement`` takes it off that way and records the method as
pending a fix, without calling the command passed and without asking the author
to accommodate it. ``insufficient_evidence`` and ``not_observed`` leave it
unverified.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SCHEMA = "long-horizon/public-failure-routing/v1"
# The native stage of the question and the lead of its prompt. It is its own
# stage with its own session: this is not asked inside another question's call.
STAGE = "public-failure-routing"
PROMPT_LEAD = "[PUBLIC_FAILURE_ROUTING]"
_BLOCK_OPEN = "<pact-public-failure-routing>"
_BLOCK_CLOSE = "</pact-public-failure-routing>"

# Where one recorded failure belongs.
#   author_defect            the requirement promises what the run asserted, and it failed
#   check_beyond_requirement the command asserts more than the requirement states
#   insufficient_evidence    the quoted facts do not settle which of the two it is
#   not_observed             the run never executed the behaviour the requirement is about
ROUTES = frozenset({"author_defect", "check_beyond_requirement", "insufficient_evidence", "not_observed"})
# Routes that take a failure off its way to the author. Neither is a pass.
NOT_THE_AUTHORS = frozenset({"check_beyond_requirement", "insufficient_evidence", "not_observed"})

# Why one returned row established nothing.
REFUSALS = frozenset(
    {
        "malformed",
        "unknown_check",
        "requirement_not_grounded",
        "observation_not_grounded",
        "repeated_check",
        "limit_reached",
        "no_rationale",
    }
)
# What happened to the question as a whole.
STATUSES = frozenset({"answered", "no_usable_answer", "not_asked", "not_admitted", "call_failed", "unavailable"})

# Failures asked about in one question.
MAX_ROWS = 6
MAX_QUOTE_CHARS = 2000
MAX_TEXT_CHARS = 1200
# What of a failure the question carries, bounded and already redacted by the
# program that recorded it.
_SHOWN = (
    "stage",
    "exit_code",
    "framework_started",
    "collection",
    "tests_reported",
    "tests_executed",
    "tests_passed",
    "tests_failed",
    "tests_skipped",
    "assertion_executed",
    "first_cause",
    "final_summary",
    "observed_difference",
    "assertion_detail",
)


def _normalized(text: object) -> str:
    return " ".join(str(text if text is not None else "").split()).casefold()


def command_digest(command: str) -> str:
    return hashlib.sha256(command.encode()).hexdigest()


def assertion_failure(row: object) -> bool:
    """Whether every run of this check executed an assertion and none of them passed.

    This reads the runs as they were observed, not the class the comparison
    afterwards gave the check: a failure the frozen baseline also has is still
    an assertion that executed here, and a reading is exactly what can say
    whether the requirement promises what it asserted. A run that stopped
    before its tests, one whose tools were missing and one that executed no
    assertion are never an assertion failure.
    """
    if not isinstance(row, dict):
        return False
    runs = [run for run in row.get("runs", ()) if isinstance(run, dict)]
    if not runs or any(run.get("result") == "passed" or run.get("observed_result") == "passed" for run in runs):
        return False
    return all(
        isinstance(run.get("evidence"), dict) and run["evidence"].get("assertion_executed") is True
        for run in runs
    )


def askable(
    observation: dict[str, Any],
    definitions: dict[str, Any],
    criteria: dict[str, str],
    criterion_of: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """The failures a reading can decide, with the facts it may rely on, and the rest.

    Only a check whose own runs show an assertion executing and none passing is
    asked about: that is the failure that would otherwise reach the author as a
    defect of the product. Nothing that was never observed is sent to a reading,
    and no reply may turn it into a change of the product.

    The second list is the failures this question does not cover -- beyond the
    batch, or without the wording of their own criterion. They are read by no
    one here, so they stay unattributed rather than going anywhere by default.
    """
    rows: list[dict[str, Any]] = []
    deferred: list[str] = []
    for name in sorted((observation.get("checks") or {})):
        row = (observation["checks"] or {})[name]
        if not assertion_failure(row):
            continue
        criterion = criterion_of.get(name)
        if criterion is None or not criteria.get(criterion) or len(rows) >= MAX_ROWS:
            deferred.append(name)
            continue
        runs = [run for run in row.get("runs", ()) if isinstance(run, dict)]
        evidence = next(run["evidence"] for run in runs if isinstance(run.get("evidence"), dict))
        rows.append(
            {
                "check": name,
                "criterion_id": criterion,
                "criterion": criteria[criterion][:MAX_QUOTE_CHARS],
                "command": definitions.get(name, {}).get("command", ""),
                "runs": len(runs),
                "observed": {key: evidence.get(key) for key in _SHOWN if key in evidence},
                "comparison": next(
                    (
                        {
                            key: run["diagnosis"].get(key)
                            for key in ("comparable", "attribution", "reason", "baseline", "baseline_passed")
                            if key in run["diagnosis"]
                        }
                        for run in runs
                        if isinstance(run.get("diagnosis"), dict)
                    ),
                    None,
                ),
            }
        )
    return rows, deferred


def prompt(contract: Any, constraints: Any, rows: list[dict[str, Any]]) -> str:
    """One question about every failure of this candidate worth a reading.

    The reply decides where a failure is routed and nothing else. The question
    carries the original requirement, the wording of each failing check's own
    criterion, the command as it is registered, the facts the program recorded
    about the run, and the comparison with the frozen baseline together with
    whether that comparison was usable at all.
    """
    return (
        PROMPT_LEAD
        + "\nThe public checks below are registered methods of this Work's own reviewed criteria. Each of them "
        "failed in every run on the draft in hand, and each executed an assertion: the facts under "
        "`observed` are what the runner recorded, and they are not in question. You cannot see the draft, you "
        "must not guess at it, and you must not restate, extend or narrow the requirement.\n"
        "Decide, for each check, whether the obligation its assertion failed on is one the original requirement "
        "states:\n"
        "- `author_defect`: the requirement (or an explicit constraint) promises what this run asserted, so the "
        "failure is the implementation's. Choose this even when the frozen baseline fails the same way or no "
        "baseline comparison was possible; the comparison only says whether this version introduced it.\n"
        "A `comparison` with `baseline_passed` true means the project satisfied this very command before this "
        "work started: the run witnesses that the candidate changed that behaviour. That alone does not make the "
        "behaviour an obligation and does not make the check right -- the requirement may ask for exactly this "
        "change. Say which it is, and quote the wording you are relying on.\n"
        "- `check_beyond_requirement`: the command asserts something the requirement does not state -- another "
        "case than the one it quotes, an internal structure, a message, or one of several implementations the "
        "contract permits but does not require. The method is then what has to change, never the product.\n"
        "- `insufficient_evidence`: the quoted facts do not settle which of the two it is.\n"
        "- `not_observed`: the run never executed the behaviour the requirement is about.\n"
        "No reply can mark a check passed, accept a draft, or close the review.\n"
        "Ground every row in text that is already there. `requirement` must be copied, as a whole clause, from "
        "the original requirement above, from an explicit constraint, or from that check's own criterion wording; "
        "a criterion written from the requirement is a clue to it, so a product change needs the requirement's or "
        "a constraint's own words. `observation` must be copied, as a whole line, from that check's own recorded "
        "output under `observed`. Give every row a one-sentence `suggestion` and a short `rationale`. A row whose "
        "quotes are not found, or that leaves either of those empty, is discarded.\n"
        "Return one block with one row per check, otherwise no block at all:\n"
        + _BLOCK_OPEN
        + '[{"check": "<one check name above>", "route": "<one of the four above>", "requirement": "<a whole '
        'clause copied from the original requirement, an explicit constraint, or that check\'s criterion>", '
        '"observation": "<a whole line copied from that check\'s recorded output>", "suggestion": "<what has to '
        'change, in one sentence>", "rationale": "<why the quoted wording does or does not promise what was '
        'asserted>"}]'
        + _BLOCK_CLOSE
        + "\n\n"
        f"Original requirement:\n{json.dumps(contract, ensure_ascii=False, indent=2)}\n"
        f"Explicit constraints:\n{json.dumps(list(constraints), ensure_ascii=False)}\n"
        f"Failing public checks:\n{json.dumps(rows, ensure_ascii=False, indent=2)}\n"
    )


def _rows(text: str) -> list[Any] | None:
    value = text if isinstance(text, str) else ""
    start = value.find(_BLOCK_OPEN)
    end = value.find(_BLOCK_CLOSE, start + len(_BLOCK_OPEN)) if start >= 0 else -1
    if start < 0 or end < 0:
        return None
    try:
        parsed = json.loads(value[start + len(_BLOCK_OPEN) : end].strip())
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, list) else None


# What of a failure a reading may quote: the lines the question showed it.
_RECORDED = ("first_cause", "observed_difference", "assertion_detail", "final_summary")


def _recorded_fields(row: dict[str, Any]) -> tuple[str, ...]:
    """Each piece of output the question showed for this check, as it showed it."""
    observed = row.get("observed") or {}
    return tuple(
        value for key in _RECORDED for value in (observed.get(key),) if isinstance(value, str) and value.strip()
    )


def _recorded_lines(row: dict[str, Any]) -> tuple[str, ...]:
    lines: list[str] = []
    for value in _recorded_fields(row):
        lines.extend(piece.strip() for piece in value.splitlines() if piece.strip())
    return tuple(dict.fromkeys(lines))


def _records(quote: object, row: dict[str, Any]) -> bool:
    """Whether ``quote`` is this check's own recorded output, and enough of it.

    The quote has to be a run of text one of the pieces the question showed for
    this check -- not lines spliced out of several of them -- and it has to carry
    at least one complete line of it: a letter or a word out of a diagnostic is
    no observation, and a line of a runner's report, the values it compared or a
    whole multi-line excerpt are.
    """
    said = _normalized(quote)
    if not said:
        return False
    if not any(said in _normalized(value) for value in _recorded_fields(row)):
        return False
    lines = _recorded_lines(row)
    return any(line in said for line in (_normalized(piece) for piece in lines) if line)


# Where one obligation of a public text ends. Both the Latin and the CJK forms
# are closers, so a short contract and a requirement written in either is one
# clause rather than a fragment.
_CLAUSE = re.compile(r"[.;!?\n]+|[。；！？]+")


def _clauses(text: object) -> list[str]:
    return [piece for piece in (part.strip() for part in _CLAUSE.split(str(text or ""))) if piece]


def cites(quote: object, source: object) -> bool:
    """Whether ``quote`` carries a whole obligation of ``source``.

    A citation is text of the source that spans at least one of the source's own
    clauses. A fragment of a word, a single character or a few words out of a
    sentence name no obligation, however literally they appear in it; a quote
    that contains a complete clause does, and so does a quote of a one-clause
    contract. The rule is the source's own punctuation, not a length anyone
    picked.
    """
    said = _normalized(quote)
    if not said or said not in _normalized(source):
        return False
    return any(clause in said for clause in (_normalized(piece) for piece in _clauses(source)) if clause)


def grounds(contract: Any, constraints: Any) -> tuple[str, ...]:
    """The public texts an obligation may be quoted from: the task and its constraints.

    ``state.contract["goal"]`` is the original request, word for word, and the
    explicit constraints are the rest of what the caller asked for. A reading
    that cites one of them is citing the requirement itself. A criterion
    generated from the requirement is a clue to it, never the authority for
    changing the product.
    """
    goal = contract.get("goal") if isinstance(contract, dict) else None
    texts = [str(goal or "")]
    texts.extend(str(item) for item in (constraints or ()))
    return tuple(text for text in texts if text.strip())


def decisions(
    text: str, rows: list[dict[str, Any]], public: tuple[str, ...] = (),
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """The routes a reply establishes, and the rows that established nothing.

    A route is kept only for a check that was asked about, with a route from the
    closed set, an obligation quoted from the public requirement -- that
    check's own criterion wording, or the original task and its constraints --
    and an observation quoted from that check's own recorded output. Anything
    else is a refusal, row by row: a malformed row never costs a reply its
    other, valid rows, and the failure of a refused row stays what the program
    recorded, attributed to no one.
    """
    parsed = _rows(text)
    if parsed is None:
        return {}, []
    asked = {row["check"]: row for row in rows}
    kept: dict[str, dict[str, Any]] = {}
    refused: list[dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            refused.append({"check": None, "reason": "malformed"})
            continue
        name = item.get("check")
        route = item.get("route")
        requirement = item.get("requirement")
        observation = item.get("observation")
        identity = name if type(name) is str else None
        if (
            type(name) is not str
            # A route of another shape (a list, a number, nothing) decides
            # nothing, and costs this reply only its own row.
            or type(route) is not str
            or route not in ROUTES
            or type(requirement) is not str
            or type(observation) is not str
            or len(requirement) > MAX_QUOTE_CHARS
            or len(observation) > MAX_QUOTE_CHARS
        ):
            refused.append({"check": identity, "reason": "malformed"})
            continue
        if name not in asked:
            refused.append({"check": name, "reason": "unknown_check"})
            continue
        if name in kept:
            refused.append({"check": name, "reason": "repeated_check"})
            continue
        if len(kept) >= MAX_ROWS:
            refused.append({"check": name, "reason": "limit_reached"})
            continue
        # Where the quoted obligation comes from. The original task and the
        # explicit constraints are the requirement itself; a generated criterion
        # is a clue to it, and on its own it authorizes no change of the product.
        if any(cites(requirement, text) for text in public):
            origin = "original_task"
        elif cites(requirement, asked[name]["criterion"]):
            origin = "derived_criterion"
        else:
            refused.append({"check": name, "reason": "requirement_not_grounded"})
            continue
        if not _records(observation, asked[name]):
            # The observation has to be what the runner recorded, in full lines,
            # so a reply can neither introduce a run fact of its own nor point
            # at one with a fragment that names nothing.
            refused.append({"check": name, "reason": "observation_not_grounded"})
            continue
        suggestion = item.get("suggestion")
        rationale = item.get("rationale")
        if type(rationale) is not str or not rationale.strip() or type(suggestion) is not str or not suggestion.strip():
            # A route is a recommendation someone has to be able to replay: what
            # to change, and why the quoted wording and the quoted observation
            # put it there.
            refused.append({"check": name, "reason": "no_rationale"})
            continue
        kept[name] = {
            "check": name,
            "criterion_id": asked[name]["criterion_id"],
            "route": route,
            "requirement": requirement[:MAX_QUOTE_CHARS],
            "requirement_source": origin,
            "observation": observation[:MAX_QUOTE_CHARS],
            "suggestion": suggestion[:MAX_TEXT_CHARS],
            "rationale": rationale[:MAX_TEXT_CHARS],
            "command_sha256": command_digest(str(asked[name].get("command") or "")),
        }
    return kept, refused


def record(
    *,
    status: str,
    asked: list[dict[str, Any]],
    routes: dict[str, dict[str, Any]],
    refusals: list[dict[str, Any]],
    prompt_sha256: str,
    deferred: list[str] | None = None,
    session: str | None = None,
    failure: str | None = None,
) -> dict[str, Any]:
    """The stage's own replayable record of one question and what it established."""
    return {
        "schema": SCHEMA,
        "stage": STAGE,
        "status": status if status in STATUSES else "unavailable",
        "session": session,
        "prompt_sha256": prompt_sha256,
        # Real failures this question did not cover: read by no one, so routed
        # nowhere.
        "deferred": sorted(deferred or ()),
        "asked": [
            {
                "check": row["check"],
                "criterion_id": row["criterion_id"],
                "command_sha256": command_digest(str(row.get("command") or "")),
                "observed": row.get("observed"),
                "comparison": row.get("comparison"),
            }
            for row in asked
        ],
        "routes": [routes[name] for name in sorted(routes)],
        "refusals": [
            {
                "check": row.get("check") if type(row.get("check")) is str else None,
                "reason": row["reason"] if row.get("reason") in REFUSALS else "malformed",
            }
            for row in refusals
        ],
        **({"failure": failure} if failure else {}),
    }


def summary(value: Any) -> dict[str, Any] | None:
    """The public, bounded summary of a routing record: counts and closed labels.

    The quotes, commands, output and session of the private record stay out of
    it; a reader of the public projection learns how many failures were read and
    where they went, never what the output said.
    """
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return None
    routes = value.get("routes") if isinstance(value.get("routes"), list) else []
    tally: dict[str, int] = {route: 0 for route in sorted(ROUTES)}
    for row in routes:
        label = row.get("route") if isinstance(row, dict) else None
        if label in tally:
            tally[label] += 1
    return {
        "schema": SCHEMA,
        "status": value.get("status") if value.get("status") in STATUSES else "unavailable",
        "asked": len(value.get("asked") or ()),
        "routes": tally,
        "refused": len(value.get("refusals") or ()),
    }


def pending_methods(value: Any) -> list[dict[str, Any]]:
    """The checks a reading placed beyond the requirement, as a method to fix.

    These are not passes and not failures of the product: the command stays
    registered and unverified, and its own reviewed definition is what has to
    change.
    """
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        return []
    return [
        {
            "check": row.get("check"),
            "criterion_id": row.get("criterion_id"),
            "requirement": row.get("requirement"),
            "suggestion": row.get("suggestion"),
            "command_sha256": row.get("command_sha256"),
        }
        for row in (value.get("routes") or ())
        if isinstance(row, dict) and row.get("route") == "check_beyond_requirement"
    ]


__all__ = [
    "MAX_ROWS",
    "NOT_THE_AUTHORS",
    "PROMPT_LEAD",
    "REFUSALS",
    "ROUTES",
    "SCHEMA",
    "STAGE",
    "STATUSES",
    "askable",
    "command_digest",
    "decisions",
    "pending_methods",
    "prompt",
    "record",
    "summary",
]
