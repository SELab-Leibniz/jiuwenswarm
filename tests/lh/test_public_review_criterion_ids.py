# Copyright (c) 2026 Chrys. All rights reserved.

"""Public review diagnostics accept every criterion id a Goal Contract accepts.

``PactAcceptanceCriterion.id`` allows up to 120 characters; the diagnostics
pattern used to stop at 64, so a completed criterion with a longer id was
counted as missing (1/2 instead of 2/2) in ``lh.finished.public_review`` and in
the recovery receipt.
"""

from __future__ import annotations

import pytest

from jiuwenswarm.lh.public_review import (
    _PUBLIC_CRITERION_ID,
    PublicReviewProgress,
    _receipt_counts,
    review_diagnostics,
)
from jiuwenswarm.long_horizon.clarification.types import PactAcceptanceCriterion

VALID = ["a" * 64, "a" * 65, "a" * 120, "ac1", "Branch-and_commit.v2", "9"]
INVALID = ["a" * 121, "a b", "a/b", "-a", "", 5, None]


def _model_accepts(value: object) -> bool:
    try:
        PactAcceptanceCriterion(id=value, text="t")
    except ValueError:
        return False
    return True


def _diagnostics_accepts(value: object) -> bool:
    return type(value) is str and _PUBLIC_CRITERION_ID.fullmatch(value) is not None


def _field_constraints() -> tuple[str | None, int | None]:
    pattern = max_length = None
    for item in PactAcceptanceCriterion.model_fields["id"].metadata:
        pattern = getattr(item, "pattern", None) or pattern
        max_length = getattr(item, "max_length", None) or max_length
    return pattern, max_length


def test_the_pattern_is_the_contracts_pattern_and_length():
    pattern, max_length = _field_constraints()

    assert (pattern, max_length) == (r"^[A-Za-z0-9][A-Za-z0-9._-]*$", 120)
    # Same first character and alphabet; the repeat bound is max_length - 1.
    assert _PUBLIC_CRITERION_ID.pattern == r"[A-Za-z0-9][A-Za-z0-9._-]{0," + str(max_length - 1) + r"}\Z"


@pytest.mark.parametrize(
    "value", VALID + INVALID,
    ids=lambda value: f"{len(value)}-chars" if isinstance(value, str) and len(value) > 20 else repr(value),
)
def test_the_diagnostics_accept_exactly_the_ids_the_contract_accepts(value):
    assert _diagnostics_accepts(value) == _model_accepts(value)
    assert _diagnostics_accepts(value) == (value in VALID)


def _progress(long_id: object) -> PublicReviewProgress:
    return PublicReviewProgress(
        started=True,
        completed_criteria=("short-id", long_id),
        required_criteria=("short-id", long_id),
        phase="generation",
        stop_class="evidence_unavailable",
    )


def test_the_diagnostics_take_only_str_ids():
    # The model may coerce bytes in lax mode; the JSONL boundary never does.
    assert not _diagnostics_accepts(b"ac1")


@pytest.mark.parametrize("length", [64, 65, 120])
def test_a_completed_criterion_with_a_long_valid_id_is_counted(length):
    progress = _progress("a" * length)

    diagnostics = review_diagnostics(progress)

    assert (diagnostics["completed_count"], diagnostics["required_count"]) == (2, 2)
    assert _receipt_counts(progress) == (2, 2)


@pytest.mark.parametrize("invalid", ["a" * 121, "a b", "a/b", "-a"], ids=["121-chars", "space", "slash", "leading-dash"])
def test_an_invalid_id_keeps_its_slot_and_is_never_counted_complete(invalid):
    # Unchanged semantics: the invalid slot still counts as required (ordinals do not shift)
    # but can never be a verified completed member.
    progress = _progress(invalid)

    diagnostics = review_diagnostics(progress)

    assert (diagnostics["completed_count"], diagnostics["required_count"]) == (1, 2)
    assert _receipt_counts(progress) == (1, 2)


def test_lh_finished_carries_no_criterion_id_and_the_receipt_keeps_them_as_before():
    long_id = "z" * 120
    progress = _progress(long_id)

    assert long_id not in repr(review_diagnostics(progress))
    # The recovery receipt has always recorded the criterion ids themselves.
    receipt = progress.receipt()
    assert receipt["completed_criteria"] == ["short-id", long_id]
    assert receipt["required_criteria"] == ["short-id", long_id]
