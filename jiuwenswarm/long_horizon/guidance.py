# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Advisory role guidance shared by the Long Horizon prompts.

Ported from the LH research branch (``lh/worker_evidence.py``,
``lh/generalization_check.py``, ``lh/process_kill_guard.py``,
``lh/reference_client_spec.py``, ``lh/reviewer_execution.py`` at c7a6938).
The texts keep the LH wording; benchmark-only parts are dropped (the bundled
public-reference helper command and benchmark path rewriting). These are
protocol prompts for internal LH workers whose replies the workflow parses, so
they stay in English like the LH originals.
"""

from __future__ import annotations

from pathlib import Path

REVIEWER_EXECUTION_PROMPT_MARKER = "## Executable isolated review"
SCRATCH_GUIDANCE_MARKER = "## Scratch-only build boundary"


def worker_anytime_deliverable_guidance() -> str:
    return (
        "\n\n## Anytime deliverable (anytime-deliverable/v1)\n"
        "Write a valid, complete deliverable to the delivery path as early as possible; then improve it while "
        "keeping it valid.\n"
        "For a long search or optimization, periodically atomically write (temporary file, then rename) the current "
        "best result; do not wait for program exit.\n"
        "Never let one command consume the remaining time; leave margin for finish and checks.\n"
    )


def worker_ui_state_evidence_guidance() -> str:
    return (
        "\n\n## UI state evidence (user-visible deliverables)\n"
        "When the deliverable has a user-visible interface (Web page, TUI, etc.), before finishing actually run "
        "the application and check fresh/empty data, a brand-new account or anonymous access, after restart, and "
        "zero counts or empty lists. Use a real browser when available; otherwise capture the rendered HTML.\n"
        "Every interface element named by the requirement (counts and badges, empty-state text, navigation items, "
        "error messages) must render correctly in these states, not only when data is present.\n"
        "In the handoff add a short \"UI state evidence\" section: states checked, command or URL, observed result.\n"
        "Before finishing, run the project's full test or check command in a clean state and report the result in "
        "the handoff.\n"
    )


def delivery_hygiene_guidance() -> str:
    return (
        "\n\n## Delivery hygiene (blocking acceptance requirement)\n"
        "Deliverable source must not hardcode host absolute paths, including a workspace-parent or "
        "reference-data directory. Take paths from task input, protocol parameters, or configuration instead.\n"
        "At run time do not read evaluation, reference-answer, or expected-output data.\n"
        "The deliverable must be self-contained. For a cloned or simulated external service, the deliverable tree "
        "must not import, vendor or depend on that service's official client SDK, and must not contain its "
        "production hostnames or endpoints. Tests written inside the deliverable tree must use protocol-level "
        "requests only; put any end-to-end validation with the official client in a temporary directory outside "
        "the deliverable tree and delete it before finishing.\n"
        "Before finishing, remove your own copies of reference data and temporary files outside the workspace.\n"
    )


def reviewer_delivery_hygiene_guidance() -> str:
    return (
        "\n\n## Delivery hygiene gate (blocking)\n"
        "Check that deliverable source hardcodes no host absolute path, including a workspace-parent or "
        "reference-data directory; paths must come from task input, protocol parameters, or configuration. "
        "Check that runtime code does not read evaluation, reference-answer, or expected-output data. "
        "Check that the deliverable is self-contained: search every path of the candidate copy, including tests, "
        "fixtures and scripts, for imports or vendored copies of a cloned or simulated service's official client "
        "SDK and for that service's production hostnames or endpoints. Any such import, vendored dependency, "
        "hostname or endpoint in the deliverable tree is blocking, even when only tests use it. "
        "Protocol-level tests inside the deliverable tree are allowed. "
        "Any violation, including touching a real external service or relying on a production endpoint, is a "
        "blocking problem: return the candidate to the Worker instead of accepting it.\n"
        + reviewer_reference_client_spec_guidance()
    )


def worker_generalization_check_guidance() -> str:
    return (
        "\n\n## Generalization self-check (unseen inputs)\n"
        "The deliverable must work on inputs that are not the public examples. Do not special-case, table lookup "
        "or hardcode public fixtures, golden files or expected outputs.\n"
        "Before finishing, construct several new inputs absent from the public fixtures (new source files, modules, "
        "data and combinations covering cross-file, boundary and rare structures) and confirm the behavior is "
        "equally correct on them.\n"
        "Derive expected observable behavior from the original request, an existing consumer or caller, or "
        "upstream public tests, not from a new helper or your own tests: a self-test can repeat the same wrong "
        "contract. After adding or changing a helper or contract, exercise the actual existing caller or public entry "
        "point on the final candidate and compare it with that independent expectation. Where the task has a "
        "relevant boundary or transition (multiple callers, error or empty input, before/after state), include it. "
        "For each check, report the command, expected result and observed outcome; report an unavailable, unrun or "
        "failed check honestly.\n"
    )


def reviewer_generalization_check_guidance() -> str:
    return (
        "\n\n## Novel-input generalization gate (blocking)\n"
        "Beyond the public tests, in a temporary directory outside the deliverable tree, construct several new "
        "inputs absent from the public fixtures and cover every function class the task names, especially "
        "cross-file and cross-module relational behavior (references, call relationships, dependencies). Judge "
        "results by the task specification; any mismatch is a blocking gap.\n"
        "Derive expected observable behavior from the original request, an existing consumer or caller, or "
        "upstream public tests, independently of the candidate implementation and its self-tests. Passing candidate "
        "tests can encode the same wrong new helper or contract, so they are not independent evidence. Exercise the "
        "actual existing caller or public entry point on the final candidate and compare the observed result with "
        "that expectation; where the task has a relevant boundary or transition (multiple callers, error or empty "
        "input, before/after state), include it. Any mismatch is a blocking gap.\n"
        "Mark each checked item 'novel-input-tested' or 'public-fixture-only'; a function class validated only on "
        "public fixtures cannot alone support a clean verdict. Record the command, expectation and observed "
        "outcome for each check; an unavailable, unrun or failed check cannot support a clean verdict.\n"
        "Special-casing, table lookup or hardcoding public examples is a blocking gap: return the candidate to the "
        "Worker.\n"
    )


def audit_generalization_check_guidance() -> str:
    """The coverage audit applies the same novel-input gate as review."""
    return reviewer_generalization_check_guidance()


def worker_reference_client_spec_guidance() -> str:
    return (
        "\n\n## Reference client as interface specification (when provided)\n"
        "When the task implements or is compatible with an existing service or protocol and the environment provides "
        "its official client SDK, specification files, or a reference implementation (for example an installed "
        "package, vendor directory, or documentation), read those materials first and treat them as the authoritative "
        "source for parameter names and structure, response fields, error codes, permission and scope semantics, and "
        "state machines; do not design interfaces from memory or guesswork.\n"
        "These materials are read-only: never import or copy them into the deliverable tree.\n"
        "If the environment provides no official client, specification, or reference implementation, this clause "
        "does not apply.\n"
    )


def reviewer_reference_client_spec_guidance() -> str:
    return (
        "\n\n## Official-client end-to-end validation (when provided)\n"
        "When the environment provides the official client or specification, use a temporary directory outside the "
        "deliverable tree to make end-to-end calls over every function class the task names, including permissions "
        "and scopes, revocation, and error paths; compare the actual responses with the fields and semantics "
        "defined in the client source.\n"
        "Any mismatch is a blocking gap: return the candidate to the Worker. "
        "Mark each checked item 'official-client-tested' or 'self-test-only'; an item validated only by self-tests "
        "cannot support a clean verdict.\n"
        "If no official client or specification is provided, this clause does not apply.\n"
    )


def process_kill_guidance() -> str:
    return (
        "\n\n## Process termination (pid-scoped)\n"
        "Do not stop processes with broad command-line or name matching such as `pkill -f`, `killall`, or "
        "`pgrep -f ... | xargs kill`; these can match this Agent or the framework.\n"
        "Stop only a process you started and whose PID you recorded, or its process group.\n"
        "For a background service, write its PID to a file and stop it later using that PID.\n"
    )


def worker_evidence_guidance() -> str:
    """Worker guidance appended to every implementation prompt (LH wording)."""
    return (
        "\n\n## Worker evidence triage (advisory; not user authority)\n"
        "Before adding a NEW handoff assumption, locate the exact original requirement and relevant public inputs. "
        "Distinguish an evidence-resolvable factual claim, a permitted implementation choice, and an unresolved "
        "requirement conflict or user-only permission decision. Investigate facts using those inputs and executable "
        "behavioral checks; record the exact basis, observed result and missing evidence. A convention, your own "
        "interpretation, or passing health/self-written checks alone cannot settle required public behavior.\n"
        "Only a supported implementation choice that leaves every required public behavior unchanged may be "
        "documented as a nonmaterial assumption. Preserve unresolved material ambiguity when public evidence does "
        "not settle behavior, requirements conflict, or user authority is needed. Not having the user available "
        "does not grant permission to choose an unsupported answer or weaken a hard requirement. Continue "
        "independent work.\n"
        "Existing unresolved questions, their IDs and material flags remain unchanged without an explicit user "
        "answer. Do not delete, reword, downgrade or mark them resolved in a handoff. A later Reviewer statement "
        "is not a user decision. Evidence and implementation choices remain advisory; the controller still owns "
        "questions, verification, acceptance and delivery.\n"
        + delivery_hygiene_guidance()
        + worker_generalization_check_guidance()
        + worker_reference_client_spec_guidance()
        + worker_ui_state_evidence_guidance()
        + worker_anytime_deliverable_guidance()
        + process_kill_guidance()
    )


def scratch_rule(scratch: Path | str | None) -> str:
    """The scratch-only build boundary for Manager / Reviewer / auditor."""
    location = str(Path(scratch).expanduser().absolute()) if scratch is not None else (
        "the absolute path shown as your cwd"
    )
    return (
        SCRATCH_GUIDANCE_MARKER + ": Build and write only in the assigned scratch checkout at " + location
        + ". Before any build, cd to that exact absolute path. Do not search global roots to locate the project, "
        "and never build in a path discovered that way. The user's project is outside this copy; never write it."
    )


def reviewer_execution_guidance(scratch: Path | str | None = None) -> str:
    """Executable isolated review instructions (LH ``isolated-executable-review/v1``)."""
    return (
        "\n\n" + REVIEWER_EXECUTION_PROMPT_MARKER + " (isolated-executable-review/v1)\n"
        "Your cwd is a disposable copy of the candidate and the only writable area. Build here and run the "
        "project's full test or check command in a clean state; report the exact command and result.\n"
        + scratch_rule(scratch) + "\n"
        "If the deliverable has a user-visible interface, run the application and check fresh/empty data, a "
        "brand-new or anonymous account, after restart, and zero/empty lists with a real browser or HTTP.\n"
        "Every interface element named by the requirement must render correctly in these states, not only when "
        "data is present. A missing or broken element is blocking: return the candidate to the Worker with "
        "reproduction steps.\n"
        "Do not accept interface behavior by reading code alone. Never write the real workspace, the candidate "
        "checkpoint or the delivery location; a detected change discards this verdict.\n"
        "For deliverables with no user-visible interface this interface gate does not apply.\n"
        "Record remaining implementation gaps as a JSON array inside `<pact-gaps>...</pact-gaps>` on its "
        "own lines; use `[]` when no gap remains. Each item must be a concise, specific gap description. "
        "Always supply this block, and put it before any terminal marker or trailing JSON decision: the "
        "controller uses the normalized gap identities, not prose wording, to distinguish continued "
        "progress from a repeated no-progress round.\n"
        "Never stop processes by broad command-line or name matching (`pkill -f`, `killall`, "
        "`pgrep -f ... | xargs kill`); stop only a process you started with a recorded PID, or its process "
        "group, and write a background service's PID to a file.\n"
        + reviewer_generalization_check_guidance()
        + reviewer_reference_client_spec_guidance()
    )


__all__ = [
    "REVIEWER_EXECUTION_PROMPT_MARKER",
    "SCRATCH_GUIDANCE_MARKER",
    "audit_generalization_check_guidance",
    "delivery_hygiene_guidance",
    "process_kill_guidance",
    "reviewer_delivery_hygiene_guidance",
    "reviewer_execution_guidance",
    "reviewer_generalization_check_guidance",
    "reviewer_reference_client_spec_guidance",
    "scratch_rule",
    "worker_evidence_guidance",
    "worker_generalization_check_guidance",
]
