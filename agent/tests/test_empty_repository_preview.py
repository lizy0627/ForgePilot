"""Regression coverage for previews of newly initialized repositories."""
import json
from pathlib import Path

import pytest

from forgepilot.errors import ForgePilotError
from forgepilot.git import SafeGit
from test_mission_service import setup
from test_workspace_manager import git


def empty_repository(tmp_path, git_exe):
    root = tmp_path / "empty source"
    root.mkdir()
    git(git_exe, root, "init", "-q")
    git(git_exe, root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "--allow-empty", "-qm", "initial")
    return root


@pytest.mark.asyncio
async def test_empty_committed_repository_can_preview_and_discard(tmp_path, git_exe):
    root = empty_repository(tmp_path, git_exe)
    before = git(git_exe, root, "rev-parse", "HEAD")
    tasks, host = await setup(tmp_path, git_exe)
    try:
        preview = await host.preview(repository_path=str(root), base_ref="HEAD")
        assert preview["base_commit"] == before.decode().strip()
        assert preview["changed_files"] == []
        pending = host._previews[preview["preview_token"]]
        snapshot = pending.workspace.inspect_task(pending.task_id)
        assert snapshot.file_hashes == {}
        record = pending.workspace.record(pending.task_id)
        assert record["status"] == "active"
        await host.discard_preview(preview["preview_token"])
        assert not Path(record["worktree_path"]).exists()
        assert git(git_exe, root, "rev-parse", "HEAD") == before
        assert git(git_exe, root, "status", "--porcelain") == b""
    finally:
        await host.close()
        await tasks.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_state", "creating"])
async def test_preview_preserves_original_creation_error(tmp_path, git_exe, monkeypatch, phase):
    root = empty_repository(tmp_path, git_exe)
    tasks, host = await setup(tmp_path, git_exe)
    original_run = SafeGit.run
    failure = ForgePilotError("git_failed", "Original creation failure")

    def fail_creation(self, args, *positional, **kwargs):
        if (phase == "before_state" and args[0] == "rev-parse") or args[0] == "read-tree":
            raise failure
        return original_run(self, args, *positional, **kwargs)

    monkeypatch.setattr(SafeGit, "run", fail_creation)
    try:
        with pytest.raises(ForgePilotError) as caught:
            await host.preview(repository_path=str(root), base_ref="HEAD")
        assert caught.value is failure
        assert host._previews == {}
        manager = host._preview_workspace()
        states = list((manager.root / "tasks").glob("*.json"))
        if phase == "creating":
            assert len(states) == 1
            state = json.loads(states[0].read_text())
            assert state["status"] == "creating"
            assert Path(state["worktree_path"]).exists()
        else:
            assert states == []
    finally:
        await host.close()
        await tasks.close()
