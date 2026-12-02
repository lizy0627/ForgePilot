"""Preview and confirmation against real local directories, Git refs and indexes."""
from hashlib import sha256

import pytest

from forgepilot import start_state
from forgepilot.errors import ForgePilotError
from forgepilot.workspace_manager import WorkspaceManager
from test_workspace_manager import git


@pytest.fixture
def project(tmp_path, git_exe):
    root = tmp_path / "用户 project"
    root.mkdir()
    manager = WorkspaceManager(tmp_path / "data", git_executable=git_exe)
    return root, manager


def test_directory_preview_and_interrupted_publication(project, git_exe, monkeypatch):
    root, workspace = project
    state = start_state.inspect_start(workspace, root)
    assert state.public() == {"target_path": str(root), "kind": "directory", "original_branch": None,
                              "operations": ["git_init", "empty_commit"], "preserved_files": []}
    assert list(root.iterdir()) == []
    publish = start_state._publish_directory

    def interrupt(source, destination):
        publish(source, destination)
        raise RuntimeError("response lost")

    with monkeypatch.context() as patch:
        patch.setattr(start_state, "_publish_directory", interrupt)
        with pytest.raises(RuntimeError, match="response lost"):
            start_state.confirm_start(workspace, state, "request-one")
    head = start_state.confirm_start(workspace, state, "request-one")
    assert head == git(git_exe, root, "rev-parse", "HEAD").decode().strip()
    assert git(git_exe, root, "ls-tree", "HEAD") == b""
    assert git(git_exe, root, "rev-list", "--count", "HEAD").strip() == b"1"


def test_unborn_branch_preserves_staged_and_working_bytes(project, git_exe):
    root, workspace = project
    git(git_exe, root, "init", "-b", "topic/custom")
    readme = root / "README.md"
    readme.write_bytes(b"staged\r\n")
    git(git_exe, root, "-c", "core.autocrlf=false", "add", "README.md")
    readme.write_bytes(b"working\r\n\xff")
    original_index = (root / ".git/index").read_bytes()
    state = start_state.inspect_start(workspace, root)
    assert state.original_branch == "topic/custom" and state.kind == "unborn"
    assert state.file_hashes == {"README.md": sha256(readme.read_bytes()).hexdigest()}
    head = start_state.confirm_start(workspace, state, "unborn-request")
    assert start_state.confirm_start(workspace, state, "unborn-request") == head
    assert (root / ".git/index").read_bytes() == original_index
    assert git(git_exe, root, "symbolic-ref", "--short", "HEAD").strip() == b"topic/custom"
    assert git(git_exe, root, "ls-tree", "HEAD") == b""
    assert git(git_exe, root, "show", ":README.md") == b"staged\r\n"
    assert readme.read_bytes() == b"working\r\n\xff"


@pytest.mark.parametrize("change", ["worktree", "branch", "index", "directory"])
def test_unborn_preview_detects_changes(project, git_exe, change):
    root, workspace = project
    git(git_exe, root, "init", "-b", "original")
    (root / "README").write_bytes(b"old")
    state = start_state.inspect_start(workspace, root)
    if change == "worktree":
        (root / "README").write_bytes(b"new")
    elif change == "branch":
        git(git_exe, root, "symbolic-ref", "HEAD", "refs/heads/other")
    elif change == "index":
        git(git_exe, root, "add", "README")
    else:
        (root / "empty").mkdir()
    with pytest.raises(ForgePilotError) as exc:
        start_state.confirm_start(workspace, state, "changed")
    assert exc.value.code == "baseline_changed"
    git(git_exe, root, "rev-parse", "--quiet", "--verify", "HEAD", allowed=(1,))


def test_starter_and_code_routing(project, git_exe):
    root, workspace = project
    git(git_exe, root, "init", "-b", "starter")
    (root / "README").write_bytes(b"read me")
    git(git_exe, root, "add", "README")
    git(git_exe, root, "-c", "user.name=User", "-c", "user.email=user@example.test", "commit", "-m", "initial")
    (root / ".env").write_bytes(b"secret")
    state = start_state.inspect_start(workspace, root)
    assert state.kind == "starter" and not state.operations
    assert start_state.confirm_start(workspace, state, "starter") == state.head
    (root / "main.cpp").write_bytes(b"int main() {}")
    assert set(start_state.inspect_start(workspace, root).file_hashes) == {"main.cpp", "README"}
    git(git_exe, root, "add", "main.cpp")
    git(git_exe, root, "-c", "user.name=User", "-c", "user.email=user@example.test", "commit", "-m", "add code")
    assert start_state.inspect_start(workspace, root) is None


@pytest.mark.parametrize("has_git", [False, True])
def test_ignore_rules_exclude_private_files_and_reconfirm_on_change(project, git_exe, has_git):
    root, workspace = project
    if has_git:
        git(git_exe, root, "init", "-b", "feature")
    (root / ".gitignore").write_bytes(b"*.private\noutput/\n")
    (root / "notes.private").write_bytes(b"local only")
    (root / "output").mkdir()
    (root / "output/private.cpp").write_bytes(b"local only")
    state = start_state.inspect_start(workspace, root)
    assert set(state.file_hashes) == {".gitignore"}
    (root / ".gitignore").write_bytes(b"output/\n")
    with pytest.raises(ForgePilotError, match="baseline_changed"):
        start_state.confirm_start(workspace, state, "ignore-rules")
    assert (root / ".git").exists() == has_git


def test_competing_git_initialization_during_publication(project, git_exe, monkeypatch):
    root, workspace = project
    state = start_state.inspect_start(workspace, root)
    publish = start_state._publish_directory

    def compete(source, destination):
        git(git_exe, root, "init", "-b", "user-init")
        (root / ".git/user-data").write_bytes(b"preserve")
        return publish(source, destination)

    monkeypatch.setattr(start_state, "_publish_directory", compete)
    with pytest.raises(ForgePilotError, match="baseline_changed"):
        start_state.confirm_start(workspace, state, "compete")
    assert git(git_exe, root, "symbolic-ref", "--short", "HEAD").strip() == b"user-init"
    assert (root / ".git/user-data").read_bytes() == b"preserve"
    git(git_exe, root, "rev-parse", "--verify", "--quiet", "HEAD", allowed=(1,))


def test_replaced_git_marker_forces_new_confirmation(project, git_exe):
    root, workspace = project
    git(git_exe, root, "init", "-b", "same")
    state = start_state.inspect_start(workspace, root)
    (root / ".git").rename(root.parent / "previous-git")
    git(git_exe, root, "init", "-b", "same")
    with pytest.raises(ForgePilotError, match="baseline_changed"):
        start_state.confirm_start(workspace, state, "replaced")
    git(git_exe, root, "rev-parse", "--quiet", "--verify", "HEAD", allowed=(1,))
