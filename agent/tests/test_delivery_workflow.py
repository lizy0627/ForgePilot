"""Complete offline Bug Fix / Feature loops use the real compiler and test runner."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from closed_loop_support import (
    CMAKE, COMPILE_BROKEN, FEATURE, FEATURE_CMAKE, FEATURE_HEADER, FEATURE_TEST,
    FIXED, ORACLE_BROKEN, ORIGINAL, TEST_BROKEN, FakeProvider, create, done,
    make_loop_case, patch, review_response,
)
from forgepilot.orchestration.models import FailureKind, NodeStatus
from forgepilot.errors import ForgePilotError


def assert_delivered(case, result, *, rounds=0):
    assert result.status is NodeStatus.SUCCEEDED, [
        (node.node_id, node.status.value, node.result.error_summary if node.result else None) for node in result.nodes
        if node.status not in {NodeStatus.PENDING, NodeStatus.SKIPPED}]
    reports = case.artifacts("ValidationReport")
    assert len(reports) == rounds + 1
    final = reports[-1].content
    assert final.status == "passed" and final.failure_classification == "none"
    assert final.hidden_oracle == final.test_integrity == "passed"
    assert final.tests_passed > 0 and final.tests_failed == 0
    review = case.artifacts("ReviewReport")[-1]
    assert review.content.recommend_delivery
    bundles = case.artifacts("DeliveryBundle")
    assert len(bundles) == 1
    delivery = bundles[0].content
    assert delivery.validation_report_artifact_id == reports[-1].artifact_id
    assert delivery.review_report_artifact_id == review.artifact_id
    assert delivery.commit == case.manager.inspect_task(case.task_id).head_commit
    assert delivery.build_test_summary and delivery.reviewer_conclusion
    assert delivery.usage_instructions and delivery.rollback
    assert isinstance(delivery.risks, tuple)
    assert delivery.patch_path and Path(delivery.patch_path).is_file()
    assert Path(delivery.patch_path).read_bytes()
    assert (case.root / "src/value.cpp").read_text(encoding="utf-8") == ORIGINAL
    assert all(not tools for _, tools in case.providers["review"].seen)
    assert {"implementer", "reviewer"} <= {item["role"] for item in case.model_calls()}
    assert all(item["total_tokens"] == 40 for item in case.model_calls())
    for provider in case.providers.values():
        observed = json.dumps(provider.seen, ensure_ascii=False)
        assert "SECRET_ORACLE_ANSWER_NEVER_MODEL_CONTEXT" not in observed
        assert str(case.oracle) not in observed
        assert "hidden.cpp" not in observed
    return bundles[0]


@pytest.mark.asyncio
async def test_bug_fix_first_pass_delivery_is_based_on_real_validation(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe)
    try:
        with pytest.raises(ForgePilotError):
            await case.service.repository_for(case.task_id).read_file(str(case.oracle / "hidden.cpp"))
        result = await case.service.approve(case.approval)
        bundle = assert_delivered(case, result)
        assert set(bundle.content.changed_files) == {"src/value.cpp"}
        assert case.providers["repair"].seen == []
        case.save_evidence("bug-fix-first-pass", result)
        repeated = await case.service.run(case.task_id)
        assert repeated.status is NodeStatus.SUCCEEDED
        assert len(case.artifacts("DeliveryBundle")) == 1
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_crlf_bug_fix_reaches_validation_review_and_delivery(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe, crlf_source=True,
        implement=[patch(before=ORIGINAL.replace("\n", "\r\n")), done()])
    try:
        result = await case.service.approve(case.approval)
        assert_delivered(case, result)
        changes = case.artifacts("ChangeSet")[-1].content
        assert "\r\n" in changes.files[0].unified_diff
        assert b"\r\n" in (case.worktree / "src/value.cpp").read_bytes()
        case.save_evidence("bug-fix-crlf", result)
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_storage_failure_recovers_observed_writer_without_model_replay(tmp_path, git_exe, monkeypatch):
    from types import SimpleNamespace
    from forgepilot.artifacts.sqlite_store import ArtifactStorageError
    from forgepilot.missions import MissionService

    case = await make_loop_case(tmp_path, git_exe, crlf_source=True,
        implement=[patch(before=ORIGINAL.replace("\n", "\r\n")), done()])
    original_put = case.events.artifacts.put
    def interrupted_put(artifact):
        if artifact.artifact_type == "ChangeSet":
            raise ArtifactStorageError("Injected publication interruption")
        original_put(artifact)
    try:
        monkeypatch.setattr(case.events.artifacts, "put", interrupted_put)
        from forgepilot.task_host import TaskHost
        host = MissionService(TaskHost(lambda trace: None, store=case.events))
        host._services[case.task_id] = case.service
        await host._launch(case.task_id, case.service.approve(case.approval))
        failed = case.service.runner.store.snapshot(case.task_id)
        assert failed.status is NodeStatus.FAILED
        assert not case.artifacts("ChangeSet") and not case.providers["review"].seen
        assert len(case.providers["implement"].seen) == 2
        monkeypatch.setattr(case.events.artifacts, "put", original_put)
        assert await asyncio.to_thread(case.service.recover_storage_failure,
            case.task_id, expected_revision=failed.revision)
        inspected = case.service.runner.store.snapshot(case.task_id)
        assert inspected.status is NodeStatus.INTERRUPTED
        assert next(n for n in inspected.nodes if n.node_id == "implementer").status is NodeStatus.INTERRUPTED
        recovery = await asyncio.to_thread(case.service.runner.prepare_recovery, case.task_id, case.service.graph())
        assert not recovery.blocked_reason
        assert any(a["node_id"] == "implementer" and a["action"] == "adopt_changes" for a in recovery.actions)
        await asyncio.to_thread(case.service.runner.confirm_recovery, case.task_id, case.service.graph(),
            token=recovery.token, expected_revision=recovery.revision)
        final = await case.service.run(case.task_id)
        assert_delivered(case, final)
        assert len(case.providers["implement"].seen) == 2
        assert len(case.providers["review"].seen) == 1
        assert case.events._db.execute("SELECT COUNT(*) FROM graph_events WHERE task_id=? AND event_type='task.failed'",
                                      (case.task_id,)).fetchone()[0] == 1
        case.save_evidence("storage-publication-recovery", final)
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_cross_file_feature_first_pass_delivery_with_new_test(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe, task_type="feature", implement=[
        patch(after=FEATURE), create("src/range.hpp", FEATURE_HEADER),
        create("tests/feature.cpp", FEATURE_TEST),
        patch(CMAKE, FEATURE_CMAKE, "CMakeLists.txt"), done(),
    ], reviews=[review_response(), review_response()])
    try:
        result = await case.service.approve(case.approval)
        bundle = assert_delivered(case, result)
        assert set(bundle.content.changed_files) == {"src/value.cpp", "src/range.hpp", "tests/feature.cpp", "CMakeLists.txt"}
        assert case.artifacts("ValidationReport")[-1].content.tests_passed == 2
        case.save_evidence("feature-cross-file", result)
        preview = case.manager.delivery_preview(case.task_id)
        revision = case.manager.revert_review_files(case.task_id, expected=case.manager.inspect_task(case.task_id),
            paths=["tests/feature.cpp", "CMakeLists.txt"], checkpoint_id="review-edits")
        with pytest.raises(ForgePilotError):
            case.manager.deliver(case.task_id, "patch", approved=True, token=preview["token"])
        candidate = dict(checkpoint_id="review-edits", head_commit=revision.head_commit,
                         file_hashes=revision.file_hashes)
        # A successor must respect the same execution policy as the original graph.
        update_policy = "UPDATE task_graph_runs SET policy_hash=? WHERE task_id=?"
        with case.events.transaction() as db:
            db.execute(update_policy, ("0" * 64, case.task_id))
        with pytest.raises(ForgePilotError, match="graph_policy_changed"):
            await case.service.revalidate_candidate(case.task_id, **candidate)
        assert len(case.artifacts("ValidationReport")) == 1
        with case.events.transaction() as db:
            db.execute(update_policy, (case.service.runner.policy.definition_hash, case.task_id))
        bundle_id = await case.service.revalidate_candidate(case.task_id, **candidate)
        successor = case.events.artifacts.get(bundle_id)
        assert set(successor.content.changed_files) == {"src/value.cpp", "src/range.hpp"}
        assert successor.content.commit == revision.head_commit
        assert successor.content.validation_report_artifact_id != bundle.content.validation_report_artifact_id
        assert successor.content.review_report_artifact_id != bundle.content.review_report_artifact_id
        assert case.artifacts("ValidationReport")[-1].content.tests_passed == 1
        assert len(case.providers["review"].seen) == 2
        assert case.service.runner.store.snapshot(case.task_id).nodes == result.nodes
        assert Path(bundle.content.patch_path).read_bytes() != Path(successor.content.patch_path).read_bytes()
    finally:
        await case.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("broken,failure_phase", [
    (COMPILE_BROKEN, "build"), (TEST_BROKEN, "test"), (ORACLE_BROKEN, "protected_test"),
])
async def test_code_failure_repairs_then_repeats_entire_pipeline(tmp_path, git_exe, broken, failure_phase):
    case = await make_loop_case(tmp_path, git_exe, implement=[patch(after=broken), done()],
                               repair=[patch(broken, FIXED), done()])
    try:
        result = await case.service.approve(case.approval)
        assert_delivered(case, result, rounds=1)
        first, final = case.artifacts("ValidationReport")
        assert first.content.failure_classification == "code_failure"
        assert any(command.kind == failure_phase and command.exit_code != 0 for command in first.content.commands)
        assert {"configure", "build", "test", "protected_test"} <= {command.kind for command in final.content.commands}
        repair_context = json.loads(case.providers["repair"].seen[0][0][1]["content"])
        assert repair_context["remaining_repair_rounds"] == 3
        assert repair_context["previous_change_set"]
        assert repair_context["validation_report"]["failure_classification"] == "code_failure"
        assert repair_context["failure_summary"] and repair_context["allowed_paths"]
        assert "repair" in {item["role"] for item in case.model_calls()}
        checkpoints = case.service.runner.checkpoints.list_for_task(case.task_id)
        assert any("repair" in str(item) for item in checkpoints)
        if failure_phase == "build":
            case.save_evidence("bug-fix-compile-repair", result)
        else:
            case.save_evidence(f"bug-fix-{failure_phase}-repair", result)
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_infrastructure_pauses_without_spending_repair_then_retries(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe)
    try:
        generator = case.validator.generator
        case.validator.generator = "ForgePilot unavailable generator"
        result = await case.service.approve(case.approval)
        assert result.status is NodeStatus.RETRYABLE, result
        baseline = next(node for node in result.nodes if node.node_id == "baseline_capture")
        assert baseline.status is NodeStatus.RETRYABLE
        assert not case.artifacts("ValidationReport")
        assert case.providers["implement"].seen == []
        assert case.providers["repair"].seen == case.providers["review"].seen == []
        assert not case.artifacts("DeliveryBundle")
        case.save_evidence("infrastructure-pause", result)
        case.validator.generator = generator
        result = await case.service.resume_infrastructure(case.task_id)
        assert result.status is NodeStatus.SUCCEEDED, result
        assert case.providers["repair"].seen == []
        assert len(case.artifacts("ValidationReport")) == 1
        attempts = case.events._db.execute(
            "SELECT attempt FROM validation_runs WHERE task_id=? ORDER BY attempt", (case.task_id,)).fetchall()
        assert [row[0] for row in attempts] == [1]
        assert case.artifacts("DeliveryBundle")
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_policy_violation_blocks_without_repair(tmp_path, git_exe, monkeypatch):
    case = await make_loop_case(tmp_path, git_exe)
    original_validate = case.validator.validate

    async def unauthorized_write(*args, **kwargs):
        (case.worktree / "README.txt").write_text("Unauthorized external mutation\n", encoding="utf-8")
        return await original_validate(*args, **kwargs)

    monkeypatch.setattr(case.validator, "validate", unauthorized_write)
    try:
        result = await case.service.approve(case.approval)
        assert result.status is NodeStatus.FAILED, result
        assert case.artifacts("ValidationReport")[-1].content.failure_classification == "policy_failure"
        assert case.providers["repair"].seen == case.providers["review"].seen == []
        assert not case.artifacts("DeliveryBundle")
        case.save_evidence("policy-block", result)
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_reviewer_blocking_issue_uses_the_shared_repair_budget(tmp_path, git_exe):
    improved = FIXED + "// Preserve positive values and clamp the negative boundary.\n"
    case = await make_loop_case(tmp_path, git_exe,
        repair=[patch(FIXED, improved), done()], reviews=[review_response(approve=False), review_response()])
    try:
        result = await case.service.approve(case.approval)
        assert_delivered(case, result, rounds=1)
        assert len(case.artifacts("ReviewReport")) == 2
        assert case.artifacts("ReviewReport")[0].content.blocking_issues
        payload = json.loads(case.providers["repair"].seen[0][0][1]["content"])
        assert payload["remaining_repair_rounds"] == 3
        assert payload["failure_source"] == "reviewer"
        assert "RI-1" in payload["failure_summary"]
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_validation_and_review_share_three_rounds_and_exhaust_fail_closed(tmp_path, git_exe):
    first = FIXED + "// First requested review detail.\n"
    second = first + "// Second requested review detail.\n"
    case = await make_loop_case(tmp_path, git_exe,
        implement=[patch(after=COMPILE_BROKEN), done()],
        repair=[patch(COMPILE_BROKEN, FIXED), done(), patch(FIXED, first), done(), patch(first, second), done()],
        reviews=[review_response(approve=False)] * 3)
    try:
        result = await case.service.approve(case.approval)
        assert result.status is NodeStatus.FAILED, result
        assert len(case.providers["repair"].seen) == 6
        assert len(case.artifacts("ValidationReport")) == 4
        assert len(case.artifacts("ReviewReport")) == 3
        assert not case.artifacts("DeliveryBundle")
        nodes = {node.node_id: node for node in result.nodes}
        assert all(nodes[f"repair_{number}"].attempt == 1 for number in (1, 2, 3))
        exhausted = nodes["reviewer_3"]
        assert exhausted.status is NodeStatus.FAILED
        assert exhausted.result.error_summary == "repair_exhausted"
        assert exhausted.result.failure_kind is FailureKind.BUILD_CODE_ERROR
    finally:
        await case.close()


@pytest.mark.asyncio
async def test_cancelling_review_never_produces_delivery(tmp_path, git_exe):
    reviewer = FakeProvider(block=True)
    case = await make_loop_case(tmp_path, git_exe, review_provider=reviewer)
    work = asyncio.create_task(case.service.approve(case.approval))
    try:
        await asyncio.wait_for(reviewer.started.wait(), timeout=120)
        snapshot = case.service.runner.store.snapshot(case.task_id)
        case.service.cancel(case.task_id, expected_revision=snapshot.revision)
        result = await asyncio.wait_for(work, timeout=10)
        assert result.status is NodeStatus.CANCELLED
        assert reviewer.cancelled.is_set()
        assert not case.artifacts("DeliveryBundle")
    finally:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
        await case.close()


@pytest.mark.asyncio
async def test_cancelling_ctest_terminates_real_test_process_before_return(tmp_path, git_exe):
    from test_build_process import alive

    case = await make_loop_case(tmp_path, git_exe, slow_test=True)
    work = asyncio.create_task(case.service.approve(case.approval))
    try:
        marker = case.validator.guard.root / case.task_id / "build" / "started.txt"
        async with asyncio.timeout(120):
            while not marker.exists():
                assert not work.done(), work.result() if work.done() else None
                await asyncio.sleep(0.02)
        pid = int(marker.read_text())
        assert alive(pid)
        snapshot = case.service.runner.store.snapshot(case.task_id)
        case.service.cancel(case.task_id, expected_revision=snapshot.revision)
        result = await asyncio.wait_for(work, timeout=10)
        assert result.status is NodeStatus.CANCELLED
        assert not alive(pid), "CTest child must be gone before cancellation is returned"
        assert not case.artifacts("DeliveryBundle")
        assert case.providers["repair"].seen == case.providers["review"].seen == []
    finally:
        if not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
        await case.close()
