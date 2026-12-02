"""Read-only mission context survives restart and never inspects today's tree."""
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from forgepilot.api import create_app
from forgepilot.sqlite_store import SqliteEventStore
from test_bootstrap_analysis import mission_host, repository
from test_mission_service import create, settled


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [{}, {"README.md": b"Starter project\n"}, {"main.cpp": b"int main() {}\n"}],
                         ids=["empty", "starter", "existing"])
async def test_mission_context_is_readable_after_restart_without_models(tmp_path, git_exe, files):
    root = repository(tmp_path, git_exe, files)
    async with mission_host(tmp_path, git_exe) as case:
        made = await create(case.missions, root, request="Create a calculator", task_type="feature")
        task_id = made["task_id"]
        waiting = await settled(case.missions, task_id)
        context = waiting["project_context"]
        if "main.cpp" not in files:
            hashes = {name: sha256(data).hexdigest() for name, data in files.items()}
            assert context == {"mode": "bootstrap", "initial_file_count": len(files),
                               **({"initial_file_hashes": hashes} if files else {}),
                               "base_commit": case.manager.inspect_task(task_id).head_commit}
            assert waiting["status"] == "awaiting_human"
            # The display must not turn off bootstrap when implementation adds files.
            worktree = Path(case.manager.record(task_id)["worktree_path"])
            (worktree / "created.cpp").write_text("int main() {}\n", encoding="utf-8")
        else:
            assert context is None
        assert case.missions.get(task_id)["project_context"] == context

    case.events.close()
    store = SqliteEventStore(tmp_path / "missions.sqlite3", artifact_root=tmp_path / "artifacts")
    app = create_app(lambda _: None, store=store)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            response = await client.get(f"/api/v2/missions/{task_id}")
            assert response.status_code == 200, response.text
            assert response.json()["project_context"] == context
            assert app.state.mission_host._services == {}
    finally:
        store.close()


@pytest.mark.asyncio
async def test_historical_graph_without_initialization_context_stays_ordinary(tmp_path):
    from test_mission_history import seed

    store = SqliteEventStore(artifact_root=tmp_path / "artifacts")
    app = create_app(lambda _: None, store=store)
    try:
        task_id = seed(store, 1)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            response = await client.get(f"/api/v2/missions/{task_id}")
            assert response.status_code == 200, response.text
            assert response.json()["project_context"] is None
    finally:
        store.close()
