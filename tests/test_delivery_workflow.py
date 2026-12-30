"""Offline provider responses with real Git worktrees, CMake, CTest and delivery."""
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import json
from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from forgepilot.api_v2_models import CreateMission, MissionSkills
from forgepilot.mission_factory import MissionDependencies
from forgepilot.missions import MissionService
from forgepilot.models.contracts import ChatReply
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration
from forgepilot.presets import BuildConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.task_host import TaskHost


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


class DeliveryWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_project_resume_before_approval(self):
        await self._deliver(bootstrap=False)

    async def test_empty_directory(self):
        await self._deliver(bootstrap=True)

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
            (root / "CMakeLists.txt").write_bytes(CMAKE.encode())
            (root / "main.cpp").write_bytes(BEFORE.encode())
            for args in (["init", "-q", "-b", "main"], ["config", "core.autocrlf", "false"],
                         ["add", "--all"], ["-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                                            "commit", "-qm", "Initial project"]):
                await asyncio.to_thread(subprocess.run, ["git", *args], cwd=root, check=True)
            analysis = evidence(BEFORE)
            files = {"main.cpp": AFTER}
            writes = [tool_call("repository_apply_patch", path="main.cpp", **mapping,
                expected_hash=sha256(BEFORE.encode()).hexdigest(), edits=[{"old_text": BEFORE, "new_text": AFTER}])]

        provider = ScriptedProvider(analysis, proposal(files),
            ChatReply(message={"role": "assistant", "tool_calls": writes}),
            {"status": "completed", "summary": "Return zero from main."},
            {"verdict": "approve", "recommend_delivery": True, "summary": "Ready to deliver.",
             "acceptance_criteria": [{"criterion_id": key, "status": "met", "evidence": "Build and CTest passed."}
                                     for key in mapping["acceptance_criteria_ids"]],
             "blocking_issues": [], "non_blocking_suggestions": [], "test_review": "Exit status tested.",
             "security_review": "No external effects."})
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
        preview = await missions.preview(repository_path=str(root))
        request = CreateMission(repository_path=str(root), request="Make a program that exits successfully.",
            task_type="feature" if bootstrap else "bug_fix", preview_token=preview["preview_token"],
            initialization_confirmed=bootstrap, selected_skills=selected)
        task_id = (await missions.create(**request.model_dump()))["task_id"]

        async def settle():
            # The durable approval pause can precede release of the worker lease.
            if worker := missions._running.get(task_id):
                await worker

        await missions.runtime.submit(settle())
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
            await missions.runtime.submit(settle())
            waiting = missions.get(task_id)
            self.assertEqual(waiting["status"], "awaiting_human")
            self.assertFalse(waiting["recovery_required"])
            self.assertEqual(len(provider.calls), 2)
            usage = MissionSkills.model_validate(missions.mission_skills(task_id))
            self.assertEqual(usage.model_dump()["injections"],
                             [dict(selected[0], node_id="analyze_task", attempt=1)])

        review = waiting["review"]
        await missions.approve(task_id, decision="approved", expected_revision=waiting["current_revision"],
            **{key: review[key] for key in ("task_spec_hash", "plan_hash", "scope_hash")})
        await missions.runtime.submit(settle())
        result = missions.observability(task_id)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual([node["node_id"] for node in result["nodes"]], [
            "analyze_task", "plan_task", "execution_approval", "baseline_capture", "implementer",
            "validation_0", "reviewer_0", "delivery_bundle"])
        self.assertEqual([c["node_id"] for c in result["model_calls"] if c["role"] == "orchestrator"],
                         ["plan_task"])
        self.assertEqual(result["model_calls"][-1]["model"], "reviewer")
        self.assertEqual(provider.payload(2)["evidence"], [analysis])
        self.assertEqual(provider.payload(-1)["evidence"], [analysis])
        self.assertEqual(provider.payload(2).get("project_context"), waiting["project_context"])
        artifacts = {a.artifact_type: a for a in missions.store.artifacts.list_for_task(task_id)}
        report = artifacts["ValidationReport"].content
        self.assertEqual((report.status, report.tests_passed, report.hidden_oracle), ("passed", 1, "not_run"))
        bundle = artifacts["DeliveryBundle"].content
        self.assertEqual(set(bundle.changed_files), set(files))
        self.assertTrue(Path(bundle.patch_path).read_bytes())
        status = await asyncio.to_thread(subprocess.check_output, ["git", "status", "--porcelain"], cwd=root)
        self.assertEqual(status, b"")
