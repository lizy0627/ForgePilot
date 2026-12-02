"""CMake project choice follows the reviewed Git baseline across preview and recovery."""
from pathlib import Path

import pytest

from forgepilot.errors import ForgePilotError
from forgepilot.missions.create import _cmake_source_selection
from test_mission_service import create, settled, setup
from test_workspace_manager import git, init_repo


def test_project_candidates_use_selected_git_paths_and_skip_examples_and_generated_trees():
    files = dict.fromkeys(("client/CMakeLists.txt", "tests/fixtures/cpp/CMakeLists.txt",
        "eval/demo/CMakeLists.txt", "client/build/CMakeLists.txt", "generated/CMakeCache.txt",
        "generated/demo/CMakeLists.txt"), "hash")
    assert _cmake_source_selection(files, {}, None) == (["client"], "client")
    assert _cmake_source_selection(files, {"CMakeLists.txt": b""}, None) == ([".", "client"], ".")
    assert _cmake_source_selection(files, {"client/CMakeLists.txt": None}, None) == (["."], ".")
    with pytest.raises(ForgePilotError, match="cmake_source_dir"):
        _cmake_source_selection(files, {}, "../other")


@pytest.mark.asyncio
async def test_ambiguous_preview_rejects_stale_choice_and_restores_child_after_restart(tmp_path, git_exe):
    committed_repo = init_repo(tmp_path, git_exe)
    for project in ("client", "tools"):
        directory = committed_repo / project
        directory.mkdir()
        (directory / "CMakeLists.txt").write_text("project(Example)\n")
    git(git_exe, committed_repo, "add", "--all")
    git(git_exe, committed_repo, "commit", "-qm", "two CMake projects")
    tasks, host = await setup(tmp_path, git_exe)
    try:
        fields = {"repository_path": str(committed_repo), "base_ref": "HEAD"}
        pending = await host.preview(**fields)
        assert pending["cmake_source_candidates"] == ["client", "tools"]
        assert pending["cmake_source_dir"] is pending["preview_token"] is pending["build"] is None
        assert not host._previews
        with pytest.raises(ForgePilotError, match="cmake_source_dir"):
            await create(host, committed_repo)
        with pytest.raises(ForgePilotError, match="cmake_source_dir"):
            await host.preview(**fields, cmake_source_dir="absent")
        preview = await host.preview(**fields, cmake_source_dir="client")
        assert preview["build"]["cmake_source_dir"] == "client"
        token = preview["preview_token"]
        with pytest.raises(ForgePilotError, match="baseline_changed"):
            await create(host, committed_repo, cmake_source_dir="tools", preview_token=token)
        made = await create(host, committed_repo, cmake_source_dir="client", preview_token=token)
        task_id = made["task_id"]
        assert (await settled(host, task_id))["status"] == "awaiting_human"
    finally:
        await host.close()
        await tasks.close()
        tasks.store.close()

    tasks, restored = await setup(tmp_path, git_exe)
    try:
        workflow = restored._workflow(task_id)
        assert workflow.mission_build_selection["cmake_source_dir"] == "client"
        assert Path(workflow.workspace.record(task_id)["repository_path"]) == committed_repo
        assert restored.get(task_id)["build_selection"] == made["build_selection"]
    finally:
        await restored.close()
        await tasks.close()
        tasks.store.close()


@pytest.mark.asyncio
async def test_child_user_preset_is_read_from_explicit_baseline(tmp_path, git_exe):
    committed_repo = init_repo(tmp_path, git_exe)
    project = committed_repo / "client"
    project.mkdir()
    (project / "CMakeLists.txt").write_text("project(Client)\n")
    (committed_repo / ".gitignore").write_text("CMakeUserPresets.json\n")
    git(git_exe, committed_repo, "add", "--all")
    git(git_exe, committed_repo, "commit", "-qm", "child with local preset")
    name = "client/CMakeUserPresets.json"
    (committed_repo / name).write_text('{"version":3,"configurePresets":[{"name":"ui","generator":"Ninja"}],'
        '"buildPresets":[{"name":"compile","configurePreset":"ui"}]}')
    tasks, host = await setup(tmp_path, git_exe)
    try:
        fields = {"repository_path": str(committed_repo), "base_ref": "HEAD"}
        initial = await host.preview(**fields)
        assert initial["cmake_source_dir"] == "client" and name in initial["changed_files"]
        await host.discard_preview(initial["preview_token"])
        selected = {"baseline_paths": [name], "configure_preset": "ui", "build_preset": "compile"}
        preview = await host.preview(**fields, **selected)
        assert dict(preview["build"]["preset_files"]).keys() == {name}
        assert preview["build"]["test_preset"] is None
        made = await create(host, committed_repo, **selected, preview_token=preview["preview_token"],
                            cmake_source_dir="client", baseline_confirmed=True)
        assert (await settled(host, made["task_id"]))["build_selection"] == made["build_selection"]
        assert git(git_exe, committed_repo, "status", "--porcelain") == b""
    finally:
        await host.close()
        await tasks.close()
