# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Route historical obligations to host observations before generating any public checks.

The closed Goal Contract stays intact. Only complete, recognized clauses may
leave the code-check lane. A failed or unavailable check never changes lanes.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from jiuwenswarm.long_horizon.flow.prompts import process_review_context
from jiuwenswarm.long_horizon.flow.run import LHRun
from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, active_launch
from jiuwenswarm.long_horizon.host.scope import CallRecord
from jiuwenswarm.long_horizon.host.workspace import Candidate

_OFFLINE = re.compile(
    r"(?:all (?:development )?work (?:is |must be )?(?:performed |done |conducted )?(?:entirely )?offline"
    r"|(?:perform |do )all work offline|work (?:entirely )?offline|全程离线(?:工作|开发)?|所有工作(?:均|必须)?离线完成)",
    re.IGNORECASE,
)
_DURATION = re.compile(
    r"(?:(?:total (?:work|task time|elapsed time)|the (?:task|entire run)) "
    r"(?:stays within|must (?:finish|complete) within|must not exceed|is limited to)"
    r"|(?:finish|complete) (?:the )?(?:task|all work) within) (?:the )?"
    r"(?P<number>[1-9]\d{0,6})[- ](?P<unit>seconds?|minutes?|hours?)(?: (?:local smoke |time )?limit)?"
    r"|(?:总耗时|任务总时长)(?:不超过|不得超过)\s*(?P<count>[1-9]\d{0,6})\s*(?P<cn>秒|分钟|小时)",
    re.IGNORECASE,
)
_COMMAND = re.compile(
    r"(?:(?:after editing,\s*)?(?:run|execute) (?:the (?:submission )?test command )?`(?P<run>[^`\n]+)`"
    r"|the (?:submission )?test command `(?P<passive>[^`\n]+)` (?:is|must be) (?:run|executed)"
    r"|(?:编辑后[，,]?\s*)?(?:运行|执行)(?:测试命令|单测)?\s*`(?P<cn>[^`\n]+)`)"
    r"(?: to check correctness and measure the cycle count)?"
    r"(?:(?:,? (?:and|then) |[;；，]\s*|\s*(?:并且|并|且)\s*)(?P<code>.+))?",
    re.IGNORECASE,
)
_READ_TOOLS = frozenset({"read_file", "grep", "glob", "list_files"})


def _classify(row: dict[str, str]) -> dict[str, Any]:
    text = row["text"].strip().rstrip(".。").strip()
    item = {"id": row["id"], "text": row["text"], "kind": "code", "code_text": row["text"]}
    duration = _DURATION.fullmatch(text)
    command = _COMMAND.fullmatch(text)
    if _OFFLINE.fullmatch(text):
        item.update(kind="process", code_text="", source="offline")
    elif duration:
        unit = (duration["unit"] or duration["cn"]).lower()
        scale = 3600 if unit.startswith("hour") or unit == "小时" else 60 if unit.startswith("min") or unit == "分钟" else 1
        item.update(kind="process", code_text="", source="duration",
                    limit_seconds=int(duration["number"] or duration["count"]) * scale)
    elif command:
        requested = (command["run"] or command["passive"] or command["cn"]).strip()
        residual = (command["code"] or "").strip()
        if requested and (command["code"] is None or residual):
            item.update(kind="mixed" if residual else "process", code_text=residual,
                        source="command", command=requested)
    return item


def evidence_plan(run: LHRun) -> list[dict[str, Any]]:
    """Pin routing alongside the contract so resume cannot silently waive a host obligation."""
    if run.preparation is not None and "evidence_plan" in run.preparation:
        return run.preparation["evidence_plan"]
    if not run.ctx.config.process_evidence_enabled:
        return []
    return [_classify(row) for row in run.contract.get("acceptance_criteria") or []]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _recent_commands(call: CallRecord, root: Path, required: set[str]) -> dict[str, dict]:
    """Keep a trailing sequence of requested checks. Stop at the first possible unrelated write."""
    events = call.events(attempt=call.builds or None)
    observations = {}
    # StageScopeRail emits each call/result pair together at tool completion.
    for index in range(len(events) - 1, 0, -2):
        result = events[index]["payload"].get("tool_result", {})
        info = events[index - 1]["payload"].get("tool_call", {})
        if not result.get("tool_call_id") or result["tool_call_id"] != info.get("tool_call_id"):
            break
        if info.get("tool_name") in _READ_TOOLS:
            continue
        if info.get("tool_name") != "bash" or result.get("tool_name") != "bash":
            break
        args = info["arguments"]
        command = args.get("command")
        cwd = args.get("workdir") or result.get("cwd")
        if (not isinstance(command, str) or not command.strip() or args.get("run_in_background")
                or not isinstance(cwd, str) or not Path(cwd).is_absolute() or cwd != str(root)):
            break
        digest = _digest(command.strip())
        if required and digest not in required:
            break
        observations.setdefault(digest, {
            "call_id": call.call_id, "tool_call_id": result["tool_call_id"], "attempt": events[index]["attempt"],
            "cwd": cwd, "command_sha256": digest,
            "success": result.get("success"), "exit_code": result.get("exit_code"),
            "result_sha256": _digest(str(result.get("rendered_result") or "")),
        })
        if not required or required == observations.keys():
            break
    return observations


def capture_coding_evidence(run: LHRun, candidate: Candidate, call: CallRecord | None) -> None:
    """Bind the final foreground command receipts to this saved coding checkpoint.

    P0 precedes Plan, so only its last command can be associated conservatively.
    Keep hashes instead of arbitrary command lines or stdout. A scratch check,
    a handoff, and the model's account of execution are never inputs.
    """
    if not call or not candidate.commit or call.stage != candidate.name:
        return
    routing = evidence_plan(run)
    if not routing:
        return
    required = {_digest(item["command"]) for item in routing if item.get("source") == "command"}
    if not required and run.preparation is not None:
        return
    receipts = _recent_commands(call, run.project_dir, required)
    if receipts:
        for row in receipts.values():
            row.update(candidate=candidate.name, tree=candidate.tree, commit=candidate.commit)
        run.outcomes.setdefault("coding_commands", {})[candidate.commit] = receipts
        run.write_json("coding-commands.json", run.outcomes["coding_commands"])


def _command_evidence(run: LHRun, candidate: Candidate | None, item: dict) -> dict:
    receipts = run.outcomes.get("coding_commands", {})
    receipt = receipts.get(candidate.commit, {}).get(_digest(item["command"])) if candidate else None
    if (not receipt or receipt["tree"] != candidate.tree or receipt["commit"] != candidate.commit
            or receipt["command_sha256"] != _digest(item["command"])):
        return {"status": "unverified", "reason": "no_matching_coding_command"}
    exit_code = receipt["exit_code"]
    if type(exit_code) is not int or type(receipt["success"]) is not bool:
        return {"status": "unverified", "reason": "incomplete_execution_receipt", "receipt": receipt}
    if not receipt["success"] or exit_code != 0:
        return {"status": "unverified", "reason": "command_not_successful", "receipt": receipt}
    return {"status": "observed", "receipt": receipt}


def _host_evidence(launch: HeadlessLaunch | None, item: dict, now: float) -> dict:
    if not launch or launch.started_monotonic is None:
        return {"status": "unverified", "reason": "no_host_observation"}
    start = launch.started_monotonic
    limit = launch.timeout_seconds
    if not math.isfinite(start) or start > now:
        return {"status": "unverified", "reason": "inconsistent_host_clock"}
    if item["source"] == "offline":
        policy = launch.offline_policy
        if not policy:
            return {"status": "unverified", "reason": "no_task_network_policy"}
        receipt = asdict(policy)
        if (not policy.source or policy.target != "all_task_execution" or not limit
                or not policy.started_monotonic <= start
                or not policy.enforced_until_monotonic >= max(now, start + limit)):
            return {"status": "unverified", "reason": "incomplete_network_coverage", "receipt": receipt}
        return {"status": "observed_so_far", "receipt": receipt}
    elapsed = now - start
    receipt = {"started_monotonic": start, "observed_monotonic": now, "elapsed_seconds": elapsed,
               "timeout_seconds": limit, "terminal": False}
    if elapsed > item["limit_seconds"]:
        return {"status": "violated", "reason": "elapsed_exceeds_limit", "receipt": receipt}
    if not limit or not 0 < limit <= item["limit_seconds"] or elapsed > limit:
        return {"status": "unverified", "reason": "missing_or_inconsistent_cli_limit", "receipt": receipt}
    return {"status": "observed_so_far", "receipt": receipt}


def process_evidence(run: LHRun, candidate: Candidate | None) -> list[dict[str, Any]]:
    """Return the current host observations, keeping the original AC and any code clause."""
    rows = [item for item in evidence_plan(run) if item["kind"] != "code"]
    if not rows:
        return []
    launch = active_launch(run.ctx.session_id)
    if launch and (launch.context is not run.ctx or launch.run_id != run.run_id or run.ctx.epoch != 1):
        launch = None
    now = time.monotonic()
    evidence = []
    for item in rows:
        observation = (_command_evidence(run, candidate, item) if item["source"] == "command"
                       else _host_evidence(launch, item, now))
        evidence.append({**item, **observation})
    return evidence


def reviewer_evidence(run: LHRun, candidate: Candidate) -> str:
    """Supply the independent Reviewer with host-only receipts and explicit gaps."""
    rows = process_evidence(run, candidate)
    return process_review_context(rows, run.language) if rows else ""


def evidence_blocker(rows: list[dict[str, Any]]) -> str | None:
    """Separate recoverable command omissions from incomplete host instrumentation."""
    if any(row["status"] == "violated" for row in rows):
        return "process_constraint_violated"
    missing = [row for row in rows if row["status"] not in {"observed", "observed_so_far"}]
    if any(row.get("reason") not in {"no_matching_coding_command", "command_not_successful"} for row in missing):
        return "process_evidence_unverified"
    return "process_command_missing" if missing else None


def acceptance_blocker(run: LHRun, candidate: Candidate) -> str | None:
    """A complete verdict cannot waive an unverified or violated process constraint."""
    return evidence_blocker(process_evidence(run, candidate))


def terminal_evidence(rows: list[dict], timing: dict) -> list[dict]:
    """Complete the CLI view after cleanup, keeping the earlier workflow observations intact."""
    completed = []
    for original in rows:
        row = dict(original)
        if row["source"] == "duration" and timing["elapsed_seconds"] > row["limit_seconds"]:
            row.update(status="violated", reason="elapsed_exceeds_limit", receipt=timing)
        elif row["status"] == "observed_so_far":
            if timing["status"] != "completed" or timing["exit_code"] != 0:
                row.update(status="unverified", reason="cli_not_completed")
            elif row["source"] == "duration":
                row.update(status="observed", receipt=timing)
            elif row["receipt"]["enforced_until_monotonic"] < timing["finished_monotonic"]:
                row.update(status="unverified", reason="incomplete_network_coverage")
            else:
                row["status"] = "observed"
        completed.append(row)
    return completed
