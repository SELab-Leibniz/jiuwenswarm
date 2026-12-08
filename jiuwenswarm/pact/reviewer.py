# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The independent Reviewer: a fresh session on a disposable candidate copy.

Ported from the Claude Code implementation's ``pact_cc.reviewer``. The review
criteria, the verdict contracts and the integrity guards are unchanged; the
execution shell is jiuwenswarm's one-shot machine protocol instead of
``claude --print``.

Three guards carry over. The Reviewer never holds an edit tool
(``permissions.tools`` denies them). It reads a disposable copy, so writes there
are expected, while the real workspace is fingerprinted before and after and a
change discards the verdict. Its output is saved before anything is validated,
so a parse failure still leaves evidence that a review happened.
"""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import shutil
import tempfile
import time
from typing import Any

from jiuwenswarm.pact import rlar_upstream
from jiuwenswarm.pact.artifacts import fingerprint_workspace, snapshot_workspace
from jiuwenswarm.pact.child import ChildRun, run_child
from jiuwenswarm.pact.config import (
    REVIEWER_DENIED_TOOLS,
    RunConfig,
    child_environment,
    workspace_binding,
)
from jiuwenswarm.pact.rlar import (
    LEGACY_REVIEWER_MODE,
    RLAR_REVIEWER_MODE,
    RLAR_UPSTREAM_MODE,
    build_rlar_request,
    parse_rlar_verdict,
)
from jiuwenswarm.pact.review_budget import (
    PROCESS_CLEANUP_RESERVE_SECONDS,
    review_attempt_deadline,
)
from jiuwenswarm.pact.verdict_text import extract_single_verdict

LEGACY_VERDICT_KEYS = ("scopeAssessment", "recommendation")

# Verbatim from the Claude Code port; hash recorded in the handoff appendix A.1.
LEGACY_INSTRUCTION = (
    "You are an independent PACT reviewer. Worker claims are untrusted. "
    "Inspect the actual files/diff in this snapshot and relevant execution evidence; "
    "run a focused check when needed, using separate direct Bash calls for each check. "
    "Judge reasonable requirement-aligned implementation "
    "and verification, not formal proof. Do not edit source files. Optional improvements "
    "and unrelated pre-existing failures are not blockers. Never access hidden tests, "
    "reference patches, other runs, or credentials. Your overall finish judgment requires "
    "coverage of the ORIGINAL request, not only the current goal. Return only one JSON "
    "object with scope(goal|overall), scopeAssessment(sufficient|needs_work|blocked), "
    "recommendation(continue|finish|pause), reason, evidenceRefs(array of actual paths/commands), "
    "nextAction, remainingUncertainty(array), stateProposals(array)."
)


class ReviewError(RuntimeError):
    """This attempt produced no usable verdict; the caller may retry once."""


def reviewer_permissions() -> dict[str, Any]:
    """Deny every edit tool. Read/Glob/Grep/Bash stay at their configured level."""
    return {"tools": {name: "deny" for name in REVIEWER_DENIED_TOOLS}}


def _prepare_candidate(workspace: Path, destination: Path, config: RunConfig) -> dict:
    """Give the Reviewer the candidate it must judge.

    ``rlar-upstream-v2`` mirrors the worker's own git state, because its prompt
    asks the Reviewer to read ``git status`` / ``git diff`` and the task usually
    requires a branch and a commit. The other modes use the frozen snapshot,
    matching the Claude Code port.
    """
    if config.reviewer_mode == RLAR_UPSTREAM_MODE:
        try:
            manifest = rlar_upstream.mirror_workspace(workspace, destination)
            manifest["git_view"] = "mirror"
            return manifest
        except rlar_upstream.MirrorUnsupported as reason:
            manifest = snapshot_workspace(workspace, destination)
            manifest["git_view"] = "reference_snapshot"
            manifest["mirror_unsupported"] = str(reason)
            return manifest
    manifest = snapshot_workspace(workspace, destination)
    manifest["git_view"] = "reference_snapshot"
    return manifest


def _build_request(packet: dict, config: RunConfig, candidate: Path, manifest: dict,
                   *, timeout: float) -> dict:
    """One run-json request for the Reviewer child."""
    profile = config.reviewer_profile()
    request: dict[str, Any] = {
        "schema_version": "0.1",
        "type": "run",
        "model": profile.model_name,
        "permissions": reviewer_permissions(),
        "workspace": workspace_binding(candidate, template=config.workspace_template),
        "timeout_seconds": timeout,
    }
    if config.child_max_turns is not None:
        request["max_turns"] = config.child_max_turns
    if config.reviewer_mode == RLAR_UPSTREAM_MODE:
        pinned = rlar_upstream.load_pinned()
        task = rlar_upstream.effective_task(packet["original_request"],
                                           packet.get("requirement_amendments"))
        prompt = rlar_upstream.build_prompt(pinned, task, packet.get("claim", ""))
        # Upstream hands the Review model to the backend as the answer shape.
        request["output_schema"] = pinned["schema"]
        # Upstream gives its reviewer the review-notes skill. A named skill only
        # resolves against the packaged skill library, where review-notes does
        # not exist: a live probe showed the request is accepted while the skill
        # returns "Skill not found", so the guidance would silently vanish. The
        # Reviewer carries it as its own instructions instead, verbatim.
        request["agent"] = {
            "name": "pact-reviewer",
            "description": "Independent PACT reviewer carrying upstream review-notes.",
            "instructions": pinned["skill"].decode("utf-8"),
        }
        request["input"] = prompt
        return request
    if config.reviewer_mode == RLAR_REVIEWER_MODE:
        document = build_rlar_request(packet, snapshot_workspace=str(candidate),
                                      candidate_patch=manifest.get("patch", ""),
                                      base_commit=manifest.get("base_commit"))
    else:
        document = {
            "instruction": LEGACY_INSTRUCTION,
            "review_packet": packet,
            "snapshot_workspace": str(candidate),
            "candidate_patch": manifest.get("patch", ""),
            "base_commit": manifest.get("base_commit"),
        }
    document["review_time_limit"] = {
        "deadline_unix": time.time() + timeout,
        "seconds_available": int(timeout),
        "note": ("This review attempt is stopped at deadline_unix. Return the final JSON "
                 "verdict before then; an attempt that ends without one is a failed review."),
    }
    request["input"] = json.dumps(document, ensure_ascii=False, indent=2)
    return request


def _parse_verdict(run: ChildRun, config: RunConfig) -> tuple[dict, str]:
    """Structured output when present, otherwise the terminal text."""
    if config.is_rlar:
        structured = run.output_json
        if structured is not None:
            if set(structured) - {"done", "notes"}:
                raise ReviewError("structured output does not match the Review schema")
            from jiuwenswarm.pact.rlar import validate_rlar_verdict

            return validate_rlar_verdict(dict(structured)), "structured_output"
        text = run.output_text
        if not text.strip():
            raise ReviewError("reviewer produced no terminal verdict text")
        return parse_rlar_verdict(text), "result_text"
    text = run.output_text
    if not text.strip():
        raise ReviewError("reviewer produced no terminal verdict text")
    return extract_single_verdict(text, LEGACY_VERDICT_KEYS), "result_text"


def run_review(
    packet: dict,
    config: RunConfig,
    *,
    workspace: Path,
    review_dir: Path,
    attempt_no: int,
    api_key: str,
    trial_deadline_unix: float,
    command: list[str] | None = None,
    observer: Callable[[ChildRun], None] | None = None,
) -> dict:
    """Run one Reviewer attempt and return its validated-shape verdict.

    Raises :class:`ReviewError` when this attempt yields nothing usable. The
    caller records the attempt and decides whether a retry fits the budget.

    ``observer`` is called with the finished child before anything is validated,
    so an attempt that yields no usable verdict still reports what it spent.
    """
    attempt_dir = review_dir / f"attempt-{attempt_no:02d}"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    deadline = review_attempt_deadline(
        "overall", started_at=time.time(), trial_deadline_unix=trial_deadline_unix,
        packet_deadline_unix=packet.get("deadline_unix"))
    timeout = deadline - time.time()
    if timeout <= PROCESS_CLEANUP_RESERVE_SECONDS:
        raise ReviewError("no review attempt time remains")

    before = fingerprint_workspace(workspace)
    if before != packet["source_fingerprint"]:
        raise ReviewError("workspace no longer matches the review checkpoint; no review was started")

    scratch = Path(tempfile.mkdtemp(prefix="pact-review-"))
    try:
        manifest = _prepare_candidate(workspace, scratch / "candidate", config)
        candidate = Path(manifest["workspace"])
        request = _build_request(packet, config, candidate, manifest, timeout=timeout)
        env = child_environment(config.reviewer_profile(), api_key, role="reviewer",
                                preserve_instance=config.preserve_instance)
        run = run_child(request, output_dir=attempt_dir / "child", env=env, timeout=timeout,
                        cwd=candidate, command=command)
        if observer is not None:
            observer(run)

        # Save output before any validation can fail: the file records that a
        # review happened, which is separate from whether it can control the loop.
        raw = run.output_text
        if raw:
            (attempt_dir / "reviewer-output.txt").write_text(raw, encoding="utf-8")
        if run.output_json is not None:
            (attempt_dir / "structured-output.json").write_text(
                json.dumps(run.output_json, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if not run.succeeded:
            raise ReviewError(
                f"reviewer child failed (timed_out={run.timed_out}, exit={run.exit_code})")
        if fingerprint_workspace(workspace) != before:
            raise ReviewError("workspace changed during the review; the verdict is discarded")

        verdict, source = _parse_verdict(run, config)
        verdict = dict(verdict)
        verdict["snapshot_hash"] = before
        if config.reviewer_mode == RLAR_UPSTREAM_MODE:
            verdict["git_state_digest"] = manifest.get("git_state_digest")
        evidence = {
            "reviewer_mode": config.reviewer_mode,
            "verdict_source": source,
            "git_view": manifest.get("git_view"),
            "candidate_hash": before,
            "review_output_saved": bool(raw),
            "elapsed_seconds": round(run.elapsed_seconds, 3),
            "usage": run.usage,
        }
        if config.reviewer_mode == RLAR_UPSTREAM_MODE:
            evidence["mirror_checks"] = manifest.get("checks")
            evidence["config_adjustments"] = manifest.get("config_adjustments")
            evidence["skill_delivery"] = "agent_instructions"
        (attempt_dir / "host-evidence.json").write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (attempt_dir / "verdict.json").write_text(
            json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if config.is_rlar:
            (attempt_dir / "review-notes.txt").write_text(verdict["notes"], encoding="utf-8")
        return verdict
    finally:
        if config.keep_review_dirs:
            marker = attempt_dir / "candidate-kept.txt"
            marker.write_text(str(scratch) + "\n", encoding="utf-8")
        else:
            shutil.rmtree(scratch, ignore_errors=True)
