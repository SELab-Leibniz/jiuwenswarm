# Copyright (c) 2026 Chrys. All rights reserved.

"""What public-check generation is told about the delivery a task asks for.

DeepSWE tasks end with "work on this in a new branch from main and commit
everything when you are done", and the goal contract turns that sentence into
its last criterion. The candidate checkout is detached, so the branch name is
not observable; when generation was told to report such evidence unavailable,
every run whose contract kept the sentence stopped at public review with
``public_evidence_unavailable``. The context now names what the checkout does
show for it.
"""

from __future__ import annotations

from jiuwenswarm.long_horizon.clarification.model import JiuwenClarificationModel


def context() -> str:
    return JiuwenClarificationModel.public_check_repository_context.fget(None)


def test_delivery_criteria_are_checked_with_candidate_local_evidence():
    text = context()

    assert "detached candidate checkout" in text
    assert "git merge-base --is-ancestor <id> HEAD" in text
    assert "git status --porcelain --untracked-files=all" in text


def test_a_candidate_equal_to_the_baseline_or_without_a_supplied_id_is_not_failed_by_wording():
    text = context()

    # The frozen ID is supplied only when the snapshot has a Git head, and the
    # candidate may be the frozen commit itself.
    assert "If a frozen baseline commit ID is supplied" in text
    assert "equality is allowed" in text
    assert "Do not require a positive commit count, a nonempty diff, or an attached branch" in text


def test_unavailable_is_not_reported_only_because_head_is_detached():
    text = context()

    assert "If primary branch evidence is explicitly required and unavailable, report unavailable" not in text
    assert "Do not report unavailable solely because HEAD is detached" in text
