# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# Ported from the LH research branch (pact_core/prompts.py, c7a6938) without semantic changes.

"""Canonical PACT role prompt fragments used by the Long Horizon workers."""

from __future__ import annotations


def build_runtime_handoff_instructions() -> str:
    """Runtime-only reconciliation and optional, non-authoritative observations."""
    return """Inspect the actual current checkout and its public check evidence before
choosing the remaining work. Separate implemented-and-verified requirements,
implemented-but-unverified requirements, and absent or failing behavior. Preserve
useful baseline behavior; a prior summary is not proof of completion.
When user-written tests are missing, derive checks from the original requirements,
public defaults, boundaries and error behavior. Record what was checked and the
observed result; missing tests do not authorize weaker requirements or a fake pass.
Follow recorded user answers that apply to the current requirements. Document
minor assumptions with their basis without turning them into hard acceptance
criteria. For material ambiguity affecting public behavior or compatibility,
record the focused user question and continue independent work; do not claim
the unresolved requirement is satisfied.
Use material=false for minor implementation choices whose evidence supports no
change to required public behavior or compatibility. Use material=true for
unresolved material ambiguity. Do not downgrade or erase an existing unresolved
question; rewording it or changing a model-reported flag is not a User answer.

An optional <pact-handoff> JSON object </pact-handoff> block can preserve observations
and questions. Use existing acceptance criterion IDs; omit sections with no entries:
{"observations":[{"requirement_id":"existing AC id", "implementation":"present",
   "checks":["task_command"], "inspection":"specific files and observed behavior"}],
 "assumptions":[{"requirement_ids":["existing AC id"],
   "assumption":"focused question or interpretation", "basis":"evidence or convention",
   "material":true}]}
implementation is present, absent or unknown. checks refer to actual public check
names; observations cannot assert a programmatic pass. The controller binds them
to its evidence, so you do not need to report checkpoint hashes or revisions.
Missing or malformed optional blocks are diagnostic only.

When the candidate is ready for review, optionally add PACT_REVIEW_READY on its own
line. Omission is valid. This is a scheduling hint; passing public tests or a ready
claim does not establish acceptance or authorize delivery."""


__all__ = ["build_runtime_handoff_instructions"]
