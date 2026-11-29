"""Public node diagnostics retain failure codes, real counts, and safe causes."""
from dataclasses import asdict
import json
from uuid import uuid4

import pytest

from forgepilot.agents.analysis_tools import AnalysisToolRegistry
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.errors import ForgePilotError, node_failure_reason
from forgepilot.models.accounting import ModelBudget
from forgepilot.orchestration.models import NodeMetrics, NodeStatus
from forgepilot.tools.registry import ToolResult
from conftest import reply
from test_analysis_boundaries import EvidenceLocationProvider
from test_analysis_workflow import AnalysisProvider, request, service_for


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,models,tools,reason", [
    ("model_calls", 6, 6, "模型调用次数已耗尽，分析尚未生成合格结果。"),
    ("tool_calls", 1, 0, "工具调用次数已耗尽，分析尚未生成合格结果。"),
    ("timeout", 0, 0, "分析已超出允许时间，尚未生成合格结果。"),
])
async def test_budget_failure_retains_cause_counts_and_durable_result(
        cpp_repo, tmp_path, kind, models, tools, reason):
    service, _, events, gateway = await service_for(
        cpp_repo, tmp_path, provider=AnalysisProvider(cpp_repo, tool_loop=True))
    task_id = str(uuid4())
    if kind != "model_calls":
        budget = ModelBudget(max_model_calls=6, max_tool_calls=0 if kind == "tool_calls" else 40)
        if kind == "timeout":
            budget.deadline = 0
        service._budgets[task_id, "root_cause_analysis"] = budget
    try:
        result = await service.run(task_id, request())
        assert result.status is NodeStatus.FAILED
        root = next(n for n in result.nodes if n.node_id == "root_cause_analysis")
        assert root.result.error_summary == "llm_budget"
        assert root.result.decision_summary == reason
        assert root.result.metrics.model_calls == models
        assert root.result.metrics.tool_calls == tools
        stored = next(n for n in service.runner.store.snapshot(task_id).nodes
                      if n.node_id == "root_cause_analysis")
        assert stored.result == root.result
        assert "Token" not in root.result.decision_summary
    finally:
        await gateway.aclose()
        events.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,code,reason", [
    ("repeat_missing", "repository_path", "不存在"),
    ("denied", "repository_denied", "受限制路径"),
])
async def test_bad_evidence_diagnostic_is_specific_without_exposing_requested_path(
        cpp_repo, tmp_path, mode, code, reason):
    service, provider, events, gateway = await service_for(
        cpp_repo, tmp_path, provider=EvidenceLocationProvider(cpp_repo, mode))
    try:
        result = await service.run(str(uuid4()), request())
        impact = next(n for n in result.nodes if n.node_id == "impact_test_analysis")
        assert impact.result.error_summary == code
        assert reason in impact.result.decision_summary
        assert impact.result.metrics.model_calls == provider.counts["impact"]
        assert "missing-file.cpp" not in impact.result.decision_summary
        assert ".git/config" not in impact.result.decision_summary
        assert not impact.result.output_artifact_ids
    finally:
        await gateway.aclose()
        events.close()


@pytest.mark.asyncio
async def test_invalid_model_format_has_readable_reason_and_stable_code(cpp_repo, tmp_path):
    service, provider, events, gateway = await service_for(cpp_repo, tmp_path,
        provider=AnalysisProvider(cpp_repo, invalid_stage="draft", always_invalid=True))
    try:
        result = await service.run(str(uuid4()), request())
        draft = next(n for n in result.nodes if n.node_id == "draft_task_spec")
        assert draft.result.error_summary == "llm_schema"
        assert draft.result.decision_summary == "模型返回结果不符合分析格式。"
        assert draft.result.metrics.model_calls == provider.counts["draft"] == 2
        assert not draft.result.output_artifact_ids
    finally:
        await gateway.aclose()
        events.close()


@pytest.mark.asyncio
async def test_semantically_invalid_task_has_safe_contract_code(cpp_repo, tmp_path):
    class InvalidTaskProvider(AnalysisProvider):
        async def chat(self, messages, tools=None):
            response = await super().chat(messages, tools)
            content = json.loads(response.message.content)
            if "task_type" in content:
                content["problem"]["expected_behavior"] = content["problem"]["observed_behavior"]
            return reply(json.dumps(content), usage=response.usage)

    service, _, events, gateway = await service_for(cpp_repo, tmp_path,
        provider=InvalidTaskProvider(cpp_repo))
    try:
        result = await service.run(str(uuid4()), request("Add a feature"))
        draft = next(n for n in result.nodes if n.node_id == "draft_task_spec")
        assert draft.result.error_summary == "analysis_contract"
        assert draft.result.decision_summary == "模型返回结果不符合分析格式。"
        assert draft.result.metrics.model_calls == 1
        assert not draft.result.output_artifact_ids
    finally:
        await gateway.aclose()
        events.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_code,expected", [
    ("repository_path", "不存在"), ("repository_denied", "受限制路径"),
    ("tool_internal", "未完成"),
])
async def test_failed_tool_keeps_outer_code_and_never_exposes_raw_error(
        cpp_repo, tmp_path, monkeypatch, tool_code, expected):
    async def fail_tool(*_):
        return ToolResult(success=False, output="", duration_ms=0,
                          error=tool_code + ": sk-secret private request body")

    monkeypatch.setattr(AnalysisToolRegistry, "execute", fail_tool)
    service, _, events, gateway = await service_for(cpp_repo, tmp_path,
        provider=AnalysisProvider(cpp_repo, tool_loop=True))
    try:
        result = await service.run(str(uuid4()), request())
        root = next(n for n in result.nodes if n.node_id == "root_cause_analysis")
        assert root.result.error_summary == "analysis_tool_failed"
        assert expected in root.result.decision_summary
        assert root.result.metrics.model_calls == root.result.metrics.tool_calls == 1
        assert "sk-secret" not in json.dumps(asdict(root.result))
        assert "private request" not in json.dumps(asdict(root.result))
    finally:
        await gateway.aclose()
        events.close()


def test_existing_project_baseline_failure_is_readable_and_keeps_retry_policy():
    result = DeliveryWorkflow._service_error(ForgePilotError("validation_infrastructure",
        "Execution baseline CMake/CTest inventory could not be captured"))
    assert result.status is NodeStatus.RETRYABLE
    assert result.error_summary == "validation_infrastructure"
    assert result.decision_summary == "无法采集已有项目的构建或测试基线。"


def test_reviewer_budget_failure_retains_actual_calls():
    result = DeliveryWorkflow._service_error(
        ForgePilotError("llm_budget", "Agent model call budget exhausted"),
        metrics=NodeMetrics(model_calls=8, total_tokens=200), action="评审")
    assert result.error_summary == "llm_budget"
    assert result.decision_summary == "模型调用次数已耗尽，评审尚未生成合格结果。"
    assert result.metrics.model_calls == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix,expected", [
    ("if(MSVC)\nadd_compile_options(/W4)\nendif()\n", "新增 CMake 控制流"),
    ("set_tests_properties(calculator_addition PROPERTIES SKIP_RETURN_CODE 1)\n", "跳过测试"),
])
async def test_bootstrap_writer_explains_integrity_rejection_before_writing(
        tmp_path, git_exe, rg_exe, suffix, expected):
    from test_bootstrap_execution import FILES, calculator_mission

    files = {**FILES, "CMakeLists.txt": FILES["CMakeLists.txt"] + suffix}
    async with calculator_mission(tmp_path, git_exe, rg_exe, files=files) as case:
        assert case.mission["status"] == "failed"
        graph = (await case.client.get(case.path + "/graph")).json()
        writer = next(node for node in graph["nodes"] if node["node_id"] == "implementer")
        assert writer["result"]["error_summary"] == "validation_integrity"
        assert expected in writer["result"]["decision_summary"]
        assert writer["result"]["metrics"]["model_calls"] == 1
        assert writer["result"]["metrics"]["tool_calls"] == 1
        assert not case.commands
        assert not (case.worktree / "CMakeLists.txt").exists()
        assert not any(a["artifact_type"] == "DeliveryBundle" for a in case.artifacts)


@pytest.mark.parametrize("code,detail,expected", [
    ("mapping_invalid", "New test must map to a plan step declaring adds_tests", "adds_tests=true"),
    ("mapping_invalid", "Write criteria must be approved for this file and plan step",
     "当前写入的验收条件未获该文件和计划步骤授权。"),
    ("validation_integrity", "Removing or weakening an assertion in a new test is forbidden", "削弱断言"),
    ("validation_integrity", "sk-secret untrusted transport error", "完整性检查"),
])
def test_write_policy_diagnostics_use_fixed_causes(code, detail, expected):
    reason = node_failure_reason(ForgePilotError(code, detail), action="实现")
    assert expected in reason
    assert "sk-secret" not in reason


@pytest.mark.parametrize("code", ["llm_budget", "llm_http", "validation_infrastructure", "unexpected"])
def test_unknown_failure_payloads_are_not_used_as_user_diagnostics(code):
    reason = node_failure_reason(ForgePilotError(code, "sk-secret private request body"))
    assert "sk-secret" not in reason and "private request" not in reason
    if code == "llm_budget":
        assert "Token" not in reason
