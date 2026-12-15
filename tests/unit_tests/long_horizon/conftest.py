# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Long Horizon tests choose the run language through the build context."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_runtime_language_provider(monkeypatch):
    """Other suites register a process-wide language provider; keep it out of these runs."""
    from jiuwenswarm.common.i18n import translate

    monkeypatch.setattr(translate, "_runtime_language_provider", None)
