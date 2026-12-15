# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The compact result a Long Horizon run returns to the Leader.

Statuses:

* ``accepted`` -- an independent Reviewer accepted the delivered candidate
  after the public checks passed on it;
* ``partial`` -- the run produced changes but no acceptance;
* ``blocked`` -- the run could not start or needs a user decision;
* ``stopped`` -- an unexpected error ended the run early;
* ``resume_unsupported`` -- SwarmFlow re-entered a paused / relaunched run,
  which this version does not continue.

SwarmFlow marks the run itself ``completed`` whenever the script returns;
the ``status`` field here is the LH outcome. Detailed records stay under the
artifacts directory.
"""

from __future__ import annotations

from typing import Any

from jiuwenswarm.long_horizon.flow.protocol import strip_protocol
from jiuwenswarm.long_horizon.flow.run import LHRun
from jiuwenswarm.long_horizon.host.workspace import changed_paths

REPORT_SCHEMA = "jiuwenswarm/long-horizon-result/v1"
_SUMMARY_CHARS = 1500


def _changes(run: LHRun) -> dict[str, list[str]]:
    workspace = run.workspace
    if workspace is None or workspace.s0 is None or workspace.latest is None:
        return {"added": [], "modified": [], "deleted": []}
    return changed_paths(workspace.s0, workspace.latest)


def _public_checks(run: LHRun) -> dict[str, Any]:
    verification = run.current_verification()
    if verification is None:
        return {"status": "not_run" if not run.checks else "stale", "checks": [check.name for check in run.checks]}
    return {
        "status": verification.status,
        "candidate": verification.candidate,
        "results": [{"name": row.name, "status": row.status, "exit_code": row.exit_code}
                    for row in verification.results],
    }


def build_report(run: LHRun, *, status: str, summary: str, stop_reason: str | None = None,
                 error: str | None = None) -> dict[str, Any]:
    """Assemble the result dict and persist the run record."""
    run.stop_reason = stop_reason or run.stop_reason
    latest = run.latest
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "status": status,
        "summary": summary,
        "stop_reason": run.stop_reason,
        "candidate": None if latest is None else {"name": latest.name, "tree": latest.tree},
        "changed_files": _changes(run),
        "acceptance": run.acceptance or {"accepted": False},
        "public_checks": _public_checks(run),
        "open_questions": [
            {"assumption": item.get("assumption"), "basis": item.get("basis")} for item in run.material_questions
        ],
        "assumptions": [
            {"assumption": item.get("assumption"), "material": bool(item.get("material")),
             "resolution": item.get("resolution")}
            for item in run.assumptions
        ],
        "external_changes": run.external_changes,
        "worker_summary": strip_protocol(run.last_worker_text, _SUMMARY_CHARS),
        "stages": [{"name": stage.name, "status": stage.status, "candidate": stage.candidate}
                   for stage in run.stages],
        "artifacts_dir": str(run.ctx.artifacts_root),
    }
    if error:
        report["error"] = error
    run.write_json("run.json", run.snapshot())
    run.write_json("result.json", report)
    return report


def early_report(run: LHRun) -> dict[str, Any] | None:
    """Report for a run that must not start (resume, unavailable), else ``None``."""
    if run.is_resume:
        return {
            "schema": REPORT_SCHEMA,
            "status": "resume_unsupported",
            "summary": (
                "This Long Horizon run was paused or relaunched. This version does not continue an "
                "interrupted run: the project keeps the changes made so far and nothing was rolled back. "
                "Start a new run to continue the task."
            ),
            "stop_reason": "resume_unsupported",
            "artifacts_dir": str(run.ctx.artifacts_root),
        }
    reason = run.unavailable_reason()
    if reason is not None:
        return {
            "schema": REPORT_SCHEMA,
            "status": "blocked",
            "summary": f"Long Horizon Coding could not start: {reason}.",
            "stop_reason": "run_unavailable",
            "artifacts_dir": str(run.ctx.artifacts_root),
        }
    return None


__all__ = ["REPORT_SCHEMA", "build_report", "early_report"]
