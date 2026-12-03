"""Observe model failures after the gateway and production delivery graph handle them."""
import json

import pytest

from closed_loop_support import ORIGINAL, create, make_loop_case, response, review_response
from conftest import call
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.errors import ForgePilotError
from forgepilot.models.errors import ModelError, http_error
from forgepilot.orchestration.models import FailureKind, NodeStatus


def policy_action(case, node):
    event = next(event for event in case.service.runner.events(case.task_id)
                 if event.event_type == "node_finished" and event.node_id == node.node_id)
    return event.payload["policy_action"]


@pytest.mark.parametrize(("error", "kind"), [
    (ForgePilotError("llm_network", "Connection failed"), FailureKind.MODEL_TRANSIENT),
    (ForgePilotError("llm_timeout", "LLM request timed out"), FailureKind.MODEL_TRANSIENT),
    (ForgePilotError("implementation_contract", "Invalid implementation output"), FailureKind.MODEL_CONTRACT_VIOLATION),
    (ModelError("llm_schema", "Invalid response", category="schema"), FailureKind.MODEL_CONTRACT_VIOLATION),
    (http_error(403), FailureKind.TOOL_POLICY_VIOLATION),
    (http_error(503), FailureKind.MODEL_TRANSIENT),
], ids=["network", "timeout", "implementation-contract", "schema", "http-403", "http-503"])
def test_delivery_classifies_model_error_with_its_original_code(error, kind):
    result = DeliveryWorkflow._service_error(error)
    assert result.failure_kind is kind
    assert result.error_summary == error.code


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "kind", "provider_calls"), [
    (408, FailureKind.MODEL_TRANSIENT, 2),
    (429, FailureKind.MODEL_RATE_LIMIT, 1),
])
async def test_writer_preserves_http_category_after_gateway_recovery(
        tmp_path, git_exe, status, kind, provider_calls):
    case = await make_loop_case(tmp_path, git_exe)

    def unavailable(_attempt):
        raise http_error(status)

    provider = case.providers["implement"]
    provider.hook = unavailable
    try:
        snapshot = await case.service.approve(case.approval)
        writer = next(node for node in snapshot.nodes if node.node_id == "implementer")
        assert writer.result.error_summary == "llm_http"
        assert writer.result.failure_kind is kind
        assert writer.status is snapshot.status is NodeStatus.RETRYABLE
        assert policy_action(case, writer) == "retry"
        with pytest.raises(ForgePilotError, match="recovery_confirmation_required"):
            case.service.runner.admit_retry(case.task_id, case.service.graph(), writer.node_id,
                                           expected_revision=snapshot.revision)
        assert len(provider.seen) == provider_calls
        assert (case.worktree / "src/value.cpp").read_bytes() == ORIGINAL.encode()
        assert not case.providers["repair"].seen
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_semantically_invalid_review_does_not_launch_code_repair(tmp_path, git_exe):
    # The JSON matches the gateway schema, but a blocking review cannot recommend delivery.
    report = json.loads(review_response(approve=False).message.content)
    report["recommend_delivery"] = True
    case = await make_loop_case(tmp_path, git_exe, reviews=[response(json.dumps(report))])
    try:
        snapshot = await case.service.approve(case.approval)
        reviewer = next(node for node in snapshot.nodes if node.node_id == "reviewer_0")
        assert reviewer.result.error_summary == "review_contract"
        assert reviewer.result.failure_kind is FailureKind.MODEL_CONTRACT_VIOLATION
        assert reviewer.status is snapshot.status is NodeStatus.FAILED
        assert policy_action(case, reviewer) == "repair"
        assert len(case.providers["review"].seen) == 1
        assert not case.providers["repair"].seen
        assert not case.artifacts("ReviewReport") and not case.artifacts("DeliveryBundle")
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_review_report_storage_failure_reaches_graph_runner(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe)
    try:
        case.events._db.execute("""CREATE TEMP TRIGGER fail_review_save BEFORE INSERT ON artifacts
            WHEN NEW.artifact_type = 'ReviewReport' BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")
        with pytest.raises(ForgePilotError) as failure:
            await case.service.approve(case.approval)
        assert failure.value.code == "graph_storage"
        snapshot = case.service.runner.store.snapshot(case.task_id)
        reviewer = next(node for node in snapshot.nodes if node.node_id == "reviewer_0")
        assert reviewer.status is NodeStatus.RUNNING and reviewer.result is None
        assert len(case.providers["review"].seen) == 1
        assert not case.providers["repair"].seen
        assert not case.artifacts("ReviewReport") and not case.artifacts("DeliveryBundle")
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_rate_limited_reviewer_retries_only_the_review(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe)

    def limit_first_review(attempt):
        if attempt == 1:
            raise http_error(429)

    case.providers["review"].hook = limit_first_review
    try:
        snapshot = await case.service.approve(case.approval)
        reviewer = next(node for node in snapshot.nodes if node.node_id == "reviewer_0")
        assert reviewer.result.error_summary == "llm_http"
        assert reviewer.result.failure_kind is FailureKind.MODEL_RATE_LIMIT
        assert reviewer.status is snapshot.status is NodeStatus.RETRYABLE
        assert policy_action(case, reviewer) == "retry"
        case.service.runner.admit_retry(case.task_id, case.service.graph(), reviewer.node_id,
                                       expected_revision=snapshot.revision)
        assert (await case.service.run(case.task_id)).status is NodeStatus.SUCCEEDED
        assert len(case.providers["review"].seen) == 2
        assert len(case.providers["implement"].seen) == 2
        assert len(case.artifacts("ValidationReport")) == 1
        assert not case.providers["repair"].seen
    finally:
        await case.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("reply", "error_code"), [
    (response(calls=[call("ungranted_tool", "{}")]), "llm_tool_unknown"),
    (create("unapproved.txt", "out of scope"), "scope_approval_required"),
])
async def test_denied_tool_or_write_cannot_retry_or_expand_scope(tmp_path, git_exe, reply, error_code):
    case = await make_loop_case(tmp_path, git_exe, implement=[reply])
    try:
        snapshot = await case.service.approve(case.approval)
        writer = next(node for node in snapshot.nodes if node.node_id == "implementer")
        assert writer.result.error_summary == error_code
        assert writer.result.failure_kind is FailureKind.TOOL_POLICY_VIOLATION
        assert writer.status is snapshot.status is NodeStatus.FAILED
        assert policy_action(case, writer) == "stop"
        assert case.service.scope_expansions.pending_node(case.task_id) is None
        with pytest.raises(ForgePilotError, match="invalid_state"):
            case.service.runner.admit_retry(case.task_id, case.service.graph(), writer.node_id,
                                           expected_revision=snapshot.revision)
        assert len(case.providers["implement"].seen) == 1
        assert not (case.worktree / "unapproved.txt").exists()
        assert not case.artifacts("ChangeSet")
    finally:
        await case.close()
