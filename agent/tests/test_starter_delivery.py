from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from forgepilot.errors import ForgePilotError
from forgepilot.workspace_manager import WorkspaceManager
from test_workspace_delivery import git


@pytest.fixture(params=[b"\xef\xbb\xbfkeep raw bytes\r\n\x00\xff", b"preserve CRLF\r\n"], ids=["binary", "text-eol"])
def starter(tmp_path, request):
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q", "-b", "任务/起步")
    git(source, "-c", "user.name=Tester", "-c", "user.email=t@example.org",
        "commit", "--allow-empty", "-qm", "initial")
    readme = source / "README.md"
    readme.write_bytes(b"staged version\r\n")
    git(source, "add", "--", "README.md")
    index = git(source, "ls-files", "-s", "--", "README.md")
    content = request.param
    (source / ".gitattributes").write_bytes(b"README.md text eol=lf\n")
    readme.write_bytes(content)
    (source / ".gitignore").write_bytes(b"*.cpp\n")
    hashes = {name: sha256((source / name).read_bytes()).hexdigest() for name in ("README.md", ".gitignore", ".gitattributes")}
    manager = WorkspaceManager(tmp_path / "data")
    task = str(uuid4())
    manager.create(source, task)
    baseline = manager.freeze_start_files(task, hashes)
    assert dict(baseline.file_hashes) == hashes
    assert git(source, "ls-tree", "-r", "HEAD") == b""
    manager.approve_plan(task, approved=True, expected=baseline)
    with manager.writer(task, expected=manager.inspect_task(task)) as worktree:
        (Path(worktree) / "main.cpp").write_bytes(b"int main() {}\n")
    final = manager.checkpoint_commit(task, kind="implementation", expected=manager.inspect_task(task))
    manager.mark_validated(task, expected=final)
    return source, manager, task, content, index


def test_squash_adds_only_generated_files_and_preserves_original_index(starter):
    source, manager, task, readme, index = starter
    token = manager.delivery_preview(task, "任务/起步")["token"]
    result = manager.deliver(task, "squash", approved=True, token=token)
    assert git(source, "rev-parse", "HEAD").decode().strip() == result["commit"]
    assert git(source, "ls-tree", "-r", "--name-only", "HEAD").splitlines() == [b"main.cpp"]
    assert git(source, "ls-files", "-s", "--", "README.md") == index
    assert (source / "README.md").read_bytes() == readme
    assert (source / "main.cpp").read_bytes().splitlines() == [b"int main() {}"]
    with pytest.raises(ForgePilotError):
        manager.deliver(task, "squash", approved=True, token=manager.delivery_preview(task, "任务/起步")["token"])
    assert git(source, "rev-list", "--count", "HEAD").strip() == b"2"


def test_concurrent_ignored_file_created_during_publication_survives(starter, monkeypatch):
    source, manager, task, _, _ = starter
    original = manager._publish_start_files
    def race(*args):
        (source / "main.cpp").write_bytes(b"user file")
        original(*args)
    monkeypatch.setattr(manager, "_publish_start_files", race)
    token = manager.delivery_preview(task, "任务/起步")["token"]
    with pytest.raises(ForgePilotError):
        manager.deliver(task, "squash", approved=True, token=token)
    assert (source / "main.cpp").read_bytes() == b"user file"
    assert git(source, "rev-list", "--count", "HEAD").strip() == b"1"
