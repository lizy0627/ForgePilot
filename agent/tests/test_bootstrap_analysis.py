"""Empty committed trees reach the existing review gate through real mission admission."""
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import reply
from forgepilot.agents.analysis import AnalysisRequest
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.errors import ForgePilotError
from forgepilot.api import create_app
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from forgepilot.orchestration.graph import validate_graph
from forgepilot.orchestration.models import GraphDefinition, NodeStatus, _plain_json
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.workspace_manager import WorkspaceManager
from test_mission_service import create, decision, settled
from test_workspace_manager import git


STRUCTURE_SUMMARY = "Use src/main.cpp as the entry point, isolate formatting from input handling, and add CMakeLists.txt."
TEST_SUMMARY = "Build the executable with CMake, register a CTest greeting test, and verify its stdout and exit code."


class BootstrapProvider:
    def __init__(self):
        self.seen = []

    async def chat(self, messages, tools=None):
        payload = json.loads(next(message["content"] for message in messages if message["role"] == "user"))
        prompt = messages[0]["content"]
        stage = ("draft" if "request" in payload else "plan" if "evidence" in payload else
                 "structure" if "root-cause-analyst.v1" in prompt else "tests")
        self.seen.append((stage, deepcopy(messages), tuple(tool.name for tool in tools or ())))
        if stage == "draft":
            content = {
                "task_type": "feature", "title": "Create a command-line greeter",
                "objective": "Create a buildable executable that prints a greeting and exits successfully",
                "repository": payload["repository"], "data_policy": payload["data_policy"],
                "problem": {"observed_behavior": "No greeting executable exists",
                            "expected_behavior": "Running the executable prints a greeting", "reproduction_steps": []},
                "acceptance_criteria": [
                    {"id": "AC-1", "description": "The configured greeting executable builds successfully", "verification": "build"},
                    {"id": "AC-2", "description": "CTest verifies the greeting output and successful exit code", "verification": "ctest"}],
                "allowed_scope": {"path_patterns": ["src/**", "tests/**", "CMakeLists.txt"], "max_changed_files": 3},
                "forbidden_scope": [".git/**", "build/**", ".forgepilot/**"],
                "test_policy": {"existing_tests_read_only": True, "allow_new_tests": True,
                                "modifiable_existing_test_patterns": []},
                "assumptions": ["Use the host-selected CMake toolchain"],
                "risks": ["The host build tools must be available"], "risk_level": "low",
            }
        elif stage == "plan":
            content = {
                "task_spec_artifact_id": payload["task_spec"]["artifact_id"], "summary": "Create and verify the minimal greeter",
                "steps": [{"step_id": "STEP-1", "owner": "implementer.v1", "depends_on": [],
                    "expected_files": ["src/main.cpp", "CMakeLists.txt", "tests/greeting.cmake"],
                    "action": "Create the entry point, CMake target, and greeting acceptance test",
                    "verification": ["build", "ctest"], "risk": "Toolchain availability", "adds_tests": True,
                    "acceptance_criteria_ids": ["AC-1", "AC-2"]}],
            }
        else:
            content = {"items": [], "summary": STRUCTURE_SUMMARY if stage == "structure" else TEST_SUMMARY}
        return reply(json.dumps(content), usage={"prompt_tokens": 20, "completion_tokens": 20, "total_tokens": 40})

    async def aclose(self):
        pass


def repository(tmp_path, git_exe, files=None):
    root = tmp_path / "source"
    root.mkdir()
    git(git_exe, root, "init", "-q", "-b", "main")
    git(git_exe, root, "config", "user.name", "Bootstrap User")
    git(git_exe, root, "config", "user.email", "bootstrap@example.invalid")
    for path, content in (files or {}).items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)
    git(git_exe, root, "add", "--all")
    git(git_exe, root, "commit", "-q", "--allow-empty", "-m", "initial baseline")
    return root


@asynccontextmanager
async def mission_host(tmp_path, git_exe):
    manager = WorkspaceManager(tmp_path / "controlled", git_executable=git_exe)
    events = SqliteEventStore(tmp_path / "missions.sqlite3", artifact_root=tmp_path / "artifacts", workspace_backend=manager)
    provider = BootstrapProvider()
    configuration = ModelConfiguration(
        profiles=(ModelProfile(profile_id="offline", base_url="http://127.0.0.1:1/v1",
            api_key_ref="env:FORGEPILOT_API_KEY", model="bootstrap-fake", family="fake", max_output_tokens=2048),),
        routes=tuple(ModelRoute(route_id=stage, primary="offline") for stage in
                     ("analysis", "orchestration", "implementation", "review", "repair")),
        enforce_review_family_separation=False)
    gateway = ModelGateway(configuration, secret_resolver=lambda _: "offline-only",
                           provider_factory=lambda *_: provider)
    validator = SimpleNamespace(workspace=manager, profile=SimpleNamespace(profile_id="cmake-ctest-v1"))
    def factory(events):
        return DeliveryWorkflow(events, manager, gateway, validator=validator)
    app = create_app(lambda _: None, store=events, mission_factory=factory, git_executable=git_exe)
    try:
        async with app.router.lifespan_context(app):
            yield SimpleNamespace(manager=manager, events=events, provider=provider, gateway=gateway,
                                  validator=validator, factory=factory,
                                  tasks=app.state.task_host, missions=app.state.mission_host)
    finally:
        await gateway.aclose()


def frozen_request(workflow, task_id):
    return _plain_json(workflow.load_frozen_graph(task_id).node("draft_task_spec").settings["request"])


@pytest.mark.asyncio
async def test_empty_repository_reaches_review_with_both_design_summaries_and_survives_restart(tmp_path, git_exe):
    root = repository(tmp_path, git_exe)
    original_head = git(git_exe, root, "rev-parse", "HEAD").decode().strip()
    async with mission_host(tmp_path, git_exe) as case:
        made = await create(case.missions, root, request="Create a command-line greeter", task_type="feature")
        task_id = made["task_id"]
        waiting = await settled(case.missions, task_id)
        assert waiting["status"] == "awaiting_human", case.missions.graph(task_id)
        workflow = case.missions._workflow(task_id)
        graph = workflow.load_frozen_graph(task_id)
        assert frozen_request(workflow, task_id)["project_context"] == {
            "mode": "bootstrap", "base_commit": original_head, "initial_file_count": 0}
        original_request = AnalysisRequest.model_validate({key: value for key, value in frozen_request(workflow, task_id).items()
                                                         if key != "project_context"})
        assert workflow.build_analysis_graph(task_id, original_request).definition_hash == graph.definition_hash
        artifacts = case.missions.artifacts(task_id)["items"]
        bundles = {artifact["producer_node"]: artifact for artifact in artifacts if artifact["artifact_type"] == "EvidenceBundle"}
        assert set(bundles) == {"root_cause_analysis", "impact_test_analysis", "join_evidence"}
        assert all(bundle["content"]["items"] == [] for bundle in bundles.values())
        joined = bundles["join_evidence"]
        assert set(joined["parent_artifact_ids"]) == {
            bundles["root_cause_analysis"]["artifact_id"], bundles["impact_test_analysis"]["artifact_id"]}
        assert STRUCTURE_SUMMARY in joined["content"]["summary"]
        assert TEST_SUMMARY in joined["content"]["summary"]
        plan_messages = next(messages for stage, messages, _ in case.provider.seen if stage == "plan")
        plan_payload = json.loads(next(message["content"] for message in plan_messages if message["role"] == "user"))
        assert plan_payload["evidence"]["content"]["summary"] == joined["content"]["summary"]
        assert [stage for stage, _, _ in case.provider.seen].count("draft") == 1
        assert sorted(stage for stage, _, _ in case.provider.seen) == ["draft", "plan", "structure", "tests"]
        assert all(not tools for _, _, tools in case.provider.seen)
        assert all(node.status is NodeStatus.PENDING for node in workflow.runner.store.snapshot(task_id).nodes
                   if node.node_id in {"baseline_capture", "implementer"})
        assert case.manager.inspect_task(task_id).file_hashes == {}
        assert git(git_exe, root, "rev-parse", "HEAD").decode().strip() == original_head
        assert git(git_exe, root, "status", "--porcelain") == b""

        # Discard the service object and rebuild from persisted graph/request and Artifacts.
        restored = case.factory(case.events)
        restored.mission_source_baseline = workflow.mission_source_baseline
        restored.mission_build_selection = workflow.mission_build_selection
        restored.configure_mission_tools(workflow.mission_tools_for(task_id))
        assert restored.load_frozen_graph(task_id).definition_hash == graph.definition_hash
        analysis = restored._analysis_for(task_id)
        assert analysis._validate_review_evidence(task_id) == (joined["artifact_id"],)
        review = restored.review(task_id)
        spec = case.events.artifacts.get(review.task_spec_artifact_id).content
        plan = case.events.artifacts.get(review.plan_artifact_id).content
        revised = analysis.revise(review, task_spec=spec, plan=plan)
        assert revised.task_spec_artifact_id != review.task_spec_artifact_id
        assert revised.plan_artifact_id != review.plan_artifact_id
        revised_plan = case.events.artifacts.get(revised.plan_artifact_id)
        assert joined["artifact_id"] in revised_plan.parent_artifact_ids
        assert restored.load_frozen_graph(task_id).definition_hash == graph.definition_hash

        # A writer may subsequently populate the approved empty baseline. Mode
        # remains bound to the initial snapshot, rather than the current tree.
        before = case.manager.inspect_task(task_id)
        case.manager.approve_plan(task_id, approved=True, expected=before, approved_paths={"src/main.cpp"})
        with case.manager.writer(task_id, expected=case.manager.inspect_task(task_id)) as worktree:
            (worktree / "src").mkdir()
            (worktree / "src/main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
        assert case.manager.inspect_task(task_id).file_hashes
        assert restored.load_frozen_graph(task_id).definition_hash == graph.definition_hash
        analysis._verify_evidence(task_id, case.events.artifacts.get(joined["artifact_id"]).content)


@pytest.mark.asyncio
async def test_bootstrap_approval_rejects_changed_baseline_without_starting_execution(tmp_path, git_exe):
    root = repository(tmp_path, git_exe)
    async with mission_host(tmp_path, git_exe) as case:
        made = await create(case.missions, root, request="Create a command-line greeter", task_type="feature")
        task_id = made["task_id"]
        waiting = await settled(case.missions, task_id)
        assert waiting["status"] == "awaiting_human", case.missions.graph(task_id)
        worktree = Path(case.manager.record(task_id)["worktree_path"])
        (worktree / "unknown.txt").write_bytes(b"external edit\n")
        with pytest.raises(ForgePilotError):
            await case.missions.approve(task_id, **decision(waiting))
        assert case.missions.get(task_id)["status"] == "awaiting_human"
        assert len(case.provider.seen) == 4
        assert not case.missions._workflow(task_id).delivery_records.approved_grant_ids(task_id, "execution")


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [{"main.cpp": b"int main() {}\n"}, {"payload.exe": b"\0\xffexisting\n"}])
async def test_existing_files_never_enable_bootstrap_even_if_no_source_is_listed(tmp_path, git_exe, files):
    root = repository(tmp_path, git_exe, files)
    async with mission_host(tmp_path, git_exe) as case:
        made = await create(case.missions, root, request="Create a command-line greeter", task_type="feature")
        task_id = made["task_id"]
        waiting = await settled(case.missions, task_id)
        assert waiting["status"] in {"failed", "retryable"}, case.missions.graph(task_id)
        workflow = case.missions._workflow(task_id)
        assert "project_context" not in frozen_request(workflow, task_id)
        assert set(case.manager.inspect_task(task_id).file_hashes) == set(files)
        # The normal host-selected source baseline is a selected-path map, not a repository inventory.
        assert workflow.mission_source_baseline["file_hashes"] == {}
        if "payload.exe" in files:
            listing = json.loads(await workflow.repository_for(task_id).list_files())
            assert listing["files"] == []
        assert not any(stage == "plan" for stage, _, _ in case.provider.seen)


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_bootstrap_detection_uses_workspace_after_selected_baseline_is_applied(tmp_path, git_exe, delete):
    root = repository(tmp_path, git_exe, {"README.md": b"Existing project\n"} if delete else None)
    if delete:
        (root / "README.md").unlink()
    else:
        (root / "README.md").write_bytes(b"Selected new project description\n")
    source_status = git(git_exe, root, "status", "--porcelain")
    async with mission_host(tmp_path, git_exe) as case:
        preview = await case.missions.preview(repository_path=str(root), base_ref="HEAD", baseline_paths=["README.md"])
        made = await create(case.missions, root, request="Create a command-line greeter", task_type="feature",
            baseline_paths=["README.md"], preview_token=preview["preview_token"], baseline_confirmed=True)
        task_id = made["task_id"]
        waiting = await settled(case.missions, task_id)
        workflow = case.missions._workflow(task_id)
        payload = frozen_request(workflow, task_id)
        if delete:
            assert waiting["status"] == "awaiting_human", case.missions.graph(task_id)
            assert payload["project_context"]["base_commit"] == case.manager.inspect_task(task_id).head_commit
            assert case.manager.inspect_task(task_id).file_hashes == {}
        else:
            assert waiting["status"] == "awaiting_human", case.missions.graph(task_id)
            assert payload["project_context"]["initial_file_count"] == 1
            assert payload["project_context"]["initial_file_hashes"] == {
                "README.md": sha256((root / "README.md").read_bytes()).hexdigest()}
        assert git(git_exe, root, "status", "--porcelain") == source_status


def test_old_request_and_empty_legacy_graph_rebuild_without_bootstrap(tmp_path, git_exe):
    root = repository(tmp_path, git_exe)
    manager = WorkspaceManager(tmp_path / "controlled", git_executable=git_exe)
    manager.create(root, "legacy")
    events = SqliteEventStore(tmp_path / "legacy.sqlite3", workspace_backend=manager)
    configuration = ModelConfiguration(
        profiles=(ModelProfile(profile_id="offline", base_url="http://127.0.0.1:1/v1",
            api_key_ref="env:FORGEPILOT_API_KEY", model="fake", family="fake"),),
        routes=tuple(ModelRoute(route_id=stage, primary="offline") for stage in
                     ("analysis", "orchestration", "implementation", "review", "repair")),
        enforce_review_family_separation=False)
    gateway = ModelGateway(configuration, secret_resolver=lambda _: "offline-only")
    try:
        workflow = DeliveryWorkflow(events, manager, gateway, validator=SimpleNamespace(workspace=manager))
        old_payload = {"request": "Create a greeter", "repository": {
            "base_ref": "HEAD", "toolchain_profile": "cmake-ctest-v1"},
            "data_policy": {"cloud_model_allowed": True, "external_mcp_allowed": False}, "language": "zh-CN"}
        old_request = AnalysisRequest.model_validate(old_payload)
        assert old_request.model_dump(mode="json") == old_payload
        explicit_none = AnalysisRequest.model_validate({**old_payload, "project_context": None})
        assert explicit_none.model_dump(mode="json") == old_payload
        new = workflow.build_analysis_graph("legacy", old_request)
        draft = new.node("draft_task_spec")
        legacy_draft = replace(draft, settings={**_plain_json(draft.settings), "request": old_payload})
        legacy = replace(new, nodes=tuple(legacy_draft if node.node_id == draft.node_id else node for node in new.nodes))
        workflow._create_run("legacy", legacy, ())
        restored = workflow.load_frozen_graph("legacy")
        assert restored.definition_hash == legacy.definition_hash
        assert "project_context" not in _plain_json(restored.node("draft_task_spec").settings["request"])
        assert GraphDefinition.from_dict(legacy.to_dict()).definition_hash == legacy.definition_hash
        assert validate_graph(restored).definition.definition_hash == legacy.definition_hash
    finally:
        events.close()
