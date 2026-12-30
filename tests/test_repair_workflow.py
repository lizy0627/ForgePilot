"""Repair routing and the diagnostics passed to the writer."""
import unittest
from unittest.mock import Mock

from forgepilot.agents.delivery import DeliveryWorkflow, _review_requires_repair
from forgepilot.agents.review import validate_review
from forgepilot.artifacts.models import CommandResult, ReviewReport, TaskSpec, ValidationReport
from test_delivery_workflow import approved_review, proposal


class RepairWorkflowTests(unittest.TestCase):
    def test_ctest_inventory_failure_keeps_diagnostic_without_duplicate_summary(self):
        summary = "ctest_inventory failed (failed)"
        diagnostic = "CMake Error at CTestTestfile.cmake:1 (bad_command): Unknown CMake command"
        stamp = "2026-01-01T00:00:00Z"
        inventory = CommandResult(kind="integrity", command_summary="ctest --show-only=json-v1",
                                  started_at=stamp, finished_at=stamp, exit_code=8, output_summary=diagnostic)
        marker = inventory.model_copy(update={"command_summary": "CTest", "exit_code": 1, "output_summary": summary})
        workflow = Mock(spec=DeliveryWorkflow)
        workflow._node_artifact.return_value.content = ValidationReport(
            toolchain_profile="cmake", status="failed", failure_classification="code_failure",
            tests_passed=0, tests_failed=0, commands=(inventory, marker), summary=summary)
        workflow._package.return_value = (Mock(), Mock(), ())
        context = Mock()
        context.node.node_id = "repair_1"
        context.node.settings = {"repair_round": 1}
        payload = DeliveryWorkflow._extra_agent_payload(workflow, context)
        self.assertEqual(payload["failure_summary"], {"summary": summary, "commands": [
            {"kind": "integrity", "exit_code": 8, "output_summary": diagnostic}]})

    def test_manual_gap_does_not_hide_confirmed_code_failure(self):
        fields = proposal()["task_spec"]
        fields["acceptance_criteria"].append({
            "id": "AC-3", "description": "Manually verify the exit status.", "verification": "manual"})
        spec = TaskSpec(**fields, task_type="bug_fix", repository={"base_ref": "HEAD", "toolchain_profile": "cmake"})
        review = approved_review()
        review.update(verdict="request_changes", recommend_delivery=False)
        review["acceptance_criteria"].append({
            "criterion_id": "AC-3", "status": "not_verified", "evidence": "No manual record."})
        review["acceptance_criteria"][1].update(status="not_met", evidence="Exit code is wrong with arguments.")
        report = validate_review(spec, ReviewReport.model_validate(review))
        self.assertTrue(_review_requires_repair(spec, report))
