"""Empty evidence admission and existing file validation share one boundary."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from forgepilot.agents.analysis_tools import build_analysis_registry, validate_evidence
from forgepilot.artifacts import create_artifact
from forgepilot.artifacts.models import EvidenceBundle, EvidenceItem
from forgepilot.errors import ForgePilotError
from forgepilot.orchestration.models import NodeStatus
from forgepilot.repository import Repository
from test_analysis_tools import evidence
from test_implementation_workflow import close_case, make_case
from test_workspace_manager import committed_repo  # noqa: F401


BOOTSTRAP = {"mode": "bootstrap", "base_commit": "a" * 40, "initial_file_count": 0}


def test_empty_evidence_requires_complete_frozen_bootstrap_context(cpp_repo, rg_exe):
    repository = Repository(cpp_repo, rg_exe)
    bundle = EvidenceBundle(items=(), summary="Create the project entry, core module and focused tests.")
    with pytest.raises(ForgePilotError, match="evidence_required"):
        validate_evidence(bundle, repository)
    registry = build_analysis_registry(repository)
    with pytest.raises(ForgePilotError, match="evidence_required"):
        registry.validate_evidence(bundle)
    registry.validate_evidence(bundle, project_context=BOOTSTRAP)
    # Files may have been added by implementation. Bootstrap is a frozen initial
    # condition, never an ongoing requirement that the worktree remain empty.
    validate_evidence(bundle, repository, project_context=BOOTSTRAP)
    for context in ({"mode": "bootstrap"}, BOOTSTRAP | {"initial_file_count": 1},
                    BOOTSTRAP | {"initial_file_count": False}):
        with pytest.raises(ValidationError):
            validate_evidence(bundle, repository, project_context=context)


@pytest.mark.parametrize("source", ["local_repository", "rag"])
def test_bootstrap_keeps_nonempty_file_hash_and_location_checks(cpp_repo, rg_exe, source):
    repository = Repository(cpp_repo, rg_exe)
    bundle = evidence(repository, source=source)
    validate_evidence(bundle, repository, project_context=BOOTSTRAP)
    with pytest.raises(ForgePilotError, match="evidence_location"):
        validate_evidence(evidence(repository, source=source, end_line=999), repository,
                          project_context=BOOTSTRAP)
    (cpp_repo / "Counter.cpp").write_text("Changed after analysis\n", encoding="utf-8")
    with pytest.raises(ForgePilotError, match="evidence_stale"):
        validate_evidence(bundle, repository, project_context=BOOTSTRAP)


@pytest.mark.parametrize("path", ["../Counter.cpp", ".git/config", ".hidden-tests/test.cpp"])
def test_bootstrap_keeps_file_boundary_checks(cpp_repo, rg_exe, path):
    repository = Repository(cpp_repo, rg_exe)
    with pytest.raises(ForgePilotError):
        validate_evidence(evidence(repository, path=path), repository, project_context=BOOTSTRAP)


async def prepare_with_evidence(case, *, empty):
    task_id = str(uuid4())
    case.manager.create(case.root, task_id)
    spec = create_artifact(task_id=task_id, producer="orchestrator.v1", producer_node="draft_task_spec",
                           content=case.spec.content)
    plan = create_artifact(task_id=task_id, producer="orchestrator.v1", producer_node="generate_plan",
                           parent_artifact_ids=(spec.artifact_id,),
                           content=case.plan.content.model_copy(update={"task_spec_artifact_id": spec.artifact_id}))
    repository = case.service.repository_for(task_id)
    _, _, digest = repository._read_snapshot("source.txt")
    bundle = EvidenceBundle(items=() if empty else (EvidenceItem(
        evidence_id="EV-1", claim="The production source needs the approved change.",
        reason="Current source contains the previous implementation.", confidence=0.9,
        path="source.txt", start_line=1, end_line=1, symbol="source", file_hash=digest,
        source="local_repository"),), summary="Apply the reviewed source change and regression tests.")
    artifact = create_artifact(task_id=task_id, producer="root-cause-analyst.v1",
                               producer_node="root_cause_analysis", content=bundle)
    for item in (spec, plan, artifact):
        case.events.artifacts.put(item)
    result = await case.service.prepare(task_id, spec.artifact_id, plan.artifact_id,
                                        evidence_artifact_ids=(artifact.artifact_id,))
    return task_id, result, repository


@pytest.mark.asyncio
async def test_direct_implementation_gate_rejects_empty_evidence(tmp_path, committed_repo, git_exe):  # noqa: F811
    case = await make_case(tmp_path, committed_repo, git_exe)
    try:
        _, result, _ = await prepare_with_evidence(case, empty=True)
        assert result.status is NodeStatus.FAILED
        gate = next(node for node in result.nodes if node.node_id == "execution_approval")
        assert "evidence_required" in gate.result.error_summary
        assert case.provider.seen == []
    finally:
        await close_case(case)


@pytest.mark.asyncio
async def test_execution_approval_rechecks_original_file_evidence(tmp_path, committed_repo, git_exe):  # noqa: F811
    case = await make_case(tmp_path, committed_repo, git_exe)
    try:
        task_id, result, repository = await prepare_with_evidence(case, empty=False)
        assert result.status is NodeStatus.AWAITING_HUMAN
        review = case.service.review(task_id)
        case.service.check_review(review)
        (repository.root / "source.txt").write_text("Unexpected user edit\n", encoding="utf-8")
        with pytest.raises(ForgePilotError, match="evidence_stale"):
            await case.service.approve(review)
        assert case.provider.seen == []
    finally:
        await close_case(case)
