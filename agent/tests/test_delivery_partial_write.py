"""A failed model turn cannot replay a completed worktree write through the workbench."""
from pathlib import Path
from time import monotonic

import httpx
import pytest

from closed_loop_support import FIXED, ORIGINAL, make_loop_case, patch
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.models.errors import http_error
from test_mission_api_workflow import AnalysisProvider, analysis_gateway
from test_mission_scope_expansion import begin_writer, client_for, mission_at, scope_app


async def join_worker(missions, task_id):
    # A pause is visible before the worker finishes releasing its lease.
    worker = missions._running.get(task_id)
    if worker is not None:
        await worker


@pytest.mark.asyncio
@pytest.mark.parametrize("max_calls", [2, 3])
async def test_partial_write_requires_confirmed_rollback_before_another_model_turn(
        tmp_path, git_exe, max_calls, monkeypatch):
    case = await make_loop_case(tmp_path, git_exe, implement=[patch()])
    gateway = analysis_gateway(case, AnalysisProvider(case))
    app = create_app(lambda _: None, store=case.events, mission_factory=lambda events:
        DeliveryWorkflow(events, case.manager, gateway, validator=case.validator,
            limits=case.service.limits.model_copy(update={"max_model_calls": max_calls})))
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            created = await client.post("/api/v2/missions", json={
                "repository_path": str(case.root), "request": "Fix negative input behavior", "task_type": "bug_fix"})
            assert created.status_code == 202, created.text
            task_id = created.json()["task_id"]
            path = f"/api/v2/missions/{task_id}"
            missions = app.state.mission_host

            await missions.runtime.submit(join_worker(missions, task_id))
            waiting = (await client.get(path)).json()
            assert waiting["status"] == "awaiting_human"
            source = Path(case.manager.record(task_id)["worktree_path"]) / "src/value.cpp"
            model_preimages = []

            def rate_limit_after_first_write(turn):
                model_preimages.append(source.read_bytes())
                if turn > 1:
                    raise http_error(429)

            def write_calls():
                return [(event.payload["tool"], event.payload["path"], event.payload["success"])
                        for event in case.events.graphs.graph_events(task_id)
                        if event.event_type == "tool.completed" and event.payload["operation"] == "write"]

            case.providers["implement"].hook = rate_limit_after_first_write
            approval = await client.post(path + "/approvals", json={
                "expected_revision": waiting["current_revision"], "decision": "approved",
                **{key: waiting["review"][key] for key in ("task_spec_hash", "plan_hash", "scope_hash")}})
            assert approval.status_code == 202, approval.text
            await missions.runtime.submit(join_worker(missions, task_id))
            graph = (await client.get(path + "/graph")).json()
            writer = next(n for n in graph["nodes"] if n["node_id"] == "implementer")
            assert (writer["result"]["error_summary"], writer["result"]["failure_kind"]) == (
                "llm_http", "model_rate_limit")
            assert graph["status"] == writer["status"] == "retryable"
            assert (writer["attempt"], writer["retry_actions"], writer["pending_action"]) == (1, ["resume"], None)
            assert source.read_bytes() == FIXED.encode()
            assert writer["result"]["output_artifact_ids"] == []
            expected_calls = [("repository_apply_patch", "src/value.cpp", True)]
            assert write_calls() == expected_calls

            revision = {"expected_revision": graph["current_revision"]}
            denied = await client.post(path + "/retry", json={**revision, "node_id": "implementer"})
            assert denied.status_code == 409 and denied.json()["error"]["code"] == "recovery_required"
            before_preview = case.events._db.total_changes
            preview = await client.post(path + "/resume", json=revision)
            assert preview.status_code == 202, preview.text
            assert case.events._db.total_changes == before_preview
            plan = preview.json()["recovery"]
            checkpoint = case.service.runner.checkpoints.latest(task_id)
            assert checkpoint.checkpoint_type == "plan_approved"
            if max_calls == 2:
                assert writer["result"]["metrics"]["model_calls"] == max_calls
                assert plan["blocked_reason"] == "model_budget_unavailable"
                assert plan["blocked_node_id"] == "implementer" and not plan["requires_confirmation"]
                assert not plan["actions"] and not plan["token"]
                assert source.read_bytes() == FIXED.encode() and write_calls() == expected_calls
                return
            assert plan["blocked_reason"] is None
            assert plan["actions"] == [{"node_id": "implementer", "action": "rollback_writer",
                                        "checkpoint_id": checkpoint.checkpoint_id}]
            assert source.read_bytes() == FIXED.encode()
            assert write_calls() == expected_calls

            # Confirmation rechecks the deadline before restoring files.
            with monkeypatch.context() as clock:
                clock.setattr("forgepilot.models.accounting.monotonic", lambda: monotonic() + 3601)
                expired = await client.post(path + "/resume", json={
                    "expected_revision": plan["revision"], "recovery_token": plan["token"]})
                assert expired.is_client_error and expired.json()["error"]["code"] == "recovery_changed"
                assert source.read_bytes() == FIXED.encode() and write_calls() == expected_calls

            confirmed = await client.post(path + "/resume", json={
                "expected_revision": plan["revision"], "recovery_token": plan["token"]})
            assert confirmed.status_code == 202, confirmed.text
            await missions.runtime.submit(join_worker(missions, task_id))
            resumed = (await client.get(path + "/graph")).json()
            writer = next(n for n in resumed["nodes"] if n["node_id"] == "implementer")
            assert writer["attempt"] == 2 and writer["status"] == "retryable"
            assert model_preimages == [ORIGINAL.encode(), FIXED.encode(), ORIGINAL.encode()]
            assert source.read_bytes() == (case.root / "src/value.cpp").read_bytes() == ORIGINAL.encode()
            assert write_calls() == expected_calls
            assert case.providers["repair"].seen == []
    finally:
        await gateway.aclose()
        await case.gateway.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("node_id,stage", [("implementer", "实现"), ("draft_task_spec", "分析")])
async def test_restart_preview_names_spent_model_node_without_replaying(tmp_path, git_exe, node_id, stage):
    class RateLimitedAnalyst(AnalysisProvider):
        async def chat(self, messages, tools=None):
            raise http_error(429)

    case = await make_loop_case(tmp_path, git_exe, implement=[patch()])
    analyst = RateLimitedAnalyst(case) if node_id == "draft_task_spec" else AnalysisProvider(case)

    def rate_limit_after_write(turn):
        if turn > 1:
            raise http_error(429)

    case.providers["implement"].hook = rate_limit_after_write
    try:
        async with scope_app(case, tmp_path, git_exe, analyst_provider=analyst) as app, client_for(app) as client:
            if node_id == "implementer":
                path, _ = await begin_writer(client, case)
            else:
                response = await client.post("/api/v2/missions", json={
                    "repository_path": str(case.root), "request": "Clamp negative inputs", "task_type": "bug_fix"})
                assert response.status_code == 202, response.text
                path = "/api/v2/missions/" + response.json()["task_id"]
            host = app.state.mission_host
            await host.runtime.submit(join_worker(host, path.rsplit("/", 1)[1]))
            mission, nodes = await mission_at(client, path, "retryable")
            assert nodes[node_id]["attempt"] == 1
            task_id = mission["task_id"]
            source = Path(case.manager.record(task_id)["worktree_path"]) / "src/value.cpp"
            expected = FIXED.encode() if node_id == "implementer" else ORIGINAL.encode()
            assert source.read_bytes() == expected

        async with scope_app(case, tmp_path, git_exe, restart=True) as app, client_for(app) as client:
            store = app.state.mission_host.store
            mission = (await client.get(path)).json()
            assert mission["recovery_required"]
            revision = mission["current_revision"]
            events = store.graphs.graph_events(task_id)
            before_preview = store._db.total_changes
            for _ in range(2):
                response = await client.post(path + "/resume", json={"expected_revision": revision})
                assert response.status_code == 202, response.text
                plan = response.json()["recovery"]
                assert plan["blocked_reason"] == "model_budget_unavailable" and not plan["token"]
                assert plan["blocked_node_id"] == node_id
                assert plan["blocked_detail"] == f"{stage}重启后无法确认剩余预算，请创建新任务。"
                assert not plan["requires_confirmation"]
                assert store._db.total_changes == before_preview
            denied = await client.post(path + "/resume", json={
                "expected_revision": revision, "recovery_token": "0" * 64})
            assert denied.status_code == 409, denied.text
            assert store.graphs.graph_events(task_id) == events
            assert source.read_bytes() == expected
    finally:
        await case.gateway.aclose()
