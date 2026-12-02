"""Frozen empty missions create their approved files and use real CMake/CTest."""
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from closed_loop_support import FakeProvider, create, done, patch, review_response
from conftest import reply
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.build_process import run_build_process
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from forgepilot.presets import BuildConfig
from forgepilot.process import executable
from forgepilot.service_composition import DevelopmentConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.toolchain import ToolchainProfile
from forgepilot.validation import ValidationService
from forgepilot.validation_evidence import PUBLIC_PIPELINE_STAGES
from forgepilot.workspace_manager import WorkspaceManager
from test_bootstrap_analysis import BootstrapProvider, repository
from test_mission_api_workflow import poll
from test_workspace_manager import git


FIXTURE = Path(__file__).parent / "fixtures/bootstrap_calculator"
FILES = {name: (FIXTURE / name).read_text(encoding="utf-8") for name in (
    "CMakeLists.txt", "src/main.cpp", "src/calculator.hpp", "tests/calculator_test.cpp")}
HEADER = FILES["src/calculator.hpp"]
BROKEN_HEADER = HEADER.replace("left + right", "left - right")
COMPILE_BROKEN_HEADER = HEADER.replace("left + right", "unknown_operand")


class CalculatorAnalysis(BootstrapProvider):
    async def chat(self, messages, tools=None):
        response = await super().chat(messages, tools)
        content = json.loads(response.message.content)
        stage = self.seen[-1][0]
        if stage == "draft":
            content.update(title="Create a command-line calculator",
                           objective="Build a calculator with a shared floating-point addition function")
            content["allowed_scope"]["max_changed_files"] = 4
            content["acceptance_criteria"] = [
                {"id": "AC-1", "description": "CLI and tests share one addition function", "verification": "ctest"},
                {"id": "AC-2", "description": "Both executables build with CMake", "verification": "build"},
                {"id": "AC-3", "description": "CTest covers positive, negative, zero and floating-point sums", "verification": "ctest"},
            ]
        elif stage == "plan":
            content["summary"] = "Create and validate the four-file calculator"
            content["steps"][0].update(expected_files=list(FILES),
                action="Create the CLI, shared addition function, CMake project and explicit exit-code tests",
                acceptance_criteria_ids=["AC-1", "AC-2", "AC-3"])
        return reply(json.dumps(content), usage=response.usage)


def calculator_models(files=None, repair=()):
    review = review_response()
    review_content = json.loads(review.message.content)
    review_content["test_review"] = "Public CTest covers addition; Protected Oracle was not configured or run"
    providers = {"analysis": CalculatorAnalysis(),
                 "implementation": FakeProvider([*(create(name, text) for name, text in (files or FILES).items()), done()]),
                 "repair": FakeProvider(repair),
                 "review": FakeProvider([reply(json.dumps(review_content), usage=review.usage)])}
    config = ModelConfiguration(profiles=tuple(ModelProfile(profile_id=name,
        base_url="http://127.0.0.1:1/v1", api_key_ref="env:FORGEPILOT_API_KEY", model="fake-" + name,
        family="independent" if name == "review" else "writer", max_output_tokens=4096) for name in providers),
        routes=tuple(ModelRoute(route_id=name, primary="analysis" if name == "orchestration" else name)
                     for name in ("analysis", "orchestration", "implementation", "repair", "review")))
    gateway = ModelGateway(config, secret_resolver=lambda _: "offline-only",
                           provider_factory=lambda profile, _: providers[profile.profile_id])
    build_config = BuildConfig(executable(None, "cmake"), executable(None, "ctest"),
        generator="Visual Studio 17 2022", architecture="x64", configuration="Debug")
    return providers, gateway, build_config


@asynccontextmanager
async def calculator_mission(tmp_path, git_exe, rg_exe, *, files=None, repair=()):
    root = repository(tmp_path, git_exe)
    original_head = git(git_exe, root, "rev-parse", "HEAD").decode().strip()
    manager = WorkspaceManager(tmp_path / "controlled", git_executable=git_exe)
    events = SqliteEventStore(tmp_path / "missions.sqlite3", artifact_root=tmp_path / "artifacts", workspace_backend=manager)
    providers, gateway, build_config = calculator_models(files, repair)
    commands = []

    async def real_process(argv, cwd, **kwargs):
        # Baseline capture must invoke no build tool: every real command must see
        # the complete four-file result from the approved Agent tool calls.
        assert all((Path(cwd) / name).is_file() for name in FILES), argv
        result = await run_build_process(argv, cwd, **kwargs)
        commands.append(asdict(result))
        return result

    def new_validator():
        return ValidationService(manager, ToolchainProfile(build_config.cmake, build_config.ctest),
            build_root=tmp_path.parent / ("b-" + tmp_path.name[-14:]), oracle=None,
            generator=build_config.generator, architecture=build_config.architecture, process_runner=real_process)

    validator = new_validator()
    workflows, restored = [], []

    def restore_after_writes(call_number):
        nonlocal validator
        messages = providers["implementation"].seen[-1][0]
        payload = json.loads(next(message["content"] for message in messages if message["role"] == "user"))
        assert payload["project_context"] == {"mode": "bootstrap", "base_commit": original_head,
                                              "initial_file_count": 0}
        assert payload["existing_planned_paths"] == []
        assert any("do not read a nonexistent file or directory first" in message["content"]
                   for message in messages if message["role"] == "system")
        if call_number == len(FILES) + 1:
            assert all((Path(manager.record(task_id)["worktree_path"]) / name).is_file() for name in FILES)
            # Lose all in-memory monitor state after the approved empty tree has
            # been populated. Validation must load the original persisted empty
            # baseline, including through subsequent repair rounds.
            validator = new_validator()
            assert validator._monitors == {}
            workflows[-1].validator = validator
            restored.append(validator)

    providers["implementation"].hook = restore_after_writes

    def check_repair_context(_):
        messages = providers["repair"].seen[-1][0]
        payload = json.loads(next(message["content"] for message in messages if message["role"] == "user"))
        assert payload["project_context"] == {"mode": "bootstrap", "base_commit": original_head,
                                              "initial_file_count": 0}
        assert set(payload["existing_planned_paths"]) == set(FILES)
        assert any("The current tree need not remain" in message["content"]
                   for message in messages if message["role"] == "system")

    providers["repair"].hook = check_repair_context

    def factory(store):
        workflow = DeliveryWorkflow(store, manager, gateway, validator=validator)
        workflows.append(workflow)
        return workflow

    app = create_app(lambda trace: None, store=events, mission_factory=factory,
        git_executable=git_exe, development_config=lambda: DevelopmentConfig(rg_exe, git_exe, build_config))
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
                made = await client.post("/api/v2/missions", json={"repository_path": str(root),
                    "request": "Create a command-line calculator with tested shared addition", "task_type": "feature"})
                assert made.status_code == 202, made.text
                task_id = made.json()["task_id"]
                path = f"/api/v2/missions/{task_id}"
                waiting = await poll(client, path, {"awaiting_human", "failed", "retryable"})
                assert waiting["status"] == "awaiting_human", (await client.get(path + "/graph")).json()
                assert manager.inspect_task(task_id).file_hashes == {}
                assert providers["implementation"].seen == [] and commands == []
                review = waiting["review"]
                approval = await client.post(path + "/approvals", json={
                    "expected_revision": waiting["current_revision"], "decision": "approved",
                    **{field: review[field] for field in ("task_spec_hash", "plan_hash", "scope_hash")}})
                assert approval.status_code == 202, approval.text
                mission = await poll(client, path, {"succeeded", "failed", "retryable", "cancelled", "awaiting_human"})
                artifacts = (await client.get(path + "/artifacts")).json()["items"]
                yield SimpleNamespace(root=root, original_head=original_head, task_id=task_id, path=path,
                    client=client, app=app, manager=manager, events=events, validator=validator,
                    providers=providers, commands=commands, restored=restored, mission=mission, artifacts=artifacts,
                    worktree=Path(manager.record(task_id)["worktree_path"]))
    finally:
        await gateway.aclose()


def save_evidence(case, label):
    destination = os.environ.get("FORGEPILOT_CLOSED_LOOP_EVIDENCE")
    if destination:
        target = Path(destination)
        target.mkdir(parents=True, exist_ok=True)
        payload = {"mode": "controlled models; real CMake/CTest; normal HTTP approval",
                   "mission": case.mission, "commands": case.commands, "artifacts": case.artifacts}
        (target / f"{label}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_empty_commit_http_approval_build_ctest_review_and_delivery(tmp_path, git_exe, rg_exe):
    async with calculator_mission(tmp_path, git_exe, rg_exe) as case:
        assert case.mission["status"] == "succeeded", (await case.client.get(case.path + "/graph")).json()
        assert case.restored == [case.validator]
        report = next(a["content"] for a in case.artifacts if a["artifact_type"] == "ValidationReport")
        assert report["status"] == "passed" and report["tests_passed"] == 1 and report["tests_failed"] == 0
        assert report["hidden_oracle"] == "not_run"
        assert report["test_integrity"] == report["diff_scope"] == "passed"
        assert tuple(report["pipeline_stages"]) == PUBLIC_PIPELINE_STAGES
        assert len(case.commands) == 4
        assert [Path(c["command"][0]).stem for c in case.commands] == ["cmake", "cmake", "ctest", "ctest"]
        assert "--show-only=json-v1" in case.commands[2]["command"]
        assert "--no-tests=error" in case.commands[3]["command"]
        assert all(c["returncode"] == 0 for c in case.commands)
        bundles = [a for a in case.artifacts if a["artifact_type"] == "DeliveryBundle"]
        assert len(bundles) == 1 and set(bundles[0]["content"]["changed_files"]) == set(FILES)
        assert any(a["artifact_type"] == "ReviewReport" and a["content"]["recommend_delivery"] for a in case.artifacts)
        assert git(git_exe, case.root, "rev-parse", "HEAD").decode().strip() == case.original_head
        assert git(git_exe, case.root, "status", "--porcelain") == b""
        baseline = json.loads(case.validator.guard.read(case.task_id + "/integrity.json"))
        assert baseline["files"] == baseline["file_hashes"] == {}
        assert baseline["snapshot"]["ctest_names"] == []
        assert baseline["snapshot"]["ctest_inventory_source"] == "ctest"
        selection = json.loads(case.validator.guard.read(case.task_id + "/build-selection.json"))["selection"]
        assert selection["source"] == "default"
        assert selection["generator"] == "Visual Studio 17 2022" and selection["architecture"] == "x64"
        assert not (case.worktree / "CMakePresets.json").exists()
        assert all(not tools for _, tools in case.providers["review"].seen)
        executable_path = case.validator.guard.path(case.task_id + "/build/Debug/calculator.exe")
        cli = await run_build_process([str(executable_path), "0.1", "0.2"], case.worktree, timeout=15)
        assert cli.returncode == 0 and cli.stdout.strip() == "0.3"
        save_evidence(case, "bootstrap-calculator-delivery")


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [BROKEN_HEADER, COMPILE_BROKEN_HEADER], ids=["wrong-sum", "compile-error"])
async def test_bootstrap_bad_implementation_fails_real_validation_then_repairs(tmp_path, git_exe, rg_exe, broken):
    files = {**FILES, "src/calculator.hpp": broken}
    async with calculator_mission(tmp_path, git_exe, rg_exe, files=files,
            repair=[patch(broken, HEADER, "src/calculator.hpp"), done()]) as case:
        assert case.mission["status"] == "succeeded", (await case.client.get(case.path + "/graph")).json()
        reports = [a["content"] for a in case.artifacts if a["artifact_type"] == "ValidationReport"]
        assert len(reports) == 2
        assert reports[0]["status"] == "failed" and reports[0]["failure_classification"] == "code_failure"
        kind = "test" if broken == BROKEN_HEADER else "build"
        assert any(c["kind"] == kind and c["exit_code"] != 0 for c in reports[0]["commands"])
        assert reports[1]["status"] == "passed" and reports[1]["tests_passed"] == 1
        assert len(case.providers["repair"].seen) == 2
        assert len(case.providers["review"].seen) == 1
        assert len([a for a in case.artifacts if a["artifact_type"] == "DeliveryBundle"]) == 1
        save_evidence(case, "bootstrap-calculator-" + kind + "-repair")


@pytest.mark.asyncio
async def test_bootstrap_zero_tests_never_delivers(tmp_path, git_exe, rg_exe):
    files = {**FILES, "CMakeLists.txt": FILES["CMakeLists.txt"].replace(
        "add_test(NAME calculator_addition COMMAND calculator_test)\n", "")}
    async with calculator_mission(tmp_path, git_exe, rg_exe, files=files) as case:
        assert case.mission["status"] != "succeeded"
        reports = [a["content"] for a in case.artifacts if a["artifact_type"] == "ValidationReport"]
        assert reports and all(report["status"] != "passed" for report in reports)
        assert reports[0]["tests_passed"] == 0
        assert any("--show-only=json-v1" in command["command"] for command in case.commands)
        assert not any(a["artifact_type"] == "DeliveryBundle" for a in case.artifacts)
        assert not case.providers["review"].seen
        save_evidence(case, "bootstrap-calculator-zero-tests")


@pytest.mark.asyncio
async def test_bootstrap_cannot_add_ctest_skip_policy(tmp_path, git_exe, rg_exe):
    files = {**FILES, "CMakeLists.txt": FILES["CMakeLists.txt"] +
             "set_tests_properties(calculator_addition PROPERTIES SKIP_RETURN_CODE 1)\n"}
    async with calculator_mission(tmp_path, git_exe, rg_exe, files=files) as case:
        assert case.mission["status"] == "failed"
        graph = (await case.client.get(case.path + "/graph")).json()
        writer = next(node for node in graph["nodes"] if node["node_id"] == "implementer")
        assert writer["status"] == "failed"
        assert not case.commands
        assert not case.providers["repair"].seen and not case.providers["review"].seen
        assert not any(a["artifact_type"] == "DeliveryBundle" for a in case.artifacts)
        save_evidence(case, "bootstrap-calculator-skip-policy")
