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


def resolve_api_key(profile: ModelProfile, *, allow_environment: bool = False) -> str:
    """The key the children will use, preferring the surrounding environment.

    A trial on the evaluation platform has no key file to read: its run shell
    loads a private file, exports the value as ``API_KEY`` and deletes the file
    before the runner starts. Reading a path there would fail the run before the
    model is ever called, so in that mode the ambient value wins and the key
    file is only the local fallback.
    """
    if allow_environment:
        ambient = os.environ.get(API_KEY_ENV, "").strip()
        if ambient:
            return ambient
    return read_api_key(profile.key_file)


def ambient_profile(*, model_name: str | None = None, api_base: str | None = None) -> ModelProfile:
    """The connection the surrounding environment already describes.

    The evaluation platform chooses the endpoint and the model for the whole
    campaign and exports them as ``API_BASE`` / ``MODEL_NAME`` /
    ``MODEL_PROVIDER`` / ``ENDPOINT_PROFILE``. PACT must not silently substitute
    its own defaults there, or the arm would be scored against another model.
    An explicit argument still wins over the environment.
    """
    chosen: dict[str, Any] = {}
    for key, env_name in (("api_base", API_BASE_ENV), ("model_name", MODEL_NAME_ENV),
                          ("client_provider", MODEL_PROVIDER_ENV),
                          ("endpoint_profile", ENDPOINT_PROFILE_ENV)):
        value = os.environ.get(env_name, "").strip()
        if value:
            chosen[key] = value
    if api_base:
        chosen["api_base"] = api_base
    if model_name:
        chosen["model_name"] = model_name
    return ModelProfile(**chosen)


def workspace_binding(path: Path, *, template: dict[str, Any] | None = None) -> dict[str, Any]:
    """A run document's ``workspace``, rebound to ``path``.

    The platform binds its repository three ways (``cwd``, ``project_dir``,
    ``trusted_dirs``). The Reviewer needs the same shape for its disposable
    copy, never the worker's repository, so the keys are copied and the paths
    are not.
    """
    binding: dict[str, Any] = {"cwd": str(path)}
    if not template:
        return binding
    if template.get("project_dir"):
        binding["project_dir"] = str(path)
    if template.get("trusted_dirs"):
        binding["trusted_dirs"] = [str(path)]
    return binding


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
    # Keep the surrounding JiuwenSwarm instance instead of dropping it. A trial
    # runs against a data dir its own seed step prepared (full access, file
    # guard off); dropping that would send every child to an unseeded instance.
    preserve_instance: bool = False
    # The run document's turn limit, applied to every child.
    child_max_turns: int | None = None
    # The run document's agent mode, applied to the worker. The Reviewer keeps
    # the default mode, because it must be able to inspect and run checks.
    worker_mode: str | None = None
    # Which workspace keys the run document bound; see ``workspace_binding``.
    workspace_template: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        validate_reviewer_mode(self.reviewer_mode)
        # Both RLAR modes record reviews from saved output; gating is unsupported.
        resolve_inspection_evidence(self.reviewer_mode, self.require_inspection_evidence)
        if self.duration_seconds <= 0:
            raise ConfigError("duration_seconds must be positive")
        if self.max_rounds < 1:
            raise ConfigError("max_rounds must be at least 1")
        if self.child_max_turns is not None and self.child_max_turns < 1:
            raise ConfigError("child_max_turns must be at least 1")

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


def child_environment(profile: ModelProfile, api_key: str, *, role: str,
                      preserve_instance: bool = False) -> dict[str, str]:
    """Build a child environment carrying the connection and the recursion guard.

    ``PACT_ROLE`` marks the child so it can never start its own PACT run. By
    default an inherited instance or config directory is dropped, so the child
    resolves the packaged configuration and nothing a surrounding shell set.

    ``preserve_instance`` keeps both, for the one case where the surrounding
    instance is the intended one: inside an evaluation trial, whose seed step
    prepared that data dir with full access and the file guard off.
    """
    if role not in ("worker", "reviewer"):
        raise ConfigError("role must be worker or reviewer")
    dropped: tuple[str, ...] = () if preserve_instance else _INHERITED_OVERRIDES
    env = {k: v for k, v in os.environ.items() if k not in dropped}
    env.update(profile.connection_env(api_key))
    env["PACT_ROLE"] = role
    return env
