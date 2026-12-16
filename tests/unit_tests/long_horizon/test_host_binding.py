# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host binding of Long Horizon runs: args, config, digest gate, controller, lock."""

from __future__ import annotations

import json
import shutil
from importlib.resources import files
from types import SimpleNamespace

import pytest
import yaml
from openjiuwen.agent_teams.runtime.background_task_controller import SwarmflowRunHandle

from jiuwenswarm.long_horizon.errors import LongHorizonHostError
from jiuwenswarm.long_horizon.host import locks
from jiuwenswarm.long_horizon.host.context import (
    LongHorizonConfig,
    current_run,
    parse_run_args,
    require_run,
)
from jiuwenswarm.long_horizon.host.controller import LongHorizonAwareController, build_run_context
from jiuwenswarm.long_horizon.host.trust import _PUBLISHED_WORKFLOW, is_published_workflow


def _handle(tmp_path, *, script=None, run_id="run-1", extra=None, config=None, project=True, args=None):
    project_dir = tmp_path / "proj"
    project_dir.mkdir(exist_ok=True)
    build_context = SimpleNamespace(
        config=config if config is not None else {},
        project_dir=str(project_dir) if project else None,
        team_ws_root=str(tmp_path / "team"),
        session_id="sess-1",
    )
    inputs = {
        "script_path": str(script or _PUBLISHED_WORKFLOW),
        "args": args if args is not None else json.dumps({"task": "add a flag", "time_budget_minutes": 30}),
    }
    inputs.update(extra or {})
    return SwarmflowRunHandle(
        task_id="task-1", run_id=run_id, abort_event=None, backend=None,
        native=SimpleNamespace(build_context=build_context), inputs=inputs, session_id="sess-1",
    )


def test_parse_run_args_accepts_json_mapping_and_plain_text():
    parsed = parse_run_args('{"task": " fix it ", "time_budget_minutes": 45, "notes": "n"}')
    assert (parsed.task, parsed.time_budget_minutes, parsed.notes) == ("fix it", 45.0, "n")
    assert parse_run_args("just do it").task == "just do it"
    assert parse_run_args({"task": "x", "time_budget_minutes": -1}).time_budget_minutes is None
    assert parse_run_args('{"task": 1}').task == ""
    assert parse_run_args(None).task == ""


def test_config_defaults_and_overrides():
    default = LongHorizonConfig.from_mapping(None)
    assert default.enabled and not default.trust_unpublished_scripts
    assert default.default_time_budget_minutes == 600.0
    template = files("jiuwenswarm").joinpath("resources", "config.yaml")
    packaged = yaml.safe_load(template.read_text(encoding="utf-8"))
    assert packaged["long_horizon"]["default_time_budget_minutes"] == default.default_time_budget_minutes
    custom = LongHorizonConfig.from_mapping({"long_horizon": {
        "enabled": False, "default_time_budget_minutes": None, "human_question_timeout_seconds": "bad",
    }})
    assert custom.enabled is False
    assert custom.default_time_budget_minutes is None
    assert custom.human_question_timeout_seconds == 600.0


def test_default_budget_is_ten_hours_and_unattended_is_session_owned(tmp_path):
    handle = _handle(tmp_path, args={"task": "add a flag", "unattended": True})
    context = build_run_context(handle, now=1000.0)
    assert context.deadline_unix == 1000.0 + 10 * 3600
    assert context.unattended is False


@pytest.mark.asyncio
async def test_headless_binding_uses_the_matching_team_session_only(tmp_path):
    from jiuwenswarm.long_horizon.host.headless import HeadlessLaunch, bind_launch

    handle = _handle(tmp_path)
    handle.session_id = ""
    with bind_launch("other-session", HeadlessLaunch(inputs=handle.inputs)):
        assert not build_run_context(handle).unattended
    with bind_launch(handle.native.build_context.session_id, HeadlessLaunch(inputs=handle.inputs)):
        assert build_run_context(handle).unattended
    assert not build_run_context(handle).unattended


def test_published_workflow_is_trusted_and_a_modified_copy_is_not(tmp_path):
    assert is_published_workflow(str(_PUBLISHED_WORKFLOW))
    copy = tmp_path / "workflow.py"
    shutil.copy2(_PUBLISHED_WORKFLOW, copy)
    assert is_published_workflow(str(copy))
    copy.write_text(copy.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    assert not is_published_workflow(str(copy))
    assert not is_published_workflow(str(tmp_path / "missing.py"))


def test_build_run_context_binds_only_trusted_enabled_runs(tmp_path):
    context = build_run_context(_handle(tmp_path), now=1000.0)
    assert context is not None
    assert context.args.task == "add a flag"
    assert context.deadline_unix == 1000.0 + 30 * 60
    assert context.artifacts_root == (tmp_path / "team").resolve() / "long-horizon" / "run-1"
    assert context.unavailable_reason is None and not context.is_resume

    untrusted = tmp_path / "other.py"
    untrusted.write_text("META = {}\n", encoding="utf-8")
    assert build_run_context(_handle(tmp_path, script=untrusted)) is None
    trusted_dev = build_run_context(_handle(
        tmp_path, script=untrusted, config={"long_horizon": {"trust_unpublished_scripts": True}}))
    assert trusted_dev is not None
    assert build_run_context(_handle(tmp_path, config={"long_horizon": {"enabled": False}})) is None


def test_build_run_context_marks_projectless_and_relaunched_runs(tmp_path):
    projectless = build_run_context(_handle(tmp_path, project=False))
    assert projectless is not None and projectless.unavailable_reason
    with pytest.raises(LongHorizonHostError):
        projectless.require_available()
    for kind in ("resume", "relaunch"):
        relaunched = build_run_context(_handle(tmp_path, extra={"_relaunch_kind": kind}))
        assert relaunched is not None and relaunched.is_resume


def test_controller_binds_in_the_registering_context_and_releases_the_lock(tmp_path):
    controller = LongHorizonAwareController()
    handle = _handle(tmp_path)
    assert current_run() is None
    controller.register(handle)
    try:
        bound = current_run()
        assert bound is not None and bound.run_id == "run-1"
        assert require_run() is bound
        assert bound.lock_held
        assert locks.holder(bound.project_dir) == "run-1"
    finally:
        controller.deregister("run-1")
    assert current_run() is None
    assert locks.holder(tmp_path / "proj") is None


def test_second_run_on_the_same_project_is_unavailable(tmp_path):
    first, second = LongHorizonAwareController(), LongHorizonAwareController()
    first.register(_handle(tmp_path, run_id="run-a"))
    try:
        second.register(_handle(tmp_path, run_id="run-b"))
        try:
            blocked = second.bound_context("run-b")
            assert blocked is not None and not blocked.lock_held
            assert "run-a" in (blocked.unavailable_reason or "")
        finally:
            second.deregister("run-b")
        assert locks.holder(tmp_path / "proj") == "run-a"
    finally:
        first.deregister("run-a")


def test_unrelated_runs_are_not_bound(tmp_path):
    controller = LongHorizonAwareController()
    script = tmp_path / "plain.py"
    script.write_text("META = {}\n", encoding="utf-8")
    controller.register(_handle(tmp_path, script=script, run_id="plain"))
    try:
        assert controller.bound_context("plain") is None
        assert current_run() is None
    finally:
        controller.deregister("plain")


def test_require_run_explains_how_to_launch():
    with pytest.raises(LongHorizonHostError) as error:
        require_run()
    assert error.value.code == "host_unbound"
