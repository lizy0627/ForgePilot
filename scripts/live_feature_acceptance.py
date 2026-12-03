"""Exercise project initialization, plan approval and delivery against the public Mission API."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic

import httpx

from live_mission_functional import ROOT, _public_view, _save
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.artifacts.models import DataPolicy
from forgepilot.build_process import run_build_process
from forgepilot.presets import BuildConfig
from forgepilot.process import executable, safe_environment
from forgepilot.service_composition import DevelopmentConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.toolchain import ToolchainProfile
from forgepilot.validation import ValidationService
from forgepilot.workspace_manager import WorkspaceManager

sys.path.insert(0, str(ROOT / "client/tests"))
from run_mission_tools_integration import serve_app


REQUEST = ("Create a C++ command line calculator named calculator. Accept exactly two numeric "
           "arguments, print their sum as one decimal number without redundant trailing zeros "
           "(0.1 + 0.2 prints 0.3) and exit successfully. Return a nonzero exit code on invalid input. Use CMake, "
           "a shared addition function and nonempty CTest coverage for negative, zero and fractional sums. "
           "Use only CMakeLists.txt, src/main.cpp, src/calculator.hpp and tests/calculator_test.cpp.")
FILES = {"CMakeLists.txt", "src/main.cpp", "src/calculator.hpp", "tests/calculator_test.cpp"}
EXAMPLES = [(("0.1", "0.2"), "0.3"), (("-7", "2"), "-5"), (("0", "0"), "0")]


class Incomplete(Exception):
    """An approval, service or runtime dependency prevented verification."""


async def human_confirmation(output, name, package):
    # Bind a decision to this exact fixture and the public fields shown to the operator.
    public = _public_view(package)
    digest = sha256(json.dumps(public, ensure_ascii=True, sort_keys=True).encode()).hexdigest()
    response_path = output / f"{name}-approval.json"
    expected = {"approved": True, "sha256": digest}
    request_path = output / f"{name}-review.json"
    _save(request_path, {"review": public, "response_path": str(response_path), "required_response": expected})
    print(f"Review {request_path} and record the decision in {response_path}", flush=True)
    deadline = monotonic() + 600
    while monotonic() < deadline:
        if response_path.is_file():
            if json.loads(response_path.read_text(encoding="utf-8-sig")) == expected:
                return
            raise Incomplete(f"{name}_not_approved")
        await asyncio.sleep(.5)
    raise Incomplete(f"{name}_approval_timeout")


async def settle(client, path, output, checkpoint):
    deadline = monotonic() + 900
    previous = None
    while monotonic() < deadline:
        state = (await client.get(path)).raise_for_status().json()
        graph = (await client.get(path + "/graph")).raise_for_status().json()
        if state["status"] in {"awaiting_human", "succeeded", "failed", "cancelled", "retryable", "interrupted"}:
            _save(output / "last-graph.json", _public_view(graph))
            return state
        active = [n["node_id"] for n in graph["nodes"] if n["status"] == "running"]
        if active and active != previous:
            checkpoint("mission/" + "+".join(active))
            previous = active
        await asyncio.sleep(.5)
    raise Incomplete("mission_timeout")


async def verify_delivery(source, build, config, output, stage):
    commands = [
        ("reconfigure", [config.cmake, "-S", str(source), "-B", str(build),
                         "-G", config.generator, "-A", config.architecture]),
        ("rebuild", [config.cmake, "--build", str(build), "--config", config.configuration]),
        ("ctest", [config.ctest, "--test-dir", str(build), "-C", config.configuration,
                   "--no-tests=error", "--output-on-failure"]),
    ]
    for name, argv in commands:
        stage(name)
        run = await run_build_process(argv, source, timeout=180)
        _save(output / f"{name}.json", asdict(run))
        if run.returncode != 0:
            raise ValueError(f"delivered_project_{name}_failed")
    stage("execute_delivered_calculator")
    observations = []
    for args, expected in EXAMPLES:
        run = await run_build_process([str(build / config.configuration / "calculator.exe"), *args],
                                      source, timeout=10)
        observations.append({"arguments": args, "expected": expected, "stdout": run.stdout.strip(),
                             "exit_code": run.returncode})
        _save(output / "calculator-output.json", observations)
        if run.returncode != 0 or run.stdout.strip() != expected:
            raise ValueError("calculator_output_mismatch")
    stage("reject_invalid_arguments")
    errors = []
    for args in (["1"], ["1", "2", "3"], ["text", "1"]):
        run = await run_build_process([str(build / config.configuration / "calculator.exe"), *args],
                                      source, timeout=10)
        errors.append({"arguments": args, "exit_code": run.returncode, "status": run.status})
        _save(output / "calculator-invalid-input.json", errors)
        if run.returncode is None or run.returncode <= 0 or run.returncode > 255:
            raise ValueError("invalid_input_not_rejected_cleanly")
    return observations


async def exercise_mission(client, source, git, output, result, checkpoint):
    async def post(path, body):
        return (await client.post(path, json=body)).raise_for_status().json()

    checkpoint("preview_initialization")
    preview = await post("missions/preview", {"repository_path": str(source)})
    init = preview["initialization"]
    if init["kind"] != "directory" or any(source.iterdir()):
        raise ValueError("empty_directory_preview_changed_target")
    checkpoint("confirm_initialization")
    await human_confirmation(output, "initialize", {"initialization": init, "request": REQUEST})
    made = await post("missions", {"repository_path": str(source), "request": REQUEST,
        "task_type": "feature", "preview_token": preview["preview_token"], "initialization_confirmed": True})
    result["task_id"] = made["task_id"]
    path = "missions/" + made["task_id"]
    checkpoint("planning")
    state = await settle(client, path, output, checkpoint)
    if state["status"] != "awaiting_human" or not state.get("review"):
        if state["status"] == "failed":
            raise ValueError("mission_failed_before_execution_review")
        raise Incomplete("execution_review_unavailable_" + state["status"])
    review = state["review"]
    artifacts = (await client.get(path + "/artifacts")).raise_for_status().json()["items"]
    checkpoint("approve_plan")
    await human_confirmation(output, "execution", {"task_id": made["task_id"], "review": review,
        "artifacts": artifacts, "request": REQUEST})
    await post(path + "/approvals", {"expected_revision": review["revision"],
        "approval_type": "execution", "decision": "approved",
        **{k: review[k] for k in ("task_spec_hash", "plan_hash", "scope_hash")}})
    checkpoint("implementation_validation_review")
    state = await settle(client, path, output, checkpoint)
    graph = (await client.get(path + "/graph")).raise_for_status().json()
    _save(output / "final-graph.json", _public_view(graph))
    observations = (await client.get(path + "/observability")).raise_for_status().json()
    _save(output / "observability.json", _public_view(observations))
    artifacts = (await client.get(path + "/artifacts")).raise_for_status().json()["items"]
    _save(output / "final-artifacts.json", _public_view(artifacts))
    if state["status"] in {"retryable", "interrupted", "awaiting_human", "cancelled"}:
        raise Incomplete("mission_" + state["status"])
    reports = {a["artifact_type"]: a["content"] for a in artifacts}
    validation = (await client.get(path + "/validation")).raise_for_status().json()["latest"]
    report = (validation or {}).get("content", {})
    result["tests_passed"] = report.get("tests_passed", 0)
    result["repair_rounds"] = sum(n["attempt"] > 0 for n in graph["nodes"]
                                  if n["node_id"].startswith("repair_"))
    if (state["status"] != "succeeded" or report.get("status") != "passed"
            or not result["tests_passed"] or not reports.get("ReviewReport", {}).get("recommend_delivery")
            or "DeliveryBundle" not in reports):
        raise ValueError("validated_reviewed_delivery_missing")
    checkpoint("preview_delivery")
    branch = subprocess.check_output([git, "-C", str(source), "symbolic-ref", "--short", "HEAD"],
                                     env=safe_environment(), text=True, timeout=10).strip()
    pack = await post(path + "/delivery", {"mode": "preview",
                                                 "target_branch": branch,
                                                 "expected_revision": state["current_revision"]})
    delivery = pack["delivery"]
    if not delivery["validated"] or not delivery["target_clean"] or set(delivery["file_hashes"]) != FILES:
        raise ValueError("delivery_scope_or_baseline_changed")
    checkpoint("confirm_delivery")
    await human_confirmation(output, "delivery", {"task_id": made["task_id"], "mode": "squash",
        "path": str(source), "preview": delivery})
    receipt = await post(path + "/delivery", {"mode": "squash", "token": delivery["token"],
        "target_branch": delivery["target_branch"], "expected_revision": pack["mission"]["current_revision"]})
    _save(output / "delivery-receipt.json", _public_view(receipt))
    result["commit"] = receipt["delivery"]["commit"]
    head = subprocess.check_output([git, "-C", str(source), "rev-parse", "HEAD"],
                                   env=safe_environment(), text=True, timeout=10).strip()
    if head != result["commit"] or head == delivery["target_commit"]:
        raise ValueError("delivered_commit_mismatch")


async def run_feature(gateway, output: Path, stage, *, fixture_parent=None):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    result = {"status": "not_verified"}

    def checkpoint(name):
        result["stage"] = name
        _save(output / "feature-result.json", result)
        stage(name)

    try:
        checkpoint("empty_directory")
        # Keep the retained MSBuild and Git worktree paths short on Windows.
        fixture = Path(tempfile.mkdtemp(prefix="fp6f-", dir=fixture_parent or output.anchor))
        source = fixture / "source"
        source.mkdir()
        result["delivery_directory"] = str(source)
        git = executable(None, "git")
        config = BuildConfig(executable(None, "cmake"), executable(None, "ctest"),
                             generator="Visual Studio 17 2022", architecture="x64", configuration="Release")
        workspace = WorkspaceManager(fixture / "w", git_executable=git)
        validator = ValidationService(workspace, ToolchainProfile(config.cmake, config.ctest),
            build_root=fixture / "v", oracle=None, configuration=config.configuration,
            generator=config.generator, architecture=config.architecture)

        def workflow(events):
            mission = DeliveryWorkflow(events, workspace, gateway, validator=validator)
            mission.mission_data_policy = DataPolicy(cloud_model_allowed=True, external_mcp_allowed=False)
            return mission

        with closing(SqliteEventStore(fixture / "missions.sqlite", artifact_root=fixture / "a",
                                      workspace_backend=workspace, redactor=gateway.redactor)) as store:
            app = create_app(lambda _: None, store=store, git_executable=git, mcp_disabled=True,
                development_config=lambda: DevelopmentConfig(executable(None, "rg"), git, config),
                mission_factory=workflow, model_client_closer=gateway.aclose)
            with serve_app(app) as url:
                async with httpx.AsyncClient(base_url=url + "/api/v2/", trust_env=False, timeout=180) as client:
                    await exercise_mission(client, source, git, output, result, checkpoint)
        result["examples"] = await verify_delivery(source, fixture / "rebuild", config, output, checkpoint)
        result.update(status="passed", stage="completed")
    except httpx.HTTPStatusError as exc:
        result.update(status="failed", http_status=exc.response.status_code,
                      reason=exc.response.json().get("error", {}).get("code", "http_error"))
    except (Incomplete, httpx.HTTPError, OSError, TimeoutError) as exc:
        result["reason"] = str(exc) if isinstance(exc, Incomplete) else type(exc).__name__
    except Exception as exc:
        result.update(status="failed", reason=str(exc) if type(exc) is ValueError else type(exc).__name__)
    finally:
        _save(output / "feature-result.json", result)
    return result
