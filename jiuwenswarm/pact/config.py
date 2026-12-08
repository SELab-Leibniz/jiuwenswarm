# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Explicit PACT run configuration and the model connection for its children.

The worker and the Reviewer each run as one ``jiuwenswarm-process --run-json``
child. ``--run-json`` must be the only argument of that child, so connection
settings cannot be passed on its command line. The packaged ``config.yaml``
already templates ``models.defaults`` as ``${API_BASE}`` / ``${API_KEY}`` /
``${MODEL_NAME}`` / ``${MODEL_PROVIDER}`` / ``${ENDPOINT_PROFILE}``, so the
connection is supplied purely through the child environment and the key never
reaches disk.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import os
from pathlib import Path
from typing import Any

from jiuwenswarm.pact.rlar import (
    LEGACY_REVIEWER_MODE,
    RLAR_UPSTREAM_MODE,
    is_rlar,
    resolve_inspection_evidence,
    validate_reviewer_mode,
)

# DeepSeek's official endpoint, called directly with no proxy in between.
DEEPSEEK_API_BASE = "https://api.deepseek.com"
DEFAULT_MODEL_NAME = "deepseek-flash"
# Where a local run looks for the key when no path is given. An evaluation trial
# never reads a file: it exports API_KEY and deletes its own copy before the
# runner starts, which ``resolve_api_key`` relies on.
DEFAULT_KEY_FILE = Path("~/.config/jiuwenswarm/pact-api-key").expanduser()
# The names the packaged config.yaml substitutes.
API_KEY_ENV = "API_KEY"
API_BASE_ENV = "API_BASE"
MODEL_NAME_ENV = "MODEL_NAME"
MODEL_PROVIDER_ENV = "MODEL_PROVIDER"
ENDPOINT_PROFILE_ENV = "ENDPOINT_PROFILE"
# Dropped from the children so an outer instance cannot redirect them.
_INHERITED_OVERRIDES = ("JIUWENSWARM_CONFIG_DIR", "JIUWENSWARM_DATA_DIR")

# Tools the Reviewer may never hold: it inspects a disposable copy and must not
# edit the candidate. These are jiuwenswarm's own tool names, confirmed against a
# live run; the Claude Code port's Edit/Write names match nothing here and would
# make the policy a silent no-op.
REVIEWER_DENIED_TOOLS = (
    "write_file", "edit_file", "apply_patch", "str_replace",
    "create_file", "delete_file", "move_file",
)


class ConfigError(ValueError):
    """A rejected PACT configuration value."""


def read_api_key(path: Path = DEFAULT_KEY_FILE) -> str:
    """Return the single-line key. The value is never logged or written to disk."""
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ConfigError(f"cannot read the model API key file: {type(error).__name__}") from None
    if not key or len(key.splitlines()) != 1 or any(ch.isspace() for ch in key):
        raise ConfigError("expected a single-line API key file; the value is never printed")
    return key


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelProfile:
    """One connection shared by the worker and the Reviewer."""

    api_base: str = DEEPSEEK_API_BASE
    model_name: str = DEFAULT_MODEL_NAME
    client_provider: str = "OpenAI"
    # DeepSeek's own dialect of the OpenAI protocol; listed in the packaged config.
    endpoint_profile: str = "deepseek"
    timeout_seconds: int = 1800
    verify_ssl: bool = True
    key_file: Path = DEFAULT_KEY_FILE

    def connection_env(self, api_key: str) -> dict[str, str]:
        """The substitutions the packaged config.yaml expects."""
        return {
            API_BASE_ENV: self.api_base,
            API_KEY_ENV: api_key,
            MODEL_NAME_ENV: self.model_name,
            MODEL_PROVIDER_ENV: self.client_provider,
            ENDPOINT_PROFILE_ENV: self.endpoint_profile,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class RunConfig:
    """Everything one PACT run needs, resolved before any child is started."""

    reviewer_mode: str = LEGACY_REVIEWER_MODE
    require_inspection_evidence: bool = False
    profile: ModelProfile = field(default_factory=ModelProfile)
    duration_seconds: float = 3600.0
    reviewer_model_name: str | None = None
    max_rounds: int = 24
    keep_review_dirs: bool = False

    def __post_init__(self) -> None:
        validate_reviewer_mode(self.reviewer_mode)
        # Both RLAR modes record reviews from saved output; gating is unsupported.
        resolve_inspection_evidence(self.reviewer_mode, self.require_inspection_evidence)
        if self.duration_seconds <= 0:
            raise ConfigError("duration_seconds must be positive")
        if self.max_rounds < 1:
            raise ConfigError("max_rounds must be at least 1")

    @property
    def is_rlar(self) -> bool:
        return is_rlar(self.reviewer_mode)

    @property
    def uses_upstream_prompt(self) -> bool:
        """``rlar-upstream-v2`` sends upstream's plain text, not a review packet."""
        return self.reviewer_mode == RLAR_UPSTREAM_MODE

    def reviewer_profile(self) -> ModelProfile:
        if self.reviewer_model_name is None:
            return self.profile
        return replace(self.profile, model_name=self.reviewer_model_name)


def child_environment(profile: ModelProfile, api_key: str, *, role: str) -> dict[str, str]:
    """Build a child environment carrying the connection and the recursion guard.

    ``PACT_ROLE`` marks the child so it can never start its own PACT run. An
    inherited instance or config directory is dropped, so the child resolves the
    packaged configuration and nothing a surrounding shell set.
    """
    if role not in ("worker", "reviewer"):
        raise ConfigError("role must be worker or reviewer")
    env = {k: v for k, v in os.environ.items() if k not in _INHERITED_OVERRIDES}
    env.update(profile.connection_env(api_key))
    env["PACT_ROLE"] = role
    return env
