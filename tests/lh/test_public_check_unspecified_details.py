# Copyright (c) 2026 Chrys. All rights reserved.

"""What public-check generation and review are told about details a requirement leaves open.

A check that asserts one representation of an unspecified detail (a unit, a key
format, an ordering, how an empty value looks) verifies the author's own reading
of the task: the candidate and the check then agree with each other and with
nothing else. The instructions keep stated behavior exact and leave open details
open, and the review relaxes such an assertion instead of deleting the check.
"""

from __future__ import annotations

import re

from jiuwenswarm.long_horizon.clarification.verification import (
    PUBLIC_VERIFICATION_INSTRUCTIONS,
    PUBLIC_VERIFICATION_REVIEW_INSTRUCTIONS,
)


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def test_generation_does_not_assert_a_form_the_requirement_leaves_open():
    text = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert "do not pick one form and assert it as if it were required" in text
    assert "do not introduce a conversion or a finer-grained form the requirement does not ask for" in text
    # A choice made while clarifying or planning is not a requirement.
    assert "A choice the clarification or plan made for such a detail is an implementation lead, not a requirement" in text


def test_stated_behavior_and_repository_conventions_stay_exact():
    text = _flat(PUBLIC_VERIFICATION_INSTRUCTIONS)

    assert "Explicitly stated behavior, values, names and negative boundaries stay exact" in text
    assert "A convention the repository already applies to the same kind of value is public evidence and may be asserted" in text
    # The earlier obligations are unchanged: every named variant still needs a real assertion.
    assert "every named variant, positive and negative boundary, and observable outcome must have an actual assertion" in text


def test_review_relaxes_an_unsupported_literal_instead_of_dropping_the_check():
    text = _flat(PUBLIC_VERIFICATION_REVIEW_INSTRUCTIONS)

    assert "Trace every exact expected value in the draft" in text
    assert "a clarification or plan choice alone does not fix it" in text
    assert "relax that assertion to what every permitted form shares instead of deleting the check" in text
    assert "keep every value the requirement does state exact" in text


def test_the_rule_names_no_benchmark_task():
    # The guidance is general; it must not single out a particular task.
    for text in (PUBLIC_VERIFICATION_INSTRUCTIONS, PUBLIC_VERIFICATION_REVIEW_INSTRUCTIONS):
        lowered = text.lower()
        for name in ("kombu", "sqlfmt", "opa", "wasmi", "scc", "kgateway", "deepswe", "ttl", "millisecond"):
            assert not re.search(rf"\b{name}\b", lowered), name
