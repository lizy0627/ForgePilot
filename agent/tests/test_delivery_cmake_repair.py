"""Configure regressions go through the approved writer and real CMake pipeline."""
import json

import pytest

from closed_loop_support import (
    CMAKE, FEATURE, FEATURE_CMAKE, FEATURE_HEADER, FEATURE_TEST,
    create, done, make_loop_case, patch,
)
from forgepilot.orchestration.models import NodeStatus


def feature_implementation(cmake):
    return [
        patch(after=FEATURE), create("src/range.hpp", FEATURE_HEADER),
        create("tests/feature.cpp", FEATURE_TEST),
        patch(CMAKE, cmake, "CMakeLists.txt"), done(),
    ]


@pytest.mark.asyncio
async def test_real_configure_parse_error_routes_to_repair_and_revalidates(tmp_path, git_exe):
    broken = FEATURE_CMAKE + ")\n"
    case = await make_loop_case(tmp_path, git_exe, task_type="feature",
        implement=feature_implementation(broken),
        repair=[patch(broken, FEATURE_CMAKE, "CMakeLists.txt"), done()])
    try:
        result = await case.service.approve(case.approval)
        nodes = {node.node_id: node for node in result.nodes}
        assert nodes["baseline_capture"].status is NodeStatus.SUCCEEDED
        assert nodes["implementer"].status is NodeStatus.SUCCEEDED
        first = case.artifacts("ValidationReport")[0].content
        configure = next(command for command in first.commands if command.kind == "configure")
        assert configure.exit_code != 0 and "Parse error" in configure.output_summary
        assert first.failure_classification == "code_failure"
        assert first.diff_scope == "passed"
        assert nodes["validation_0"].result.next_route == "repair"

        messages, _ = case.providers["repair"].seen[0]
        payload = json.loads(messages[1]["content"])
        assert "Parse error" in payload["failure_summary"]
        assert f"CMakeLists.txt:{len(broken.splitlines())}" in payload["failure_summary"]
        assert payload["repair_round"] == 1 and payload["remaining_repair_rounds"] == 3
        assert payload["allowed_paths"] == sorted(case.plan.content.steps[0].expected_files)
        assert nodes["repair_1"].status is NodeStatus.SUCCEEDED
        assert nodes["repair_2"].attempt == 0

        _, final = case.artifacts("ValidationReport")
        assert final.content.status == "passed" and final.content.tests_passed == 2
        public_runs = [case.validator.read_log(case.task_id, log_id)["content"]
                       for log_id in final.content.log_artifact_ids]
        assert [run["phase"] for run in public_runs] == [
            "cmake_configure", "cmake_build", "ctest_inventory", "run_tests"]
        assert all(run["returncode"] == 0 for run in public_runs)
        assert result.status is NodeStatus.SUCCEEDED
        bundle, = case.artifacts("DeliveryBundle")
        assert bundle.content.validation_report_artifact_id == final.artifact_id
        assert (case.worktree / "CMakeLists.txt").read_text(encoding="utf-8") == FEATURE_CMAKE
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_real_configure_missing_sdk_pauses_without_repair(tmp_path, git_exe):
    missing_sdk = FEATURE_CMAKE + "find_package(ForgePilotMissingSDK CONFIG REQUIRED NO_DEFAULT_PATH)\n"
    case = await make_loop_case(tmp_path, git_exe, task_type="feature",
        implement=feature_implementation(missing_sdk))
    try:
        result = await case.service.approve(case.approval)
        nodes = {node.node_id: node for node in result.nodes}
        assert nodes["baseline_capture"].status is NodeStatus.SUCCEEDED
        assert nodes["implementer"].status is NodeStatus.SUCCEEDED
        report, = case.artifacts("ValidationReport")
        configure = next(command for command in report.content.commands if command.kind == "configure")
        assert configure.exit_code != 0 and "ForgePilotMissingSDK" in configure.output_summary
        assert "CMakeLists.txt:" in configure.output_summary
        assert report.content.failure_classification == "infrastructure_failure"
        assert result.status is nodes["validation_0"].status is NodeStatus.RETRYABLE
        assert all(nodes[f"repair_{number}"].attempt == 0 for number in (1, 2, 3))
        assert not case.providers["repair"].seen and not case.artifacts("DeliveryBundle")
    finally:
        await case.close()
