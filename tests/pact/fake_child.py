#!/usr/bin/env python3
"""A fake ``jiuwenswarm-process --run-json`` child for PACT tests.

It validates the parts of the request PACT depends on, records every invocation,
and replays a scripted outcome. No model is contacted.

Scenario file (``PACT_FAKE_SCRIPT``): a JSON list of steps, consumed in order by
role. Each step may set ``output``, ``output_json``, ``events``, ``exit_code``,
``status``, ``sleep``, ``touch`` (write files in cwd), ``edit_source`` (write
into the worker workspace given by ``PACT_FAKE_WORKSPACE``).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
import uuid


def emit(record: dict) -> None:
    sys.stdout.write(json.dumps(record, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    argv = sys.argv[1:]
    if len(argv) != 2 or argv[0] != "--run-json":
        sys.stderr.write("fake child expects exactly: --run-json FILE\n")
        return 2
    request = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    role = os.environ.get("PACT_ROLE", "unknown")
    record_path = Path(os.environ["PACT_FAKE_RECORD"])
    history = json.loads(record_path.read_text()) if record_path.exists() else []
    history.append({"role": role, "request": request, "cwd": os.getcwd(),
                    "api_base": os.environ.get("API_BASE"),
                    "model_name": os.environ.get("MODEL_NAME"),
                    "has_key": bool(os.environ.get("API_KEY"))})
    record_path.write_text(json.dumps(history, ensure_ascii=False, indent=1))

    steps = json.loads(Path(os.environ["PACT_FAKE_SCRIPT"]).read_text(encoding="utf-8"))
    mine = [step for step in steps if step.get("role", role) == role]
    index = sum(1 for item in history[:-1] if item["role"] == role)
    step = mine[index] if index < len(mine) else (mine[-1] if mine else {})

    if step.get("sleep"):
        time.sleep(float(step["sleep"]))
    for name, text in (step.get("touch") or {}).items():
        target = Path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    for name, text in (step.get("edit_source") or {}).items():
        target = Path(os.environ["PACT_FAKE_WORKSPACE"]) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    sequence = 0
    session = request.get("session_id") or ("fake-" + uuid.uuid4().hex[:8])
    for event in step.get("events") or []:
        sequence += 1
        emit({"schema_version": "0.1", "type": "event", "sequence": sequence,
              "request_id": "fake", "session_id": session,
              "event_type": event.get("event_type", "chat.tool_result"),
              "payload": event.get("payload")})
    sequence += 1
    exit_code = int(step.get("exit_code", 0))
    result = {"schema_version": "0.1", "type": "result", "sequence": sequence,
              "request_id": "fake", "session_id": session,
              "status": step.get("status", "completed" if exit_code == 0 else "failed"),
              "exit_code": exit_code, "output": step.get("output", ""),
              "usage": step.get("usage", {"total_tokens": 10})}
    if "output_json" in step:
        result["output_json"] = step["output_json"]
    if "error" in step:
        result["error"] = step["error"]
    emit(result)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
