"""Offline provider responses with real Git worktrees, CMake, CTest and delivery."""
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from uuid import uuid4

from forgepilot.agents.delivery import DeliveryWorkflow, _review_requires_repair
from forgepilot.api_v2_models import CreateMission, MissionGraph, MissionSkills
from forgepilot.artifacts.models import ReviewReport, TaskSpec
from forgepilot.errors import ForgePilotError
from forgepilot.mission_factory import MissionDependencies
from forgepilot.missions import MissionService
from forgepilot.models.contracts import ChatReply
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration
from forgepilot.orchestration.models import FailureKind, NodeStatus
from forgepilot.presets import BuildConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.task_host import TaskHost
from forgepilot.validation_diagnostics import classify_command


def gateway(provider):
    config = ModelConfiguration.for_mission_roles(base_url="http://127.0.0.1:1/v1",
        models={"task": "writer"}, review_model="reviewer", task_family="writer",
        review_family="reviewer", timeout=30)
    return ModelGateway(config, secret_resolver=lambda _: "offline-only",
                        provider_factory=lambda profile, key: provider)


class ScriptedProvider:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    async def chat(self, messages, tools=None):
        self.calls.append((messages, tools))
        response = next(self.responses)
        if isinstance(response, ChatReply):
            return response
        return ChatReply(message={"role": "assistant", "content": json.dumps(response)})

    def payload(self, index):
        messages, _ = self.calls[index]
        return json.loads(next(m["content"] for m in messages if m["role"] == "user"))

    async def aclose(self):
        pass


def tool_call(name, **arguments):
    return {"id": uuid4().hex, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


def evidence(content="old\n"):
    return {"summary": "Check the exit status of main with CTest.", "items": [{
        "evidence_id": "EV-1", "source": "local_repository", "path": "main.cpp", "symbol": "main",
        "start_line": 1, "end_line": 1, "file_hash": sha256(content.encode()).hexdigest(),
        "claim": "The entry point returns failure.", "reason": "Explicit return code.", "confidence": 1.0,
    }]}


def proposal(files=("main.cpp",)):
    return {
        "task_spec": {
            "title": "Successful exit", "objective": "Make the program exit successfully.",
            "problem": {"observed_behavior": "No successful exit", "expected_behavior": "Zero exit status",
                        "reproduction_steps": ["Build and run the program."]},
            "acceptance_criteria": [
                {"id": "AC-1", "description": "The program builds with CMake.", "verification": "build"},
                {"id": "AC-2", "description": "CTest confirms a zero exit code.", "verification": "ctest"}],
            "allowed_scope": {"path_patterns": list(files), "max_changed_files": len(files)},
            "forbidden_scope": [".git/**"], "assumptions": [], "risks": ["Exit status changes."],
            "risk_level": "low",
        },
        "execution_plan": {"summary": "Build and run the executable.", "steps": [{
            "step_id": "STEP-1", "owner": "implementer", "action": "Return zero from main.",
            "expected_files": list(files), "adds_tests": "CMakeLists.txt" in files,
            "risk": "Changed status", "verification": ["build", "ctest"],
            "acceptance_criteria_ids": ["AC-1", "AC-2"],
        }]},
    }


BEFORE = "int main() { return 1; }\n"
AFTER = "int main() { return 0; }\n"
CMAKE = """cmake_minimum_required(VERSION 3.21)
project(ExitStatus LANGUAGES CXX)
enable_testing()
add_executable(program main.cpp)
add_test(NAME exit_status COMMAND program)
"""


async def existing_project(root):
    (root / "CMakeLists.txt").write_bytes(CMAKE.encode())
    (root / "main.cpp").write_bytes(BEFORE.encode())
    for args in (["init", "-q", "-b", "main"], ["config", "core.autocrlf", "false"],
                 ["add", "--all"], ["-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                    "commit", "-qm", "Initial project"]):
        await asyncio.to_thread(subprocess.run, ["git", *args], cwd=root, check=True)


def patch_main(old_text, new_text):
    return tool_call("repository_apply_patch", path="main.cpp", plan_step_id="STEP-1",
        acceptance_criteria_ids=["AC-1", "AC-2"], expected_hash=sha256(old_text.encode()).hexdigest(),
        edits=[{"old_text": old_text, "new_text": new_text}])


def approved_review():
    return {"verdict": "approve", "recommend_delivery": True, "summary": "Ready to deliver.",
            "acceptance_criteria": [{"criterion_id": key, "status": "met", "evidence": "Build and CTest passed."}
                                    for key in ("AC-1", "AC-2")],
            "blocking_issues": [], "non_blocking_suggestions": [], "test_review": "Exit status tested.",
            "security_review": "No external effects."}


async def settle(missions, task_id):
    # The durable approval pause can precede release of the worker lease.
    if worker := missions._running.get(task_id):
        await worker


class DeliveryWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_project_resume_before_approval(self):
        await self._deliver(bootstrap=False)

    async def test_empty_directory(self):
        await self._deliver(bootstrap=True)

    async def test_feature_scope_expansion_replays_only_writer_with_new_package(self):
        temp = Path(self.enterContext(TemporaryDirectory()))
        root = temp / "source"
        root.mkdir()
        await existing_project(root)
        plan = proposal()
        plan["task_spec"]["objective"] = "Add a reusable success status function."
        plan["execution_plan"]["steps"][0]["action"] = "Return the new success status from main."
        mapping = {"plan_step_id": "STEP-1", "acceptance_criteria_ids": ["AC-1", "AC-2"]}
        expansion = {"status": "awaiting_human", "summary": "Share status via a header.",
                     "scope_expansion": {"files": [dict(mapping, path="status.h", reason="Expose success status.")]}}
        writes = [tool_call("repository_create_file", path="status.h", **mapping,
                            content="inline int success() { return 0; }\n"),
                  patch_main(BEFORE, '#include "status.h"\nint main() { return success(); }\n')]
        provider = ScriptedProvider(evidence(BEFORE), plan, expansion,
            ChatReply(message={"role": "assistant", "tool_calls": writes}),
            {"status": "completed", "summary": "Added success status."}, approved_review())
        missions = await self._start(await self.enterAsyncContext(AsyncExitStack()), temp, provider)
        task = await self._create(missions, root, plan["task_spec"]["objective"], task_type="feature")
        waiting = missions.get(task)
        await self._approve(missions, task, waiting)
        pending = missions.scope_expansion(task)
        self.assertEqual((pending["status"], pending["node_id"], len(provider.calls)), ("pending", "implementer", 3))
        self.assertEqual(missions.observability(task)["files_modified"], [])
        approval = dict(decision="approved", approval_type="scope_expansion", expected_revision=pending["revision"])
        keys = ("task_spec_hash", "plan_hash", "scope_hash")
        with self.assertRaisesRegex(ForgePilotError, "mission_approval_conflict"):
            await missions.approve(task, **approval, **{k: waiting["review"][k] for k in keys})
        await missions.approve(task, **approval, **{k: pending[k] for k in keys})
        await missions.runtime.submit(settle(missions, task))
        observations = missions.observability(task)
        self.assertEqual(observations["status"], "succeeded", observations["nodes"])
        self.assertEqual([c["node_id"] for c in observations["model_calls"]],
                         ["analyze_task", "plan_task", "implementer", "implementer", "implementer", "reviewer_0"])
        artifacts = missions.store.artifacts
        spec = artifacts.get(pending["task_spec_artifact_id"])
        revised = artifacts.get(pending["plan_artifact_id"])
        self.assertEqual(spec.content.task_type, "feature")
        self.assertEqual(revised.content.task_spec_artifact_id, spec.artifact_id)
        self.assertEqual(provider.payload(3)["execution_plan"]["steps"][0]["expected_files"], ["main.cpp", "status.h"])
        self.assertEqual(provider.payload(3)["evidence"], evidence(BEFORE)["items"])
        for node in observations["nodes"][5:]:
            self.assertIn(spec.artifact_id, node["input_artifact_ids"])
            self.assertIn(revised.artifact_id, node["input_artifact_ids"])
        self.assertEqual((spec.producer, revised.producer), ("orchestrator.v2", "orchestrator.v2"))

    async def _start(self, session, temp, provider):
        models = gateway(provider)
        store = SqliteEventStore(temp / "tasks.db", artifact_root=temp / "a")
        session.callback(store.close)
        host = TaskHost(None, store=store)
        await host.start()
        session.push_async_callback(host.close, models.aclose)
        config = BuildConfig(which("cmake"), which("ctest"), generator="Visual Studio 17 2022",
                             architecture="x64", configuration="Debug")
        deps = MissionDependencies(models, store, which("rg"), which("git"), config,
                                   models.redactor, mcp_connection_factory=None)
        missions = MissionService(host, dependencies=deps)
        session.push_async_callback(missions.close)
        return missions

    async def _create(self, missions, root, request, *, bootstrap=False, selected=(), task_type="bug_fix"):
        preview = await missions.preview(repository_path=str(root))
        request = CreateMission(repository_path=str(root), request=request,
            task_type="feature" if bootstrap else task_type, preview_token=preview["preview_token"],
            initialization_confirmed=bootstrap, selected_skills=list(selected))
        task_id = (await missions.create(**request.model_dump()))["task_id"]
        await missions.runtime.submit(settle(missions, task_id))
        return task_id

    async def _approve(self, missions, task_id, waiting):
        review = waiting["review"]
        await missions.approve(task_id, decision="approved", expected_revision=waiting["current_revision"],
            **{key: review[key] for key in ("task_spec_hash", "plan_hash", "scope_hash")})
        await missions.runtime.submit(settle(missions, task_id))

    async def _execute(self, provider, request):
        temp = Path(self.enterContext(TemporaryDirectory()))
        root = temp / "source"
        root.mkdir()
        await existing_project(root)
        missions = await self._start(await self.enterAsyncContext(AsyncExitStack()), temp, provider)
        task_id = await self._create(missions, root, request)
        waiting = missions.get(task_id)
        self.assertEqual(waiting["status"], "awaiting_human", missions.observability(task_id))
        await self._approve(missions, task_id, waiting)
        return missions, task_id

    async def test_reads_reuse_only_the_current_node_until_a_write(self):
        def batch(*calls):
            return ChatReply(message={"role": "assistant", "content": "Checking again.", "tool_calls": list(calls)})

        def read(**options):
            return tool_call("repository_read_range", path="main.cpp", **options)

        first = [read(), tool_call("repository_search_text", query="exit_status")]
        repeated = [read(end_line=200, start_line=1),
                    tool_call("repository_search_text", path=".", query="exit_status")]
        writer = [read(), read(), patch_main(BEFORE, AFTER), read()]
        provider = ScriptedProvider(batch(*first), batch(*repeated), evidence(BEFORE), proposal(),
            batch(writer[0]), batch(*writer[1:]), {"status": "completed", "summary": "Fixed main."},
            approved_review())
        missions, task_id = await self._execute(provider, "Fix main.cpp so the exit_status test passes.")
        observations = missions.observability(task_id)
        self.assertEqual(observations["status"], "succeeded", observations)
        self.assertEqual([item["tool"] for item in observations["tools"]], [
            "repository_read_range", "repository_search_text", "repository_read_range",
            "repository_apply_patch", "repository_read_range"])

        def outputs(index, calls):
            messages, _ = provider.calls[index]
            history = [m for m in messages if m["role"] == "assistant"]
            self.assertEqual([call for m in history for call in m["tool_calls"]], calls)
            self.assertFalse(any(m.get("content") for m in history))
            results = [m for m in messages if m["role"] == "tool"]
            self.assertEqual([m["tool_call_id"] for m in results], [call["id"] for call in calls])
            return [json.loads(m["content"]) for m in results]

        analyst = outputs(2, first + repeated)
        self.assertEqual(analyst[2:], [{"reuse_tool_call_id": call["id"]} for call in first])
        before, duplicate, change, after = outputs(6, writer)
        self.assertEqual(before["sha256"], sha256(BEFORE.encode()).hexdigest())
        self.assertEqual(duplicate, {"reuse_tool_call_id": writer[0]["id"]})
        self.assertEqual(after["sha256"], change["after_sha256"])
        self.assertIn(AFTER.strip(), after["content"])

    def test_suggestions_and_uncertainty_do_not_authorize_repairs(self):
        fields = proposal()["task_spec"]
        spec = TaskSpec(**fields, task_type="bug_fix", repository={"base_ref": "HEAD", "toolchain_profile": "cmake"})
        report = approved_review()
        report.update(verdict="request_changes", recommend_delivery=False,
                      non_blocking_suggestions=["Use a named constant."])
        self.assertFalse(_review_requires_repair(spec, ReviewReport.model_validate(report)))
        report["acceptance_criteria"][1]["status"] = "not_verified"
        self.assertFalse(_review_requires_repair(spec, ReviewReport.model_validate(report)))
        report["blocking_issues"] = [{"issue_id": "RI-1", "description": "Wrong exit code.", "path": "main.cpp"}]
        self.assertTrue(_review_requires_repair(spec, ReviewReport.model_validate(report)))
        report["blocking_issues"] = []
        report["acceptance_criteria"][1]["status"] = "not_met"
        self.assertTrue(_review_requires_repair(spec, ReviewReport.model_validate(report)))

    def test_missing_build_environment_remains_retryable(self):
        for phase, diagnostic in (
            ("cmake_configure", "Could not find a package configuration file provided by Qt6"),
            ("cmake_build", "fatal error C1083: Cannot open include file: 'windows.h'"),
            ("cmake_build", "MSB8036: Windows SDK version 10.0 was not found"),
        ):
            result = SimpleNamespace(status="failed", stdout="", stderr=diagnostic, returncode=1)
            self.assertEqual(classify_command(result, phase), "infrastructure_failure")
        paused = DeliveryWorkflow._service_error(ForgePilotError("validation_infrastructure", "Missing compiler"))
        self.assertEqual(paused.status, NodeStatus.RETRYABLE)
        self.assertEqual(paused.failure_kind, FailureKind.BUILD_CONFIGURATION)
        self.assertIsNone(paused.next_route)

    async def test_manual_evidence_gap_pauses_without_repair(self):
        plan = proposal()
        plan["task_spec"]["acceptance_criteria"].append({
            "id": "AC-3", "description": "A person confirms the exit status.", "verification": "manual",
            "manual_request": "Fix the exit code and manually verify the exit status."})
        step = plan["execution_plan"]["steps"][0]
        step["acceptance_criteria_ids"].append("AC-3")
        step["verification"].append("manual")
        review = approved_review()
        review.update(verdict="request_changes", recommend_delivery=False, summary="Missing manual evidence.",
                      blocking_issues=[{"issue_id": "RI-1", "description": "No manual record.", "path": "main.cpp"}])
        review["acceptance_criteria"].append({
            "criterion_id": "AC-3", "status": "not_verified", "evidence": "No manual record."})
        provider = ScriptedProvider(evidence(BEFORE), plan,
            ChatReply(message={"role": "assistant", "tool_calls": [patch_main(BEFORE, AFTER)]}),
            {"status": "completed", "summary": "Fixed main."}, review)
        missions, task_id = await self._execute(provider,
            "Fix the exit code and manually verify the exit status.")
        graph = MissionGraph.model_validate(missions.graph(task_id)).model_dump(mode="json")
        self.assertEqual(graph["status"], "awaiting_human", missions.observability(task_id))
        nodes = {node["node_id"]: node for node in graph["nodes"]}
        self.assertEqual(nodes["reviewer_0"]["status"], "awaiting_human")
        self.assertIsNone(nodes["reviewer_0"]["pending_action"])
        self.assertEqual(nodes["reviewer_0"]["retry_actions"], [])
        result = nodes["reviewer_0"]["result"]
        self.assertIsNone(result["next_route"])
        self.assertIn("AC-3", result["decision_summary"])
        self.assertIn("人工验收", result["decision_summary"])
        self.assertEqual(nodes["repair_1"]["attempt"], 0)
        self.assertEqual(nodes["delivery_bundle"]["attempt"], 0)
        self.assertEqual(len(provider.calls), 5)
        self.assertNotIn("manual_request", provider.payload(-1)["task_spec"]["acceptance_criteria"][2])
        self.assertEqual(missions.validation(task_id)["latest"]["content"]["status"], "passed")

    async def test_compile_test_and_review_failures_share_three_repairs(self):
        compile_error = "int main() { return undefined_exit_code; }\n"
        test_failure = "int main() { return 2; }\n"
        incomplete = "int main(int argc, char**) { return argc > 1; }\n"
        objection = approved_review()
        objection.update(verdict="request_changes", recommend_delivery=False, summary="Argument handling fails.",
            blocking_issues=[{"issue_id": "RI-1", "description": "Any argument causes failure.", "path": "main.cpp"}])
        final = approved_review()
        final["non_blocking_suggestions"] = ["Use a named constant for zero."]

        def write(old, new):
            return (ChatReply(message={"role": "assistant", "tool_calls": [patch_main(old, new)]}),
                    {"status": "completed", "summary": "Updated main."})

        provider = ScriptedProvider(evidence(BEFORE), proposal(), *write(BEFORE, compile_error),
            *write(compile_error, test_failure), *write(test_failure, incomplete), objection,
            *write(incomplete, AFTER), final)
        missions, task_id = await self._execute(provider, "Return zero from main with or without arguments.")
        result = missions.observability(task_id)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual([node["node_id"] for node in result["nodes"]][5:], [
            "validation_0", "repair_1", "validation_1", "repair_2", "validation_2",
            "reviewer_2", "repair_3", "validation_3", "reviewer_3", "delivery_bundle"])
        artifacts = {a.producer_node: a.content for a in missions.store.artifacts.list_for_task(task_id)
                     if a.artifact_type in {"ValidationReport", "DeliveryBundle"}}
        self.assertIn("undefined_exit_code", "".join(artifacts["validation_0"].compile_errors))
        self.assertEqual(artifacts["validation_1"].tests_failed, 1)
        self.assertEqual([artifacts[f"validation_{i}"].failure_classification for i in range(4)],
                         ["code_failure", "code_failure", "none", "none"])
        self.assertEqual(artifacts["validation_3"].tests_passed, 1)
        self.assertIn(final["non_blocking_suggestions"][0], artifacts["delivery_bundle"].risks)
        repairs = [provider.payload(i) for i in (4, 6, 9)]
        self.assertEqual([r["failure_source"] for r in repairs], ["validation", "validation", "reviewer"])
        for payload, current in zip(repairs, (compile_error, test_failure, incomplete)):
            self.assertNotIn("validation_report", payload)
            self.assertNotIn("allowed_scope", payload)
            self.assertNotIn("evidence", payload)
            self.assertIn(current, payload["previous_change_set"]["files"][0]["unified_diff"])
        for payload, kind, detail in zip(repairs[:2], ("build", "test"), ("undefined_exit_code", "exit_status")):
            commands = payload["failure_summary"]["commands"]
            self.assertEqual([command["kind"] for command in commands], [kind])
            self.assertNotEqual(commands[0]["exit_code"], 0)
            self.assertIn(detail, commands[0]["output_summary"])
        self.assertEqual(repairs[2]["failure_summary"]["blocking_issues"], objection["blocking_issues"])

    async def _deliver(self, *, bootstrap):
        temp = Path(self.enterContext(TemporaryDirectory()))
        root = temp / "source"
        root.mkdir()
        mapping = {"plan_step_id": "STEP-1", "acceptance_criteria_ids": ["AC-1", "AC-2"]}
        if bootstrap:
            analysis = {"items": [], "summary": "Create an executable and register its exit test."}
            files = {"CMakeLists.txt": CMAKE, "main.cpp": AFTER}
            writes = [tool_call("repository_create_file", path=path, content=text, **mapping)
                      for path, text in files.items()]
        else:
            await existing_project(root)
            analysis = evidence(BEFORE)
            files = {"main.cpp": AFTER}
            writes = [patch_main(BEFORE, AFTER)]

        provider = ScriptedProvider(analysis, proposal(files),
            ChatReply(message={"role": "assistant", "tool_calls": writes}),
            {"status": "completed", "summary": "Return zero from main."}, approved_review())
        session = await self.enterAsyncContext(AsyncExitStack())
        missions = await self._start(session, temp, provider)
        selected = []
        if not bootstrap:
            skills = missions.store.skills
            draft = skills.create_draft(request_id="draft", data={"name": "Exit codes", "content": {
                "stages": ["root_cause_analysis", "impact_test_analysis"], "triggers": ["exit"],
                "body": "Check main and the CTest registration.", "boundaries": ["Verify in this repository."]}})
            skill = skills.publish_local(draft.draft_id, expected_revision=draft.revision, request_id="publish")
            selected.append(skill.model_dump(include={"skill_id", "version", "content_sha256"}))
        task_id = await self._create(missions, root, "Make a program that exits successfully.",
                                     bootstrap=bootstrap, selected=selected)
        waiting = missions.get(task_id)
        self.assertEqual(waiting["graph_id"], "task-analysis-delivery.v5")
        before = missions.observability(task_id)
        self.assertEqual(waiting["status"], "awaiting_human", before)
        self.assertEqual((waiting["project_context"] or {}).get("mode"), "bootstrap" if bootstrap else None)
        self.assertEqual([n["node_id"] for n in before["nodes"] if n["status"] == "succeeded"],
                         ["analyze_task", "plan_task"])
        self.assertEqual([call["node_id"] for call in before["model_calls"]], ["analyze_task", "plan_task"])
        self.assertEqual(len(provider.calls), 2)
        self.assertFalse(provider.calls[1][1])

        if bootstrap:
            self.assertFalse(provider.calls[0][1])
            for index in (0, 1):
                self.assertEqual(provider.payload(index)["project_context"], waiting["project_context"])
        else:
            self.assertEqual([ref["body"] for ref in provider.payload(0)["skill_references"]], [skill.content.body])
            self.assertNotIn("skill_references", provider.payload(1))
            await session.aclose()
            missions = await self._start(session, temp, provider)
            reopened = missions.get(task_id)
            self.assertTrue(reopened["recovery_required"])
            plan = (await missions.resume(task_id, expected_revision=reopened["current_revision"]))["recovery"]
            self.assertIsNone(plan["blocked_reason"])
            await missions.resume(task_id, expected_revision=plan["revision"], recovery_token=plan["token"])
            await missions.runtime.submit(settle(missions, task_id))
            waiting = missions.get(task_id)
            self.assertEqual(waiting["status"], "awaiting_human")
            self.assertFalse(waiting["recovery_required"])
            self.assertEqual(len(provider.calls), 2)
            usage = MissionSkills.model_validate(missions.mission_skills(task_id))
            self.assertEqual(usage.model_dump()["injections"],
                             [dict(selected[0], node_id="analyze_task", attempt=1)])

        await self._approve(missions, task_id, waiting)
        result = missions.observability(task_id)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual([node["node_id"] for node in result["nodes"]], [
            "analyze_task", "plan_task", "execution_approval", "baseline_capture", "implementer",
            "validation_0", "reviewer_0", "delivery_bundle"])
        self.assertEqual([c["node_id"] for c in result["model_calls"] if c["role"] == "orchestrator"],
                         ["plan_task"])
        self.assertEqual(result["model_calls"][-1]["model"], "reviewer")
        writer, reviewer = provider.payload(2), provider.payload(-1)
        for payload in (writer, reviewer):
            self.assertEqual(payload["evidence"], analysis["items"])
            self.assertEqual(payload["task_spec"]["acceptance_criteria"], proposal()["task_spec"]["acceptance_criteria"])
            self.assertNotIn("data_policy", payload["task_spec"])
            self.assertNotIn("repository", payload["task_spec"])
        self.assertEqual(writer.get("project_context"), waiting["project_context"])
        self.assertEqual(list(writer["execution_plan"]), ["steps"])
        self.assertEqual(writer["execution_plan"]["steps"][0]["expected_files"], list(files))
        self.assertNotIn("allowed_paths", writer)
        self.assertNotIn("execution_plan", reviewer)
        self.assertNotIn("log_artifact_ids", reviewer["validation"])
        commands = reviewer["validation"]["commands"]
        self.assertEqual(commands[:2], [{"kind": "configure", "exit_code": 0}, {"kind": "build", "exit_code": 0}])
        self.assertIn("exit_status", commands[2]["output_summary"])
        artifacts = {a.artifact_type: a for a in missions.store.artifacts.list_for_task(task_id)}
        report = artifacts["ValidationReport"].content
        self.assertEqual((report.status, report.tests_passed, report.hidden_oracle), ("passed", 1, "not_run"))
        self.assertEqual(reviewer["final_diff"], [f.model_dump(mode="json", exclude={"plan_step_ids"}, exclude_none=True)
                                                  for f in artifacts["ChangeSet"].content.files])
        bundle = artifacts["DeliveryBundle"].content
        self.assertEqual(set(bundle.changed_files), set(files))
        self.assertTrue(Path(bundle.patch_path).read_bytes())
        status = await asyncio.to_thread(subprocess.check_output, ["git", "status", "--porcelain"], cwd=root)
        self.assertEqual(status, b"")
