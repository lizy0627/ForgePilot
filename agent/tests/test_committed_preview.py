from hashlib import sha256

from forgepilot.committed_preview import inspect_committed
from forgepilot.presets import BuildConfig
from forgepilot.process import executable
from forgepilot.workspace_manager import WorkspaceManager
from test_workspace_delivery import git


def test_existing_project_patch_preview_does_not_write_source_git(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q", "-b", "existing")
    (source / "CMakeLists.txt").write_bytes(b"project(Example)\n")
    git(source, "add", ".")
    git(source, "-c", "user.name=Tester", "-c", "user.email=t@example.org", "commit", "-qm", "source")
    (source / "new.bin").write_bytes(b"\0binary\xff")
    manager = WorkspaceManager(tmp_path / "data")
    fields = {"repository_path": str(source), "baseline_paths": ["new.bin"], "_task_id": "test"}
    config = BuildConfig(executable(None, "cmake"), executable(None, "ctest"))
    def admin_files():
        return {p.relative_to(source): sha256(p.read_bytes()).digest() for p in (source / ".git").rglob("*") if p.is_file()}
    before = admin_files()
    preview = inspect_committed(manager, fields, config)
    assert admin_files() == before
    assert not list((manager.root / "worktrees").iterdir())
    assert sorted(preview["initialization"]["preserved_files"]) == ["CMakeLists.txt", "new.bin"]
    assert "GIT binary patch" in preview["patch"]
    git(source, "add", "new.bin")
    assert inspect_committed(manager, fields, config)["identity"] != preview["identity"]
    manager.create(source, "test")
    confirmed = manager.prepare_baseline("test", ["new.bin"])
    assert confirmed["sha256"] == preview["patch_sha256"]
