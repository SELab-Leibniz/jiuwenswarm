# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""PACT: plan-anchored work gated by an independent reviewer.

Ported from the Claude Code implementation at commit ``88867a8``. Entry points
are the ``--pact`` and ``--pact-rlar`` flags of the Process CLI; see
:mod:`jiuwenswarm.pact.cli`. This package is self-contained and does not depend
on the long-horizon controller or on any vendored PACT Core.
"""

__all__ = ["cli", "config", "controller", "loop", "reviewer"]
