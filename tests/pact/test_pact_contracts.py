# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The verdict contracts must match the Claude Code implementation exactly.

The golden corpus holds 1,194 real reviewer terminal outputs (DeepSeek Flash,
Claude Haiku 5.5 and GPT-6 Luna) together with the result the reference parser
at ``88867a8`` produced for each. Point ``PACT_GOLDEN_CORPUS`` at
``golden/verdict-corpus.jsonl`` from the handoff package to run it; the file is
large and lives outside this repository, so the test skips without it.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from jiuwenswarm.pact.rlar import (
    LEGACY_REVIEWER_MODE,
    RLAR_REVIEWER_MODE,
    is_rlar,
    parse_rlar_verdict,
    validate_reviewer_mode,
)
from jiuwenswarm.pact.reviewer import LEGACY_INSTRUCTION, LEGACY_VERDICT_KEYS
from jiuwenswarm.pact.review_budget import (
    GOAL_REVIEW_TIMEOUT_SECONDS,
    OVERALL_REVIEW_TIMEOUT_SECONDS,
    REVIEW_MAX_ATTEMPTS,
)
from jiuwenswarm.pact.verdict_text import extract_single_verdict

CORPUS = os.environ.get("PACT_GOLDEN_CORPUS")
requires_corpus = pytest.mark.skipif(not CORPUS, reason="PACT_GOLDEN_CORPUS is not set")

# Appendix A of the handoff plan. These must never drift.
LEGACY_INSTRUCTION_SHA256 = "6a47dba00d1c4c2c1f33bbfbc33326eec2da419c3c9953a04ef7d7c3b1b9f71b"
PINNED_TEMPLATE_SHA256 = {
    "rlar-init.py": "3e0ecb952626cb068ee790e3a573a154f9a88d923c17bc46ba907176ca9bc5fd",
    "review-notes.SKILL.md": "91a5c680a4eec99c1636096ac0212ca4be84e9a74e5f2db1a87a2b8ff870af55",
    "LICENSE": "a0b6dd5508792b29e0eb6f0db5b361b470e91fd2cab3c613d7adf29658c5424f",
    "prompt-texts.json": "415a5ab991ae9e28db06e536d1cae3757366ceac08a32d8e4a5d545257647345",
}


def rows():
    with Path(CORPUS).open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def parse(mode: str, text: str) -> dict:
    """The port's parse path for a terminal text, by mode."""
    if is_rlar(mode):
        return parse_rlar_verdict(text)
    return extract_single_verdict(text, LEGACY_VERDICT_KEYS)


# ------------------------------------------------------------ pinned material

def test_legacy_instruction_is_verbatim():
    assert hashlib.sha256(LEGACY_INSTRUCTION.encode()).hexdigest() == LEGACY_INSTRUCTION_SHA256
    assert len(LEGACY_INSTRUCTION) == 850


@pytest.mark.parametrize("mode", [RLAR_REVIEWER_MODE, "rlar-upstream-v2"])
def test_pinned_upstream_files_are_unmodified(mode):
    from jiuwenswarm.pact import rlar

    directory = rlar.TEMPLATE_DIR.parent / mode
    for name, digest in PINNED_TEMPLATE_SHA256.items():
        actual = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        assert actual == digest, f"{mode}/{name}"


def test_budget_constants_match_the_reference():
    assert OVERALL_REVIEW_TIMEOUT_SECONDS == 900
    assert GOAL_REVIEW_TIMEOUT_SECONDS == 180
    assert REVIEW_MAX_ATTEMPTS == 2


def test_both_rlar_modes_refuse_the_inspection_gate():
    from jiuwenswarm.pact.rlar import resolve_inspection_evidence

    for mode in (RLAR_REVIEWER_MODE, "rlar-upstream-v2"):
        assert resolve_inspection_evidence(mode, None) is False
        with pytest.raises(ValueError):
            resolve_inspection_evidence(mode, True)
    assert resolve_inspection_evidence(LEGACY_REVIEWER_MODE, None) is True
    assert resolve_inspection_evidence(LEGACY_REVIEWER_MODE, False) is False


def test_unknown_reviewer_mode_is_rejected():
    with pytest.raises(ValueError):
        validate_reviewer_mode("rlar")


# -------------------------------------------------------------- golden corpus

@requires_corpus
def test_corpus_parses_exactly_as_the_reference():
    counts = {"ok": 0, "rejected": 0}
    for row in rows():
        expected = row["expected"]
        try:
            verdict = parse(row["mode"], row["text"])
        except ValueError:
            assert not expected["ok"], f"{row['id']}: reference accepted this, the port rejected it"
            counts["rejected"] += 1
            continue
        assert expected["ok"], f"{row['id']}: reference rejected this, the port accepted it"
        # Compare only the model's own fields; host evidence is added later.
        for key, value in expected["verdict"].items():
            assert verdict[key] == value, f"{row['id']}: field {key} differs"
        counts["ok"] += 1
    assert counts["ok"] == 1183 and counts["rejected"] == 11


@requires_corpus
def test_corpus_rejections_keep_their_failure_class():
    from jiuwenswarm.pact.verdict_text import _container_end  # noqa: F401 - import guard

    seen: dict[str, int] = {}
    for row in rows():
        if row["expected"]["ok"]:
            continue
        with pytest.raises(ValueError) as error:
            parse(row["mode"], row["text"])
        message = str(error.value)
        kind = row["expected"]["failure_class"]
        if kind == "duplicate_key":
            assert "duplicate JSON key" in message
        elif kind == "malformed":
            assert "malformed verdict" in message
        elif kind in ("zero_candidates", "multiple_candidates"):
            assert "exactly one unambiguous top-level verdict" in message
        elif kind == "unterminated":
            assert "unterminated verdict" in message
        seen[kind] = seen.get(kind, 0) + 1
    assert seen == {"malformed": 4, "zero_candidates": 3, "duplicate_key": 3,
                    "multiple_candidates": 1}


@requires_corpus
def test_legacy_semantic_validation_matches_the_reference():
    from jiuwenswarm.pact.controller import Controller

    packet = {"source_fingerprint": "h", "reviewer_mode": LEGACY_REVIEWER_MODE}
    checked = 0
    for row in rows():
        expected = row["expected"]
        if row["mode"] != LEGACY_REVIEWER_MODE or not expected["ok"]:
            continue
        if "legacy_semantic_ok" not in expected:
            continue
        verdict = dict(expected["verdict"], snapshot_hash="h")
        try:
            Controller.validate_verdict(verdict, packet)
            actual = True
        except ValueError:
            actual = False
        assert actual == expected["legacy_semantic_ok"], row["id"]
        checked += 1
    assert checked > 500
