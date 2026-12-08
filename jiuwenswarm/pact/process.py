"""Run a bounded process, persist its raw output, and stop its process group."""
from __future__ import annotations

import json
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import time


def _registered(path: Path | None, event: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(json.dumps({"time": time.time(), **event}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
        fcntl.flock(handle, fcntl.LOCK_UN)


def stop_group(pgid: int, grace: float = 2) -> dict:
    if pgid == os.getpgrp() or pgid <= 1:
        raise ValueError("Refusing to signal the host's process group")
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return {"pgid": pgid, "already_gone": True}
    except PermissionError:
        return {"pgid": pgid, "signal_permission_denied": True}
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return {"pgid": pgid, "terminated": True}
        except PermissionError:
            # Some parent sandboxes deny a signal-0 probe once the group has
            # disappeared. Record uncertainty; never retry through another API.
            return {"pgid": pgid, "term_sent": True, "group_probe_unavailable": True}
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        return {"pgid": pgid, "term_sent": True, "kill_permission_denied": True}
    return {"pgid": pgid, "kill_sent": True}


def cleanup_registry(path: Path) -> list[dict]:
    active = {}
    for event in read_events(path):
        if event.get("event") == "start":
            active[event["pgid"]] = event
        elif event.get("event") == "cleaned":
            active.pop(event["pgid"], None)
    results = []
    for pgid in active:
        result = stop_group(pgid)
        results.append(result)
        _registered(path, {"event": "cleaned", "pgid": pgid, "host_cleanup": result})
    return results


def run_capture(command: list[str], *, cwd: Path, env: dict[str, str],
                output_dir: Path, timeout: float, stdin_text: str | None = None) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "command.json").write_text(json.dumps(command, indent=2) + "\n")
    if stdin_text is not None:
        (output_dir / "prompt.txt").write_text(stdin_text)
    started = time.time()
    timed_out = False
    registry = Path(env["PACT_PROCESS_REGISTRY"]) if env.get("PACT_PROCESS_REGISTRY") else None
    with (output_dir / "stdout.jsonl").open("wb") as out, (output_dir / "stderr.log").open("wb") as err:
        proc = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=out, stderr=err, start_new_session=True)
        try:
            _registered(registry, {"event": "start", "pid": proc.pid, "pgid": proc.pid,
                                   "output_dir": str(output_dir), "executable": command[0]})
            proc.communicate(None if stdin_text is None else stdin_text.encode(), timeout=max(0.1, timeout))
        except subprocess.TimeoutExpired:
            timed_out = True
            stop_group(proc.pid)
            proc.wait(timeout=3)
        finally:
            # The independent reviewer has its own group. The host also walks
            # the shared registry after a worker/hook crash to clean that group.
            stopped = stop_group(proc.pid)
            proc.wait(timeout=3)
            _registered(registry, {"event": "cleaned", "pgid": proc.pid, "cleanup": stopped})
    result = {"started_at": started, "ended_at": time.time(),
              "elapsed_seconds": time.time() - started,
              "exit_code": proc.returncode, "timed_out": timed_out}
    (output_dir / "process.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def read_events(path: Path) -> list[dict]:
    events = []
    if not path.exists():
        return events
    for line in path.read_text(errors="replace").splitlines():
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                events.append(item)
        except json.JSONDecodeError:
            continue
    return events


def response_text(events: list[dict]) -> str:
    for item in reversed(events):
        if item.get("type") == "result" and isinstance(item.get("result"), str):
            return item["result"]
    texts = []
    for item in events:
        if item.get("type") == "assistant":
            for part in item.get("message", {}).get("content", []):
                if part.get("type") == "text":
                    texts.append(part.get("text", ""))
    return "\n".join(texts)
