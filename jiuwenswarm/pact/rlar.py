"""Pinned RLAR review text and a small done/notes protocol adapter."""
from __future__ import annotations

import json
from pathlib import Path

from .verdict_text import extract_single_verdict


LEGACY_REVIEWER_MODE = "legacy"
RLAR_REVIEWER_MODE = "rlar-verbatim-v1"
RLAR_UPSTREAM_MODE = "rlar-upstream-v2"
REVIEWER_MODES = (LEGACY_REVIEWER_MODE, RLAR_REVIEWER_MODE, RLAR_UPSTREAM_MODE)
RLAR_MODES = (RLAR_REVIEWER_MODE, RLAR_UPSTREAM_MODE)
RLAR_UPSTREAM_COMMIT = "7694ab04461549483ad244577e2217987a19a63b"
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates" / RLAR_REVIEWER_MODE


def validate_reviewer_mode(mode: str) -> str:
    if mode not in REVIEWER_MODES:
        raise ValueError(f"Unsupported reviewer mode: {mode!r}")
    return mode


def resolve_inspection_evidence(mode: str, requested: bool | None) -> bool:
    """Resolve the historical defaults without accepting truthy configuration strings."""
    validate_reviewer_mode(mode)
    if requested is not None and type(requested) is not bool:
        raise ValueError("require_inspection_evidence must be a boolean or null")
    enabled = mode == LEGACY_REVIEWER_MODE if requested is None else requested
    if enabled and is_rlar(mode):
        raise ValueError("RLAR records reviews from saved output; inspection gating is not supported")
    return enabled


def is_rlar(mode: str) -> bool:
    """Both RLAR modes share the done/notes contract and the overall scope."""
    return mode in RLAR_MODES


def validate_rlar_verdict(result: object) -> dict:
    """Validate model fields without changing notes or inventing host evidence."""
    if not isinstance(result, dict):
        raise ValueError("RLAR verdict must be a JSON object")
    if type(result.get("done")) is not bool:
        raise ValueError("RLAR done must be an explicit boolean")
    notes = result.get("notes")
    if not isinstance(notes, str):
        raise ValueError("RLAR notes must be a string")
    if not result["done"] and not notes.strip():
        raise ValueError("RLAR done=false requires nonempty notes for the worker")
    return result


def parse_rlar_verdict(text: str) -> dict:
    """Accept one top-level verdict amid prose/fences, never a nested example."""
    return validate_rlar_verdict(extract_single_verdict(text, ("done", "notes")))


def effective_task(packet: dict) -> str:
    """Only the original request and host-held requirement amendments define task."""
    original = packet.get("original_request")
    if not isinstance(original, str) or not original:
        raise ValueError("RLAR review requires the full original task")
    amendments = packet.get("requirement_amendments", [])
    if not isinstance(amendments, list):
        raise ValueError("RLAR requirement amendments must be a list")
    if not amendments:
        return original
    return original + "\n\nUser-confirmed task amendments:\n" + json.dumps(
        amendments, ensure_ascii=False, indent=2,
    )


def build_rlar_request(packet: dict, *, snapshot_workspace: str,
                       candidate_patch: str, base_commit: str | None) -> dict:
    """Load pinned text deterministically; the adaptation adds only I/O framing."""
    if packet.get("scope") != "overall":
        raise ValueError("RLAR always reviews the complete task with overall scope")
    said = packet.get("claim", "")
    if not isinstance(said, str):
        raise ValueError("RLAR worker claim must be a string")
    text = json.loads((TEMPLATE_DIR / "prompt-texts.json").read_text())
    return {
        "instruction": (TEMPLATE_DIR / "review-notes.SKILL.md").read_text(),
        "review_prompt": text["REVIEW_PROMPT"] + effective_task(packet) + text["SAID"].format(said=said),
        "output_format": "Return only one JSON object matching output_schema.",
        "output_schema": {
            "type": "object",
            "properties": {
                "done": {"type": "boolean", "description": text["field_descriptions"]["done"]},
                "notes": {"type": "string", "description": text["field_descriptions"]["notes"]},
            },
            "required": ["done", "notes"],
            "additionalProperties": False,
        },
        "review_packet": packet,
        "snapshot_workspace": snapshot_workspace,
        "candidate_patch": candidate_patch,
        "base_commit": base_commit,
        "reviewer_mode": RLAR_REVIEWER_MODE,
        "upstream_commit": RLAR_UPSTREAM_COMMIT,
    }
