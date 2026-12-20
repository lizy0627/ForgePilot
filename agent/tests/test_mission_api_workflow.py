"""API v2 creates, reviews, validates and delivers through the real backend."""
import asyncio
from contextlib import AsyncExitStack, closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Event

import httpx
import pytest

from closed_loop_support import FIXED, ORIGINAL, create as create_file, done, make_loop_case, patch, review_response
from conftest import reply
from forgepilot.agents.contracts import DraftTaskSpecInput
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from forgepilot.presets import BuildConfig
from forgepilot.process import executable
from forgepilot.service_composition import DevelopmentConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.validation import ValidationService
from forgepilot.workspace_manager import WorkspaceManager
from test_mission_service import ControlledWorkflow, create, decision, settled, setup
from test_workspace_delivery import artifact_bytes
from test_workspace_manager import approve, checkpoint, committed_repo, edit, git


def frames(text):
    events = []
    for frame in text.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        if "data" in lines:
            payload = json.loads(lines["data"])
            assert payload["event_type"] == lines["event"]
            assert payload["event_id"] == lines["id"]
            events.append((lines["id"], payload))
    return events


class AnalysisProvider:
    def __init__(self, case, *, public_only=False, draft_types=(), plan_owners=(), test_declarations=()):
        self.case = case
        self.public_only = public_only
        self.draft_types = iter(draft_types)
        self.draft_inputs = []
        self.plan_owners = iter(plan_owners)
        self.test_declarations = iter(test_declarations)
        self.plan_messages = []

    async def chat(self, messages, tools=None):
        payload = json.loads(next(message["content"] for message in messages if message["role"] == "user"))
        if "request" in payload:
            self.draft_inputs.append(payload)
            result = self.case.spec.content.model_dump(mode="json")
            result["task_type"] = next(self.draft_types, result["task_type"])
            result["repository"] = payload["repository"]
            result["data_policy"] = payload["data_policy"]
            if self.public_only:
                result["acceptance_criteria"][0].update(
                    description="Public regression behavior passes", verification="ctest")
        elif "evidence" in payload:
            self.plan_messages.append(messages)
            result = self.case.plan.content.model_dump(mode="json")
            result["task_spec_artifact_id"] = payload["task_spec"]["artifact_id"]
            owner = next(self.plan_owners, None)
            if owner is not None:
                result["steps"][0].update(owner=owner, action="Clamp negative input to zero in src/value.cpp",
                                          verification=["protected_test"], acceptance_criteria_ids=["AC-1"])
                result["steps"].append({
                    "step_id": "STEP-2", "owner": "validator", "depends_on": ["STEP-1"],
                    "expected_files": [], "action": "Build and run CTest", "verification": ["build", "ctest"],
                    "risk": "Toolchain unavailable", "adds_tests": False, "acceptance_criteria_ids": ["AC-2", "AC-3"],
                })
            if self.public_only:
                result["steps"][0]["verification"] = ["build", "ctest"]
            declaration = next(self.test_declarations, None)
            if declaration is not None:
                files, adds_tests = declaration
                result["steps"][0].update(expected_files=files, adds_tests=adds_tests)
        else:
            result = {"items": [{"evidence_id": "EV-1", "claim": "Negative input is returned unchanged",
                "reason": "The value function returns its input", "confidence": 0.9,
                "path": "src/value.cpp", "start_line": 1, "end_line": 1, "symbol": "value",
                "file_hash": sha256(ORIGINAL.encode()).hexdigest(), "source": "local_repository"}],
                "summary": "The boundary behavior needs a regression fix"}
        return reply(json.dumps(result), usage={"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40})

    async def aclose(self):
        pass


def analysis_gateway(case, analyst):
    base = case.gateway.router.configuration
    providers = {**case.providers, "analysis": analyst}
    config = ModelConfiguration(profiles=(*base.profiles, ModelProfile(profile_id="analysis",
        base_url="http://127.0.0.1:1/v1", api_key_ref="env:FORGEPILOT_API_KEY", model="fake-analysis",
        family="analyst")), routes=(*base.routes,
        ModelRoute(route_id="analysis", primary="analysis"), ModelRoute(route_id="orchestration", primary="analysis")))
    return ModelGateway(config, secret_resolver=lambda _: "offline-only",
        provider_factory=lambda profile, _: providers[profile.profile_id])


@pytest.mark.asyncio
async def test_http_public_mission_without_oracle_reaches_truthful_delivery(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe)
    gateway = analysis_gateway(case, AnalysisProvider(case, public_only=True, plan_owners=["implementer.v1"]))
    response = review_response()
    public_review = json.loads(response.message.content)
    public_review["test_review"] = "Public CTest passed; Protected Oracle was not run"
    case.providers["review"].responses = [reply(json.dumps(public_review), usage=response.usage)]
    validator = ValidationService(case.manager, case.validator.profile, build_root=case.validator.guard.root,
        oracle=None, generator="Visual Studio 17 2022", architecture="x64")
    app = create_app(lambda trace: None, store=case.events,
        mission_factory=lambda events: DeliveryWorkflow(events, case.manager, gateway, validator=validator))
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                    base_url="http://127.0.0.1") as client:
                created = await client.post("/api/v2/missions", json={
                    "repository_path": str(case.root), "request": "Fix negative input behavior",
                    "task_type": "bug_fix"})
                assert created.status_code == 202, created.text
                path = f"/api/v2/missions/{created.json()['task_id']}"
                waiting = await poll(client, path, {"awaiting_human", "failed", "retryable"})
                assert waiting["status"] == "awaiting_human", (await client.get(path + "/graph")).json()
                assert (await client.get(path + "/graph")).json()["graph_id"] == "task-analysis-delivery.v4"
                review = waiting["review"]
                approved = await client.post(path + "/approvals", json={
                    "expected_revision": waiting["current_revision"], "decision": "approved",
                    **{field: review[field] for field in ("task_spec_hash", "plan_hash", "scope_hash")}})
                assert approved.status_code == 202, approved.text
                completed = await poll(client, path, {"succeeded", "failed", "retryable", "cancelled"})
                assert completed["status"] == "succeeded", (await client.get(path + "/graph")).json()
                validation = (await client.get(path + "/validation")).json()["latest"]["content"]
                assert validation["status"] == "passed"
                assert {item["kind"] for item in validation["commands"]} >= {"build", "test"}
                assert validation["hidden_oracle"] == "not_run"
                assert "not configured and not run" in validation["summary"]
                assert "Protected Oracle (not run)" in validation["pipeline_stages"]
                assert not any(item["kind"] == "protected_test" for item in validation["commands"])
                artifacts = (await client.get(path + "/artifacts")).json()["items"]
                plan = next(item["content"] for item in artifacts if item["artifact_type"] == "ExecutionPlan")
                verify = plan["steps"][1]
                assert (verify["owner"], verify["expected_files"], verify["adds_tests"]) == ("validator", [], False)
                delivery = next(item["content"] for item in artifacts if item["artifact_type"] == "DeliveryBundle")
                assert "Protected Oracle not run" in delivery["build_test_summary"]
                preview = await client.post(path + "/delivery", json={
                    "expected_revision": completed["current_revision"]})
                assert preview.status_code == 200, preview.text
                denied = await client.post(path + "/delivery", json={
                    "expected_revision": preview.json()["mission"]["current_revision"],
                    "mode": "patch", "token": "0" * 64})
                assert denied.status_code == 403 and denied.json()["error"]["code"] == "delivery_approval"
                preview = await client.post(path + "/delivery", json={
                    "expected_revision": (await client.get(path)).json()["current_revision"]})
                assert preview.status_code == 200, preview.text
                exported = await client.post(path + "/delivery", json={
                    "expected_revision": preview.json()["mission"]["current_revision"],
                    "mode": "patch", "token": preview.json()["delivery"]["token"]})
                assert exported.status_code == 200, exported.text
                assert exported.json()["delivery"]["mode"] == "patch"
    finally:
        await gateway.aclose()
        await case.gateway.aclose()


async def poll(client, path, statuses):
    for _ in range(6000):
        response = await client.get(path)
        assert response.status_code == 200, response.text
        mission = response.json()
        if mission["status"] in statuses:
            # The service also owns cleanup after the terminal/gate transaction.
            await asyncio.sleep(.03)
            return (await client.get(path)).json()
        await asyncio.sleep(.01)
    pytest.fail("Mission did not settle within 60 seconds")


@pytest.mark.asyncio
@pytest.mark.parametrize("selection,outputs,expected", [
    ("auto", ["bug_fix"], "bug_fix"),
    ("auto", ["feature"], "feature"),
    ("bug_fix", ["bug_fix"], "bug_fix"),
    ("feature", ["feature"], "feature"),
    ("feature", ["bug_fix", "feature"], "feature"),
    ("bug_fix", ["feature", "feature"], None),
])
async def test_http_task_type_at_draft(tmp_path, git_exe, selection, outputs, expected):
    case = await make_loop_case(tmp_path, git_exe)
    analyst = AnalysisProvider(case, draft_types=outputs)
    gateway = analysis_gateway(case, analyst)
    app = create_app(lambda _: None, store=case.events, mission_factory=lambda events:
        DeliveryWorkflow(events, case.manager, gateway, validator=case.validator))
    body = "  修复窗口关闭行为\n"
    if selection == "feature":
        body = " " + ("修复窗口关闭行为" * 1024)[:8190] + "\n"
        assert len(body) == 8192
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            created = await client.post("/api/v2/missions", json={
                "repository_path": str(case.root), "request": body, "task_type": selection})
            assert created.status_code == 202, created.text
            task_id = created.json()["task_id"]
            path = f"/api/v2/missions/{task_id}"
            mission = await poll(client, path, {"awaiting_human", "failed", "retryable"})
            graph = (await client.get(path + "/graph")).json()
            draft = next(n for n in graph["definition"]["nodes"] if n["node_id"] == "draft_task_spec")
            frozen = draft["settings"]["request"]
            assert frozen["request"] == body
            assert frozen.get("requested_task_type") == (None if selection == "auto" else selection)
            assert DraftTaskSpecInput.model_validate(frozen).model_dump(mode="json") == frozen
            assert analyst.draft_inputs == [frozen] * len(outputs)
            artifacts = (await client.get(path + "/artifacts")).json()["items"]
            specs = [a for a in artifacts if a["artifact_type"] == "TaskSpec"]
            if expected is None:
                assert specs == [] and mission["review"] is None
                assert mission["status"] == "failed"
                node = next(n for n in graph["nodes"] if n["node_id"] == "draft_task_spec")
                assert node["result"]["failure_kind"] == "model_contract_violation"
            else:
                assert [a["content"]["task_type"] for a in specs] == [expected]
                assert mission["status"] == "awaiting_human"
    finally:
        await gateway.aclose()
        await case.gateway.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("owners,accepted", [
    (["implementer.v1"], True),
    (["reviewer.v1", "implementer.v1"], True),
    (["reviewer.v1", "reviewer.v1"], False),
])
async def test_http_write_step_owner_before_approval(tmp_path, git_exe, owners, accepted):
    case = await make_loop_case(tmp_path, git_exe)
    analyst = AnalysisProvider(case, plan_owners=owners)
    gateway = analysis_gateway(case, analyst)
    app = create_app(lambda _: None, store=case.events, mission_factory=lambda events:
        DeliveryWorkflow(events, case.manager, gateway, validator=case.validator))
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            created = await client.post("/api/v2/missions", json={
                "repository_path": str(case.root), "request": "Fix negative input behavior", "task_type": "bug_fix"})
            assert created.status_code == 202, created.text
            path = "/api/v2/missions/" + created.json()["task_id"]
            mission = await poll(client, path, {"awaiting_human", "failed", "retryable"})
            assert len(analyst.plan_messages) == len(owners)
            if len(owners) == 2:
                correction = next(m["content"] for m in reversed(analyst.plan_messages[1]) if m["role"] == "user")
                for detail in ("STEP-1", "src/value.cpp", "reviewer.v1"):
                    assert detail in correction
            artifacts = (await client.get(path + "/artifacts")).json()["items"]
            plans = [item for item in artifacts if item["artifact_type"] == "ExecutionPlan"]
            if accepted:
                assert mission["status"] == "awaiting_human" and mission["review"]
                write, verify = plans[0]["content"]["steps"]
                assert (write["owner"], write["expected_files"]) == ("implementer.v1", ["src/value.cpp"])
                assert (verify["owner"], verify["expected_files"]) == ("validator", [])
            else:
                assert mission["status"] == "failed"
                assert mission["review"] is None and plans == []
    finally:
        await gateway.aclose()
        await case.gateway.aclose()


NEW_TEST_PATH = "tests/test_new.py"
VALID_TEST = ([NEW_TEST_PATH], True)
UNDECLARED_TEST = ([NEW_TEST_PATH], False)
MISSING_PATH = ([], True)


@pytest.mark.asyncio
@pytest.mark.parametrize("declarations", [
    [VALID_TEST],
    [UNDECLARED_TEST, VALID_TEST], [MISSING_PATH, VALID_TEST],
    [UNDECLARED_TEST, UNDECLARED_TEST], [MISSING_PATH, MISSING_PATH],
], ids=["valid", "undeclared-corrected", "empty-corrected", "undeclared-repeated", "empty-repeated"])
async def test_http_new_test_plan(tmp_path, git_exe, declarations):
    case = await make_loop_case(tmp_path, git_exe)
    analyst = AnalysisProvider(case, test_declarations=declarations)
    gateway = analysis_gateway(case, analyst)
    app = create_app(lambda _: None, store=case.events, mission_factory=lambda events:
        DeliveryWorkflow(events, case.manager, gateway, validator=case.validator))
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            created = await client.post("/api/v2/missions", json={
                "repository_path": str(case.root), "request": "Fix negative input behavior", "task_type": "bug_fix"})
            assert created.status_code == 202, created.text
            path = "/api/v2/missions/" + created.json()["task_id"]
            mission = await poll(client, path, {"awaiting_human", "failed", "retryable"})
            assert len(analyst.plan_messages) == len(declarations)
            if len(declarations) == 2:
                correction = next(m["content"] for m in reversed(analyst.plan_messages[1]) if m["role"] == "user")
                files, adds_tests = declarations[0]
                for detail in ("STEP-1", f"adds_tests={str(adds_tests).lower()}", "expected_files",
                               files[0] if files else "[]"):
                    assert detail in correction
            artifacts = (await client.get(path + "/artifacts")).json()["items"]
            plans = [item["content"] for item in artifacts if item["artifact_type"] == "ExecutionPlan"]
            if declarations[-1] == VALID_TEST:
                assert mission["status"] == "awaiting_human" and mission["review"]
                assert len(plans) == 1
                step = plans[0]["steps"][0]
                assert (step["expected_files"], step["adds_tests"]) == VALID_TEST
            else:
                assert mission["status"] == "failed"
                assert mission["review"] is None and plans == []
                graph = (await client.get(path + "/graph")).json()
                generate = next(n for n in graph["nodes"] if n["node_id"] == "generate_plan")
                assert generate["result"]["failure_kind"] == "model_contract_violation"
    finally:
        await gateway.aclose()
        await case.gateway.aclose()


async def assert_file_comparison(client, mission, path, before, after, **scope):
    response = await client.get(mission + "/changes", params=scope)
    assert response.status_code == 200, response.text
    listing = response.json()
    assert listing["task_id"] == mission.rsplit("/", 1)[1]
    assert listing["scope"] == scope.get("scope", "task")
    assert (listing["node_id"], listing["attempt"]) == (scope.get("node_id"), scope.get("attempt"))
    entries = {item["path"]: item for item in listing["files"]}
    assert all("before" not in item and "after" not in item and "unified_diff" not in item for item in entries.values())
    params = {**scope, "path": path, "comparison_id": listing["comparison_id"]}
    response = await client.get(mission + "/changes/file", params=params)
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["path"] == path and detail["availability"] == "full"
    assert detail["comparison_id"] == listing["comparison_id"]
    assert detail["change_type"] == entries[path]["change_type"] == ("added" if before is None else "modified")
    for key, value in (("before", before), ("after", after)):
        digest = sha256(value.encode()).hexdigest() if value is not None else None
        assert detail[key] == {"text": value, "exists": value is not None, "sha256": digest}
        assert entries[path][key + "_sha256"] == digest
    return listing


async def settled_candidate(client, path):
    async with asyncio.timeout(180):
        while True:
            response = await client.get(path + "/changes")
            assert response.status_code == 200, response.text
            candidate = response.json()
            if candidate["candidate_status"] != "validating" and not candidate["undo_busy"]:
                return candidate
            await asyncio.sleep(.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("undo_all", [False, True], ids=["deliver-revision", "undo-all"])
async def test_http_mission_analysis_approval_validation_delivery_and_sse(tmp_path, git_exe, undo_all, monkeypatch):
    notes = "src/notes.txt"
    empty = "src/empty.txt"
    user_text = "用户选入的草稿\n" + "保留这行\n" * 8 + "待修改"
    final_text = user_text.replace("待修改", "已修正")
    reviews = [review_response()]
    if not undo_all:
        reviews.append(review_response(approve=False))
    reviews.append(review_response())
    case = await make_loop_case(tmp_path, git_exe, implement=[
        patch(), patch(user_text, final_text, notes), create_file(empty, ""), done()],
        reviews=reviews)
    (case.root / notes).write_bytes(user_text.encode())
    source_index = git(git_exe, case.root, "ls-files", "--stage", "-z")
    analyst = AnalysisProvider(case, test_declarations=[(["src/value.cpp", notes, empty], False)])
    gateway = analysis_gateway(case, analyst)
    workspace = case.manager
    def factory(events):
        validator = ValidationService(workspace, case.validator.profile, build_root=case.validator.guard.root,
            oracle=case.validator.oracle, generator="Visual Studio 17 2022", architecture="x64")
        return DeliveryWorkflow(events, workspace, gateway, validator=validator)
    app = create_app(lambda trace: None, store=case.events, mission_factory=factory)
    try:
        async with AsyncExitStack() as server:
            await server.enter_async_context(app.router.lifespan_context(app))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                source = {"repository_path": str(case.root), "baseline_paths": [notes]}
                preview = await client.post("/api/v2/missions/preview", json=source)
                assert preview.status_code == 200, preview.text
                response = await client.post("/api/v2/missions", json={**source, "baseline_confirmed": True,
                    "preview_token": preview.json()["preview_token"], "request": "Fix negative input behavior",
                    "task_type": "bug_fix"})
                assert response.status_code == 202, response.text
                tid = response.json()["task_id"]
                path = f"/api/v2/missions/{tid}"
                mission = await poll(client, path, {"awaiting_human", "failed", "retryable"})
                assert mission["status"] == "awaiting_human", (await client.get(path + "/graph")).json()
                assert (await client.get(path + "/graph")).json()["graph_id"] == "task-analysis-delivery.v4"
                artifacts = (await client.get(path + "/artifacts")).json()["items"]
                assert {a["artifact_type"] for a in artifacts} == {"TaskSpec", "EvidenceBundle", "ExecutionPlan"}
                assert (await client.get(path + "/artifacts/" + artifacts[0]["artifact_id"])).json() == artifacts[0]
                foreign = await client.get(path + "/artifacts/" + case.spec.artifact_id)
                assert foreign.status_code == 404
                review = mission["review"]
                approval = {"expected_revision": mission["current_revision"], "decision": "approved",
                    **{field: review[field] for field in ("task_spec_hash", "plan_hash", "scope_hash")}}
                conflict = await client.post(path + "/approvals", json={**approval, "plan_hash": "0" * 64})
                assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "mission_approval_conflict"
                response = await client.post(path + "/approvals", json=approval)
                assert response.status_code == 202, response.text
                mission = await poll(client, path, {"succeeded", "failed", "retryable", "cancelled"})
                assert mission["status"] == "succeeded", (await client.get(path + "/graph")).json()
                validation = (await client.get(path + "/validation")).json()["latest"]["content"]
                assert validation["status"] == "passed" and validation["hidden_oracle"] == "passed"
                diff = (await client.get(path + "/diff")).json()["patch"]
                assert "+int value(int input) { return input < 0 ? 0 : input; }" in diff
                listing = await assert_file_comparison(client, path, notes, user_text, final_text)
                assert {entry["path"] for entry in listing["files"]} == {"src/value.cpp", notes, empty}
                await assert_file_comparison(client, path, empty, None, "")
                await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, FIXED)
                for other in ("README.txt", "../src/notes.txt"):
                    missing = await client.get(path + "/changes/file", params={
                        "comparison_id": listing["comparison_id"], "path": other})
                    assert missing.status_code == 404, missing.text
                assert (await client.get(path + "/changes", params={"scope": "node"})).status_code == 422
                assert (case.root / notes).read_bytes() == user_text.encode()
                entries = {f["path"]: f for f in listing["files"]}
                endpoint = path + "/changes/decision"
                keep = {"action": "keep", "path": empty, "version_id": entries[empty]["version_id"]}
                assert (await client.post(endpoint, json={**keep, "version_id": "0" * 64})).status_code == 409
                original = case.manager.inspect_task(tid)
                kept = await client.post(endpoint, json=keep)
                assert kept.status_code == 200, kept.text
                assert [f["path"] for f in kept.json()["files"] if f["kept"]] == [empty]
                assert case.manager.inspect_task(tid) == original
                worktree = Path(case.manager.record(tid)["worktree_path"])
                selected = {"path": notes, "version_id": entries[notes]["version_id"]}
                # Edits outside Mission do not produce a file_changed event.
                (worktree / notes).write_bytes(b"external edit")
                for selection in (selected, {"candidate_id": listing["candidate_id"]}):
                    for action in ("keep", "undo"):
                        refused = await client.post(endpoint, json={"action": action, **selection})
                        assert refused.status_code == 409, refused.text
                assert (worktree / notes).read_bytes() == b"external edit"
                assert (await client.get(path + "/changes")).json() == kept.json()
                (worktree / notes).write_bytes(final_text.encode())
                reports = (await client.get(path + "/validation")).json()["items"]
                assert len(reports) == 1
                mission = (await client.get(path)).json()
                prior = await client.post(path + "/delivery", json={"expected_revision": mission["current_revision"]})
                assert prior.status_code == 200, prior.text
                stale = prior.json()["delivery"]["token"]
                undone = await client.post(endpoint, json={"action": "undo", **selected})
                assert undone.status_code == 200, undone.text
                assert undone.json()["candidate_status"] == "validating"
                assert [f["path"] for f in undone.json()["files"] if f["kept"]] == [empty]
                assert (await client.get(path + "/validation")).json()["latest"] is None
                mission = (await client.get(path)).json()
                assert (await client.post(path + "/delivery", json={"mode": "patch", "token": stale,
                        "expected_revision": mission["current_revision"]})).status_code == 409
                assert (await client.post(endpoint, json={"action": "undo",
                        "candidate_id": listing["candidate_id"]})).status_code == 409
                fresh = await settled_candidate(client, path)
                if not undo_all:
                    assert fresh["candidate_status"] == "failed"
                    validation = (await client.get(path + "/validation")).json()["latest"]
                    assert validation["content"]["status"] == "passed"
                    artifacts = (await client.get(path + "/artifacts")).json()["items"]
                    rejected, = [a for a in artifacts if a["artifact_type"] == "ReviewReport"
                                 and a["content"]["verdict"] == "request_changes"]
                    assert validation["artifact_id"] in rejected["parent_artifact_ids"]
                    assert len([a for a in artifacts if a["artifact_type"] == "DeliveryBundle"]) == 1
                    mission = (await client.get(path)).json()
                    blocked = await client.post(path + "/delivery", json={"expected_revision": mission["current_revision"]})
                    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "invalid_state"
                    retry = await client.post(path + "/changes/revalidate", json={"candidate_id": fresh["candidate_id"]})
                    assert retry.status_code == 200 and retry.json()["candidate_status"] == "validating", retry.text
                    retry_reports = (await client.get(path + "/validation")).json()
                    assert retry_reports["latest"] is None and validation in retry_reports["items"]
                    fresh = await settled_candidate(client, path)
                    assert fresh["candidate_id"] == retry.json()["candidate_id"]
                assert fresh["candidate_status"] == "ready", case.events.missions.review_revision(tid)
                assert {f["path"] for f in fresh["files"]} == {"src/value.cpp", empty}
                assert (await client.get(path + "/validation")).json()["latest"]["artifact_id"] != reports[0]["artifact_id"]
                historical = await assert_file_comparison(client, path, notes, user_text, final_text,
                                                          scope="node", node_id="implementer", attempt=1)
                assert not historical["can_keep"] and not historical["can_undo"]
                archived_bundle = await assert_file_comparison(client, path, notes, user_text, final_text,
                                                               scope="node", node_id="delivery_bundle", attempt=1)
                assert not archived_bundle["can_keep"] and not archived_bundle["can_undo"]
                if undo_all:
                    from forgepilot import file_access

                    bulk = await client.post(endpoint, json={"action": "keep", "candidate_id": fresh["candidate_id"]})
                    assert all(f["kept"] for f in bulk.json()["files"])
                    # Paths are restored in order. Interrupt after unlinking the
                    # new empty file, before replacing the modified source.
                    entered, release = Event(), Event()

                    def interrupt_replace(repo, file_path, stream, content, *, expected_sha256):
                        assert file_path == "src/value.cpp"
                        entered.set()
                        assert release.wait(30)
                        raise OSError("interrupted review")

                    with monkeypatch.context() as crash:
                        crash.setattr(file_access, "atomic_replace", interrupt_replace)
                        request = {"action": "undo", "candidate_id": fresh["candidate_id"]}
                        operation = asyncio.create_task(client.post(endpoint, json=request))
                        try:
                            assert await asyncio.to_thread(entered.wait, 30)
                            writing = (await client.get(path + "/changes")).json()
                            assert writing["candidate_status"] == "applying" and not writing["undo_pending"]
                            assert writing["undo_busy"] and not writing["can_keep"] and not writing["can_undo"]
                            assert writing["files"] == bulk.json()["files"]
                        finally:
                            release.set()
                        interrupted = await operation
                        assert interrupted.is_error and interrupted.json()["error"]["code"] == "file_access"
                    await server.aclose()
                    case.events.close()
                    workspace = WorkspaceManager(case.manager.root, git_executable=git_exe)
                    store = SqliteEventStore(case.events.path, artifact_root=case.events.artifacts.root,
                                             workspace_backend=workspace)
                    server.callback(store.close)
                    restarted = create_app(lambda trace: None, store=store, mission_factory=factory)
                    await server.enter_async_context(restarted.router.lifespan_context(restarted))
                    client = await server.enter_async_context(httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=restarted), base_url="http://127.0.0.1"))
                    partial = (await client.get(path + "/changes")).json()
                    assert partial["undo_pending"] and not partial["empty_candidate"]
                    assert [(f["path"], f["kept"]) for f in partial["files"]] == [("src/value.cpp", True)]
                    worktree = Path(workspace.record(tid)["worktree_path"])
                    assert not (worktree / empty).exists()
                    assert (worktree / "src/value.cpp").read_text(encoding="utf-8") == FIXED
                    assert (await client.post(endpoint, json=request)).status_code == 409
                    result = await client.post(endpoint, json={"action": "undo", "candidate_id": partial["candidate_id"]})
                    assert result.status_code == 200, result.text
                    assert result.json()["empty_candidate"] and result.json()["files"] == []
                    assert (await client.get(path + "/changes")).json() == result.json()
                    assert (await client.get(path + "/graph")).json()["status"] == "succeeded"
                    mission = (await client.get(path)).json()
                    blocked = await client.post(path + "/delivery", json={"expected_revision": mission["current_revision"]})
                    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "invalid_state"
                    assert (await client.get(path + "/diff")).json()["patch"] == ""
                    assert (await client.get(path + "/validation")).json()["latest"] is None
                    assert len((await client.get(path + "/validation")).json()["items"]) == 2
                    assert (case.root / notes).read_bytes() == user_text.encode()
                    assert (worktree / notes).read_bytes() == user_text.encode()
                    assert (worktree / "src/value.cpp").read_text(encoding="utf-8") == ORIGINAL
                    assert not (worktree / empty).exists()
                    assert git(git_exe, case.root, "ls-files", "--stage", "-z") == source_index
                    return
                # A revised candidate should still be readable from the recorded
                # writes when the original repository is temporarily unavailable.
                offline = case.root.rename(tmp_path / "offline")
                try:
                    recorded = await assert_file_comparison(client, path, "src/value.cpp", ORIGINAL, FIXED)
                    assert recorded["files"] == fresh["files"]
                    with monkeypatch.context() as legacy:
                        legacy.setattr(case.events.missions, "get_review_file", lambda *_: None)
                        await assert_file_comparison(client, path, empty, None, "")
                        detail = (await client.get(path + "/changes/file", params={
                            "comparison_id": recorded["comparison_id"], "path": "src/value.cpp"})).json()
                        assert detail["availability"] == "historical_patch_only"
                        assert f"-{ORIGINAL}+{FIXED}" in detail["unified_diff"]
                finally:
                    offline.rename(case.root)
                diff = (await client.get(path + "/diff")).json()["patch"]
                assert detail["unified_diff"] in diff
                assert notes not in diff and empty in diff and "src/value.cpp" in diff
                mission = (await client.get(path)).json()
                expired = await client.post(path + "/delivery", json={"mode": "patch", "token": stale,
                    "expected_revision": mission["current_revision"]})
                assert expired.status_code == 403 and expired.json()["error"]["code"] == "delivery_approval"
                mission = (await client.get(path)).json()
                for mode in ("patch", "bundle"):
                    preview = await client.post(path + "/delivery", json={
                        "expected_revision": mission["current_revision"], "mode": mode})
                    assert preview.status_code == 200, preview.text
                    response = await client.post(path + "/delivery", json={
                        "expected_revision": preview.json()["mission"]["current_revision"],
                        "mode": mode, "token": preview.json()["delivery"]["token"]})
                    assert response.status_code == 200, response.text
                    mission = response.json()["mission"]
                    result = response.json()["delivery"]
                    assert result["mode"] == mode
                    assert artifact_bytes(case.manager, result["patch"]).decode() == diff
                    if mode == "bundle":
                        bundle = json.loads(artifact_bytes(case.manager, result["bundle"]))
                        approved = (await client.get(path + "/artifacts/" + bundle["review_report_artifact_id"])).json()
                        assert approved["artifact_id"] != rejected["artifact_id"] and approved["content"]["verdict"] == "approve"
                        latest = (await client.get(path + "/validation")).json()["latest"]["artifact_id"]
                        assert latest == bundle["validation_report_artifact_id"] and latest != validation["artifact_id"]
                        assert {latest, bundle["change_set_artifact_id"]} <= set(approved["parent_artifact_ids"])
                        assert bundle["commit"] == preview.json()["delivery"]["head_commit"]
                        assert bundle["patch_path"] == result["patch"]["path"]
                        assert json.loads(artifact_bytes(case.manager, result["manifest"]))["lineage_verified"]
                assert (case.root / "src/value.cpp").read_text(encoding="utf-8") == ORIGINAL
                stream = frames((await client.get(path + "/events")).text)
                categories = {event["event_type"].split(".")[0] for _, event in stream}
                assert {"task", "node", "artifact", "approval", "model", "tool", "validation", "workspace"} <= categories
                revisions = [event["task_revision"] for _, event in stream]
                assert all(a < b for a, b in zip(revisions, revisions[1:]))
                replay = frames((await client.get(path + "/events", headers={"Last-Event-ID": stream[8][0]})).text)
                assert replay == stream[9:]
                assert (await client.get(path + "/events", headers={"Last-Event-ID": stream[-1][0]})).status_code == 204
    finally:
        await gateway.aclose()
        await case.gateway.aclose()


@pytest.mark.asyncio
async def test_http_baseline_admission_and_legacy_head(tmp_path, git_exe, rg_exe, committed_repo):
    workspace = WorkspaceManager(tmp_path / "workspaces", git_executable=git_exe)
    store = SqliteEventStore(tmp_path / "missions.sqlite3", artifact_root=tmp_path / "artifacts",
                             workspace_backend=workspace)
    config = BuildConfig(executable(None, "cmake"), executable(None, "ctest"), configuration="Debug")
    app = create_app(lambda trace: None, store=store, max_tasks=1,
        development_config=lambda: DevelopmentConfig(rg_exe, git_exe, config),
        mission_factory=lambda events: ControlledWorkflow(events, workspace))
    endpoint = "/api/v2/missions"
    legacy = {"repository_path": str(committed_repo), "request": "Review the worker"}
    source = committed_repo / "source.txt"
    source.write_bytes(b"first edit\n")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        async def denied(payload, status, code):
            response = await client.post(endpoint, json=payload)
            assert response.status_code == status, response.text
            assert response.json()["error"]["code"] == code
            assert (await client.get(endpoint)).json()["total"] == 0

        await denied({**legacy, "configure_preset": "debug"}, 403, "baseline_approval")
        selected = {"repository_path": str(committed_repo), "baseline_paths": ["source.txt"]}
        preview = await client.post(endpoint + "/preview", json=selected)
        assert preview.status_code == 200, preview.text
        package = preview.json()
        head = git(git_exe, committed_repo, "rev-parse", "HEAD").decode().strip()
        assert package["base_commit"] == head and "+first edit" in package["patch"]
        create_selected = {**legacy, **selected, "preview_token": package["preview_token"]}
        await denied(create_selected, 403, "baseline_approval")
        confirmed = {**create_selected, "baseline_confirmed": True}
        source.write_bytes(b"second edit\n")
        await denied(confirmed, 409, "baseline_changed")
        source.write_bytes(b"first edit\n")
        config = replace(config, configuration="Release")
        await denied(confirmed, 409, "build_selection_changed")

        created = await client.post(endpoint, json=legacy)
        assert created.status_code == 202, created.text
        task = await poll(client, endpoint + "/" + created.json()["task_id"], {"awaiting_human"})
        assert task["base_ref"] == "HEAD" and task["source_baseline"]["task_commit"] == head
        assert task["source_baseline"]["paths"] == [] and task["source_baseline"]["patch_sha256"] is None
        assert task["build_selection"]["configuration"] == "Release"
        assert source.read_bytes() == b"first edit\n"


@pytest.mark.asyncio
async def test_http_recovery_and_delivery_require_fresh_explicit_confirmation(tmp_path, git_exe, committed_repo):
    """Exercise the UI's preview/confirm boundary over HTTP, including stale state."""
    workspace = WorkspaceManager(tmp_path / "workspaces", git_executable=git_exe)
    store = SqliteEventStore(tmp_path / "missions.sqlite3", artifact_root=tmp_path / "artifacts",
                             workspace_backend=workspace)
    app = create_app(lambda trace: None, store=store,
                     mission_factory=lambda events: ControlledWorkflow(events, workspace, pause=True))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            created = await client.post("/api/v2/missions", json={
                "repository_path": str(committed_repo), "request": "Fix the worker", "task_type": "bug_fix"})
            assert created.status_code == 202, created.text
            path = f"/api/v2/missions/{created.json()['task_id']}"
            waiting = await poll(client, path, {"awaiting_human"})
            assert waiting["review"] is not None
            review = waiting["review"]
            artifacts = (await client.get(path + "/artifacts")).json()["items"]
            assert {item["artifact_type"] for item in artifacts} == {"TaskSpec", "ExecutionPlan"}
            assert review["task_spec_artifact_id"] in {item["artifact_id"] for item in artifacts}
            assert review["plan_artifact_id"] in {item["artifact_id"] for item in artifacts}
            approval = {"expected_revision": waiting["current_revision"], "decision": "approved",
                        **{field: review[field] for field in ("task_spec_hash", "plan_hash", "scope_hash")}}
            stale = await client.post(path + "/approvals", json={**approval, "expected_revision": approval["expected_revision"] - 1})
            assert stale.status_code == 409 and stale.json()["error"]["code"] == "mission_revision_conflict"
            assert (await client.get(path)).json()["current_revision"] == waiting["current_revision"]
            accepted = await client.post(path + "/approvals", json=approval)
            assert accepted.status_code == 202, accepted.text
            paused = await poll(client, path, {"retryable"})
            assert paused["recovery_required"] is False
            paused_graph = (await client.get(path + "/graph")).json()
            assert {n["node_id"]: n["retry_actions"] for n in paused_graph["nodes"]} == {
                "draft": [], "execution_approval": [], "finish": ["retry"]}
            assert (await client.get(path + "/validation")).json()["latest"] is None
            assert (await client.get(path + "/diff")).json()["patch"] == ""

            recovery = await client.post(path + "/resume", json={"expected_revision": paused["current_revision"]})
            assert recovery.status_code == 202, recovery.text
            preview = recovery.json()
            assert preview["mission"]["recovery_required"] is True
            assert preview["recovery"]["blocked_reason"] is None
            assert preview["recovery"]["token"]
            recovering_graph = (await client.get(path + "/graph")).json()
            assert recovering_graph["current_revision"] == preview["mission"]["current_revision"]
            assert next(n for n in recovering_graph["nodes"] if n["node_id"] == "finish")["retry_actions"] == ["resume"]
            assert recovering_graph["definition"] == paused_graph["definition"]
            assert recovering_graph["definition_hash"] == paused_graph["definition_hash"]
            assert all("retry_actions" not in n for n in recovering_graph["definition"]["nodes"])
            denied = await client.post(path + "/retry", json={
                "expected_revision": recovering_graph["current_revision"], "node_id": "finish"})
            assert denied.status_code == 409 and denied.json()["error"]["code"] == "recovery_required"
            wrong = await client.post(path + "/resume", json={
                "expected_revision": preview["mission"]["current_revision"], "recovery_token": "0" * 64})
            assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "graph_conflict"
            assert (await client.get(path)).json()["status"] == "retryable"
            resumed = await client.post(path + "/resume", json={
                "expected_revision": preview["mission"]["current_revision"],
                "recovery_token": preview["recovery"]["token"]})
            assert resumed.status_code == 202, resumed.text
            completed = await poll(client, path, {"succeeded"})
            assert completed["recovery_required"] is False
            assert next(node for node in (await client.get(path + "/graph")).json()["nodes"]
                        if node["node_id"] == "finish")["attempt"] == 2

            delivery = await client.post(path + "/delivery", json={"expected_revision": completed["current_revision"]})
            assert delivery.status_code == 200, delivery.text
            package = delivery.json()
            assert package["delivery"]["token"]
            wrong = await client.post(path + "/delivery", json={
                "expected_revision": package["mission"]["current_revision"],
                "mode": "abandon", "token": "0" * 64})
            assert wrong.status_code == 403 and wrong.json()["error"]["code"] == "delivery_approval"
            assert (await client.get(path)).json()["status"] == "succeeded"
            delivery = await client.post(path + "/delivery", json={
                "expected_revision": (await client.get(path)).json()["current_revision"]})
            assert delivery.status_code == 200, delivery.text
            package = delivery.json()
            delivered = await client.post(path + "/delivery", json={
                "expected_revision": package["mission"]["current_revision"],
                "mode": "abandon", "token": package["delivery"]["token"]})
            assert delivered.status_code == 200, delivered.text
            assert delivered.json()["delivery"]["status"] == "abandoned"
            stream = frames((await client.get(path + "/events")).text)
            assert [event["event_type"] for _, event in stream].count("workspace.delivered") == 1
            assert (await client.get(path + "/events", headers={"Last-Event-ID": stream[-1][0]})).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,interrupt_receipt", [
    ("completed", False), ("restored", False), ("manual_inspection", False),
    pytest.param("restored", True, id="restored-before-receipt"),
])
async def test_http_interrupted_squash_after_restart(
        tmp_path, git_exe, committed_repo, monkeypatch, outcome, interrupt_receipt):
    from forgepilot.git import SafeGit

    tasks, missions = await setup(tmp_path, git_exe)
    parent = git(git_exe, committed_repo, "rev-parse", "HEAD").decode().strip()
    try:
        task_id = (await create(missions, committed_repo))["task_id"]
        await missions.approve(task_id, **decision(await settled(missions, task_id)))
        completed = await settled(missions, task_id)
        assert completed["status"] == "succeeded"
        manager = tasks.store.workspace_backend
        approve(manager, task_id)
        edit(manager, task_id=task_id)
        manager.mark_validated(task_id, expected=checkpoint(manager, task_id))
        revision = completed["current_revision"]
        preview = await missions.delivery(task_id, mode="squash", expected_revision=revision, target_branch="main")
        run = SafeGit.run

        def interrupt(git_client, args, **kwargs):
            assert not tasks.store._db.in_transaction
            if args[:2] == ["update-ref", "refs/heads/main"]:
                with closing(sqlite3.connect(tmp_path / "mission.sqlite3")) as observer:
                    kind, payload = observer.execute(
                        "SELECT event_type,payload_json FROM graph_events WHERE task_id=? ORDER BY sequence DESC LIMIT 1",
                        (task_id,)).fetchone()
                    assert kind == "workspace.delivery_requested"
                    intent = json.loads(payload)
                    assert intent["operation_id"] and intent["mode"] == "squash"
                if outcome == "completed":
                    run(git_client, args, **kwargs)
                raise RuntimeError("interrupted at squash publication")
            return run(git_client, args, **kwargs)

        with monkeypatch.context() as crash:
            crash.setattr(SafeGit, "run", interrupt)
            with pytest.raises(RuntimeError, match="interrupted at squash publication"):
                await missions.delivery(task_id, mode="squash", expected_revision=revision,
                                        token=preview["delivery"]["token"])
    finally:
        await missions.close()
        await tasks.close()
        tasks.store.close()

    if outcome == "restored":
        git(git_exe, committed_repo, "reset", "--hard", parent)
    head = git(git_exe, committed_repo, "rev-parse", "HEAD").decode().strip()
    monkeypatch.setattr(WorkspaceManager, "_squash", lambda *_: pytest.fail("Recovery attempted another squash"))
    store = SqliteEventStore(tmp_path / "mission.sqlite3", artifact_root=tmp_path / "artifacts")
    try:
        app = create_app(lambda trace: None, store=store)
        path = f"/api/v2/missions/{task_id}"
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            async def recover(token=None):
                revision = (await client.get(path)).json()["current_revision"]
                body = {"mode": "recover", "expected_revision": revision}
                if token:
                    body["token"] = token
                return await client.post(path + "/delivery", json=body)

            preview = await recover()
            assert preview.status_code == 200, preview.text
            evidence = preview.json()["delivery"]
            assert evidence["outcome"] == outcome and evidence["target_branch"] == "main"
            assert evidence["parent_commit"] == parent and evidence["current_target_commit"] == head
            assert (evidence["delivery_commit"] == head) == (outcome == "completed")
            if outcome == "manual_inspection":
                assert evidence["reason"] and not evidence["target_clean"]
                denied = await recover(evidence["token"])
                assert denied.status_code == 409, denied.text
            else:
                (committed_repo / "new-user-file").write_bytes(b"new work")
                stale = await recover(evidence["token"])
                assert stale.status_code == 409 and stale.json()["error"]["code"] == "delivery_changed"
                assert (committed_repo / "new-user-file").read_bytes() == b"new work"
                (committed_repo / "new-user-file").unlink()
                fresh = await recover()
                assert fresh.status_code == 200, fresh.text
                token = fresh.json()["delivery"]["token"]
                if interrupt_receipt:
                    def fail_receipt(*args, **kwargs):
                        raise sqlite3.OperationalError("simulated lost delivery receipt")

                    with monkeypatch.context() as crash:
                        crash.setattr(store.missions, "record_delivery_outcome", fail_receipt)
                        assert (await recover(token)).status_code == 503
                    # The graph exposes the outstanding request revision without reconciling it.
                    graph = (await client.get(path + "/graph")).json()
                    retry = await client.post(path + "/delivery", json={"mode": "recover", "token": token,
                        "expected_revision": graph["current_revision"]})
                    assert retry.status_code == 409 and retry.json()["error"]["code"] == "mission_revision_conflict"
                else:
                    resolved = await recover(token)
                    assert resolved.status_code == 200, resolved.text
                    result = resolved.json()["delivery"]
                    assert result["outcome"] == outcome
                    assert result["status"] == ("delivered" if outcome == "completed" else "active")
                assert (await recover(token)).status_code in {403, 409}
            events = frames((await client.get(path + "/events")).text)
            types = [event["event_type"] for _, event in events]
            assert types.count("workspace.delivered") == (outcome == "completed")
            assert types.count("workspace.delivery_restored") == (outcome == "restored")
            assert git(git_exe, committed_repo, "rev-parse", "HEAD").decode().strip() == head
            assert (committed_repo / "source.txt").read_bytes() == (
                b"original source\n" if outcome == "restored" else b"agent edit\n")
    finally:
        store.close()
