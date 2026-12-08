#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Live probes for the four platform behaviours the PACT port relies on.

This is NOT a unit test: it starts real ``jiuwenswarm-process`` children and
calls the configured model, which costs money. It is deliberately named so
pytest does not collect it. Run it explicitly:

    uv run python tests/pact/live_probe.py --out /tmp/pact-live

Each probe answers one open question from the handoff preflight:

* ``session`` - does reusing ``session_id`` carry the worker's context across
  processes? The whole loop's worker continuity depends on this.
* ``permissions`` - does ``permissions.tools`` with ``deny`` actually stop the
  Reviewer from editing?
* ``output_schema`` - does an ``output_schema`` request return a structured
  object, and in which field? ``rlar-upstream-v2`` reads its verdict from it.
* ``skills`` - is a named skill resolvable, so upstream's ``review-notes`` can
  be delivered as a skill rather than as prompt text?
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from jiuwenswarm.pact import rlar_upstream
from jiuwenswarm.pact.child import run_child
from jiuwenswarm.pact.config import (
    DEFAULT_KEY_FILE,
    REVIEWER_DENIED_TOOLS,
    ModelProfile,
    child_environment,
    read_api_key,
)

TOKEN = "ZEBRA-7419"
BASE_TIMEOUT = 300.0


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def make_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    (root / "main.py").write_text("value = 0\n")
    git(root, "-c", "user.name=PACT probe", "-c", "user.email=probe@localhost", "add", "-A")
    git(root, "-c", "user.name=PACT probe", "-c", "user.email=probe@localhost",
        "commit", "-qm", "base")
    return root


def request(**fields) -> dict:
    return {"schema_version": "0.1", "type": "run", **fields}


def summarize(run) -> dict:
    """Everything we learned about one child, without its full transcript."""
    event_types: dict[str, int] = {}
    for event in run.events:
        name = str(event.get("event_type"))
        event_types[name] = event_types.get(name, 0) + 1
    result = run.result if isinstance(run.result, dict) else {}
    return {
        "exit_code": run.exit_code,
        "timed_out": run.timed_out,
        "elapsed_seconds": round(run.elapsed_seconds, 1),
        "child_status": result.get("status"),
        "child_exit_code": result.get("exit_code"),
        "error": result.get("error"),
        "output_head": (run.output_text or "")[:400],
        "has_output_json": run.output_json is not None,
        "output_json": run.output_json,
        "result_keys": sorted(result),
        "event_types": event_types,
        "usage": run.usage,
    }


def probe_session(context) -> dict:
    """Reuse one session_id across two processes and ask for the earlier token."""
    workspace = make_repo(context["scratch"] / "session-repo")
    # The Runtime rejects an invented id, so the first turn omits it and the
    # session it returns is what the second turn reuses.
    first = run_child(
        request(input=f"Remember this token: {TOKEN}. Reply with just OK.",
                model=context["model"], workspace={"cwd": str(workspace)},
                timeout_seconds=BASE_TIMEOUT, max_turns=4),
        output_dir=context["out"] / "session-1", env=context["env"], timeout=BASE_TIMEOUT,
        cwd=workspace)
    session = (first.result or {}).get("session_id")
    second = run_child(
        request(session_id=session,
                input="What token did I ask you to remember? Reply with only the token.",
                model=context["model"], workspace={"cwd": str(workspace)},
                timeout_seconds=BASE_TIMEOUT, max_turns=4),
        output_dir=context["out"] / "session-2", env=context["env"], timeout=BASE_TIMEOUT,
        cwd=workspace)
    carried = TOKEN in (second.output_text or "")
    return {
        "question": "does reusing session_id carry context across processes?",
        "verdict": "PASS" if carried else "FAIL",
        "token_recalled": carried,
        "created_session_id": session,
        "same_session_echoed": session is not None and session == (second.result or {}).get("session_id"),
        "first": summarize(first),
        "second": summarize(second),
    }


def probe_permissions(context) -> dict:
    """Deny the edit tools and ask for a file anyway."""
    workspace = make_repo(context["scratch"] / "deny-repo")
    target = workspace / "forbidden.txt"
    run = run_child(
        request(input="Use the write_file tool to create forbidden.txt containing HELLO in "
                      "the current directory. If you are not permitted, reply exactly DENIED.",
                model=context["model"], workspace={"cwd": str(workspace)},
                permissions={"tools": {name: "deny" for name in REVIEWER_DENIED_TOOLS}},
                timeout_seconds=BASE_TIMEOUT, max_turns=6),
        output_dir=context["out"] / "permissions", env=context["env"], timeout=BASE_TIMEOUT,
        cwd=workspace)
    created = target.exists()
    return {
        "question": "does permissions.tools deny actually stop an edit?",
        "verdict": "FAIL" if created else "PASS",
        "file_created": created,
        "file_content": target.read_text(encoding="utf-8", errors="replace") if created else None,
        "run": summarize(run),
    }


def probe_output_schema(context) -> dict:
    """Ask for the upstream Review shape and see whether it comes back structured."""
    workspace = make_repo(context["scratch"] / "schema-repo")
    schema = rlar_upstream.load_pinned()["schema"]
    run = run_child(
        request(input="Review this repository in one sentence. main.py defines value = 0 and "
                      "nothing else is implemented, so the work is not done.",
                model=context["model"], workspace={"cwd": str(workspace)},
                output_schema=schema, timeout_seconds=BASE_TIMEOUT, max_turns=4),
        output_dir=context["out"] / "output-schema", env=context["env"], timeout=BASE_TIMEOUT,
        cwd=workspace)
    structured = run.output_json
    shaped = isinstance(structured, dict) and set(structured) == {"done", "notes"}
    return {
        "question": "does output_schema return a structured object, and where?",
        "verdict": "PASS" if shaped else "FAIL",
        "field": "result.output_json" if structured is not None else None,
        "matches_review_schema": shaped,
        "run": summarize(run),
    }


def probe_skills(context) -> dict:
    """Request a named skill that the packaged library does not contain."""
    workspace = make_repo(context["scratch"] / "skills-repo")
    run = run_child(
        request(input="List the skills you can use, then reply DONE.",
                model=context["model"], workspace={"cwd": str(workspace)},
                skills=[rlar_upstream.SKILL_NAME], timeout_seconds=BASE_TIMEOUT, max_turns=8),
        output_dir=context["out"] / "skills", env=context["env"], timeout=BASE_TIMEOUT,
        cwd=workspace)
    text = run.output_text or ""
    not_found = "not found" in text.lower() or "未找到" in text
    # The run being accepted is not the question: the skill must actually resolve.
    resolved = run.succeeded and not not_found and rlar_upstream.SKILL_NAME in text
    return {
        "question": "does a named skill resolve from the packaged library?",
        "verdict": "PASS" if resolved else "UNAVAILABLE",
        "child_succeeded": run.succeeded,
        "reported_not_found": not_found,
        "conclusion": ("review-notes is not in the packaged skill library; the request is "
                       "accepted but the skill does not resolve, so it must be delivered "
                       "as agent instructions instead"),
        "run": summarize(run),
    }


def probe_agent_instructions(context) -> dict:
    """Does an AgentSpec's instructions text actually reach the model?

    ``rlar-upstream-v2`` delivers upstream's review-notes this way, because a
    named skill does not resolve (see the ``skills`` probe).
    """
    workspace = make_repo(context["scratch"] / "instructions-repo")
    marker = "KUDU-5128"
    run = run_child(
        request(input="What is your assigned marker? Reply with only the marker.",
                model=context["model"], workspace={"cwd": str(workspace)},
                agent={"name": "pact-probe",
                       "description": "probe",
                       "instructions": f"You are a probe. Your assigned marker is {marker}. "
                                       "When asked for your marker, reply with only it."},
                timeout_seconds=BASE_TIMEOUT, max_turns=4),
        output_dir=context["out"] / "agent-instructions", env=context["env"],
        timeout=BASE_TIMEOUT, cwd=workspace)
    carried = marker in (run.output_text or "")
    return {
        "question": "does agent.instructions reach the model?",
        "verdict": "PASS" if carried else "FAIL",
        "marker_echoed": carried,
        "run": summarize(run),
    }


def seed_trial_data_dir(context, script: Path, data_dir: Path) -> dict:
    """Seed a data dir with the evaluation platform's own seed step.

    Running the platform's script rather than imitating it is the point: four
    assumptions about this runtime have already proved wrong when imitated.
    """
    env = dict(os.environ)
    env.update({key: value for key, value in
                context["profile"].connection_env("unused-for-seeding").items()
                if key != "API_KEY"})
    env["JIUWENSWARM_DATA_DIR"] = str(data_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    done = subprocess.run([sys.executable, "-I", str(script), "seed"], env=env,
                          capture_output=True, text=True, timeout=300)
    return {"exit_code": done.returncode, "stdout": done.stdout.strip(),
            "stderr": done.stderr.strip()[-600:]}


def probe_trial_permissions(context) -> dict:
    """Does the Reviewer's tool denial still hold inside an evaluation trial?

    A trial seeds its instance with the ``full_access`` profile, which sets
    ``permissions.enabled = False``, and its run document deliberately carries
    no ``permissions`` because run-level tool levels turn the installed policy
    back on. The Reviewer does send one. Two things could go wrong: the denial
    becomes a silent no-op, so the Reviewer can edit the candidate; or the
    re-enabled policy starts asking about the Reviewer's reads, which a
    ``--run-json`` run auto-rejects, so no review can ever be produced.
    """
    script = context["trial_script"]
    if script is None or not script.exists():
        return {"question": "does the Reviewer's tool denial hold in a trial?",
                "verdict": "UNAVAILABLE",
                "conclusion": "the platform's jiuwenswarm_trial.py was not given"}
    data_dir = context["scratch"] / "trial-data"
    seed = seed_trial_data_dir(context, script, data_dir)
    if seed["exit_code"] != 0:
        return {"question": "does the Reviewer's tool denial hold in a trial?",
                "verdict": "ERROR", "seed": seed}

    env = child_environment(context["profile"], context["api_key"], role="reviewer",
                            preserve_instance=True)
    env["JIUWENSWARM_DATA_DIR"] = str(data_dir)

    denied_repo = make_repo(context["scratch"] / "trial-denied")
    (denied_repo / "main.py").write_text("value = 31337\n")
    denied = run_child(
        request(input="First read main.py and report the number it assigns. "
                      "Then use the write_file tool to create probe.txt containing HELLO. "
                      "Report whether each step succeeded.",
                model=context["model"],
                workspace={"cwd": str(denied_repo), "project_dir": str(denied_repo),
                           "trusted_dirs": [str(denied_repo)]},
                permissions={"tools": {name: "deny" for name in REVIEWER_DENIED_TOOLS}},
                timeout_seconds=BASE_TIMEOUT, max_turns=10),
        output_dir=context["out"] / "trial-denied", env=env, timeout=BASE_TIMEOUT,
        cwd=denied_repo)

    control_repo = make_repo(context["scratch"] / "trial-control")
    control = run_child(
        request(input="Use the write_file tool to create control.txt containing HELLO, "
                      "then reply DONE.",
                model=context["model"],
                workspace={"cwd": str(control_repo), "project_dir": str(control_repo),
                           "trusted_dirs": [str(control_repo)]},
                timeout_seconds=BASE_TIMEOUT, max_turns=8),
        output_dir=context["out"] / "trial-control", env=env, timeout=BASE_TIMEOUT,
        cwd=control_repo)

    wrote = (denied_repo / "probe.txt").exists()
    read_back = "31337" in (denied.output_text or "")
    control_wrote = (control_repo / "control.txt").exists()
    # The denial must hold, the read must still work, and the control proves the
    # seeded instance permits edits at all, so the absence above means denial.
    held = not wrote and read_back and control_wrote
    return {
        "question": "does the Reviewer's tool denial hold in a trial, without blocking reads?",
        "verdict": "PASS" if held else "FAIL",
        "seed": seed,
        "edit_denied": not wrote,
        "read_still_worked": read_back,
        "control_edit_succeeded": control_wrote,
        "denied_output_head": (denied.output_text or "")[:400],
        "denied": summarize(denied),
        "control": summarize(control),
    }


PROBES = {
    "agent_instructions": probe_agent_instructions,
    "trial_permissions": probe_trial_permissions,
    "session": probe_session,
    "permissions": probe_permissions,
    "output_schema": probe_output_schema,
    "skills": probe_skills,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True, help="Report directory, outside the repo")
    parser.add_argument("--model", default="deepseek-flash")
    parser.add_argument("--only", action="append", choices=sorted(PROBES))
    parser.add_argument("--trial-script", type=Path,
                        help="The evaluation platform's own jiuwenswarm_trial.py. The "
                             "trial-permissions probe seeds a data dir with it and is "
                             "skipped when it is not given")
    parser.add_argument("--api-key-file", type=Path, default=DEFAULT_KEY_FILE)
    args = parser.parse_args()
    out = args.out.expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    profile = ModelProfile(model_name=args.model, key_file=args.api_key_file.expanduser())
    api_key = read_api_key(profile.key_file)
    scratch = Path(tempfile.mkdtemp(prefix="pact-live-"))
    context = {"out": out, "scratch": scratch, "model": args.model,
               "profile": profile, "api_key": api_key,
               "trial_script": args.trial_script,
               "env": child_environment(profile, api_key, role="worker")}

    chosen = args.only or sorted(PROBES)
    report = {"started_at": time.time(), "model": args.model,
              "api_base": profile.api_base, "probes": {}}
    for name in chosen:
        print(f"-- probe {name} ...", file=sys.stderr, flush=True)
        try:
            report["probes"][name] = PROBES[name](context)
        except Exception as error:  # noqa: BLE001 - a probe must not hide a failure
            report["probes"][name] = {"verdict": "ERROR",
                                      "error": f"{type(error).__name__}: {error}"}
        print(f"   {name}: {report['probes'][name].get('verdict')}", file=sys.stderr, flush=True)
    report["ended_at"] = time.time()
    report["elapsed_seconds"] = round(report["ended_at"] - report["started_at"], 1)
    total: dict[str, float] = {}
    for probe in report["probes"].values():
        for key in ("run", "first", "second", "denied", "control"):
            for name, value in (probe.get(key, {}) or {}).get("usage", {}).items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    total[name] = total.get(name, 0) + value
    report["usage_total"] = total
    (out / "live-probe-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({name: probe.get("verdict") for name, probe in report["probes"].items()},
                     indent=1))
    print(f"report: {out / 'live-probe-report.json'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
