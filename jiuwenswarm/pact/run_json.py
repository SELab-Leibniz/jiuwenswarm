# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The evaluation platform's entry: ``--run-json DOC`` beside a PACT flag.

The Harbor adapter runs one trial as

    jiuwenswarm-run --run-json /tmp/jiuwenswarm_run.json [JIUWENSWARM_EXTRA_ARGS]

so a PACT flag arrives next to ``--run-json``, never alone. Filling the
platform's ``JIUWENSWARM_EXTRA_ARGS`` with ``--pact`` or ``--pact-rlar`` is
therefore the whole switch between the arms, and this module is what makes that
true.

The run document belongs to the platform and is honoured rather than
reinterpreted: its ``input`` is the task, its ``workspace`` binds the
repository, and its ``mode``, ``max_turns`` and ``timeout_seconds`` reach the
children. The connection is honoured the same way. A trial exports ``API_KEY``,
``API_BASE`` and ``MODEL_NAME`` into the environment and has no key file at
all, and its seed step prepared the surrounding data dir, so PACT keeps that
instance instead of substituting its own defaults.

stdout stays the machine protocol the platform reads: the children's ``event``
lines are forwarded, then exactly one terminal ``result`` line. The platform
captures the candidate patch from the repository itself, so a run that ends
without a finish receipt still leaves gradeable work behind, and its non-zero
exit code is recorded rather than fatal.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
import uuid

from jiuwenswarm.pact.config import (
    DEFAULT_KEY_FILE,
    ConfigError,
    RunConfig,
    ambient_profile,
)
from jiuwenswarm.pact.loop import run_pact
from jiuwenswarm.pact.rlar import LEGACY_REVIEWER_MODE, RLAR_UPSTREAM_MODE

RUN_JSON_FLAG = "--run-json"
SUPPORTED_SCHEMA = "0.1"
# JiuwenSwarm's own ceiling, as the platform's trial script states it.
MAX_TURNS_CEILING = 1000
DEFAULT_BUDGET_SECONDS = 3600.0
# The document owns these; naming them again on the command line is a mistake
# worth reporting rather than silently resolving one way or the other.
DOCUMENT_OWNED = ("--task", "--cwd", "--workdir", "--timeout")


class RunDocumentError(ValueError):
    """This trial cannot be executed as asked."""


def find_run_json(argv: list[str]) -> tuple[str | None, list[str]]:
    """Split ``--run-json DOC`` (or ``--run-json=DOC``) out of the arguments."""
    source: str | None = None
    rest: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == RUN_JSON_FLAG:
            if index + 1 >= len(argv):
                raise RunDocumentError(f"{RUN_JSON_FLAG} needs a file path")
            source = argv[index + 1]
            index += 2
            continue
        if item.startswith(RUN_JSON_FLAG + "="):
            source = item.split("=", 1)[1]
            index += 1
            continue
        rest.append(item)
        index += 1
    return source, rest


def read_document(source: str) -> dict[str, Any]:
    """Load and check the platform's run document."""
    try:
        raw = Path(source).read_text(encoding="utf-8")
    except OSError as error:
        raise RunDocumentError(f"cannot read {source}: {type(error).__name__}") from None
    try:
        document = json.loads(raw)
    except ValueError as error:
        raise RunDocumentError(f"{source} is not valid JSON: {error}") from None
    if not isinstance(document, dict):
        raise RunDocumentError("the run document must be a JSON object")
    version = document.get("schema_version", SUPPORTED_SCHEMA)
    if version != SUPPORTED_SCHEMA:
        raise RunDocumentError(f"unsupported schema_version {version!r}")
    if document.get("type") not in (None, "run"):
        raise RunDocumentError(f"unsupported document type {document.get('type')!r}")
    task = document.get("input")
    if not isinstance(task, str) or not task.strip():
        raise RunDocumentError("the run document needs a nonempty input")
    return document


def document_workspace(document: dict[str, Any]) -> tuple[Path, dict[str, Any] | None]:
    """The repository to work in, and which keys the document bound it with."""
    binding = document.get("workspace")
    if binding is None:
        return Path.cwd().resolve(), None
    if not isinstance(binding, dict):
        raise RunDocumentError("workspace must be an object")
    cwd = binding.get("cwd")
    if cwd is not None and not isinstance(cwd, str):
        raise RunDocumentError("workspace.cwd must be a path")
    workspace = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    return workspace, dict(binding)


def document_turns(document: dict[str, Any]) -> int | None:
    value = document.get("max_turns")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise RunDocumentError("max_turns must be a positive integer")
    if value > MAX_TURNS_CEILING:
        raise RunDocumentError(f"max_turns={value} is over JiuwenSwarm's {MAX_TURNS_CEILING}")
    return value


def document_timeout(document: dict[str, Any]) -> float | None:
    value = document.get("timeout_seconds")
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        raise RunDocumentError("timeout_seconds must be a positive number")
    return float(value)


class _Parser(argparse.ArgumentParser):
    """An argparse that reports instead of exiting: the platform needs a result."""

    def error(self, message: str):  # noqa: ANN201 - argparse's own signature
        raise RunDocumentError(message)

    def exit(self, status: int = 0, message: str | None = None):  # noqa: ANN201
        raise RunDocumentError(message or f"argument parsing stopped with status {status}")


def build_options_parser(prog: str) -> argparse.ArgumentParser:
    """Only the knobs that still make sense when a run document is present."""
    parser = _Parser(prog=prog, add_help=False)
    parser.add_argument("--model", help="Worker model; default: the trial's MODEL_NAME")
    parser.add_argument("--reviewer-model", help="Reviewer model; default: same as the worker")
    parser.add_argument("--api-base", help="Model endpoint; default: the trial's API_BASE")
    parser.add_argument("--api-key-file", type=Path, default=DEFAULT_KEY_FILE,
                        help="Only used when the trial exports no API_KEY")
    parser.add_argument("--budget-seconds", type=float,
                        help="PACT budget; default: the document's timeout_seconds")
    parser.add_argument("--max-rounds", type=int, default=24, help="Worker/review rounds")
    parser.add_argument("--output", type=Path, help="Run directory, outside the repository")
    parser.add_argument("--keep-review-dirs", action="store_true")
    return parser


def parse_options(pact_argv: list[str], *, prog: str) -> argparse.Namespace:
    named = [item for item in pact_argv if item.split("=", 1)[0] in DOCUMENT_OWNED]
    if named:
        raise RunDocumentError(
            f"the run document already carries the task, the workspace and the timeout; "
            f"drop {' '.join(sorted(set(named)))}")
    return build_options_parser(prog).parse_args(pact_argv)


class ProtocolWriter:
    """Forward child events, then close with exactly one terminal result."""

    def __init__(self, stream: Any, request_id: str):
        self._stream = stream
        self.request_id = request_id
        self.sequence = 0
        self.closed = False

    def event(self, record: dict) -> None:
        self._write({**record, "type": "event"})

    def result(self, **fields: Any) -> None:
        if self.closed:  # One terminal record per run; the platform reads the last.
            raise RuntimeError("the result line was already written")
        self.closed = True
        self._write({"schema_version": SUPPORTED_SCHEMA, "type": "result", **fields})

    def _write(self, record: dict) -> None:
        self.sequence += 1
        record["sequence"] = self.sequence
        record.setdefault("request_id", self.request_id)
        self._stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._stream.flush()


def build_config(document: dict[str, Any], options: argparse.Namespace, *, flag: str,
                 template: dict[str, Any] | None) -> RunConfig:
    """One run configuration from the document, the environment and the flags."""
    profile = replace(ambient_profile(model_name=options.model, api_base=options.api_base),
                      key_file=options.api_key_file.expanduser())
    budget = options.budget_seconds or document_timeout(document) or DEFAULT_BUDGET_SECONDS
    return RunConfig(
        reviewer_mode=RLAR_UPSTREAM_MODE if flag == "--pact-rlar" else LEGACY_REVIEWER_MODE,
        profile=profile,
        duration_seconds=budget,
        reviewer_model_name=options.reviewer_model,
        max_rounds=options.max_rounds,
        keep_review_dirs=options.keep_review_dirs,
        preserve_instance=True,
        child_max_turns=document_turns(document),
        worker_mode=document.get("mode") if isinstance(document.get("mode"), str) else None,
        workspace_template=template,
    )


def reject(message: str, *, stream: Any = None) -> int:
    """Report a rejected invocation on the protocol, not only on stderr.

    The platform's report reads the terminal line's ``error``; a trial that
    fails because its ``JIUWENSWARM_EXTRA_ARGS`` was mistyped should say so
    there rather than leaving an empty row and a stderr file.
    """
    ProtocolWriter(stream if stream is not None else sys.stdout,
                   str(uuid.uuid4())).result(
        status="failed", exit_code=2, output="",
        error={"code": "INVALID_ARGUMENTS", "message": message}, usage={})
    return 2


def execute(source: str, pact_argv: list[str], *, flag: str, stream: Any = None,
            command: list[str] | None = None) -> int:
    """Run one platform trial under PACT and report it on the machine protocol."""
    writer = ProtocolWriter(stream if stream is not None else sys.stdout, str(uuid.uuid4()))
    started = time.time()
    try:
        document = read_document(source)
        workspace, template = document_workspace(document)
        if not (workspace / ".git").exists():
            raise RunDocumentError(f"{workspace} is not a Git repository root")
        options = parse_options(pact_argv, prog=f"jiuwenswarm-run {RUN_JSON_FLAG} ... {flag}")
        config = build_config(document, options, flag=flag, template=template)
    except (RunDocumentError, ConfigError) as error:
        writer.result(status="failed", exit_code=2, output="",
                      error={"code": "INVALID_INPUT", "message": str(error)}, usage={})
        return 2

    run_dir = (options.output.expanduser().resolve() if options.output
               else Path(tempfile.mkdtemp(prefix="pact-run-")))
    try:
        outcome = run_pact(task_text=document["input"], workspace=workspace, run_dir=run_dir,
                           config=config, command=command, event_sink=writer.event)
    except ConfigError as error:
        writer.result(status="failed", exit_code=2, output="",
                      error={"code": "INVALID_CONFIG", "message": str(error)}, usage={})
        return 2
    except Exception as error:  # noqa: BLE001 - the platform must get one result line
        writer.result(status="failed", exit_code=1, output="",
                      error={"code": "PACT_HOST_ERROR",
                             "message": f"{type(error).__name__}: {error}"}, usage={})
        return 1

    status, exit_code = terminal_status(outcome)
    error = None if exit_code == 0 else {
        "code": "PACT_" + (outcome.stop_reason or outcome.status or "unfinished").upper(),
        "message": outcome.error or f"PACT ended as {outcome.status} with no finish receipt",
    }
    writer.result(
        status=status, exit_code=exit_code,
        output=outcome.reviewer_completion_notes or "", error=error, usage=outcome.usage,
        pact={"reviewer_mode": config.reviewer_mode, "rounds": outcome.rounds,
              "reviews": outcome.reviews, "receipt_valid": outcome.receipt_valid,
              "status": outcome.status, "stop_reason": outcome.stop_reason,
              "model": config.profile.model_name, "run_dir": str(run_dir),
              "elapsed_seconds": round(time.time() - started, 1)})
    return exit_code


def terminal_status(outcome: Any) -> tuple[str, int]:
    """Map a PACT outcome onto the platform's status and exit-code vocabulary."""
    if outcome.status == "independently_reviewed":
        return "completed", 0
    if outcome.status in ("worker_timeout", "timed_out", "review_deadline_exhausted"):
        return "timed_out", 124
    if outcome.status == "host_error":
        return "failed", 1
    return "failed", 3
