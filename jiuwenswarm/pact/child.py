# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Run one bounded ``jiuwenswarm-process --run-json`` child and archive it.

This is the jiuwenswarm equivalent of the Claude Code port's ``run_capture`` of
``claude --print``: one process, one Runtime lifecycle, raw output persisted
before anything is parsed. ``--run-json`` must be the child's only argument, so
the model connection is supplied through an isolated ``JIUWENSWARM_CONFIG_DIR``
(see :mod:`jiuwenswarm.pact.config`) rather than on the command line.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

PROCESS_CLEANUP_RESERVE_SECONDS = 5


class ChildError(RuntimeError):
    """The child could not be run, or produced no usable terminal result."""


@dataclass(slots=True)
class ChildRun:
    """One finished child: its archived output and parsed records."""

    command: list[str]
    exit_code: int | None
    timed_out: bool
    elapsed_seconds: float
    events: list[dict] = field(default_factory=list)
    result: dict | None = None
    output_dir: Path | None = None

    @property
    def output_text(self) -> str:
        """The child's closing text: the worker's claim, or the Reviewer's verdict."""
        if not isinstance(self.result, dict):
            return ""
        value = self.result.get("output")
        return value if isinstance(value, str) else ""

    @property
    def output_json(self) -> dict | None:
        """Structured output when the request carried an ``output_schema``."""
        if not isinstance(self.result, dict):
            return None
        value = self.result.get("output_json")
        return value if isinstance(value, dict) else None

    @property
    def succeeded(self) -> bool:
        return (
            not self.timed_out
            and self.exit_code == 0
            and isinstance(self.result, dict)
            and self.result.get("exit_code") == 0
        )

    @property
    def usage(self) -> dict:
        value = self.result.get("usage") if isinstance(self.result, dict) else None
        return value if isinstance(value, dict) else {}


def _stop_group(pgid: int, grace: float = 2.0) -> None:
    """Stop the child's own process group; never the host's."""
    if pgid <= 1 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


# The console script an installed runtime exposes next to its interpreter.
PROCESS_CLI_SCRIPT = "jiuwenswarm-process"


def process_cli_command() -> list[str]:
    """Prefer the installed console script; fall back to the module.

    This is not a cosmetic preference. ``python -m`` puts the child's working
    directory first on ``sys.path``, and that directory is the repository under
    test. A repository with a top-level module named like one the runtime
    imports (``logging.py``, ``json.py``, ``queue.py``, ...) shadows it, and the
    child dies during startup without ever reaching the model, so the worker
    makes no edits and the run yields an empty candidate. The platform's own
    invocation goes through the console script and is unaffected, which would
    make the failure look like a PACT-only defect. ``-P`` gives the fallback the
    same protection wherever the script is absent.
    """
    script = Path(sys.executable).with_name(PROCESS_CLI_SCRIPT)
    if script.is_file() and os.access(script, os.X_OK):
        return [str(script)]
    return [sys.executable, "-P", "-m", "jiuwenswarm.channels.process_cli.main"]


def run_child(
    run_input: dict[str, Any],
    *,
    output_dir: Path,
    env: dict[str, str],
    timeout: float,
    cwd: Path | None = None,
    command: list[str] | None = None,
) -> ChildRun:
    """Write the request, run the child, archive stdout/stderr, parse records.

    Raises :class:`ChildError` only when the process could not be started. A
    non-zero exit or a missing terminal result is reported on the returned
    object so the caller can record the attempt and retry under its own budget.
    """
    if timeout <= PROCESS_CLEANUP_RESERVE_SECONDS:
        raise ChildError("no time remains for a child run after reserving cleanup")
    output_dir.mkdir(parents=True, exist_ok=True)
    request_path = output_dir / "run-input.json"
    request_path.write_text(json.dumps(run_input, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
    argv = (command or process_cli_command()) + ["--run-json", str(request_path)]
    (output_dir / "command.json").write_text(json.dumps(argv, indent=2) + "\n", encoding="utf-8")
    started = time.time()
    timed_out = False
    stdout_path = output_dir / "stdout.jsonl"
    with stdout_path.open("wb") as out, (output_dir / "stderr.log").open("wb") as err:
        try:
            process = subprocess.Popen(argv, cwd=str(cwd) if cwd else None, env=env,
                                       stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       start_new_session=True)
        except OSError as error:
            raise ChildError(f"cannot start the child process: {type(error).__name__}") from None
        try:
            process.communicate(timeout=max(0.1, timeout - PROCESS_CLEANUP_RESERVE_SECONDS))
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop_group(process.pid)
            with contextlib.suppress(Exception):
                process.wait(timeout=3)
        finally:
            _stop_group(process.pid)
            with contextlib.suppress(Exception):
                process.wait(timeout=3)
    events, result = _parse_records(stdout_path)
    run = ChildRun(command=argv, exit_code=process.returncode, timed_out=timed_out,
                   elapsed_seconds=time.time() - started, events=events, result=result,
                   output_dir=output_dir)
    (output_dir / "process.json").write_text(json.dumps({
        "exit_code": run.exit_code, "timed_out": run.timed_out,
        "elapsed_seconds": round(run.elapsed_seconds, 3), "events": len(events),
        "has_result": result is not None,
    }, indent=2) + "\n", encoding="utf-8")
    return run


def _parse_records(path: Path) -> tuple[list[dict], dict | None]:
    """Split the child's JSONL into observation events and the terminal result."""
    events: list[dict] = []
    result: dict | None = None
    if not path.exists():
        return events, result
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        kind = record.get("type")
        if kind == "event":
            events.append(record)
        elif kind == "result":
            result = record  # The last terminal record wins.
    return events, result

