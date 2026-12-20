"""Exercise writer scope expansion over HTTP with real Git, CMake, CTest and oracle."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from threading import Event
from uuid import uuid4

import httpx
import pytest

from closed_loop_support import ORIGINAL, create, done, make_loop_case, patch, response, review_response
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.artifacts import create_artifact
from forgepilot.changes import ChangeSet
from forgepilot.errors import ForgePilotError
from forgepilot.http_api.events import MissionEventStream
from forgepilot.missions.change_review import MissionChangeReview
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from forgepilot.orchestration.checkpoint import CheckpointStore
from forgepilot.orchestration.models import GraphDefinition
from forgepilot.orchestration.scope_expansion import ScopeExpansionStore, _revised_contents
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.validation import ValidationService
from forgepilot.workspace_manager import WorkspaceManager
from test_mission_api_workflow import AnalysisProvider, assert_file_comparison, frames, poll, settled_candidate
from test_workspace_manager import git


HELPER = "clamp.hpp"
HEADER = "inline int clamp_input(int n) { return n < 0 ? 0 : n; }\n"
USES_HELPER = '#include "../clamp.hpp"\nint value(int input) { return clamp_input(input); }\n'
PARTIAL = "// awaiting approval for header\n"
REQUEST = {"path": HELPER, "reason": "Share the clamp implementation via this header",
           "plan_step_id": "STEP-1", "acceptance_criteria_ids": ["AC-1"]}
HASHES = ("task_spec_hash", "plan_hash", "scope_hash")


def request_scope():
    return response(json.dumps({"status": "awaiting_human", "summary": "Need the shared header",
                                "scope_expansion": {"files": [REQUEST]}}))


@asynccontextmanager
async def scope_app(case, tmp_path, git_exe, *, restart=False, analyst_provider=None):
    # Reopen all durable state and use fresh service, validator and model budget
    # instances. Only the offline providers' queues represent the external model.
    manager = WorkspaceManager(tmp_path / "host data", git_executable=git_exe) if restart else case.manager
    store = (SqliteEventStore(tmp_path / "closed-loop.sqlite3", workspace_backend=manager,
                             artifact_root=tmp_path / "artifact store") if restart else case.events)
    base = case.gateway.router.configuration
    analyst = ModelProfile(profile_id="analysis", base_url="http://127.0.0.1:1/v1",
        api_key_ref="env:FORGEPILOT_API_KEY", model="fake-analysis", family="analyst")
    config = ModelConfiguration(profiles=(*base.profiles, analyst), routes=(*base.routes,
        ModelRoute(route_id="analysis", primary="analysis"), ModelRoute(route_id="orchestration", primary="analysis")))
    providers = {**case.providers, "analysis": analyst_provider or AnalysisProvider(case)}
    gateway = ModelGateway(config, secret_resolver=lambda _: "offline-only",
        provider_factory=lambda profile, _: providers[profile.profile_id])
    validator = ValidationService(manager, case.validator.profile, build_root=case.validator.guard.root,
        oracle=case.validator.oracle, generator="Visual Studio 17 2022", architecture="x64")
    app = create_app(lambda trace: None, store=store, git_executable=git_exe,
        mission_factory=lambda events: DeliveryWorkflow(events, manager, gateway, validator=validator))
    try:
        yield app
    finally:
        await gateway.aclose()
        store.close()


@asynccontextmanager
async def client_for(app):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            yield client


@asynccontextmanager
async def server(case, tmp_path, git_exe, *, restart=False):
    async with scope_app(case, tmp_path, git_exe, restart=restart) as app, client_for(app) as client:
        yield client


async def mission_at(client, path, status):
    mission = await poll(client, path, {"awaiting_human", "retryable", "failed", "cancelled", "succeeded"})
    graph = (await client.get(path + "/graph")).json()
    nodes = {node["node_id"]: node for node in graph["nodes"]}
    assert mission["status"] == status, {key: node["result"] for key, node in nodes.items() if node["result"]}
    return mission, nodes


async def begin_writer(client, case):
    created = await client.post("/api/v2/missions", json={"repository_path": str(case.root),
        "request": "Clamp negative inputs via a shared header", "task_type": "bug_fix"})
    assert created.status_code == 202, created.text
    path = "/api/v2/missions/" + created.json()["task_id"]
    mission, nodes = await mission_at(client, path, "awaiting_human")
    assert {key: node["pending_action"] for key, node in nodes.items() if node["pending_action"]} == {
        "execution_approval": "execution"}
    review = mission["review"]
    decision = await client.post(path + "/approvals", json={"decision": "approved",
        "expected_revision": mission["current_revision"], **{key: review[key] for key in HASHES}})
    assert decision.status_code == 202, decision.text
    return path, review


@contextmanager
def pause_after_writes(provider, count):
    """Hold the next model call so HTTP reads see writes before the node publishes its ChangeSet."""
    entered = [Event() for _ in range(count)]
    release = [Event() for _ in entered]
    chat = provider.chat
    previous = len(provider.seen)

    async def pause(messages, tools=None):
        calls = len(provider.seen) - previous
        if 1 <= calls <= count:
            entered[calls - 1].set()
            assert await asyncio.to_thread(release[calls - 1].wait, 30)
        return await chat(messages, tools)

    async def wait(index):
        if index:
            release[index - 1].set()
        # The first repair call follows real CMake configuration and a failed build.
        assert await asyncio.to_thread(entered[index].wait, 180)

    provider.chat = pause
    try:
        yield wait
    finally:
        provider.chat = chat
        for gate in release:
            gate.set()


async def pending(client, path, writer):
    mission, nodes = await mission_at(client, path, "awaiting_human")
    assert nodes[writer]["status"] == "awaiting_human", nodes[writer]
    assert {key: node["pending_action"] for key, node in nodes.items() if node["pending_action"]} == {
        writer: "scope_expansion"}
    result = await client.get(path + "/scope-expansion")
    assert result.status_code == 200, result.text
    preview = result.json()
    assert preview["files"] == [REQUEST]
    assert (preview["node_id"], preview["attempt"]) == (writer, 1)
    assert preview["checkpoint_id"] and "checkpoint" in preview["replay_behavior"].lower()
    assert preview["revision"] == mission["current_revision"]
    return preview, nodes


async def assert_pause_has_no_generic_resume(client, path, mission, nodes, writer):
    assert nodes[writer]["retry_actions"] == []
    payload = {"expected_revision": mission["current_revision"]}
    preview = await client.post(path + "/resume", json=payload)
    assert preview.status_code == 409 and preview.json()["error"]["code"] == "invalid_state", preview.text
    assert (await client.get(path)).json() == mission
    assert {n["node_id"]: n for n in (await client.get(path + "/graph")).json()["nodes"]} == nodes


def decide(preview, decision):
    return {"approval_type": "scope_expansion", "decision": decision,
            "expected_revision": preview["revision"], **{key: preview[key] for key in HASHES}}


async def deliver(client, path, case, preview, original):
    confirmation = decide(preview, "approved")
    conflict = await client.post(path + "/approvals", json={**confirmation, "scope_hash": "0" * 64})
    assert conflict.status_code == 409, conflict.text
    accepted = await client.post(path + "/approvals", json=confirmation)
    assert accepted.status_code == 202, accepted.text
    mission, nodes = await mission_at(client, path, "succeeded")
    duplicate = await client.post(path + "/approvals", json=confirmation)
    assert duplicate.status_code == 409, duplicate.text
    duplicate = await client.post(path + "/approvals", json={
        **confirmation, "expected_revision": mission["current_revision"]})
    assert duplicate.status_code == 409, duplicate.text
    assert mission["task_id"] == path.rsplit("/", 1)[1]
    assert all(node["pending_action"] is None for node in nodes.values())
    assert nodes[preview["node_id"]]["attempt"] == 2
    assert nodes["baseline_capture"]["attempt"] == 1

    artifacts = (await client.get(path + "/artifacts")).json()["items"]
    by_id = {a["artifact_id"]: a for a in artifacts}
    bundle, = [a["content"] for a in artifacts if a["artifact_type"] == "DeliveryBundle"]
    changes = by_id[bundle["change_set_artifact_id"]]
    if preview["partial_change_set_artifact_id"]:
        partial_changes = by_id[preview["partial_change_set_artifact_id"]]["content"]["files"]
        assert "".join(item["unified_diff"] for item in partial_changes) == preview["partial_patch"]
    validation = by_id[bundle["validation_report_artifact_id"]]["content"]
    review = by_id[bundle["review_report_artifact_id"]]
    assert validation["tests_passed"] > 0 and validation["hidden_oracle"] == "passed"
    assert {"configure", "build", "test"} <= {c["kind"] for c in validation["commands"]}
    assert review["content"]["recommend_delivery"] and changes["artifact_id"] in review["parent_artifact_ids"]
    plan = by_id[changes["content"]["execution_plan_artifact_id"]]
    spec = by_id[plan["content"]["task_spec_artifact_id"]]
    assert spec["artifact_id"] in review["parent_artifact_ids"]
    assert plan["content_sha256"] == preview["plan_hash"] != original["plan_hash"]
    assert spec["content_sha256"] == preview["task_spec_hash"] != original["task_spec_hash"]
    old_plan = by_id[original["plan_artifact_id"]]["content"]
    assert HELPER not in old_plan["steps"][0]["expected_files"]
    assert HELPER in plan["content"]["steps"][0]["expected_files"]
    assert plan["content"]["steps"][0]["file_criteria"] == [
        {key: REQUEST[key] for key in ("path", "reason", "acceptance_criteria_ids")}]
    assert {item["path"] for item in changes["content"]["files"]} == {"src/value.cpp", HELPER}
    final_patch = (await client.get(path + "/diff")).json()["patch"]
    assert "clamp_input(input)" in final_patch and HEADER.strip() in final_patch and PARTIAL.strip() not in final_patch

    package = await client.post(path + "/delivery", json={"expected_revision": mission["current_revision"]})
    assert package.status_code == 200, package.text
    package = package.json()
    exported = await client.post(path + "/delivery", json={"expected_revision": package["mission"]["current_revision"],
        "mode": "patch", "token": package["delivery"]["token"]})
    assert exported.status_code == 200, exported.text
    assert exported.json()["delivery"]["mode"] == "patch"
    events = frames((await client.get(path + "/events")).text)
    requested, = [event for _, event in events if event["event_type"] == "approval.required"
                  and event["data"].get("approval_type") == "scope_expansion"]
    assert requested["node_id"] == preview["node_id"]
    for key in ("checkpoint_id", "partial_change_set_artifact_id", "attempt"):
        assert requested["data"][key] == preview[key]
    assert (case.root / "src/value.cpp").read_bytes() == ORIGINAL.encode()
    assert not (case.root / HELPER).exists()
    return nodes


@pytest.mark.asyncio
async def test_implementer_requests_before_writing_and_delivers(tmp_path, git_exe, monkeypatch):
    case = await make_loop_case(tmp_path, git_exe, implement=[
        request_scope(), create(HELPER, HEADER), patch(after=USES_HELPER), done()])
    try:
        async with server(case, tmp_path, git_exe) as client:
            path, original = await begin_writer(client, case)
            preview, _ = await pending(client, path, "implementer")
            assert preview["partial_change_set_artifact_id"] is None and preview["partial_patch"] == ""
            latest = CheckpointStore.latest
            with monkeypatch.context() as changed:
                changed.setattr(CheckpointStore, "latest", lambda store, task_id:
                                replace(latest(store, task_id), checkpoint_id=str(uuid4())))
                denied = await client.post(path + "/approvals", json=decide(preview, "approved"))
                assert denied.status_code == 409 and denied.json()["error"]["code"] == "checkpoint_integrity"
            assert (await client.get(path + "/scope-expansion")).json() == preview
            await deliver(client, path, case, preview, original)
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
async def test_repair_partial_replayed_after_restart_with_original_budget_and_baseline(tmp_path, git_exe):
    repaired = "// boundary fix\n" + USES_HELPER
    case = await make_loop_case(tmp_path, git_exe, implement=[patch(after=USES_HELPER), done()],
        repair=[patch(USES_HELPER, PARTIAL + USES_HELPER), request_scope(), create(HELPER, HEADER),
                patch(USES_HELPER, repaired), done()])
    try:
        async with server(case, tmp_path, git_exe) as client:
            first = {"scope": "node", "node_id": "repair_1", "attempt": 1}
            with pause_after_writes(case.providers["repair"], 1) as wait:
                path, original = await begin_writer(client, case)
                await wait(0)
                task_id = path.rsplit("/", 1)[1]
                page, _ = file_events(case.events, task_id)
                assert [(event.node_id, event.data["after_sha256"]) for event in page] == [
                    ("implementer", sha256(USES_HELPER.encode()).hexdigest()),
                    ("repair_1", sha256((PARTIAL + USES_HELPER).encode()).hexdigest()),
                ]
                await assert_file_comparison(client, path, "src/value.cpp", USES_HELPER, PARTIAL + USES_HELPER, **first)
                await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, PARTIAL + USES_HELPER)
            preview, before = await pending(client, path, "repair_1")
            assert preview["partial_change_set_artifact_id"] and PARTIAL.strip() in preview["partial_patch"]
            paused = (await client.get(path + "/changes")).json()
            assert paused["can_keep"] and not paused["can_undo"]
            attempt = await assert_file_comparison(client, path, "src/value.cpp", USES_HELPER, PARTIAL + USES_HELPER, **first)
            integrity = case.validator.guard.root / task_id / "integrity.json"
            first_baseline = integrity.read_bytes()
            # Simulate an implementation completed before per-write snapshots
            # existed. Its frozen input, checkpoint, and ChangeSet still exist.
            with case.events.transaction() as db:
                assert db.execute("DELETE FROM mission_review_files WHERE task_id=? AND node_id='implementer'",
                                  (task_id,)).rowcount == 1
        async with server(case, tmp_path, git_exe, restart=True) as client:
            await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, USES_HELPER,
                                         scope="node", node_id="implementer", attempt=1)
            persisted, nodes = await pending(client, path, "repair_1")
            assert not (await client.get(path + "/changes")).json()["can_undo"]
            await assert_pause_has_no_generic_resume(client, path, (await client.get(path)).json(), nodes, "repair_1")
            assert persisted["revision"] > preview["revision"]
            assert persisted == {**preview, "revision": persisted["revision"]}
            stale = await client.post(path + "/approvals", json=decide(preview, "approved"))
            assert stale.status_code == 409, stale.text
            after = await deliver(client, path, case, persisted, original)
            assert after["implementer"] == before["implementer"]
            assert after["validation_0"] == before["validation_0"]
            assert after["repair_2"]["attempt"] == 0
            assert after["repair_1"]["result"]["metrics"]["model_calls"] == 5
            assert after["repair_1"]["result"]["metrics"]["tool_calls"] == 3
            assert integrity.read_bytes() == first_baseline
            assert git(git_exe, case.root, "status", "--porcelain") == b""
            historical = await assert_file_comparison(client, path, "src/value.cpp", USES_HELPER, PARTIAL + USES_HELPER, **first)
            assert historical["comparison_id"] == attempt["comparison_id"]
            second = {**first, "attempt": 2}
            replay = await assert_file_comparison(client, path, HELPER, None, HEADER, **second)
            await assert_file_comparison(client, path, "src/value.cpp", USES_HELPER, repaired, **second)
            assert {item["path"] for item in replay["files"]} == {HELPER, "src/value.cpp"}
            assert replay["comparison_id"] != attempt["comparison_id"]
            stale = await client.get(path + "/changes/file", params={
                **first, "attempt": 2, "comparison_id": attempt["comparison_id"], "path": HELPER})
            assert stale.status_code == 409, stale.text
            cumulative = await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, repaired)
            assert not cumulative["can_keep"] and not cumulative["can_undo"]
            assert {item["path"] for item in cumulative["files"]} == {"src/value.cpp", HELPER}
            assert (await client.get(path + "/changes", params={**first, "attempt": 3})).status_code == 404
    finally:
        await case.gateway.aclose()


def file_events(store, task_id, cursor=None):
    subscription = MissionEventStream(store.missions, page_size=256).subscribe(task_id, cursor)
    try:
        events, _ = subscription.read()
        writes = [event for event in events if event.event_type == "workspace.file_changed"]
        return writes, events[-1].event_id if events else cursor
    finally:
        subscription.close()


@pytest.mark.asyncio
async def test_selection_feedback_revises_current_candidate_and_preserves_history(tmp_path, git_exe):
    source = "src/value.cpp"
    initial = ("int value(int input) {\n    // 💡判断负数\n\n"
               "    if (input < 0) return 0;\n    return input;\n}\n")
    updated = initial.replace("input < 0", "input <= 0")
    final = USES_HELPER.replace("return clamp_input", "if (!input) return 0; return clamp_input")
    case = await make_loop_case(tmp_path, git_exe, implement=[
        patch(after=initial), done(), patch(initial, updated), done(),
        patch(updated, PARTIAL + updated), request_scope(), create(HELPER, HEADER), patch(updated, final), done()],
        reviews=[review_response() for _ in range(3)])
    writer = case.providers["implement"]
    try:
        async with server(case, tmp_path, git_exe) as client:
            path, _ = await begin_writer(client, case)
            mission, _ = await mission_at(client, path, "succeeded")
            task_id = mission["task_id"]
            worktree = Path(case.manager.record(task_id)["worktree_path"])
            initial_candidate = await settled_candidate(client, path)
            assert initial_candidate["can_revise"]
            endpoint = path + "/changes/revise"
            # The light bulb occupies two UTF-16 units. The middle blank line is real source.
            request = dict(path=source, candidate_id=initial_candidate["candidate_id"],
                           version_id=initial_candidate["files"][0]["version_id"],
                           start_line=2, start_column=9, end_line=4, end_column=28, requirement="空输入时直接返回")
            selection = dict(**request, task_id=task_id, selected_text="判断负数\n\n    if (input < 0) return 0;")
            for invalid in ({"start_column": 8}, {"end_column": 29}, {"end_line": 2, "end_column": 9},
                            {"requirement": "   "}, {"selected_text": "forged"}):
                rejected = await client.post(endpoint, json=request | invalid)
                assert 400 <= rejected.status_code < 500, rejected.text
            for key in ("candidate_id", "version_id"):
                stale = await client.post(endpoint, json=request | {key: "0" * 64})
                assert stale.status_code == 409 and stale.json()["error"]["code"] == "comparison_changed"
            # A worktree edit made while the form is open does not change the stored version IDs.
            external = initial.replace("input < 0", "input > 0").encode()
            (worktree / source).write_bytes(external)
            assert (await client.post(endpoint, json=request)).status_code == 409
            assert (worktree / source).read_bytes() == external
            (worktree / source).write_bytes(initial.encode())
            assert len(writer.seen) == 2
            _, cursor = file_events(case.events, task_id)
            with pause_after_writes(writer, 1) as wait:
                accepted = await client.post(endpoint, json=request)
                assert accepted.status_code == 200 and accepted.json()["candidate_status"] == "editing", accepted.text
                await wait(0)
                messages, tools = writer.seen[-1]
                payload = json.loads(next(m["content"] for m in messages if m["role"] == "user"))
                assert payload["selection_feedback"] == selection
                assert payload["allowed_paths"] == [source] and "repository_apply_patch" in tools
                assert "failure_classification" not in payload
                event, = file_events(case.events, task_id, cursor)[0]
                assert event.data["path"] == source and event.data["after_sha256"] == sha256(updated.encode()).hexdigest()
                # The archived graph is terminal, but the reader still needs
                # subsequent writes on this stream even after catching up.
                stream = MissionEventStream(case.events.missions).subscribe(task_id, event.event_id)
                try:
                    assert not stream.read()[1]
                finally:
                    stream.close()
                live = await assert_file_comparison(client, path, source, ORIGINAL, updated)
                assert not live["can_revise"] and not live["can_undo"]
                current = request | {"candidate_id": live["candidate_id"], "version_id": live["files"][0]["version_id"]}
                assert (await client.post(endpoint, json=current)).status_code == 409
                assert (worktree / source).read_bytes() == updated.encode()
                assert (case.root / source).read_bytes() == ORIGINAL.encode()
            ready = await settled_candidate(client, path)
            assert ready["candidate_status"] == "ready" and ready["can_revise"], ready
            assert ready["candidate_id"] == live["candidate_id"]
            stale = await client.post(endpoint, json=request)
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "comparison_changed"
            assert len(writer.seen) == 4

            # Request a second revision on the new bytes. Replaying a scope approval
            # must restore this candidate, not the task's first implementation.
            second = dict(path=source, candidate_id=ready["candidate_id"], version_id=ready["files"][0]["version_id"],
                          start_line=4, start_column=8, end_line=4, end_column=18, requirement="提取共享的截断函数")
            fragment = dict(**second, task_id=task_id, selected_text="input <= 0")
            accepted = await client.post(endpoint, json=second)
            assert accepted.status_code == 200, accepted.text
            paused = await settled_candidate(client, path)
            assert paused["candidate_status"] == "awaiting_scope" and not paused["can_revise"], paused
            assert (await client.get(path + "/validation")).json()["latest"] is None
            preview = (await client.get(path + "/scope-expansion")).json()
            assert preview["files"] == [REQUEST] and PARTIAL.strip() in preview["partial_patch"]
            assert paused["pending_scope_node"] == preview["node_id"]
            assert not (worktree / HELPER).exists()
        async with server(case, tmp_path, git_exe, restart=True) as client:
            assert (await client.get(path + "/scope-expansion")).json() == preview
            approved = await client.post(path + "/approvals", json=decide(preview, "approved"))
            assert approved.status_code == 202, approved.text
            ready = await settled_candidate(client, path)
            assert ready["candidate_status"] == "ready", ready
            replay = json.loads(next(m["content"] for m in writer.seen[-1][0] if m["role"] == "user"))
            assert replay["selection_feedback"] == fragment and HELPER in replay["allowed_paths"]
            assert not case.providers["repair"].seen
            assert not (case.root / HELPER).exists()
            assert (case.root / source).read_bytes() == ORIGINAL.encode()

        async with server(case, tmp_path, git_exe, restart=True) as client:
            restored = await assert_file_comparison(client, path, source, ORIGINAL, final)
            await assert_file_comparison(client, path, HELPER, None, HEADER)
            assert restored["candidate_id"] == ready["candidate_id"]
            assert sorted(restored["feedback_history"], key=lambda record: record["number"]) == [
                selection | {"number": 1}, fragment | {"number": 2}]
            history = await assert_file_comparison(client, path, source, ORIGINAL, initial,
                                                   scope="node", node_id="implementer", attempt=1)
            assert not history["can_revise"]
            await assert_file_comparison(client, path, source, initial, updated,
                                         scope="node", node_id="candidate_1_implementer", attempt=1)
            reports = (await client.get(path + "/validation")).json()
            assert len(reports["items"]) == 3 and reports["latest"]["content"]["status"] == "passed"
            bundle = (await client.get(path + "/artifacts/" + restored["bundle_id"])).json()["content"]
            assert bundle["validation_report_artifact_id"] == reports["latest"]["artifact_id"]
            assert set(bundle["changed_files"]) == {source, HELPER}
            assert len(case.providers["review"].seen) == 3
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
async def test_selection_feedback_shutdown_restores_verified_input_and_allows_new_edit(tmp_path, git_exe, monkeypatch):
    source = "src/value.cpp"
    original = ORIGINAL.replace("\n", "\r\n")
    # The offline Analyst's evidence hash must match the Windows fixture.
    monkeypatch.setattr("test_mission_api_workflow.ORIGINAL", original)
    initial = "// 中文💡\r\n\r\nint value(int input) { return input < 0 ? 0 : input; }\r\n"
    partial = PARTIAL.replace("\n", "\r\n") + initial
    case = await make_loop_case(tmp_path, git_exe, crlf_source=True, implement=[
        patch(original, initial), done(), patch(initial, partial), patch(initial, original), done()])
    writer = case.providers["implement"]
    try:
        async with server(case, tmp_path, git_exe) as client:
            path, _ = await begin_writer(client, case)
            await mission_at(client, path, "succeeded")
            current = await settled_candidate(client, path)
            endpoint = path + "/changes/revise"
            request = dict(path=source, candidate_id=current["candidate_id"],
                           version_id=current["files"][0]["version_id"],
                           start_line=1, start_column=3, end_line=3, end_column=3, requirement="简化注释")
            # An interrupted delivery owns this same HEAD until it is resolved.
            record = WorkspaceManager.record
            with monkeypatch.context() as pending:
                pending.setattr(WorkspaceManager, "record",
                    lambda self, task: record(self, task) | {"status": "pending_delivery"})
                assert (await client.post(endpoint, json=request)).status_code == 409
                assert (await client.get(path + "/changes")).json() == current
            blocked = Event()

            def hold_after_patch(count):
                if count == 4:
                    writer.block = True
                    blocked.set()

            writer.hook = hold_after_patch
            accepted = await client.post(endpoint, json=request)
            assert accepted.status_code == 200, accepted.text
            assert accepted.json()["feedback_history"][0]["selected_text"] == "中文💡\r\n\r\nint"
            assert await asyncio.to_thread(blocked.wait, 60)
            await assert_file_comparison(client, path, source, original, partial)
        assert writer.cancelled.is_set()
        writer.block = False
        async with server(case, tmp_path, git_exe, restart=True) as client:
            restored = await assert_file_comparison(client, path, source, original, initial)
            assert restored["candidate_status"] == "edit_failed" and restored["can_revise"]
            request.update(candidate_id=restored["candidate_id"], requirement="恢复原实现")
            assert (await client.post(endpoint, json=request)).status_code == 200
            empty = await settled_candidate(client, path)
            assert empty["empty_candidate"] and not empty["files"]
            assert len(empty["feedback_history"]) == 2
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
async def test_post_write_audit_failure_preserves_actual_attempt(tmp_path, git_exe, monkeypatch):
    changed = "// first write\n" + ORIGINAL
    case = await make_loop_case(tmp_path, git_exe, implement=[patch(after=changed)])
    verify = ChangeSet.verify_scope

    def fail_after_commit(changes, ignore_path=None):
        verify(changes, ignore_path)
        if ignore_path is None and changes.snapshots:
            raise ForgePilotError("scope_violation", "Injected post-write audit failure")

    monkeypatch.setattr(ChangeSet, "verify_scope", fail_after_commit)
    try:
        async with server(case, tmp_path, git_exe) as client:
            path, _ = await begin_writer(client, case)
            mission, nodes = await mission_at(client, path, "failed")
            assert nodes["implementer"]["status"] == "failed"
            assert nodes["implementer"]["result"]["error_summary"] == "scope_violation"
            events, _ = file_events(case.events, mission["task_id"])
            event, = events
            assert event.data == dict(path="src/value.cpp", attempt=1, after_sha256=sha256(changed.encode()).hexdigest())
            await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, changed)
            await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, changed,
                                         scope="node", node_id="implementer", attempt=1)
            assert (case.root / "src/value.cpp").read_bytes() == ORIGINAL.encode()
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
async def test_reject_preserves_partial_and_cannot_be_confirmed_again(tmp_path, git_exe, monkeypatch):
    source, notes = "src/value.cpp", "src/notes.txt"
    intermediate = "// first write\n" + ORIGINAL
    second = "// second write\n" + ORIGINAL
    final = PARTIAL + ORIGINAL
    note_text = "new file\n"
    case = await make_loop_case(tmp_path, git_exe, implement=[
        patch(after=intermediate), patch(intermediate, second), create(notes, note_text),
        patch(second, final), request_scope()])
    analyst = AnalysisProvider(case, test_declarations=[([source, notes], False)])
    writes = [(source, ORIGINAL, intermediate), (source, ORIGINAL, second),
              (notes, None, note_text), (source, ORIGINAL, final)]
    try:
        async with scope_app(case, tmp_path, git_exe, analyst_provider=analyst) as app, client_for(app) as client:
            with pause_after_writes(case.providers["implement"], len(writes)) as wait, monkeypatch.context() as live:
                live.setattr(MissionChangeReview, "committed_text",
                             lambda *_: pytest.fail("Live snapshots must not read Git"))
                path, _ = await begin_writer(client, case)
                task_id = path.rsplit("/", 1)[1]
                writer = {"scope": "node", "node_id": "implementer", "attempt": 1}
                decision_url = path + "/changes/decision"
                cursor = None
                for i, (file, before, after) in enumerate(writes):
                    await wait(i)
                    # Reconnect from the last acknowledged cursor while the writer is still running.
                    events, cursor = file_events(case.events, task_id, cursor)
                    event, = events
                    assert event.node_id == "implementer"
                    assert event.data == dict(path=file, attempt=1, after_sha256=sha256(after.encode()).hexdigest())
                    listing = await assert_file_comparison(client, path, file, before, after, **writer)
                    task = await assert_file_comparison(client, path, file, before, after)
                    files = {entry["path"]: entry for entry in task["files"]}
                    if i == 0:
                        first = listing
                    elif i == 1:
                        assert listing["comparison_id"] != first["comparison_id"]
                        stale = await client.get(path + "/changes/file", params={
                            **writer, "path": source, "comparison_id": first["comparison_id"]})
                        assert stale.status_code == 409 and stale.json()["error"]["code"] == "comparison_changed"
                        kept_version = {"path": source, "version_id": files[source]["version_id"]}
                        assert task["can_keep"] and task["undo_busy"] and not task["can_undo"]
                        busy = await client.post(decision_url, json={"action": "undo", **kept_version})
                        assert busy.status_code == 409 and busy.json()["error"]["code"] == "invalid_state"
                        kept = await client.post(decision_url, json={"action": "keep", **kept_version})
                        assert kept.status_code == 200 and kept.json()["files"][0]["kept"], kept.text
                    elif i == 2:
                        assert files[source]["version_id"] == kept_version["version_id"]
                        assert files[source]["kept"] and not files[notes]["kept"]
                        seen_batch = {"candidate_id": task["candidate_id"]}
                        kept = await client.post(decision_url, json={"action": "keep", **seen_batch})
                        assert kept.status_code == 200 and all(f["kept"] for f in kept.json()["files"]), kept.text
                    else:
                        assert set(files) == {source, notes}
                        assert {entry["path"] for entry in listing["files"]} == set(files)
                        assert files[notes]["kept"] and not files[source]["kept"]
                        for old in (kept_version, seen_batch):
                            stale = await client.post(decision_url, json={"action": "keep", **old})
                            assert stale.status_code == 409 and stale.json()["error"]["code"] == "comparison_changed"
            preview, _ = await pending(client, path, "implementer")
            assert file_events(case.events, task_id, cursor)[0] == []
            assert PARTIAL.strip() in preview["partial_patch"]
            latest = await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, PARTIAL + ORIGINAL, **writer)
            assert latest["comparison_id"] != first["comparison_id"]
            stale = await client.get(path + "/changes/file", params={
                **writer, "path": "src/value.cpp", "comparison_id": first["comparison_id"]})
            assert stale.status_code == 409, stale.text
            rejected = await client.post(path + "/approvals", json=decide(preview, "rejected"))
            assert rejected.status_code in {200, 202}, rejected.text
            current, nodes = await mission_at(client, path, "awaiting_human")
            assert nodes["implementer"]["attempt"] == 1
            assert nodes["implementer"]["pending_action"] is None
            retained = (await client.get(path + "/scope-expansion")).json()
            assert retained["status"] == "rejected"
            assert retained["partial_change_set_artifact_id"] == preview["partial_change_set_artifact_id"]
            assert retained["partial_patch"] == preview["partial_patch"]
            for decision in ("rejected", "approved"):
                confirmation = decide(preview, decision) | {"expected_revision": current["current_revision"]}
                duplicate = await client.post(path + "/approvals", json=confirmation)
                assert duplicate.status_code == 409, duplicate.text
        async with server(case, tmp_path, git_exe, restart=True) as client:
            restored, nodes = await mission_at(client, path, "awaiting_human")
            assert restored["recovery_required"] and nodes["implementer"]["pending_action"] is None
            await assert_pause_has_no_generic_resume(client, path, restored, nodes, "implementer")
            assert (await client.get(path + "/scope-expansion")).json() == {
                **retained, "revision": restored["current_revision"]}
            task = await assert_file_comparison(client, path, source, ORIGINAL, final)
            assert {entry["path"] for entry in task["files"] if entry["kept"]} == {notes}
            await assert_file_comparison(client, path, notes, None, note_text, **writer)
            assert len(case.providers["implement"].seen) == len(writes) + 1
            assert not (case.root / HELPER).exists()
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("free_text", [True, False], ids=["legacy-free-text", "denied-write"])
async def test_only_structured_voluntary_requests_allow_scope_review(tmp_path, git_exe, free_text):
    summary = f"请批准新增 {HELPER}，用于 STEP-1，满足 AC-1。"
    output = (response(json.dumps({"status": "awaiting_human", "summary": summary})) if free_text
              else create(HELPER, HEADER))
    case = await make_loop_case(tmp_path, git_exe, implement=[output])
    try:
        async with server(case, tmp_path, git_exe) as client:
            path, review = await begin_writer(client, case)
            mission, nodes = await mission_at(client, path, "awaiting_human" if free_text else "failed")
            assert all(node["pending_action"] is None for node in nodes.values())
            if free_text:
                assert nodes["implementer"]["result"]["decision_summary"] == summary
                await assert_pause_has_no_generic_resume(client, path, mission, nodes, "implementer")
            assert (await client.get(path + "/scope-expansion")).status_code == 404
            confirmation = {"expected_revision": mission["current_revision"], "decision": "approved",
                            "approval_type": "scope_expansion", **{name: review[name] for name in HASHES}}
            refused = await client.post(path + "/approvals", json=confirmation)
            assert refused.status_code in {404, 409}
            if free_text:
                execution = await client.post(path + "/approvals", json={**confirmation, "approval_type": "execution"})
                assert execution.status_code == 409 and execution.json()["error"]["code"] == "invalid_state"
                assert (await client.get(path)).json() == mission
            worktree = case.manager.record(mission["task_id"])["worktree_path"]
            assert not (Path(worktree) / HELPER).exists()
            assert file_events(case.events, mission["task_id"])[0] == []
            assert (await client.get(path + "/changes")).json()["files"] == []
        if free_text:
            async with server(case, tmp_path, git_exe, restart=True) as client:
                restored, nodes = await mission_at(client, path, "awaiting_human")
                assert restored["recovery_required"]
                assert nodes["implementer"]["pending_action"] is None
                assert nodes["implementer"]["result"]["decision_summary"] == summary
                await assert_pause_has_no_generic_resume(client, path, restored, nodes, "implementer")
                assert (await client.get(path + "/scope-expansion")).status_code == 404
                assert len(case.providers["implement"].seen) == 1
                assert not (Path(worktree) / HELPER).exists()
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
async def test_scope_action_on_custom_node_matches_the_current_grant_and_attempt(tmp_path, git_exe, monkeypatch):
    case = await make_loop_case(tmp_path, git_exe, implement=[request_scope(), create(HELPER, HEADER), done()])
    writer = "apply_changes"
    original_graph = DeliveryWorkflow.graph

    def custom_graph(service, task_id=None):
        definition = original_graph(service, task_id).to_dict()
        nodes = {n["node_id"]: n for n in definition["nodes"]}
        nodes["implementer"]["node_id"] = writer
        return GraphDefinition.from_dict({**definition, "edges": [], "nodes": [
            nodes["execution_approval"], nodes["baseline_capture"], nodes["implementer"]]})

    def publish_fixture_proposal(store, context, spec, plan, files, *, repository,
                                 partial_change_set_artifact_id, checkpoint_id, budget_usage):
        # Model an already authorized custom writer. The production writers retain
        # their own admission policy. All reads and decisions use the real store.
        assert context.node.node_id == writer and partial_change_set_artifact_id is None
        new_spec_id = str(uuid4())
        spec_content, plan_content = _revised_contents(spec.content, plan.content, files, repository, new_spec_id)
        new_spec = store.events.artifacts.revise(spec.artifact_id, content=spec_content,
            producer="orchestrator.v1", producer_node=writer, artifact_id_override=new_spec_id)
        new_plan = create_artifact(task_id=context.task_id, producer="orchestrator.v1", producer_node=writer,
            parent_artifact_ids=(new_spec.artifact_id, plan.artifact_id), content=plan_content)
        store.events.artifacts.put(new_plan)
        with store.events.transaction() as db:
            db.execute("""INSERT INTO writer_scope_expansions(task_id,node_id,attempt,base_spec_id,base_plan_id,
                spec_id,plan_id,checkpoint_id,budget_json,status) VALUES(?,?,?,?,?,?,?,?,?,'pending')""",
                (context.task_id, writer, context.attempt, spec.artifact_id, plan.artifact_id,
                 new_spec.artifact_id, new_plan.artifact_id, checkpoint_id, json.dumps(budget_usage)))

    monkeypatch.setattr(DeliveryWorkflow, "graph", custom_graph)
    monkeypatch.setattr(ScopeExpansionStore, "propose", publish_fixture_proposal)
    try:
        async with scope_app(case, tmp_path, git_exe) as app, client_for(app) as client:
            path, _ = await begin_writer(client, case)
            proposal, _ = await pending(client, path, writer)
            task_id = proposal["task_id"]
            graph = (await client.get(path + "/graph")).json()
            original = case.events.missions.get_graph_run(task_id)
            assert graph["definition"] == json.loads(original["definition_json"])
            assert graph["definition_hash"] == GraphDefinition.from_dict(graph["definition"]).definition_hash
            assert all("pending_action" not in n for n in graph["definition"]["nodes"])

            # Project stale records against the same snapshot and undo each fixture
            # change before checking the original valid approval through HTTP.
            stale_records = [
                ("UPDATE graph_node_states SET attempt=2 WHERE task_id=? AND node_id=?", (task_id, writer)),
                ("UPDATE writer_scope_expansions SET node_id='execution_approval' WHERE task_id=?", (task_id,)),
                ("UPDATE approvals SET task_id=? WHERE task_id=?", (case.task_id, task_id)),
                ("UPDATE approvals SET status='invalidated' WHERE task_id=?", (task_id,)),
            ]
            for statement, params in stale_records:
                with case.events.locked_connection() as db:
                    db.execute("SAVEPOINT stale_fixture")
                    try:
                        assert db.execute(statement, params).rowcount == 1
                        historical = app.state.mission_host.graph(task_id)
                        assert all(node["pending_action"] is None for node in historical["nodes"]), statement
                    finally:
                        db.execute("ROLLBACK TO stale_fixture")
                        db.execute("RELEASE stale_fixture")

            approval = decide(proposal, "approved")
            stale = await client.post(path + "/approvals", json={
                **approval, "expected_revision": proposal["revision"] - 1})
            assert stale.status_code == 409, stale.text
            accepted = await client.post(path + "/approvals", json=approval)
            assert accepted.status_code == 202, accepted.text
            _, nodes = await mission_at(client, path, "succeeded")
            assert nodes[writer]["attempt"] == 2 and nodes[writer]["pending_action"] is None
            assert (await client.get(path + "/scope-expansion")).json()["status"] == "approved"
            final = case.events.missions.get_graph_run(task_id)
            assert final["definition_json"] == original["definition_json"]
            assert final["definition_hash"] == graph["definition_hash"]
    finally:
        await case.gateway.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [PARTIAL + USES_HELPER, ORIGINAL], ids=["modified", "back-to-baseline"])
async def test_rollback_then_cancel_keeps_checkpoint_visible_and_attempt_in_history(tmp_path, git_exe, monkeypatch, partial):
    source = "src/value.cpp"
    case = await make_loop_case(tmp_path, git_exe, implement=[patch(after=USES_HELPER), done()],
        repair=[patch(USES_HELPER, partial), request_scope()])
    try:
        async with server(case, tmp_path, git_exe) as client:
            path, _ = await begin_writer(client, case)
            proposal, _ = await pending(client, path, "repair_1")
            if partial == ORIGINAL:
                # The repair cancels the implementation in task scope only.
                listing = (await client.get(path + "/changes")).json()
                assert listing["files"] == []
                await assert_file_comparison(client, path, source, USES_HELPER, ORIGINAL,
                                             scope="node", node_id="repair_1", attempt=1)
            else:
                await assert_file_comparison(client, path, source, ORIGINAL, partial)

            # Pause dispatch between checkpoint restore and the next writer claim.
            async def wait_to_claim(workflow, task_id):
                await asyncio.Event().wait()

            monkeypatch.setattr(DeliveryWorkflow, "run", wait_to_claim)
            approved = await client.post(path + "/approvals", json=decide(proposal, "approved"))
            assert approved.status_code == 202, approved.text
            graph = (await client.get(path + "/graph")).json()
            repair = next(node for node in graph["nodes"] if node["node_id"] == "repair_1")
            assert (repair["status"], repair["attempt"]) == ("ready", 1)
            worktree = Path(case.manager.record(proposal["task_id"])["worktree_path"])
            assert (worktree / source).read_bytes() == USES_HELPER.encode()
            await assert_file_comparison(client, path, source, ORIGINAL, USES_HELPER)

            cancelled = await client.post(path + "/cancel", json={"expected_revision": graph["current_revision"]})
            assert cancelled.status_code == 200, cancelled.text
            assert cancelled.json()["status"] == "cancelled"
            await assert_file_comparison(client, path, source, ORIGINAL, USES_HELPER)
            await assert_file_comparison(client, path, source, USES_HELPER, partial,
                                         scope="node", node_id="repair_1", attempt=1)
    finally:
        await case.gateway.aclose()
