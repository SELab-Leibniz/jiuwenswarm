# Copyright (c) 2026 Chrys. All rights reserved.

"""What public-check generation and review are told about text that a candidate normalizes.

For a criterion about a formatter or normalizing serializer, a check written only
against inputs in one spacing can pass while the same input written another way,
or the formatter's own output fed back in, gives a different result. The
instructions ask for those two properties only where they follow from the task:
rerunning applies when the output is a normalized form the candidate accepts again;
equal output across whitespace variants only when one canonical form is required,
and otherwise the invariant the task states. Literals, indentation-sensitive
syntax and preserved layout are never varied, and no other criterion is affected.
"""

from __future__ import annotations

import re

from jiuwenswarm.long_horizon.clarification.verification import (
    PUBLIC_VERIFICATION_INSTRUCTIONS,
    PUBLIC_VERIFICATION_REVIEW_INSTRUCTIONS,
)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_rerunning_is_checked_only_for_output_the_candidate_accepts_again():
    text = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert (
        "Only when a criterion concerns text the candidate rewrites into a normalized form that it accepts again as input"
        in text
    )
    assert "check that rewriting its own output again leaves it unchanged" in text


def test_whitespace_variants_compare_equal_only_under_a_canonical_form():
    text = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert "compare the outputs for equality only when the requirement or the tool's documented contract calls for one canonical form" in text
    assert "otherwise assert the invariant it does state" in text


def test_literals_indentation_and_preserved_layout_are_never_varied():
    text = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert "Never vary whitespace inside string or other literals, in indentation-sensitive syntax, or in a layout the requirement says to preserve" in text


def test_other_criteria_get_neither_check_and_no_rule_is_added():
    generation = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)
    review = _flat(PUBLIC_VERIFICATION_REVIEW_INSTRUCTIONS)

    assert "Skip both checks for any other criterion; they add no requirement of their own" in generation
    assert "Do not add either check to any other criterion" in review
    assert "compared for equality only where one canonical form is required and otherwise checked against the stated invariant" in review


def test_the_rule_names_no_benchmark_task_or_language_construct():
    for text in (PUBLIC_VERIFICATION_INSTRUCTIONS, PUBLIC_VERIFICATION_REVIEW_INSTRUCTIONS):
        lowered = text.lower()
        for name in ("kombu", "sqlfmt", "wasmi", "kgateway", "deepswe", "create table"):
            assert name not in lowered, name
        # No particular spelling is singled out as the whitespace variant to test.
        assert "in(" not in lowered and "in (" not in lowered
