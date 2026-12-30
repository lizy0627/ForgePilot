"""Exercise the model gateway, artifact checks and durable approval without a network provider."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from forgepilot.agents.analysis import AnalysisRequest, AnalysisService, validate_skill_routes
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.agents.review import validate_review
from forgepilot.agents.workflow_graphs import analysis_with_approval
from forgepilot.artifacts.models import DataPolicy, ReviewReport, TestPolicy
from forgepilot.errors import ForgePilotError
from forgepilot.mission_tools import MissionToolDependencies, MissionToolSelection
from forgepilot.models.contracts import ChatReply
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from forgepilot.orchestration.graph import validate_graph
from forgepilot.orchestration.models import GraphDefinition, NodeStatus
from forgepilot.repository import Repository
from forgepilot.skills.models import SkillContent
from forgepilot.skills.selection import FrozenSkill
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.tools.registry import FunctionTool
from forgepilot.tools.repository_tools import Arguments
from forgepilot.workspace_manager import WorkspaceManager
from test_delivery_workflow import ScriptedProvider, approved_review, evidence, gateway, proposal, tool_call


class AnalysisWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory()))
        root = self.temp / "source"
        root.mkdir()
        self.source = root / "main.cpp"
        self.source.write_bytes(b"old\n")
        self.repository = Repository(root, "rg")
        self.events = SqliteEventStore(self.temp / "tasks.db", artifact_root=self.temp / "artifacts")
        self.addCleanup(self.events.close)
        self.request = AnalysisRequest(request="Fix the application exit code.", requested_task_type="bug_fix",
            repository={"base_ref": "HEAD", "toolchain_profile": "cmake-ctest-v1"})
        self.task = str(uuid4())

    def service(self, *responses, **kwargs):
        self.provider = ScriptedProvider(*responses)
        self.gateway = gateway(self.provider)
        self.addAsyncCleanup(self.gateway.aclose)
        return AnalysisService(self.events, self.repository, self.gateway, **kwargs)

    async def test_read_only_analysis_joint_plan_and_revision(self):
        read = tool_call("repository_read_range", path="main.cpp")
        service = self.service(ChatReply(message={"role": "assistant", "tool_calls": [read]}),
                               evidence(), proposal())
        result = await service.run(self.task, self.request)
        self.assertEqual(result.status, NodeStatus.AWAITING_HUMAN, result)
        self.assertEqual([c.role for c in self.gateway.accounting.snapshot()],
                         ["task_analyst", "task_analyst", "orchestrator"])
        first, _, last = self.provider.calls
        task_input = {"request": self.request.request, "language": "zh-CN", "requested_task_type": "bug_fix"}
        self.assertEqual(json.loads(first[0][1]["content"]), task_input)
        names = {tool.name for tool in first[1]}
        self.assertIn("repository_read_range", names)
        self.assertFalse({"repository_apply_patch", "repository_create_file", "cmake_build"} & names)
        self.assertFalse(last[1])
        artifacts = {a.artifact_type: a for a in self.events.artifacts.list_for_task(self.task)}
        bundle, spec, plan = artifacts["EvidenceBundle"], artifacts["TaskSpec"], artifacts["ExecutionPlan"]
        self.assertEqual(json.loads(last[0][1]["content"]),
                         {**task_input, "evidence": bundle.content.model_dump(mode="json")})
        self.assertEqual(spec.parent_artifact_ids, (bundle.artifact_id,))
        self.assertEqual(plan.parent_artifact_ids, (spec.artifact_id, bundle.artifact_id))
        self.assertEqual(plan.content.task_spec_artifact_id, spec.artifact_id)
        self.assertEqual(spec.content.task_type, self.request.requested_task_type)
        self.assertEqual(spec.content.repository, self.request.repository)
        self.assertEqual(spec.content.data_policy, self.request.data_policy)
        self.assertEqual(spec.content.test_policy, TestPolicy())

        review = service.review(self.task)
        self.source.write_bytes(b"changed\n")
        with self.assertRaisesRegex(ForgePilotError, "evidence_stale"):
            service.approve(review)
        self.source.write_bytes(b"old\n")
        revised = service.revise(review, task_spec=spec.content,
                                 plan=plan.content.model_copy(update={"summary": "Updated verification"}))
        updated = self.events.artifacts.get(revised.plan_artifact_id)
        self.assertEqual(updated.content.task_spec_artifact_id, revised.task_spec_artifact_id)
        self.assertIn(bundle.artifact_id, updated.parent_artifact_ids)
        self.assertNotEqual(review.task_spec_artifact_id, revised.task_spec_artifact_id)
        gate = next(n for n in service.runner.store.snapshot(self.task).nodes if n.node_id == "execution_approval")
        self.assertIn(bundle.artifact_id, gate.result.output_artifact_ids)
        self.assertIsNone(service.runner.prepare_recovery(self.task, service.graph(self.request),
                                                         read_only=True).blocked_reason)
        with self.assertRaisesRegex(ForgePilotError, "approval_stale"):
            service.approve(review)
        self.assertTrue(service.approve(revised)["valid"])
        self.assertEqual(len(self.provider.calls), 3)

    async def test_analysis_tools_follow_frozen_data_permissions(self):
        read = AsyncMock(return_value="Reference material")
        tool = FunctionTool("mcp_lookup", "Lookup", Arguments, read, read_only=True)
        tool.mcp_approved, tool.server_id, tool.remote_tool_name = True, str(uuid4()), "lookup"
        call = ChatReply(message={"role": "assistant", "tool_calls": [tool_call(tool.name)]})
        service = self.service(call, evidence(), proposal(), evidence(), proposal(),
            approved_mcp=(tool,), approved_server_ids=(tool.server_id,),
            intelligence=SimpleNamespace(query=AsyncMock()), retrieval=SimpleNamespace(repository_id="local"))
        allowed = self.request.model_copy(update={"data_policy":
            DataPolicy(cloud_model_allowed=True, external_mcp_allowed=True)})
        self.assertEqual((await service.run(self.task, allowed)).status, NodeStatus.AWAITING_HUMAN)
        self.assertEqual((await service.run(str(uuid4()), self.request)).status, NodeStatus.AWAITING_HUMAN)
        names = [{t.name for t in tools} for _, tools in self.provider.calls]
        self.assertTrue({tool.name, "rag_retrieve", "repository_get_symbol", "repository_find_references"} <= names[0])
        self.assertFalse(names[2] or names[4])
        self.assertNotIn(tool.name, names[3])
        read.assert_awaited_once()

    async def test_existing_click_test_and_diff_inspection_fit_one_step(self):
        request = self.request.model_copy(update={"request":
            "Fix counter.h. Keep the layout unchanged and pass counter_increments in counter_test.cpp."})
        files = {"counter.h": "count = count - 1;", "counter_test.cpp": "button.click(); CHECK(count == 1);"}
        citations = []
        for path, code in files.items():
            (self.source.parent / path).write_bytes(code.encode())
            citations.append(dict(evidence()["items"][0], evidence_id=f"EV-{len(citations)+1}", path=path,
                symbol="count", claim=code, reason="Counter click", file_hash=sha256(code.encode()).hexdigest()))
        batch = [tool_call("repository_read_range", path=path) for path in files]
        analysis = {"items": citations, "summary": "counter_increments already covers the button click."}
        plan = proposal(["counter.h"])
        fields = plan["task_spec"]
        fields.update(title="Fix counter", objective="Increment on click", risks=["Counter behavior changes."],
            problem={"observed_behavior": "Decrement", "expected_behavior": "Increment",
                     "reproduction_steps": ["Run counter_increments."]})
        fields["acceptance_criteria"][1]["description"] = "counter_increments verifies one increment per click."
        fields["acceptance_criteria"].append({"id": "AC-3", "description": "Layout is unchanged in the diff.",
                                              "verification": "inspection"})
        step = plan["execution_plan"]["steps"][0]
        step.update(action="Increment the count.", acceptance_criteria_ids=["AC-1", "AC-2", "AC-3"])
        del step["verification"]
        service = self.service(ChatReply(message={"role": "assistant", "tool_calls": batch}), analysis, plan)
        result = await service.run(self.task, request)
        self.assertEqual(result.status, NodeStatus.AWAITING_HUMAN, result)
        self.assertEqual(len(self.provider.calls), 3)
        self.assertFalse(self.provider.calls[-1][1])
        self.assertEqual(self.provider.payload(-1)["evidence"], analysis)
        review = service.review(self.task)
        steps = self.events.artifacts.get(review.plan_artifact_id).content.steps
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0].verification, ("build", "ctest", "inspection"))
        spec = self.events.artifacts.get(review.task_spec_artifact_id).content
        self.assertEqual([c.model_dump() for c in spec.acceptance_criteria], fields["acceptance_criteria"])

    async def test_unrequested_manual_check_is_corrected_before_approval(self):
        invalid = proposal()
        invalid["task_spec"]["acceptance_criteria"].append({
            "id": "AC-3", "verification": "manual", "description": "Manually launch the application."})
        step = invalid["execution_plan"]["steps"][0]
        step["verification"].append("manual")
        step["acceptance_criteria_ids"].append("AC-3")
        for request, quote in (
            (self.request.request, "manually launch the application."),
            (self.request.request, self.request.request),
            ("修复退出码，保持界面布局。", "保持界面布局。"),
            ("Fix the exit code. Do not manually launch the application.", "manually launch the application."),
            ("Fix the exit code. Do not manually launch the application.", "Do not manually launch the application."),
            ("Fix the exit code, no manual acceptance required.", "no manual acceptance required."),
            ("修复退出码，无需人工验收。", "无需人工验收。"),
        ):
            with self.subTest(request=request):
                invalid["task_spec"]["acceptance_criteria"][-1]["manual_request"] = quote
                task = str(uuid4())
                service = self.service(evidence(), invalid, proposal())
                result = await service.run(task, self.request.model_copy(update={"request": request}))
                self.assertEqual(result.status, NodeStatus.AWAITING_HUMAN, result)
                self.assertIn("manual_request", self.provider.calls[-1][0][-2]["content"])
                review = service.review(task)
                spec = self.events.artifacts.get(review.task_spec_artifact_id).content
                self.assertEqual([c.verification for c in spec.acceptance_criteria], ["build", "ctest"])
                self.assertEqual(len(self.events.artifacts.list_for_task(task)), 3)

    async def test_explicit_manual_check_requires_human_evidence(self):
        request = self.request.model_copy(update={"request": "修复程序退出码，必须手动启动，验证退出码为零。"})
        plan = proposal()
        plan["task_spec"]["acceptance_criteria"].append({
            "id": "AC-3", "verification": "manual", "description": "手动启动并确认退出码为零。",
            "manual_request": "必须手动启动，验证退出码为零"})
        step = plan["execution_plan"]["steps"][0]
        del step["verification"]
        step["acceptance_criteria_ids"].append("AC-3")
        service = self.service(evidence(), plan)
        result = await service.run(self.task, request)
        self.assertEqual(result.status, NodeStatus.AWAITING_HUMAN, result)
        review = service.review(self.task)
        spec = self.events.artifacts.get(review.task_spec_artifact_id).content
        self.assertEqual(spec.acceptance_criteria[-1].verification, "manual")
        self.assertEqual(self.events.artifacts.get(review.plan_artifact_id).content.steps[0].verification,
                         ("build", "ctest", "manual"))
        claimed = approved_review()
        claimed["acceptance_criteria"].append({"criterion_id": "AC-3", "status": "met", "evidence": "CTest passed."})
        checked = validate_review(spec, ReviewReport.model_validate(claimed))
        self.assertEqual(checked.acceptance_criteria[-1].status, "not_verified")
        self.assertFalse(checked.recommend_delivery)

    async def test_auto_classification_and_bounded_plan_correction(self):
        request = self.request.model_copy(update={"requested_task_type": None})
        invalid, valid = proposal(), proposal()
        for response in (invalid, valid):
            response["task_spec"]["task_type"] = "feature"
        invalid["execution_plan"]["steps"][0]["acceptance_criteria_ids"] = ["AC-1"]
        service = self.service(evidence(), invalid, valid)
        result = await service.run(self.task, request)
        self.assertEqual(result.status, NodeStatus.AWAITING_HUMAN, result)
        self.assertEqual(len(self.provider.calls), 3)
        self.assertIn("missing ['AC-2']", self.provider.calls[-1][0][-2]["content"])
        self.assertEqual(len(self.events.artifacts.list_for_task(self.task)), 3)
        spec = self.events.artifacts.get(service.review(self.task).task_spec_artifact_id)
        self.assertEqual(spec.content.task_type, "feature")

    async def test_rejected_proposals_publish_neither_spec_nor_plan(self):
        for reason in ("permissions", "wrong_id", "coverage", "outside_scope", "existing_tests"):
            with self.subTest(reason=reason):
                invalid = proposal()
                spec, plan = invalid["task_spec"], invalid["execution_plan"]
                step = plan["steps"][0]
                if reason == "permissions":
                    spec["data_policy"] = {"cloud_model_allowed": True}
                elif reason == "wrong_id":
                    plan["task_spec_artifact_id"] = str(uuid4())
                elif reason == "coverage":
                    step["verification"] = ["build"]
                elif reason == "outside_scope":
                    step["expected_files"] = ["other.cpp"]
                else:
                    tests = self.source.parent / "tests"
                    tests.mkdir()
                    (tests / "main.cpp").write_bytes(b"existing\n")
                    invalid = proposal(["tests/main.cpp"])
                service = self.service(evidence(), invalid, invalid)
                task = str(uuid4())
                result = await service.run(task, self.request)
                self.assertEqual(result.status, NodeStatus.FAILED, result)
                self.assertEqual(len(self.provider.calls), 3)
                self.assertEqual([a.artifact_type for a in self.events.artifacts.list_for_task(task)],
                                 ["EvidenceBundle"])

    async def test_empty_evidence_for_existing_project_never_reaches_planning(self):
        empty = {"items": [], "summary": "No evidence"}
        service = self.service(empty, empty)
        result = await service.run(self.task, self.request)
        self.assertEqual(result.status, NodeStatus.FAILED)
        self.assertEqual([c.role for c in self.gateway.accounting.snapshot()], ["task_analyst"] * 2)
        self.assertFalse(self.events.artifacts.list_for_task(self.task))

    async def test_storage_failure_rolls_back_both_planning_artifacts(self):
        service = self.service(evidence(), proposal())
        with self.events.transaction() as db:
            db.execute("""CREATE TEMP TRIGGER reject_plan BEFORE INSERT ON artifacts
                          WHEN NEW.artifact_type='ExecutionPlan'
                          BEGIN SELECT RAISE(ABORT, 'simulate failed save'); END""")
        with self.assertRaisesRegex(ForgePilotError, "graph_storage"):
            await service.run(self.task, self.request)
        self.assertEqual([a.artifact_type for a in self.events.artifacts.list_for_task(self.task)],
                         ["EvidenceBundle"])

    async def test_cancel_during_planning_only_keeps_evidence(self):
        service = self.service(evidence())
        started = asyncio.Event()
        first = self.provider.chat

        async def chat(messages, tools=None):
            if not self.provider.calls:
                return await first(messages, tools)
            started.set()
            await asyncio.Event().wait()

        self.provider.chat = chat
        async with asyncio.timeout(10):
            running = asyncio.create_task(service.run(self.task, self.request))
            await started.wait()
            service.cancel(self.task, expected_revision=service.runner.store.snapshot(self.task).revision)
            result = await running
        self.assertEqual(result.status, NodeStatus.CANCELLED)
        self.assertEqual([a.artifact_type for a in self.events.artifacts.list_for_task(self.task)],
                         ["EvidenceBundle"])

    def test_local_skill_checks_actual_analyst_fallback_and_combined_size(self):
        service = self.service()
        profiles = tuple(ModelProfile(profile_id=name, model=name, family=name, base_url=url,
            api_key_ref="env:FORGEPILOT_API_KEY") for name, url in (
                ("local", "http://127.0.0.1:1"), ("remote", "https://offline.invalid")))
        router = ModelConfiguration(profiles=profiles, routes=(
            ModelRoute(route_id="analysis", role="root_cause_analyst", primary="local", fallback="remote"),
            ModelRoute(route_id="analysis", role="impact_test_analyst", primary="local"))).router()
        workflow = SimpleNamespace(agents=service.agents, gateway=SimpleNamespace(router=router))
        skills = tuple(FrozenSkill(stage, 1, "0" * 64, SkillContent(
            body="查" * 2000, boundaries=("界" * 256,) * 4, triggers=("test",), stages=(stage,)))
            for stage in ("root_cause_analysis", "impact_test_analysis"))
        policy = DataPolicy(cloud_model_allowed=True)
        validate_skill_routes(workflow, skills[1:], policy, combined=False)
        with self.assertRaisesRegex(ForgePilotError, "skill_route_denied"):
            validate_skill_routes(workflow, skills[1:], policy)
        with self.assertRaisesRegex(ForgePilotError, "skill_budget_exceeded"):
            validate_skill_routes(service, skills, policy)

    async def test_frozen_delivery_v4_and_locked_spec_keep_original_analysis(self):
        analysis = self.service()
        locked = dict(proposal()["task_spec"], task_type="bug_fix", repository=self.request.repository,
                      test_policy=TestPolicy(), data_policy=self.request.data_policy)
        # Hashes captured with the pre-change builders at 6912146.
        self.assertEqual(analysis.graph(self.request, locked_task_spec=locked).definition_hash,
                         "3786dcd31f7ddbdb9c417e1f68c7f8d237221b7d2c1d69a34313fbe32f6ce9b7")
        old = analysis._graph(analysis.agents, self.request, locked_task_spec=None, legacy=True)
        self.assertEqual(old.definition_hash, "3547a355bc3e63436dab433c301e6b0bf79705a1197c9a3579acb9edbcabfa63")
        manager = WorkspaceManager(self.temp / "workspace")
        workflow = DeliveryWorkflow(self.events, manager, self.gateway, validator=SimpleNamespace(workspace=manager))
        tools = MissionToolSelection(False, self.request.data_policy)
        workflow.configure_mission_tools(MissionToolDependencies(self.task, tools, {}, repository=self.repository))
        execution = workflow.graph(self.task)
        frozen = GraphDefinition("task-analysis-delivery.v4", 4, (
            *analysis_with_approval(old, execution.node("execution_approval")), *execution.nodes[1:]), execution.edges)
        self.assertEqual(frozen.definition_hash, "450eeed51b623ac2c1fecd1be712687c86b8907103b6bec1df8fab0969d9062c")
        self.events.graphs.create_run(self.task, validate_graph(frozen), policy_hash=workflow.runner.policy.definition_hash)
        self.assertEqual(workflow.load_frozen_graph(self.task), frozen)

        async def legacy_chat(messages, tools=None):
            payload = json.loads(next(m["content"] for m in messages if m["role"] == "user"))
            if "request" in payload:
                response = dict(locked, repository=self.request.repository.model_dump(),
                                test_policy=TestPolicy().model_dump(), data_policy=self.request.data_policy.model_dump())
            elif "evidence" in payload:
                response = dict(proposal()["execution_plan"], task_spec_artifact_id=payload["task_spec"]["artifact_id"])
            else:
                response = evidence()
            return ChatReply(message={"role": "assistant", "content": json.dumps(response)})

        self.provider.chat = legacy_chat
        result = await workflow.run(self.task)
        self.assertEqual(result.status, NodeStatus.AWAITING_HUMAN, result)
        workflow.check_review(workflow.review(self.task))
        self.assertEqual(len(self.gateway.accounting.snapshot()), 4)
        locked_run = await analysis.run(str(uuid4()), self.request, locked_task_spec=locked)
        self.assertEqual(locked_run.status, NodeStatus.AWAITING_HUMAN, locked_run)
        self.assertEqual(len(self.gateway.accounting.snapshot()), 7)
