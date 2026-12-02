"""Exercise the desktop source-preview contract through its HTTP endpoints."""
import asyncio
from contextlib import asynccontextmanager, closing
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from forgepilot.api import create_app
from forgepilot.errors import ForgePilotError
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.workspace_manager import WorkspaceManager
from test_mission_api_workflow import poll
from test_mission_service import ControlledWorkflow
from test_workspace_manager import git


@asynccontextmanager
async def project_api(tmp_path, git_exe):
    workspace = WorkspaceManager(tmp_path / "data", git_executable=git_exe)
    with closing(SqliteEventStore(tmp_path / "missions.sqlite3", artifact_root=tmp_path / "artifacts",
                                  workspace_backend=workspace)) as store:
        app = create_app(lambda trace: None, store=store, mission_factory=lambda events: ControlledWorkflow(events, workspace))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            yield client, workspace


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["directory", "unborn", "starter", "existing"])
async def test_http_project_start(tmp_path, git_exe, kind):
    root = tmp_path / "selected"
    root.mkdir()
    readme = root / "README.md"
    working = b"local README\r\n\xff"
    if kind != "directory":
        git(git_exe, root, "init", "-b", "custom")
        readme.write_bytes(b"initially staged\n")
        git(git_exe, root, "add", "README.md")
        if kind == "existing":
            (root / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.20)\nproject(sample)\n")
            git(git_exe, root, "add", "CMakeLists.txt")
        if kind in ("existing", "starter"):
            git(git_exe, root, "-c", "user.name=User", "-c", "user.email=user@example.test", "commit", "-m", "seed")
        readme.write_bytes(working)
    endpoint = "/api/v2/missions"
    async with project_api(tmp_path, git_exe) as (client, workspace):
        async def preview():
            response = await client.post(endpoint + "/preview", json={"repository_path": str(root)})
            assert response.status_code == 200, response.text
            return response.json()

        pack = await preview()
        if kind == "directory":
            discarded = await client.delete(endpoint + "/previews/" + pack["preview_token"])
            assert discarded.status_code == 200 and list(root.iterdir()) == []
            pack = await preview()
        create = {"repository_path": str(root), "request": "Build a calculator", "preview_token": pack["preview_token"]}
        if kind != "existing":
            init = pack["initialization"]
            assert init["kind"] == kind and init["target_path"] == str(root)
            assert init["preserved_files"] == ([] if kind == "directory" else ["README.md"])
            assert init["original_branch"] == (None if kind == "directory" else "custom")
            if kind != "starter":
                denied = await client.post(endpoint, json=create)
                assert denied.status_code == 403
                if kind == "directory":
                    assert not (root / ".git").exists()
                else:
                    git(git_exe, root, "rev-parse", "--quiet", "--verify", "HEAD", allowed=(1,))
            create["initialization_confirmed"] = True
            # Retrying the same confirmed preview may arrive while the first admission is still running.
            one, two = await asyncio.gather(*(client.post(endpoint, json=create) for _ in range(2)))
            assert one.status_code == two.status_code == 202, (one.text, two.text)
            assert one.json()["task_id"] == two.json()["task_id"]
            created = one.json()
        else:
            assert pack["initialization"] == {"kind": "existing", "target_path": str(root), "original_branch": "custom",
                                               "operations": [], "preserved_files": ["CMakeLists.txt", "README.md"]}
            assert not (root / ".git/worktrees").exists() and not any((workspace.root / "tasks").iterdir())
            response = await client.post(endpoint, json=create)
            assert response.status_code == 202, response.text
            created = response.json()
        tid = created["task_id"]
        task = await poll(client, endpoint + "/" + tid, {"awaiting_human"})
        assert (await client.get(endpoint)).json()["total"] == 1
        if kind in ("unborn", "starter"):
            assert task["source_baseline"]["file_hashes"] == {"README.md": sha256(working).hexdigest()}
            assert (Path(workspace.record(tid)["worktree_path"]) / "README.md").read_bytes() == working
            assert readme.read_bytes() == working
        if kind in ("directory", "unborn"):
            initial_commit = git(git_exe, root, "rev-parse", "HEAD")
            assert git(git_exe, root, "ls-tree", "-r", "HEAD") == b""
            if kind == "unborn":
                assert git(git_exe, root, "show", ":README.md") == b"initially staged\n"
            cancelled = await client.post(endpoint + "/" + tid + "/cancel", json={"expected_revision": task["current_revision"]})
            assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled", cancelled.text
            assert git(git_exe, root, "rev-parse", "HEAD") == initial_commit


@pytest.mark.asyncio
async def test_interrupted_admission_reuses_source_commit_after_service_restart(tmp_path, git_exe, monkeypatch):
    root = tmp_path / "selected"
    root.mkdir()
    endpoint = "/api/v2/missions"
    source = {"repository_path": str(root)}
    request = {**source, "request": "Build a calculator", "initialization_confirmed": True}

    async with project_api(tmp_path, git_exe) as (client, workspace):
        preview = (await client.post(endpoint + "/preview", json=source)).json()
        assert preview["initialization"]["operations"] == ["git_init", "empty_commit"]
        def interrupt(*args, **kwargs):
            raise ForgePilotError("workspace_lease_busy", "Simulated interruption before allocating the task tree")
        with monkeypatch.context() as patch:
            patch.setattr(workspace, "create", interrupt)
            interrupted = await client.post(endpoint, json={**request, "preview_token": preview["preview_token"]})
        assert interrupted.json()["error"]["code"] == "workspace_lease_busy"
        assert (await client.get(endpoint)).json()["total"] == 0
        initial_commit = git(git_exe, root, "rev-parse", "HEAD").decode().strip()

    async with project_api(tmp_path, git_exe) as (client, _):
        preview = (await client.post(endpoint + "/preview", json=source)).json()
        assert preview["source_head"] == initial_commit and preview["initialization"]["operations"] == []
        confirmed = {**request, "preview_token": preview["preview_token"]}
        created = await client.post(endpoint, json=confirmed)
        assert created.status_code == 202, created.text
        tid = created.json()["task_id"]
        task_path = f"{endpoint}/{tid}"
        task = await poll(client, task_path, {"awaiting_human"})
        assert task["source_baseline"]["source_commit"] == initial_commit
        cancelled = await client.post(task_path + "/cancel", json={"expected_revision": task["current_revision"]})
        assert cancelled.json()["status"] == "cancelled"

    async with project_api(tmp_path, git_exe) as (client, _):
        replayed = await client.post(endpoint, json=confirmed)
        assert replayed.status_code == 202, replayed.text
        assert replayed.json()["task_id"] == tid and replayed.json()["status"] == "cancelled"
        assert (await client.get(endpoint)).json()["total"] == 1
        assert git(git_exe, root, "rev-parse", "HEAD").decode().strip() == initial_commit
        assert git(git_exe, root, "rev-list", "--count", "HEAD").strip() == b"1"
