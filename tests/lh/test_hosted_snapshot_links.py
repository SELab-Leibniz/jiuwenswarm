"""Check hosted repair and publication with a dangling tracked link."""

import json
from pathlib import Path

import pytest

import partial_review_support as support


class BehavioralScript(support.Script):
    @property
    def criteria(self):
        return list(self.reviewed)


@pytest.mark.asyncio
async def test_hosted_repair_preserves_unresolved_link(tmp_path, monkeypatch):
    build = support.build_repository
    side_call = support.ScriptedNative._side_call

    def with_link(path, project):
        repo = build(path, project)
        link = repo / ".config" / "guide"
        link.parent.mkdir()
        link.symlink_to("unavailable.md")
        support.git(repo, "add", ".config/guide")
        support.git(repo, "commit", "-qm", "Keep a dangling guide link")
        return repo

    def reply(self, kwargs, prompt):
        if "[SUITE_PLANNER]" in prompt:
            return self._reply(kwargs, json.dumps(self.script.plan()))
        if "exactly one JSON object containing verdict" in prompt:
            return self._reply(kwargs, json.dumps({"verdict": "complete", "reason": "Verified."}))
        return side_call(self, kwargs, prompt)

    monkeypatch.setattr(support, "build_repository", with_link)
    monkeypatch.setattr(support.ScriptedNative, "_side_call", reply)
    run = await support.run_hosted(
        tmp_path, BehavioralScript(later_drafts=(support.COMPLETE,)),
        "--max-stalled-turns", "2", "--max-role-calls", "48",
        "--lh-diagnostics-dir", str(tmp_path / "logs"),
    )
    assert run.report["stop_reason"] == "accepted"
    assert run.report["internal_accepted"] is True
    assert run.delivered_words() == support.COMPLETE
    assert (run.repository / ".config" / "guide").readlink() == Path("unavailable.md")
    assert not (run.repository / ".config" / "unavailable.md").exists()
