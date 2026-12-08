# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""``--pact`` and ``--pact-rlar`` entry points.

Both flags are consumed before the ordinary Process CLI parser runs, the same
shape the long-horizon flag uses. ``--pact`` selects the legacy eight-field
verdict; ``--pact-rlar`` selects ``rlar-upstream-v2``, whose Reviewer receives
upstream's plain-text prompt and answers the upstream Review schema.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sys
import time

from jiuwenswarm.pact.config import (
    DEFAULT_KEY_FILE,
    DEEPSEEK_API_BASE,
    DEFAULT_MODEL_NAME,
    ConfigError,
    ModelProfile,
    RunConfig,
)
from jiuwenswarm.pact import run_json
from jiuwenswarm.pact.loop import run_pact
from jiuwenswarm.pact.rlar import LEGACY_REVIEWER_MODE, RLAR_UPSTREAM_MODE

PACT_FLAG = "--pact"
RLAR_FLAG = "--pact-rlar"
FLAGS = (PACT_FLAG, RLAR_FLAG)


class UsageError(ValueError):
    """A rejected invocation. ``str()`` is the message shown to the user."""

    exit_code = 2


def selected_flags(argv: list[str]) -> list[str]:
    """Exact token matches, so ``--pact-rlar`` never counts as ``--pact``."""
    return [flag for flag in FLAGS if flag in argv]


def split_pact_flag(argv: list[str]) -> tuple[str, list[str]]:
    """Return the chosen flag and the remaining arguments.

    Raises when both flags appear, or when the long-horizon flag is combined
    with either: the modes own the whole run and cannot share it.
    """
    chosen = selected_flags(argv)
    if not chosen:
        raise UsageError("no PACT flag was given")
    if len(chosen) > 1:
        raise UsageError(f"{PACT_FLAG} and {RLAR_FLAG} are mutually exclusive")
    if "--lh" in argv:
        raise UsageError(f"{chosen[0]} cannot be combined with --lh")
    remaining = [item for item in argv if item != chosen[0]]
    return chosen[0], remaining


def reviewer_mode_for(flag: str) -> str:
    return RLAR_UPSTREAM_MODE if flag == RLAR_FLAG else LEGACY_REVIEWER_MODE


def build_parser(prog: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, add_help=True)
    parser.add_argument("prompt", nargs="?", help="Task text; alternatively use --task FILE")
    parser.add_argument("--task", type=Path, help="Task description file")
    parser.add_argument("--cwd", "--workdir", dest="workdir", type=Path,
                        help="Git repository to work on; default: .")
    parser.add_argument("--output", type=Path, help="Run directory, outside the repository")
    parser.add_argument("--model", default=DEFAULT_MODEL_NAME, help="Worker model name")
    parser.add_argument("--reviewer-model", help="Reviewer model name; default: same as --model")
    parser.add_argument("--api-base", default=DEEPSEEK_API_BASE)
    parser.add_argument("--api-key-file", type=Path, default=DEFAULT_KEY_FILE)
    parser.add_argument("--budget-seconds", "--timeout", dest="budget_seconds", type=float,
                        default=3600.0)
    parser.add_argument("--max-rounds", type=int, default=24)
    parser.add_argument("--keep-review-dirs", action="store_true",
                        help="Keep each Reviewer's disposable copy for inspection")
    parser.add_argument("--print-result", action="store_true",
                        help="Write the run outcome as JSON to stdout")
    return parser


def resolve(args: argparse.Namespace, flag: str) -> tuple[str, Path, Path, RunConfig]:
    """Turn parsed arguments into the four things a run needs."""
    if args.task is not None:
        try:
            task_text = args.task.read_text(encoding="utf-8")
        except OSError as error:
            raise UsageError(f"cannot read --task: {type(error).__name__}") from None
    elif args.prompt:
        task_text = args.prompt
    else:
        raise UsageError(f"usage: {flag} <task>  |  {flag} --task FILE --cwd REPO")
    if not task_text.strip():
        raise UsageError("the task text is empty")
    workspace = (args.workdir or Path.cwd()).expanduser().resolve()
    if not (workspace / ".git").exists():
        raise UsageError(f"{workspace} is not a Git repository root")
    run_dir = (args.output or Path.cwd() / ".pact-runs" /
               time.strftime("%Y%m%d-%H%M%S")).expanduser().resolve()
    if run_dir == workspace or run_dir.is_relative_to(workspace):
        raise UsageError("--output must be outside the repository")
    profile = ModelProfile(api_base=args.api_base, model_name=args.model,
                           key_file=args.api_key_file.expanduser())
    try:
        config = RunConfig(reviewer_mode=reviewer_mode_for(flag), profile=profile,
                           duration_seconds=args.budget_seconds,
                           reviewer_model_name=args.reviewer_model,
                           max_rounds=args.max_rounds,
                           keep_review_dirs=args.keep_review_dirs)
    except ConfigError as error:
        raise UsageError(str(error)) from None
    return task_text, workspace, run_dir, config


def main(argv: list[str] | None = None, *, prog: str = "jiuwenswarm --pact") -> int:
    """Run one PACT run. ``argv`` must already have the PACT flag removed."""
    raw = list(sys.argv[1:] if argv is None else argv)
    flag = RLAR_FLAG if prog.endswith(RLAR_FLAG) else PACT_FLAG
    parser = build_parser(prog)
    args = parser.parse_args(raw)
    try:
        task_text, workspace, run_dir, config = resolve(args, flag)
    except UsageError as error:
        print(str(error), file=sys.stderr)
        return UsageError.exit_code
    try:
        outcome = run_pact(task_text=task_text, workspace=workspace, run_dir=run_dir,
                           config=config)
    except ConfigError as error:
        print(str(error), file=sys.stderr)
        return 2
    if args.print_result:
        print(json.dumps(outcome.to_dict(), ensure_ascii=False))
    else:
        print(f"PACT {outcome.status}: rounds={outcome.rounds} reviews={outcome.reviews} "
              f"receipt_valid={outcome.receipt_valid}", file=sys.stderr)
        print(f"run directory: {run_dir}", file=sys.stderr)
    if outcome.status == "independently_reviewed":
        return 0
    if outcome.status == "host_error":
        return 1
    return 3


def dispatch(argv: list[str], *, prog_base: str) -> int:
    """Shared entry for the two Process CLI pre-parser branches.

    Two shapes reach here. A person types the flag with a task; the evaluation
    platform appends it to ``--run-json DOC``, because its Harbor adapter builds
    ``jiuwenswarm-run --run-json FILE $JIUWENSWARM_EXTRA_ARGS``. The second shape
    speaks the machine protocol on stdout and is handled by
    :mod:`jiuwenswarm.pact.run_json`.
    """
    try:
        source, rest = run_json.find_run_json(argv)
    except run_json.RunDocumentError as error:
        print(str(error), file=sys.stderr)
        return UsageError.exit_code
    try:
        flag, options = split_pact_flag(rest)
    except UsageError as error:
        if source is not None:
            return run_json.reject(str(error))
        print(str(error), file=sys.stderr)
        return UsageError.exit_code
    if source is not None:
        return run_json.execute(source, options, flag=flag)
    return main(options, prog=f"{prog_base} {flag}")
