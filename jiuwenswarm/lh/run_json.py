"""``jiuwenswarm-process --run-json FILE --lh [LH options]``.

The run JSON keeps its usual role (task text, workspace, timeout); the extra
CLI arguments after ``--lh`` configure the long-horizon controller. Output
follows the machine protocol: JSONL ``event`` records, then exactly one
``result`` record with the summed usage of every native worker call.

The controller works in a private copy of the workspace, so its ``.pact``
ledger and role worktrees never appear in the caller's repository. Only the
exported candidate patch is applied back to the original workspace.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from typing import Any

from jiuwenswarm.channels.process_cli.machine_io import (
    MachineInputError,
    OneShotWriter,
    read_run_input,
)
from jiuwenswarm.channels.process_cli.protocol import (
    OneShotRunResult,
    RunStatus,
    RuntimeErrorInfo,
)

from .checkpoint_guard import sanitize_controller_memory_diagnostic
from .dependency_environment import (
    BASIS_IMAGE_TREE,
    BASIS_TRACKED_LOCK,
    CAPTURE_SCHEMA,
    LAYOUT_LABELS,
    DependencyIntegrityError,
    LayoutDecision,
    capture_dependency_input,
    descriptor_cleanup_available,
    unsupported_dependency_layout,
)
from .partial_review_feedback import sanitize_projection
from .public_review_export import export_public_review
from .publication import apply_candidate, caller_tracked, git_env
from .public_review import sanitize_review_diagnostics
from .research_export import emit, recording
from .runtime_error_diagnostics import sanitize_runtime_error_category

LH_EVENT_ENABLED = "lh.enabled"
LH_EVENT_FINISHED = "lh.finished"
LH_EVENT_ROUTED = "lh.routed"
# ``off`` switches the dependency preflight routing off (to measure LH alone).
ROUTING_SWITCH_ENV = "JIUWENSWARM_LH_ROUTING"
# The ordinary run's cleanup runs after its main deadline: at most seven
# bounded steps of five seconds (``machine.SHUTDOWN_TIMEOUT_SECONDS``).
ORDINARY_CLEANUP_RESERVE_SECONDS = 35.0
_CLOSED_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_REVISION = re.compile(r"[0-9a-f]{7,64}\Z")
SUPPORTED_MODES = (None, "agent.code.normal")
HOST_DEADLINE_ENV = "JIUWENSWARM_HOST_DEADLINE_UNIX"
# ``datetime`` only represents years 1..9999. A larger epoch (for example a
# millisecond value) is not a deadline this process can observe, so reject it
# instead of letting conversion or "now" arithmetic silently move the cap.
_MAX_HOST_DEADLINE_UNIX = 253402300799.0  # 9999-12-31T23:59:59Z
# The run JSON already names the task and its workspace.
_RESERVED = ("prompt", "task", "workdir")
_USAGE_KEYS = ("input_tokens", "output_tokens", "total_tokens", "cache_tokens", "model_calls")


class LHArgumentError(MachineInputError):
    code = "INVALID_ARGUMENTS"


class LHCombinationError(MachineInputError):
    code = "UNSUPPORTED_COMBINATION"


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise LHArgumentError(f"--lh: {message}")


def find_run_json(argv: list[str]) -> tuple[str | None, list[str]]:
    """Split ``--run-json VALUE`` / ``--run-json=VALUE`` out of ``argv``."""
    rest: list[str] = []
    source: str | None = None
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--run-json" and index + 1 < len(argv):
            source = argv[index + 1]
            index += 2
            continue
        if value.startswith("--run-json="):
            source = value.split("=", 1)[1]
        else:
            rest.append(value)
        index += 1
    return source, rest


def parse_lh_arguments(argv: list[str]) -> argparse.Namespace:
    from .cli import build_parser

    template = build_parser("jiuwenswarm-process --run-json FILE --lh")
    parser = _Parser(prog=template.prog, add_help=False)
    for action in template._actions:  # noqa: SLF001 - reuse the one LH option table
        if action.dest in ("help",):
            continue
        parser._add_action(action)  # noqa: SLF001
    # Deliberately run-json-only: the direct ``--lh`` parser keeps rejecting it
    # so Beacon can add one extra CLI string without changing long-lived runs.
    parser.add_argument(
        "--host-timeout-seconds",
        type=float,
        help="run-json only: finite positive wall-clock limit measured from this process entry",
    )
    # The parser itself records presence. Scanning raw argv would miss an
    # accepted abbreviation such as ``--clarification-budget-rat``. Only this
    # run-json parser gets the sentinel default; the direct CLI keeps 0.20.
    parser.set_defaults(clarification_budget_ratio=None)
    parser.add_argument(
        "--lh-debug", "--debug", dest="lh_debug", action="store_true",
        help="Archive bounded research evidence under --lh-diagnostics-dir (default /logs/agent).",
    )
    options = parser.parse_args(argv)
    if options.lh_debug and not {"--lh-debug", "--debug"}.intersection(argv):
        raise LHArgumentError("spell --lh-debug in full to enable research evidence")
    ratio = options.clarification_budget_ratio
    options.clarification_budget_ratio_explicit = ratio is not None
    if ratio is None:
        options.clarification_budget_ratio = 0.20
    # Hosted provenance is set by run_lh_document only after the deadline
    # resolver proves a real host ceiling exists. Direct/legacy callers stay
    # unhosted even when they pass an unrelated --host-timeout-seconds.
    options.hosted_run_json = False
    given = [name for name in _RESERVED if getattr(options, name) is not None]
    if given:
        raise LHArgumentError(
            "--run-json supplies the task and workspace; remove " + ", ".join(f"--{n}" for n in given)
        )
    return options


def _validate_run_input(run_input: Any) -> None:
    unsupported = {
        "mode": run_input.mode not in SUPPORTED_MODES,
        "session_id": run_input.session_id is not None,
        "model": run_input.model is not None,
        "output_schema": run_input.output_schema is not None,
        "host_tools": bool(run_input.host_tools),
    }
    names = [name for name, bad in unsupported.items() if bad]
    if names:
        raise LHCombinationError(
            "--lh supports only a new agent.code.normal run; unsupported fields: " + ", ".join(names),
            request_id=run_input.request_id,
        )


@dataclass(frozen=True, slots=True)
class DeadlineBudget:
    """The effective controller budget and its independent delivery ceiling."""

    seconds: float
    started_at_unix: float
    deadline_unix: float
    source: str
    hard_deadline_unix: float | None
    hard_deadline_source: str | None
    host_deadline_unix: float | None
    publication_deadline_unix: float
    publish_reserve_seconds: float | None
    # The caller/default model deadline before any host clipping; an ordinary
    # run routed from this request keeps it (``origin + model budget``).
    model_deadline_unix: float | None = None

    @property
    def host_ceiling(self) -> bool:
        return self.host_deadline_unix is not None


def _positive_finite(value: Any, label: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise LHArgumentError(f"{label} must be a positive finite number")
    return float(value)


def read_host_deadline() -> float | None:
    """Read the host's absolute wall-clock deadline, rejecting unsafe values.

    An explicitly present but empty value is invalid: a host that configured
    the variable must not silently fall back to another budget source.
    """
    raw = os.environ.get(HOST_DEADLINE_ENV)
    if raw is None:
        return None
    try:
        value = float(raw.strip())
    except (AttributeError, TypeError, ValueError):
        raise LHArgumentError(
            f"{HOST_DEADLINE_ENV} must be a positive finite Unix epoch"
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise LHArgumentError(f"{HOST_DEADLINE_ENV} must be a positive finite Unix epoch")
    if value > _MAX_HOST_DEADLINE_UNIX:
        raise LHArgumentError(
            f"{HOST_DEADLINE_ENV} must be a standard Unix epoch representable as UTC"
        )
    try:
        datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise LHArgumentError(
            f"{HOST_DEADLINE_ENV} must be a positive finite representable Unix epoch"
        ) from None
    return value


def resolve_deadline_budget(options: argparse.Namespace, run_input: Any, entry: float) -> DeadlineBudget:
    """Separate the controller/model budget from the delivery hard ceiling.

    The run-json-only relative host timeout and the absolute host epoch are
    always hard bounds. Without either host bound, the run-JSON timeout is the
    controller budget when no explicit CLI model budget was supplied and the
    accepted-publication clock, but it is not a hard partial-publication cap:
    a sealed partial export may still be applied after a late controller
    return. Under an explicit host bound, an earlier run-JSON timeout is
    authoritative as a hard bound for both accepted and partial publication.
    Hard bounds are measured independently of ``--budget-started-at-unix``.
    The controller budget is the caller/default model budget, shortened only
    when a hard bound (or, for an explicit host ceiling, the delivery reserve
    inside it) would otherwise be exceeded.
    """
    from .cli import default_budget_seconds

    host_timeout = getattr(options, "host_timeout_seconds", None)
    host_timeout = (
        None if host_timeout is None else _positive_finite(host_timeout, "--host-timeout-seconds")
    )
    host_epoch = read_host_deadline()
    run_timeout = (
        None
        if run_input.timeout_seconds is None
        else _positive_finite(run_input.timeout_seconds, "run input timeout_seconds")
    )
    caller_budget = (
        None if options.budget_seconds is None else _positive_finite(options.budget_seconds, "--budget-seconds")
    )
    caller_origin = (
        None
        if options.budget_started_at_unix is None
        else _positive_finite(options.budget_started_at_unix, "--budget-started-at-unix")
    )
    if getattr(options, "deadline_only_turns", False) and caller_budget is None and run_timeout is None:
        # At d6604e84 this mode worked with an explicit CLI or run-JSON
        # duration because the entry time supplied a missing origin. Neither a
        # lone host option nor a workflow default is such an opt-in.
        raise LHArgumentError(
            "--deadline-only-turns requires an explicitly supplied --budget-seconds "
            "or run input timeout_seconds"
        )

    origin = entry if caller_origin is None else min(caller_origin, entry)
    if caller_budget is not None:
        model_seconds = caller_budget
        model_source = "cli_budget"
    elif run_timeout is not None:
        # Preserve the run-JSON priority contract: when the JSON duration is
        # the only supplied duration it sets the controller budget, even when
        # it is longer than the benchmark workflow's implicit default.
        model_seconds = run_timeout
        model_source = "run_input_timeout"
    else:
        model_seconds = default_budget_seconds(options.workflow)
        model_source = "workflow_default"
    model_deadline = origin + model_seconds
    if not math.isfinite(model_deadline):
        raise LHArgumentError("effective LH budget must be finite")

    host_limits = []
    if host_timeout is not None:
        host_limits.append((entry + host_timeout, "host_timeout"))
    if host_epoch is not None:
        host_limits.append((host_epoch, "host_deadline"))
    host_deadline = min(host_limits, key=lambda item: item[0])[0] if host_limits else None
    hard_limits = list(host_limits)
    if run_timeout is not None and host_limits:
        # Without a host contract the JSON timeout remains the historical
        # controller budget and accepted-publication clock; it must not turn
        # into a hard partial-publication cap. A host makes an earlier JSON
        # timeout authoritative for both accepted and partial delivery.
        hard_limits.append((entry + run_timeout, "run_input_timeout"))
    hard_deadline, hard_source = (
        min(hard_limits, key=lambda item: item[0]) if hard_limits else (None, None)
    )
    if hard_deadline is not None and not math.isfinite(hard_deadline):
        raise LHArgumentError("effective LH deadline must be finite")

    now = time.time()
    if hard_deadline is not None and hard_deadline <= now:
        raise LHArgumentError(f"LH deadline expired before startup ({hard_source})")
    if model_deadline <= now:
        raise LHArgumentError(f"LH budget expired before startup ({model_source})")

    # Keep a real publication window after the controller's finish deadline.
    # Only an explicit host ceiling needs this adapter-level reserve; the
    # unhosted JSON/default paths retain their prior exact budgets.
    reserve = None
    controller_limit = hard_deadline
    if host_deadline is not None:
        from .controller import finish_grace_seconds

        host_seconds = hard_deadline - entry
        if not math.isfinite(host_seconds) or host_seconds <= 0:
            raise LHArgumentError("effective LH deadline must be positive and finite")
        reserve = finish_grace_seconds(host_seconds)
        controller_limit = hard_deadline - reserve

    if controller_limit is not None and model_deadline > controller_limit:
        deadline = controller_limit
        effective_origin = entry
        source = hard_source or model_source
        # Clipping uses the real absolute cutoff, which may differ from the
        # nominal duration by the epoch's floating-point granularity.
        seconds = deadline - effective_origin
    else:
        deadline = model_deadline
        effective_origin = origin
        source = model_source
        # Keep the caller's exact duration instead of re-deriving it through a
        # large Unix epoch, which can perturb values such as 9000.1.
        seconds = model_seconds
    if not math.isfinite(seconds) or seconds <= 0:
        raise LHArgumentError("effective LH budget must be positive and finite")
    if deadline <= now:
        raise LHArgumentError(f"LH deadline expired before startup ({source})")

    # Publication receives the full end-to-end window whenever the controller
    # cutoff is the host reserve (``min(model, hard - reserve)``) rather than
    # the model. A genuinely shorter explicit model window keeps its own
    # cutoff. The accepted/partial split is left to apply_candidate, which also
    # receives the hard ceiling separately.
    explicit_model = caller_budget is not None or run_timeout is not None
    if hard_deadline is not None and (
        not explicit_model
        or (controller_limit is not None and model_deadline >= controller_limit)
    ):
        publication_deadline = hard_deadline
    else:
        publication_deadline = model_deadline
    return DeadlineBudget(
        seconds=seconds,
        started_at_unix=effective_origin,
        deadline_unix=deadline,
        source=source,
        hard_deadline_unix=hard_deadline,
        hard_deadline_source=hard_source,
        host_deadline_unix=host_deadline,
        publication_deadline_unix=publication_deadline,
        publish_reserve_seconds=reserve,
        model_deadline_unix=model_deadline,
    )


def ensure_deadline_not_expired(budget: DeadlineBudget) -> None:
    """Recheck after arena setup, before any controller or model work starts."""
    now = time.time()
    if budget.deadline_unix <= now:
        raise LHArgumentError(f"LH deadline expired during startup ({budget.source})")
    if budget.hard_deadline_unix is not None and budget.hard_deadline_unix <= now:
        raise LHArgumentError(
            f"LH hard deadline expired during startup ({budget.hard_deadline_source})"
        )


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.name=jiuwenswarm-lh", "-c", "user.email=lh@localhost", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        env=git_env(),
        text=True,
    )


def prepare_arena(source: Path, arena: Path) -> Path:
    """Copy ``source`` without its ``.git`` into a fresh single-commit repository."""
    work = arena / "source"
    shutil.copytree(source, work, symlinks=True, ignore=shutil.ignore_patterns(".git", ".pact"))
    _git(work, "init", "-q")
    _git(work, "add", "-A")
    # The fresh index cannot infer files force-added despite .gitignore.
    ignored = []
    for name in caller_tracked(source, ignored_only=True):
        relative = Path(os.fsdecode(name))
        path = work / relative
        if ".pact" not in relative.parts and (path.is_symlink() or path.is_file()):
            ignored.append(name)
    if ignored:
        subprocess.run(
            ["git", "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"],
            cwd=work, env=git_env(), input=b"\0".join(ignored) + b"\0", capture_output=True, check=True,
        )
    _git(work, "commit", "-q", "--allow-empty", "--no-verify", "-m", "S0")
    return work


def collect_usage(output: Path) -> dict[str, int | float]:
    """Sum the per-call ``usage.json`` written by every native worker call."""
    total: dict[str, int | float] = {}
    for path in sorted(output.rglob("usage.json")):
        try:
            usage = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total[key] = total.get(key, 0) + value
    return total


def _event(writer: OneShotWriter, event_type: str, payload: dict[str, Any]) -> None:
    from jiuwenswarm.runtime.events import RuntimeEvent

    writer.write_event(
        RuntimeEvent(
            request_id=writer.request_id,
            channel_id="process_cli",
            session_id=writer.session_id,
            payload={"event_type": event_type, **payload},
        )
    )


def _clock_payload(budget: DeadlineBudget) -> dict[str, Any]:
    """Return new clock fields only for an explicitly hosted entry."""
    hard = budget.hard_deadline_unix
    host = budget.host_deadline_unix
    reserve = budget.publish_reserve_seconds
    if not budget.host_ceiling or hard is None or host is None or reserve is None:
        return {}
    return {
        "budget_source": budget.source,
        "deadline_unix": round(budget.deadline_unix, 3),
        "hard_deadline_unix": round(hard, 3),
        "hard_deadline_source": budget.hard_deadline_source,
        "host_deadline_unix": round(host, 3),
        "publish_reserve_seconds": round(reserve, 3),
    }


def _capture_basis(options: argparse.Namespace) -> str:
    """The capture basis ``--dependency-parity`` selects: the image's tree, or the tracked lock (default)."""
    return BASIS_IMAGE_TREE if getattr(options, "dependency_parity", "lock") == "verifier" else BASIS_TRACKED_LOCK


def _capture_hosted_dependencies(
    options: argparse.Namespace, scratch_path: Path, budget: DeadlineBudget, *, image_root: Path | None = None
) -> dict[str, object] | None:
    """Detach ignored pnpm roots from the disposable arena before Core starts.

    Only the approved hosted native suite opts in.  Benchmark, ordinary direct
    ``--lh``, unhosted run-json and the explicit opt-out keep their original
    behavior and produce no capture record (``None``). An ``empty`` record (no
    ``node_modules``) is returned as it is, for the observation; the caller
    hands only a non-empty record to the controller. ``image_root`` is the
    caller's workspace the arena was copied from: the image's absolute links
    name places in it.
    """
    if (
        bool(getattr(options, "no_dependency_materialization", False))
        or getattr(options, "workflow", "") != "suite"
        or not bool(getattr(options, "hosted_run_json", False))
        or not descriptor_cleanup_available()
    ):
        return None
    try:
        capture = capture_dependency_input(
            options.workdir,
            scratch_path / "dependency-input",
            max_total_bytes=options.snapshot_max_total_bytes,
            deadline=budget.deadline_unix,
            basis=_capture_basis(options),
            image_root=image_root,
        )
    except DependencyIntegrityError:
        # The arena could not be restored after a partial move.  Starting Core
        # from that partial tree would silently lose source, so fail the run.
        raise
    except Exception as exc:  # The feature is optional; never fail the run here.
        return {
            "schema": CAPTURE_SCHEMA,
            "status": "skipped",
            "reason": f"dependency capture failed: {exc}"[:500],
            "reason_code": "capture_failed",
            "input_dir": None,
            "roots": [],
            "identity": {},
        }
    return capture


def _prepare_hosted_arena(
    options: argparse.Namespace, target: Path, scratch_path: Path, budget: DeadlineBudget
) -> dict[str, object] | None:
    """Copy the caller's workspace ``target`` into the arena, which becomes ``options.workdir``, and capture it.

    The capture learns where the arena came from (``image_root``): the image's
    absolute links still name places in the caller's workspace.
    """
    options.workdir = prepare_arena(target, scratch_path)
    return _capture_hosted_dependencies(options, scratch_path, budget, image_root=target)


def _closed_code(value: object) -> str | None:
    """A reason code as a closed label: a fixed identifier, or ``other``."""
    if value is None:
        return None
    return value if isinstance(value, str) and _CLOSED_CODE.fullmatch(value) else "other"


def dependency_capture_observation(
    options: argparse.Namespace, capture: dict[str, object] | None, preflight: LayoutDecision | None
) -> dict[str, object]:
    """The closed ``lh.finished.dependency_capture`` fields of one LH run.

    Every case has its own value: ``disabled`` (the run never captures),
    ``not_applicable`` (no host ceiling), and otherwise the capture's own
    status (``empty``, ``ready``, ``skipped``, ``rejected``). The preflight that
    let the request run as LH is reported next to it; ``not_run`` when no
    routing preflight was made for this run. No path, reason text or Git
    output is copied.
    """
    capture_layouts = {
        "pnpm": "pnpm",
        "npm": "npm-root",
        "npm-workspace": "npm-workspace",
        "pnpm-no-root-manifest": "pnpm-no-root-manifest",
        "image-tree": "image-tree",
    }
    if bool(getattr(options, "no_dependency_materialization", False)) or getattr(options, "workflow", "") != "suite":
        status, reason_code = "disabled", None
    elif not bool(getattr(options, "hosted_run_json", False)):
        status, reason_code = "not_applicable", None
    elif capture is None:
        status, reason_code = "skipped", "descriptor_cleanup_unavailable"
    else:
        status = str(capture.get("status"))
        reason_code = _closed_code(capture.get("reason_code"))
    if status not in ("disabled", "not_applicable", "empty", "ready", "skipped", "rejected"):
        status = "skipped"
    roots = capture.get("roots") if isinstance(capture, dict) else None
    layout = capture_layouts.get(str(capture.get("layout"))) if isinstance(capture, dict) else None
    if layout is None and preflight is not None and preflight.layout in LAYOUT_LABELS and preflight.layout != "none":
        layout = preflight.layout
    return {
        "preflight_status": preflight.status if preflight is not None else "not_run",
        "preflight_reason_code": _closed_code(preflight.reason_code) if preflight is not None else None,
        "capture_status": status,
        "basis": (
            capture.get("basis")
            if status == "ready"
            and isinstance(capture, dict)
            and capture.get("basis") in (BASIS_TRACKED_LOCK, BASIS_IMAGE_TREE)
            else None
        ),
        "layout": layout,
        "roots_count": len(roots) if isinstance(roots, list) else 0,
        "reason_code": reason_code,
    }


@dataclass
class LHRequest:
    """One ``--run-json … --lh`` request, parsed and budgeted exactly once.

    ``budget`` is the request's only ``DeadlineBudget``; both the LH run and an
    ordinary run routed from it consume it. ``enabled`` turns true once
    ``lh.enabled`` has been written.
    """

    options: argparse.Namespace
    run_input: Any
    budget: DeadlineBudget
    entry: float
    preflight: LayoutDecision | None = None
    enabled: bool = False
    capture: dict[str, object] | None = field(default=None, repr=False)


def prepare_lh_request(
    source: str, lh_argv: list[str], writer: OneShotWriter, *, entry: float
) -> LHRequest:
    """Parse the options and the run input once, fix the request ID and resolve the budget.

    The request ID is taken from the input before anything is written. Every
    step is side-effect free: an invalid request raises the structured
    argument or input error the LH entry has always reported.
    """
    options = parse_lh_arguments(lh_argv)
    run_input = read_run_input(source)
    writer.request_id = run_input.request_id or writer.request_id
    _validate_run_input(run_input)
    original_cli_budget = options.budget_seconds
    budget = resolve_deadline_budget(options, run_input, entry)
    # Only a real host ceiling opts into the hosted-suite continuation. A
    # run-JSON timeout alone, or the historical --host-timeout-seconds path
    # without a ceiling, keeps the original legacy behavior.
    options.hosted_run_json = budget.host_ceiling
    if options.deadline_only_turns:
        # Compare against the original, untrimmed duration before the host
        # reserve can shorten the controller budget. Only deadline-only calls
        # synchronize their explicit turn timeout; other modes keep theirs.
        original_seconds = (
            original_cli_budget
            if original_cli_budget is not None
            else run_input.timeout_seconds
        )
        if options.turn_timeout is not None:
            if options.turn_timeout != original_seconds:
                raise LHArgumentError(
                    "deadline-only role timeout must equal the original full task budget"
                )
            options.turn_timeout = budget.seconds
    options.budget_seconds = budget.seconds
    options.budget_started_at_unix = budget.started_at_unix
    return LHRequest(options=options, run_input=run_input, budget=budget, entry=entry)


def _not_applicable(reason_code: str) -> LayoutDecision:
    return LayoutDecision("not_applicable", reason_code)


def _ordinary_deadline(budget: DeadlineBudget) -> float | None:
    """The main deadline of an ordinary run: the model deadline or the hard one less cleanup, the earlier."""
    if budget.hard_deadline_unix is None:
        return None
    model = budget.model_deadline_unix if budget.model_deadline_unix is not None else budget.deadline_unix
    return min(model, budget.hard_deadline_unix - ORDINARY_CLEANUP_RESERVE_SECONDS)


def routing_decision(source: str, request: LHRequest, writer: OneShotWriter) -> LayoutDecision:
    """Decide whether this LH request runs as an ordinary one-shot run instead.

    Only a request whose hosted dependency capture would run can be routed,
    and only when routing loses none of its execution constraints. In order:
    the routing switch, stdin, a missing host ceiling, a non-suite workflow,
    an explicit opt-out, a platform without descriptor cleanup, the bounded
    control profile, an explicit Work resume and any explicit ``--verify`` are
    ``not_applicable``. Then the full option contract of the controller runs
    on a copy of the options (``invalid_arguments`` keeps LH, which reports
    the error itself). Only then is the workspace inspected, within the same
    budget. Nothing is written.
    """
    options, budget = request.options, request.budget
    if os.environ.get(ROUTING_SWITCH_ENV, "").strip().lower() == "off":
        return _not_applicable("routing_disabled")
    if source == "-":
        return _not_applicable("stdin")
    if not budget.host_ceiling:
        return _not_applicable("not_hosted")
    if getattr(options, "workflow", "") != "suite":
        return _not_applicable("not_suite")
    if bool(getattr(options, "no_dependency_materialization", False)):
        return _not_applicable("materialization_disabled")
    if not descriptor_cleanup_available():
        return _not_applicable("descriptor_cleanup_unavailable")
    if getattr(options, "control_profile", "legacy") == "bounded":
        return _not_applicable("bounded_profile")
    if getattr(options, "work_id", None) is not None:
        return _not_applicable("explicit_work_id")
    if getattr(options, "verify", None) is not None:
        return _not_applicable("explicit_verify")
    workspace = request.run_input.workspace
    try:
        target = Path(workspace.cwd if workspace and workspace.cwd else os.getcwd()).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return LayoutDecision("inspection_failed", "read_failed")
    from .cli import validate_options

    candidate = argparse.Namespace(**vars(options))
    candidate.workdir = target
    candidate.prompt = request.run_input.input
    candidate.trial_id = candidate.trial_id or "1"
    candidate.task_id = candidate.task_id or f"run-{writer.request_id}"
    try:
        validate_options(candidate)
    except Exception:  # noqa: BLE001 - any contract error keeps LH, which reports it
        return LayoutDecision("invalid_arguments", "argument_validation")
    deadline = min(budget.deadline_unix, _ordinary_deadline(budget) or budget.deadline_unix)
    return unsupported_dependency_layout(target, deadline=deadline, basis=_capture_basis(options))


def preflight_decision(source: str, lh_argv: list[str], *, entry: float | None = None) -> LayoutDecision:
    """The routing decision of one run-JSON document, without running it.

    A document or option that cannot be read keeps LH, as the LH entry then
    reports the error itself.
    """
    if source == "-":
        return _not_applicable("stdin")
    writer = OneShotWriter(io.StringIO(), request_id="preflight")
    try:
        request = prepare_lh_request(source, lh_argv, writer, entry=time.time() if entry is None else entry)
    except (LHArgumentError, LHCombinationError):
        return LayoutDecision("invalid_arguments", "argument_validation")
    except MachineInputError:
        return LayoutDecision("inspection_failed", "read_failed")
    return routing_decision(source, request, writer)


def _controller_revision() -> str | None:
    value = os.environ.get("JIUWENSWARM_SUITE_COMMIT", "").strip().lower()
    return value if _REVISION.fullmatch(value) else None


def _timed_out(writer: OneShotWriter) -> OneShotRunResult:
    return OneShotRunResult(
        sequence=writer.sequence,
        request_id=writer.request_id,
        session_id=writer.session_id,
        status=RunStatus.TIMED_OUT,
        exit_code=124,
        error=RuntimeErrorInfo(code="TIMEOUT", message="Command timed out."),
    )


def _budget_spent(budget: DeadlineBudget, deadline: float | None = None) -> bool:
    now = time.time()
    limits = [budget.deadline_unix, budget.hard_deadline_unix, deadline]
    return any(limit is not None and limit <= now for limit in limits)


async def _run_routed(request: LHRequest, writer: OneShotWriter) -> OneShotRunResult:
    """Announce the routing in the same stream, then run the ordinary one-shot run."""
    from jiuwenswarm.channels.process_cli.machine_entry import execute_run_input

    decision = request.preflight or LayoutDecision("not_applicable", "not_run")
    _event(
        writer,
        LH_EVENT_ROUTED,
        {
            "decision": "ordinary",
            "stage": "preflight",
            "status": decision.status,
            "reason_code": _closed_code(decision.reason_code),
            "layout": decision.layout if decision.layout in LAYOUT_LABELS else None,
            "roots_count": decision.roots_count,
            "controller_rev": _controller_revision(),
        },
    )
    sys.stderr.write(
        f"jiuwenswarm-process: --lh 已改为普通运行：{decision.status}/{decision.reason_code}\n"
    )
    sys.stderr.flush()
    deadline = _ordinary_deadline(request.budget)
    if deadline is None or _budget_spent(request.budget, deadline):
        return _timed_out(writer)
    return await execute_run_input(
        request.run_input,
        writer,
        deadline_unix=deadline,
        cleanup_deadline_unix=request.budget.hard_deadline_unix,
    )


async def _owned_by(signals: Any, operation: Any) -> OneShotRunResult:
    return await signals.run(operation)


def _lh_startup_failure(writer: OneShotWriter, error: BaseException) -> OneShotRunResult:
    return OneShotRunResult(
        sequence=writer.sequence,
        request_id=writer.request_id,
        session_id=writer.session_id,
        status=RunStatus.FAILED,
        exit_code=1,
        error=RuntimeErrorInfo(
            code="LH_STARTUP_FAILED", message=f"{type(error).__name__}: {error}"[:2000]
        ),
    )


def execute_lh_run_json(source: str, lh_argv: list[str], *, entry: float | None = None) -> int:
    """The single outer entry of ``--run-json FILE --lh``.

    It owns the whole lifecycle: one start time, one parse of the run input
    (the request ID is fixed before the first record), one budget, stdout, the
    signal handlers, logging and exactly one terminal result. The preflight
    then dispatches to the LH run or, when the decision table routes the
    request, to the ordinary one-shot run in the same JSONL stream after an
    ``lh.routed`` event. A failure before ``lh.enabled`` carries the closed
    ``{preflight_status, startup_failed}`` in its error details.
    """
    started = time.time() if entry is None else entry
    state: dict[str, LHRequest | None] = {"request": None}

    def dispatch(writer: OneShotWriter, signals: Any) -> OneShotRunResult:
        from jiuwenswarm.channels.process_cli.machine_entry import run_async

        request = prepare_lh_request(source, lh_argv, writer, entry=started)
        state["request"] = request
        request.preflight = routing_decision(source, request, writer)
        if request.preflight.routes:
            return run_async(_run_routed(request, writer), signals)
        if _budget_spent(request.budget):
            # The preflight used the rest of the budget: no model starts.
            return _timed_out(writer)
        # The LH run keeps its own event-loop shutdown semantics; only the
        # task is bound to the one signal owner.
        return asyncio.run(_owned_by(signals, run_lh_document(source, lh_argv, writer, request=request)))

    def annotate(writer: OneShotWriter, result: OneShotRunResult) -> OneShotRunResult:
        request = state["request"]
        routed = request is not None and request.preflight is not None and request.preflight.routes
        if routed or (request is not None and request.enabled) or result.error is None:
            return result
        preflight = request.preflight if request is not None else None
        details = {
            **dict(result.error.details),
            "preflight_status": preflight.status if preflight is not None else "not_run",
            "startup_failed": True,
        }
        return replace(result, error=replace(result.error, details=details))

    from jiuwenswarm.channels.process_cli.machine_entry import execute_request

    return execute_request(dispatch, startup_failure=_lh_startup_failure, annotate=annotate)


async def run_lh_document(
    source: str, lh_argv: list[str], writer: OneShotWriter, *, request: LHRequest | None = None
) -> OneShotRunResult:
    """Run one prepared request through the long-horizon controller.

    ``request`` is what the outer entry already parsed, budgeted and routed;
    without one (a direct call) the document is prepared here, with this
    call's start as the entry time and no routing preflight.
    """
    from .cli import _complete_options, arguments_from_namespace, outcome_exit_code, run_controller

    if request is None:
        # The hard window is process-entry relative, so parsing and reading the
        # document count as setup rather than free time before the clock starts.
        request = prepare_lh_request(source, lh_argv, writer, entry=time.time())
    started = request.entry
    options, run_input, budget = request.options, request.run_input, request.budget
    workspace = run_input.workspace
    target = Path(workspace.cwd if workspace and workspace.cwd else os.getcwd()).expanduser().resolve(strict=True)
    options.trial_id = options.trial_id or "1"
    options.task_id = options.task_id or f"run-{writer.request_id}"
    writer.session_id = f"lh-{writer.request_id}"
    debug = getattr(options, "lh_debug", False)
    with (
        recording(debug, getattr(options, "lh_diagnostics_dir", None), target) as research,
        tempfile.TemporaryDirectory(prefix="jiuwenswarm-lh-arena-") as scratch,
    ):
        scratch_path = Path(scratch)
        capture = _prepare_hosted_arena(options, target, scratch_path, budget)
        # The arena's committed tree: the capture moves only ignored roots out of it.
        baseline = _git(options.workdir, "rev-parse", "HEAD^{tree}").stdout.strip()
        if isinstance(capture, dict) and request.preflight is not None:
            # Both verdicts stay on the record: the preflight on the caller's
            # workspace and the capture on the prepared arena.
            capture["preflight_status"] = request.preflight.status
            capture["preflight_reason_code"] = request.preflight.reason_code
        request.capture = capture
        # An empty capture authorises nothing; the controller sees no record.
        options.dependency_capture = None if capture is None or capture.get("status") == "empty" else capture
        options.prompt = run_input.input
        if options.output is None:
            options.output = Path(tempfile.gettempdir()) / "jiuwenswarm-lh" / f"{options.task_id}-{options.trial_id}"
        options = _complete_options(options)
        args = arguments_from_namespace(options)
        ensure_deadline_not_expired(budget)
        enabled_payload = {
            "long_horizon": True,
            "controller": "jiuwenswarm.lh",
            "workflow": args.workflow,
            "control_profile": args.control_profile,
            "budget_seconds": args.budget_seconds,
            "verify_command": args.verify_command,
            "memgraph": bool(options.memgraph_command),
            "workspace": str(target),
            "output": str(options.output),
            "argv": list(lh_argv),
        }
        enabled_payload.update(_clock_payload(budget))
        _event(writer, LH_EVENT_ENABLED, enabled_payload)
        request.enabled = True
        outcome = await run_controller(options)
        changed: list[str] = []
        verified_tree: str | None = None
        apply_error: str | None = None
        # A fresh sink per attempt: the publication helper fills it only after
        # it has verified the caller tree against the selected tree.
        publication_evidence: dict[str, object] = {}
        if outcome.selection is not None and outcome.candidate_available:
            try:
                cancelled = Event()
                apply_kwargs = {
                    "work_id": outcome.work_id,
                    "deadline": budget.publication_deadline_unix,
                    "cancelled": cancelled,
                    "publication_evidence": publication_evidence,
                }
                if budget.hard_deadline_unix is not None:
                    apply_kwargs["hard_deadline"] = budget.hard_deadline_unix
                publication = asyncio.create_task(asyncio.to_thread(
                    apply_candidate, outcome.selection, target, options.workdir, baseline,
                    **apply_kwargs,
                ))
                try:
                    changed, verified_tree = await asyncio.shield(publication)
                except asyncio.CancelledError:
                    cancelled.set()
                    # Keep the arena alive until its publication reader has stopped.
                    await asyncio.gather(publication, return_exceptions=True)
                    raise
            except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                emit("error", exc, "publication")
                detail = exc.stderr.decode(errors="replace") if isinstance(exc, subprocess.CalledProcessError) and isinstance(exc.stderr, bytes) else str(exc)
                apply_error = f"{type(exc).__name__}: {detail}"[:2000]
        usage = collect_usage(options.output)
        # Sanitize the raw values before asdict: asdict deep-copies field
        # values, so a malformed value could otherwise transform into a
        # permitted builtin or raise before the projection gets to reject it.
        runtime_error_category = sanitize_runtime_error_category(outcome.runtime_error_category)
        memory_pressure = sanitize_controller_memory_diagnostic(
            outcome.controller_memory_diagnostic
        )
        review_feedback = sanitize_projection(getattr(outcome, "partial_review_feedback", None))
        outcome_payload = asdict(
            replace(
                outcome,
                runtime_error_category=None,
                controller_memory_diagnostic=None,
                partial_review_feedback=None,
            )
        )
        public_review = sanitize_review_diagnostics(
            outcome_payload.pop("public_review_diagnostics", None)
        )
        outcome_payload.pop("runtime_error_category", None)
        outcome_payload.pop("controller_memory_diagnostic", None)
        outcome_payload.pop("partial_review_feedback", None)
        # Opt-in (--lh-diagnostics-dir): one bounded file beside the archived logs.
        # Never raises; ``None`` without the option keeps the event's prior shape.
        diagnostics = export_public_review(
            getattr(options, "lh_diagnostics_dir", None),
            outcome.selection,
            options.output,
            public_review,
            review_feedback,
        )
        finished_payload = {
            "long_horizon": True,
            "outcome": outcome_payload | {"selection": str(outcome.selection) if outcome.selection else None},
            "applied_files": changed,
            "verified_workspace_tree": verified_tree,
            "apply_error": apply_error,
            "elapsed_seconds": round(time.time() - started, 3),
            "dependency_capture": dependency_capture_observation(options, request.capture, request.preflight),
        }
        if budget.host_ceiling:
            finished_payload["budget_seconds"] = args.budget_seconds
            finished_payload.update(_clock_payload(budget))
        # Map only the two verified provenance fields; presence of applied
        # files is not evidence of task changes (an idempotent candidate can
        # return no changed paths). A failed/cancelled export leaves the sink
        # empty and therefore omits the block.
        if apply_error is None and {
            "selected_tree",
            "has_task_changes",
        } <= publication_evidence.keys():
            finished_payload["publication"] = {
                "selected_tree": publication_evidence["selected_tree"],
                "has_task_changes": publication_evidence["has_task_changes"],
            }
        # Explicit whitelist projection: never forward the controller's
        # free-form detail/notes. The old payload keeps exactly its prior keys
        # when no mandatory public review was closed.
        if public_review is not None:
            finished_payload["public_review"] = public_review
        # Counts and closed labels of the feedback stage that may follow a closed
        # review. Absent whenever that stage did not run.
        if review_feedback is not None:
            finished_payload["partial_review_feedback"] = review_feedback
        if diagnostics is not None:
            finished_payload["diagnostics"] = diagnostics
        if (
            runtime_error_category is not None
            and outcome.internal_failure is True
            and outcome.stop_reason == "runtime_error"
        ):
            finished_payload["runtime_error_category"] = runtime_error_category
        if (
            memory_pressure is not None
            and budget.host_ceiling
            and outcome.internal_failure is True
            and outcome.stop_reason == "memory_pressure"
        ):
            finished_payload["memory_pressure"] = memory_pressure
        if debug:
            emit("finish", finished_payload, usage)
            finished_payload["research"] = {
                "written": bool(research and research.final_size),
                "bytes": research.final_size if research else 0,
                "truncated": bool(research and research.omitted),
                "write_errors": research.errors if research else 1,
            }
        _event(writer, LH_EVENT_FINISHED, finished_payload)
    code = outcome_exit_code(outcome)
    if code == 0 and apply_error is not None:
        code = 5
    if code == 0:
        return OneShotRunResult(
            sequence=writer.sequence,
            request_id=writer.request_id,
            session_id=writer.session_id,
            status=RunStatus.COMPLETED,
            exit_code=0,
            output=(
                f"long-horizon run finished ({outcome.stop_reason}); "
                f"applied {len(changed)} changed file(s) to {target}"
            ),
            usage=usage,
        )
    reasons = {
        1: ("LH_NO_SELECTION", "The long-horizon controller did not publish a selection."),
        3: ("LH_INTERNAL_FAILURE", "The long-horizon controller recorded an internal failure."),
        4: ("LH_NO_CANDIDATE", "The long-horizon controller produced no exportable candidate."),
        5: ("LH_APPLY_FAILED", "The selected candidate could not be applied to the workspace."),
    }
    error_code, message = reasons[code]
    return OneShotRunResult(
        sequence=writer.sequence,
        request_id=writer.request_id,
        session_id=writer.session_id,
        status=RunStatus.FAILED,
        exit_code=code,
        error=RuntimeErrorInfo(
            code=error_code,
            message=message,
            details={"stop_reason": outcome.stop_reason, "output": str(options.output)},
        ),
        usage=usage,
    )
