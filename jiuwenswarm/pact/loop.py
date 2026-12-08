# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The PACT loop: a worker turn, then an independent review, then the decision.

The Claude Code port put this decision in a synchronous Stop hook that returned
``block`` to force the worker to continue. jiuwenswarm's agent loop does not
offer a blocking turn-end gate (``openjiuwen``'s ``on_stop`` only observes), so
the loop lives here instead: the controller decides, and this module starts the
next worker turn with the reviewer's feedback as its input. That is also the
shape of upstream rlar-flow, where the reviewer's notes become the actor's next
prompt.

The worker keeps one ``session_id`` across rounds, so its context carries over;
each Reviewer runs with no session id and is therefore fresh.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any

from jiuwenswarm.pact import rlar, rlar_upstream
from jiuwenswarm.pact.child import PROCESS_CLEANUP_RESERVE_SECONDS, ChildError, run_child
from jiuwenswarm.pact.config import (
    ConfigError,
    RunConfig,
    child_environment,
    resolve_api_key,
    workspace_binding,
)
from jiuwenswarm.pact.controller import Controller, Decision
from jiuwenswarm.pact.review_budget import REVIEW_MAX_ATTEMPTS
from jiuwenswarm.pact.reviewer import ReviewError, run_review

WORKER_PROTOCOL = """\
You are the implementing worker of a PACT run. Implement the task below in this \
repository and run the checks that matter.

An independent reviewer will read the actual repository state after your turn and \
decide whether the work is complete. Your own summary does not approve completion. \
When the reviewer asks for more work, you will receive its feedback as your next \
message; address the evidence it cites rather than restating that you are done.

Reasonable requirement-aligned implementation and relevant verification are the \
standard. Do not expand scope for optional refactoring or unrelated pre-existing \
failures. You may honestly report a blocker. Follow the task's own commit instructions.

Task:
{task}
"""


@dataclass(slots=True)
class LoopOutcome:
    """What one PACT run came to."""

    status: str
    stop_reason: str | None
    rounds: int
    reviews: int
    receipt_valid: bool
    reviewer_completion_notes: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "stop_reason": self.stop_reason,
            "rounds": self.rounds,
            "reviews": self.reviews,
            "receipt_valid": self.receipt_valid,
            "reviewer_completion_notes": self.reviewer_completion_notes,
            "usage": self.usage,
            "error": self.error,
        }


def _accumulate(total: dict[str, Any], usage: dict[str, Any]) -> None:
    for key, value in usage.items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total[key] = total.get(key, 0) + value


def _observer(usage: dict[str, Any], event_sink: Callable[[dict], None] | None,
              *, role: str, round_no: int) -> Callable[[Any], None]:
    """Count what a child spent and forward its events, whatever it returned.

    Called before any validation, so a Reviewer attempt that yields no usable
    verdict still appears in the run's token total.
    """
    def observe(run: Any) -> None:
        _accumulate(usage, run.usage)
        if event_sink is None:
            return
        for event in run.events:
            event_sink({**event, "pact": {"role": role, "round": round_no}})

    return observe


def require_reviewer_templates(config: RunConfig) -> None:
    """Fail before a worker round when the reviewer's templates are missing.

    The RLAR prompts, schema and skill are data files rather than modules, so an
    installed package whose ``package-data`` does not name them imports cleanly
    and only fails at the first review. Checking here turns a wasted worker turn
    and a host error into an immediate, legible configuration failure.
    """
    if not config.is_rlar:
        return
    directory = (rlar_upstream.TEMPLATE_DIR if config.uses_upstream_prompt
                 else rlar.TEMPLATE_DIR)
    try:
        if config.uses_upstream_prompt:
            rlar_upstream.load_pinned(directory)
        else:
            json.loads((directory / "prompt-texts.json").read_text(encoding="utf-8"))
            (directory / "review-notes.SKILL.md").read_text(encoding="utf-8")
    except OSError as error:
        raise ConfigError(
            f"the {config.reviewer_mode} reviewer templates are not installed under "
            f"{directory}: {type(error).__name__}. A packaged build must ship "
            f"jiuwenswarm/pact/templates as package data.") from None


def worker_failure_reason(run: Any) -> str:
    """Why a worker turn failed, in one line a report can show.

    Without this the run reports only that the turn failed, and the cause stays
    buried in the forwarded event stream: a run that stopped because the model
    endpoint answered 402 reads exactly like a run that stopped because the
    repository was unusable. The reviewer never runs in either case, so this is
    the only place the reason can reach the caller.
    """
    result = run.result if isinstance(run.result, dict) else {}
    error = result.get("error")
    if isinstance(error, dict) and (error.get("message") or error.get("code")):
        code = str(error.get("code") or "CHILD_ERROR")
        message = str(error.get("message") or "").strip()
        return f"{code}: {message}"[:600] if message else code
    for event in reversed(run.events):
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        kinds = {event.get("event_type"), payload.get("event_type")}
        if "chat.error" in kinds:
            text = str(payload.get("error") or event.get("error") or "").strip()
            if text:
                return text[:600]
    if run.timed_out:
        return "the worker child exceeded its timeout"
    detail = ""
    if run.output_dir is not None:
        path = Path(run.output_dir) / "stderr.log"
        if path.is_file():
            lines = [line.strip() for line
                     in path.read_text(encoding="utf-8", errors="replace").splitlines()
                     if line.strip()]
            detail = lines[-1][:300] if lines else ""
    return (f"the worker child exited {run.exit_code} without a usable result"
            + (f": {detail}" if detail else ""))


def _worker_request(config: RunConfig, text: str, session_id: str | None, workspace: Path,
                    timeout: float) -> dict[str, Any]:
    """One worker turn.

    ``session_id`` is omitted on the first turn: the Runtime rejects an id it has
    never seen with ``SESSION_NOT_FOUND``, so the session is created by omission
    and its returned id is reused afterwards to carry the worker's context.
    """
    request: dict[str, Any] = {
        "schema_version": "0.1",
        "type": "run",
        "input": text,
        "model": config.profile.model_name,
        "workspace": workspace_binding(workspace, template=config.workspace_template),
        "timeout_seconds": timeout,
    }
    if config.worker_mode:
        request["mode"] = config.worker_mode
    if config.child_max_turns is not None:
        request["max_turns"] = config.child_max_turns
    if session_id is not None:
        request["session_id"] = session_id
    return request


def run_pact(
    *,
    task_text: str,
    workspace: Path,
    run_dir: Path,
    config: RunConfig,
    command: list[str] | None = None,
    event_sink: Callable[[dict], None] | None = None,
) -> LoopOutcome:
    """Drive one PACT run to a receipt, a halt, or an exhausted budget.

    ``event_sink`` receives every child event as it is collected, so a caller
    speaking the machine protocol can forward the transcript.
    """
    workspace = Path(workspace).resolve()
    require_reviewer_templates(config)
    run_dir = Path(run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    api_key = resolve_api_key(config.profile, allow_environment=config.preserve_instance)

    started = time.time()
    deadline = started + config.duration_seconds
    controller = Controller(run_dir, workspace)
    controller.initialize(task_text, deadline, reviewer_mode=config.reviewer_mode,
                          require_inspection_evidence=config.require_inspection_evidence,
                          command="pact-rlar" if config.is_rlar else "pact")
    (run_dir / "run.json").write_text(json.dumps({
        "reviewer_mode": config.reviewer_mode,
        "require_inspection_evidence": config.require_inspection_evidence,
        "workspace": str(workspace),
        "deadline_unix": deadline,
        "model": config.profile.model_name,
        "reviewer_model": config.reviewer_profile().model_name,
        "api_base": config.profile.api_base,
        "max_rounds": config.max_rounds,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    worker_session: str | None = None  # created by omission on the first turn
    failure: str | None = None  # why a worker turn failed, for the caller's report
    usage: dict[str, Any] = {}
    next_input = WORKER_PROTOCOL.format(task=task_text)
    rounds = reviews = 0
    outcome: LoopOutcome | None = None

    try:
        while rounds < config.max_rounds:
            remaining = deadline - time.time()
            # A round needs enough budget for the child plus its cleanup reserve;
            # anything less is an expired run, not a host failure.
            if remaining <= PROCESS_CLEANUP_RESERVE_SECONDS:
                controller.finalize("worker_timeout")
                break
            rounds += 1
            round_dir = run_dir / "rounds" / f"{rounds:02d}"
            try:
                worker = run_child(
                    _worker_request(config, next_input, worker_session, workspace, remaining),
                    output_dir=round_dir / "worker",
                    env=child_environment(config.profile, api_key, role="worker",
                                          preserve_instance=config.preserve_instance),
                    timeout=remaining, cwd=workspace, command=command)
            except ChildError as error:
                outcome = LoopOutcome(status="host_error", stop_reason=None, rounds=rounds,
                                      reviews=reviews, receipt_valid=False,
                                      usage=usage, error=str(error))
                controller.finalize("worker_start_failed")
                break
            _observer(usage, event_sink, role="worker", round_no=rounds)(worker)
            returned = (worker.result or {}).get("session_id")
            if isinstance(returned, str) and returned:
                worker_session = returned
            controller.record_turn(worker.output_text, worker.events,
                                   turn_id=f"{worker_session or 'unknown'}#{rounds}")
            if not worker.succeeded:
                # A failed worker turn is not a reviewable candidate.
                controller.finalize("worker_turn_failed")
                failure = worker_failure_reason(worker)
                break

            decision, state = controller.open_review()
            if decision is None:
                reviews += 1
                decision = _review_once(controller, config, workspace, run_dir, api_key,
                                        deadline, command, usage, event_sink=event_sink,
                                        round_no=rounds)
            if decision.kind == "finish":
                break
            if decision.kind == "halt":
                break
            next_input = decision.feedback
        else:
            controller.finalize("max_rounds_reached")
    finally:
        pass

    state = controller.read_state()
    if outcome is None:
        receipt_valid = controller.receipt_is_valid()
        notes = None
        if receipt_valid and config.is_rlar:
            receipt = state.get("finish_receipt") or {}
            result = state.get("reviews", {}).get(receipt.get("review_id"), {}).get("result", {})
            if result.get("done") is True:
                notes = result.get("notes")
        outcome = LoopOutcome(
            status="independently_reviewed" if receipt_valid else (state.get("stop_reason") or state["phase"]),
            stop_reason=state.get("stop_reason"), rounds=rounds, reviews=reviews,
            receipt_valid=receipt_valid, reviewer_completion_notes=notes, usage=usage,
            error=failure)
    (run_dir / "result.json").write_text(
        json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return outcome


def _review_once(controller: Controller, config: RunConfig, workspace: Path, run_dir: Path,
                 api_key: str, deadline: float,
                 command: list[str] | None, usage: dict[str, Any], *,
                 event_sink: Callable[[dict], None] | None = None,
                 round_no: int = 0) -> Decision:
    """Run the review for the open checkpoint, retrying once as the budget allows."""
    state = controller.read_state()
    review_id = state["last_review_id"]
    review_dir = run_dir / "reviews" / review_id
    packet = json.loads((review_dir / "request.json").read_text(encoding="utf-8"))
    last_error = "review_not_attempted"
    for attempt_no in range(1, REVIEW_MAX_ATTEMPTS + 1):
        if time.time() >= deadline:
            return controller.fail_review(review_id, "review_deadline_exhausted")
        try:
            verdict = run_review(packet, config, workspace=workspace, review_dir=review_dir,
                                 attempt_no=attempt_no, api_key=api_key,
                                 trial_deadline_unix=deadline, command=command,
                                 observer=_observer(usage, event_sink, role="reviewer",
                                                    round_no=round_no))
            validated = controller.validate_verdict(verdict, packet)
        except (ReviewError, ChildError, ValueError) as error:
            last_error = f"{type(error).__name__}: {error}"
            controller.record_attempt(review_id, number=attempt_no, error=last_error)
            continue
        controller.record_attempt(review_id, number=attempt_no, error=None)
        return controller.accept_review(review_id, validated)
    return controller.fail_review(review_id, "review_attempts_exhausted")
