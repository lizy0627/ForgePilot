"""A failed model turn cannot replay a completed worktree write through the workbench."""
from pathlib import Path

import httpx
import pytest

from closed_loop_support import FIXED, ORIGINAL, make_loop_case, patch
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.models.errors import http_error
from test_mission_api_workflow import AnalysisProvider, analysis_gateway


@pytest.mark.asyncio
async def test_partial_write_requires_confirmed_rollback_before_another_model_turn(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe, implement=[patch()])
    gateway = analysis_gateway(case, AnalysisProvider(case))
    app = create_app(lambda _: None, store=case.events, mission_factory=lambda events:
        DeliveryWorkflow(events, case.manager, gateway, validator=case.validator))
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            created = await client.post("/api/v2/missions", json={
                "repository_path": str(case.root), "request": "Fix negative input behavior", "task_type": "bug_fix"})
            assert created.status_code == 202, created.text
            task_id = created.json()["task_id"]
            path = f"/api/v2/missions/{task_id}"
            missions = app.state.mission_host

            async def join_worker():
                # A pause is visible before the worker finishes releasing its lease.
                worker = missions._running.get(task_id)
                if worker is not None:
                    await worker

            await missions.runtime.submit(join_worker())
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
            await missions.runtime.submit(join_worker())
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
            preview = await client.post(path + "/resume", json=revision)
            assert preview.status_code == 202, preview.text
            plan = preview.json()["recovery"]
            checkpoint = case.service.runner.checkpoints.latest(task_id)
            assert checkpoint.checkpoint_type == "plan_approved"
            assert plan["blocked_reason"] is None
            assert plan["actions"] == [{"node_id": "implementer", "action": "rollback_writer",
                                        "checkpoint_id": checkpoint.checkpoint_id}]
            assert source.read_bytes() == FIXED.encode()
            assert write_calls() == expected_calls

            confirmed = await client.post(path + "/resume", json={
                "expected_revision": plan["revision"], "recovery_token": plan["token"]})
            assert confirmed.status_code == 202, confirmed.text
            await missions.runtime.submit(join_worker())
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
