"""Exercise the public workbench controls against a real Git and CMake project."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from closed_loop_support import FIXED, make_loop_case, response
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from test_api_v2 import api
from test_mission_api_workflow import AnalysisProvider, poll
from test_workspace_manager import git


@pytest.mark.asyncio
async def test_workbench_requires_reviewed_bindings_and_rejects_client_supplied_edits():
    async with api() as (_, client):
        url = f"/api/v2/missions/{uuid4()}/build-repair"
        for body in ({"action": "approve"}, {"action": "continue", "plan_hash": "0" * 64},
                     {"action": "propose", "edits": [{"path": "CMakeLists.txt"}]},
                     {"action": "approve", "plan_hash": "1" * 64, "scope_hash": "2" * 64,
                      "allowed_files": ["another.cmake"]}):
            result = await client.post(url, json={"expected_revision": 1, **body})
            assert result.status_code == 422
        assert (await client.get(url)).status_code == 404


async def approve_execution(client, path):
    mission = await poll(client, path, {"awaiting_human", "failed", "retryable"})
    assert mission["status"] == "awaiting_human", (await client.get(path + "/graph")).json()
    review = mission["review"]
    approved = await client.post(path + "/approvals", json={
        "expected_revision": mission["current_revision"], "decision": "approved",
        **{key: review[key] for key in ("plan_hash", "task_spec_hash", "scope_hash")}})
    assert approved.status_code == 202, approved.text


@pytest.mark.asyncio
@pytest.mark.parametrize("broken_preset", [False, True], ids=["configure-failure", "unreadable-preset"])
async def test_build_repair_then_continue_original_bug(tmp_path, git_exe, broken_preset):
    case = await make_loop_case(tmp_path, git_exe)
    # This test already passed before the bug fix. The original bug has its own protected oracle.
    (case.root / "tests/public.cpp").write_text("int value(int);\nint main(){return value(1) != 1;}\n")
    fields = {"repository_path": str(case.root)}
    if broken_preset:
        path = "CMakePresets.json"
        good = {"version": 3, "configurePresets": [{"name": "local", "generator": "Visual Studio 17 2022"}],
                "buildPresets": [{"name": "compile", "configurePreset": "local", "configuration": "Debug"}]}
        (case.root / path).write_text(json.dumps(good) + "invalid")
        old_text, new_text = "}invalid", "}"
        fields.update(configure_preset="local", build_preset="compile")
    else:
        path = "CMakeLists.txt"
        with (case.root / path).open("a") as f:
            f.write("\n) # stray delimiter\n")
        old_text, new_text = ") # stray delimiter", "# repaired"
    git(git_exe, case.root, "add", "--all")
    git(git_exe, case.root, "commit", "-qm", "unconfigurable project")
    original = (case.root / path).read_bytes()
    edit = {"path": path, "old_text": old_text, "new_text": new_text}
    case.providers["repair"].responses = [response(json.dumps({"edits": [edit]}))]
    providers = {**case.providers, "analysis": AnalysisProvider(case)}
    base = case.gateway.router.configuration
    models = ModelConfiguration(profiles=(*base.profiles, ModelProfile(profile_id="analysis",
        base_url="http://127.0.0.1:1/v1", api_key_ref="env:FORGEPILOT_API_KEY", model="fake-analysis",
        family="analyst")), routes=(*base.routes, ModelRoute(route_id="analysis", primary="analysis"),
            ModelRoute(route_id="orchestration", primary="analysis")))
    gateway = ModelGateway(models, secret_resolver=lambda _: "offline",
                           provider_factory=lambda profile, _: providers[profile.profile_id])
    app = create_app(lambda trace: None, store=case.events, mission_factory=lambda events:
        DeliveryWorkflow(events, case.manager, gateway, validator=case.validator))
    try:
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            preview = await client.post("/api/v2/missions/preview", json=fields)
            assert preview.status_code == 200, preview.text
            if broken_preset:
                assert preview.json()["build"]["error"]["path"] == path
            made = await client.post("/api/v2/missions", json={**fields, "task_type": "bug_fix",
                "request": "Fix negative input behavior", "preview_token": preview.json()["preview_token"]})
            assert made.status_code == 202, made.text
            parent = "/api/v2/missions/" + made.json()["task_id"]
            await approve_execution(client, parent)
            paused = await poll(client, parent, {"retryable", "failed", "succeeded"})
            assert paused["status"] == "retryable", (await client.get(parent + "/graph")).json()
            url = parent + "/build-repair"
            details = await client.get(url)
            assert details.status_code == 200, details.text
            assert details.json()["status"] == "available", (details.json(), (await client.get(parent + "/graph")).json()["nodes"])
            evidence = details.json()["evidence"]
            assert evidence["test_protection"]["inventory_status"] == "unavailable"
            assert evidence["relevant_file_hashes"][path]
            assert evidence["command"]["log_artifact_id"]
            proposal = await client.post(url, json={"action": "propose", "expected_revision": paused["current_revision"]})
            assert proposal.status_code == 200, proposal.text
            card = proposal.json()
            assert card["status"] == "pending" and card["allowed_files"] == [path]
            assert old_text in card["patch"] and card["validation_steps"]
            binding = {"expected_revision": card["revision"], "plan_hash": card["plan_hash"],
                       "scope_hash": card["scope_hash"]}
            stale = await client.post(url, json={**binding, "scope_hash": "0" * 64, "action": "approve"})
            assert stale.status_code == 409, stale.text
            applied = await client.post(url, json={**binding, "action": "approve"})
            assert applied.status_code == 200, applied.text
            verified = applied.json()
            async with asyncio.timeout(180):
                while verified["status"] == "running":
                    await asyncio.sleep(.1)
                    verified = (await client.get(url)).json()
            assert verified["status"] == "verified", verified["result"]
            result = verified["result"]
            assert [step["phase"] for step in result["commands"]] == [
                "cmake_configure", "cmake_build", "ctest_inventory", "run_tests"]
            assert all(step["exit_code"] == 0 for step in result["commands"])
            assert result["approved_plan_hash"] == binding["plan_hash"]
            assert sha256(Path(result["patch_path"]).read_bytes()).hexdigest() == result["patch_sha256"]
            repaired_bytes = git(git_exe, case.root, "show", f"{result['head_commit']}:{path}")
            assert repaired_bytes.splitlines() == original.replace(old_text.encode(), new_text.encode()).splitlines()
            if broken_preset:
                assert result["selection"]["configure_preset"] == "local"
            assert (case.root / path).read_bytes() == original
            continued = await client.post(url, json={**binding, "expected_revision": verified["revision"],
                                                      "action": "continue"})
            assert continued.status_code == 200, continued.text
            child = "/api/v2/missions/" + continued.json()["continued_task_id"]
            await approve_execution(client, child)
            final = await poll(client, child, {"succeeded", "failed", "retryable"})
            assert final["status"] == "succeeded", (await client.get(child + "/graph")).json()
            assert final["request"] == paused["request"] and final["task_type"] == "bug_fix"
            validation = (await client.get(child + "/validation")).json()["latest"]["content"]
            assert validation["tests_passed"] == 1 and validation["hidden_oracle"] == "passed"
            artifacts = (await client.get(child + "/artifacts")).json()["items"]
            bundle, = [item for item in artifacts if item["artifact_type"] == "DeliveryBundle"]
            preview = await client.post(child + "/delivery", json={"expected_revision": final["current_revision"]})
            assert preview.status_code == 200, preview.text
            delivery = await client.post(child + "/delivery", json={
                "expected_revision": preview.json()["mission"]["current_revision"], "mode": "patch",
                "token": preview.json()["delivery"]["token"]})
            assert delivery.status_code == 200, delivery.text
            receipt = delivery.json()["delivery"]
            assert receipt["commit"] == bundle["content"]["commit"]
            assert git(git_exe, case.root, "show", f"{receipt['commit']}:src/value.cpp").decode().splitlines() == FIXED.splitlines()
            assert git(git_exe, case.root, "show", f"{receipt['commit']}:{path}") == repaired_bytes
            patch = Path(receipt["patch"]["path"]).read_bytes()
            assert sha256(patch).hexdigest() == receipt["patch"]["sha256"]
            assert (case.root / path).read_bytes() == original
    finally:
        await gateway.aclose()
        await case.close()
