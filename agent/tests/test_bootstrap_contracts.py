"""Bootstrap relaxes only evidence cardinality, with host-frozen context."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import MappingProxyType

from jsonschema import Draft202012Validator, ValidationError as JsonValidationError
from pydantic import ValidationError
import pytest

from forgepilot.agents.contracts import (
    AnalystInput, DraftTaskSpecInput, GeneratePlanInput, input_schema, output_schema,
    validate_evidence_bundle, validate_task_spec,
)
from forgepilot.agents.project_context import ProjectContext, is_bootstrap
from forgepilot.artifacts import EvidenceBundle, InMemoryArtifactStore, create_artifact, validate_artifact
from forgepilot.artifacts.schemas import SCHEMA_DIRECTORY, schema_drift, schema_resource_directory

from test_analysis_contracts import SPEC_ID, TASK_ID, evidence_payload, task_payload


CONTEXT = {"mode": "bootstrap", "base_commit": "a" * 40, "initial_file_count": 0}
EMPTY_EVIDENCE = {"items": [], "summary": "Create the minimal application entry, core modules and tests."}


def test_empty_evidence_can_be_stored_and_read_without_a_new_artifact_type():
    content = EvidenceBundle.model_validate(EMPTY_EVIDENCE)
    artifact = create_artifact(task_id=TASK_ID, producer="root-cause-analyst.v1",
                               producer_node="root_cause_analysis", content=content)
    store = InMemoryArtifactStore()
    store.put(artifact)
    assert store.get(artifact.artifact_id) == artifact
    assert validate_artifact(artifact.model_dump_json()) == artifact
    assert artifact.artifact_type == "EvidenceBundle"


@pytest.mark.parametrize("stage", ["root_cause_analysis", "impact_test_analysis", "generalist_analysis"])
def test_only_bootstrap_output_contract_allows_empty_file_evidence(stage):
    with pytest.raises(ValidationError):
        validate_evidence_bundle(EMPTY_EVIDENCE)
    with pytest.raises(JsonValidationError):
        Draft202012Validator(output_schema(stage)).validate(EMPTY_EVIDENCE)
    bootstrap = output_schema(stage, project_context=CONTEXT)
    assert "bootstrap-output" in bootstrap["$id"]
    Draft202012Validator(bootstrap).validate(EMPTY_EVIDENCE)
    assert validate_evidence_bundle(EMPTY_EVIDENCE, project_context=CONTEXT).items == ()
    for summary in ("", "   "):
        with pytest.raises(ValidationError):
            validate_evidence_bundle({**EMPTY_EVIDENCE, "summary": summary}, project_context=CONTEXT)


@pytest.mark.parametrize("field", ["path", "start_line", "end_line", "file_hash", "symbol"])
def test_bootstrap_nonempty_evidence_keeps_the_complete_location_contract(field):
    payload = evidence_payload()
    assert validate_evidence_bundle(payload, project_context=CONTEXT).items
    del payload["items"][0][field]
    with pytest.raises(ValidationError):
        validate_evidence_bundle(payload, project_context=CONTEXT)
    with pytest.raises(JsonValidationError):
        Draft202012Validator(output_schema("root_cause_analysis", project_context=CONTEXT)).validate(payload)


@pytest.mark.parametrize("context", [
    {"mode": "bootstrap"},
    {**CONTEXT, "base_commit": "HEAD"},
    {**CONTEXT, "initial_file_count": 1},
    {**CONTEXT, "initial_file_count": False},
    {**CONTEXT, "initial_file_count": "0"},
    {**CONTEXT, "model_selected": True},
])
def test_bootstrap_requires_a_complete_strict_host_context(context):
    with pytest.raises(ValidationError):
        is_bootstrap(context)
    with pytest.raises(ValidationError):
        validate_evidence_bundle(EMPTY_EVIDENCE, project_context=context)


def test_context_accepts_frozen_graph_mappings_and_missing_context_is_ordinary():
    assert is_bootstrap(None) is False
    assert is_bootstrap(ProjectContext.model_validate(CONTEXT))
    assert is_bootstrap(MappingProxyType(CONTEXT))


def test_old_analysis_inputs_omit_new_optional_fields_and_keep_legacy_serialization():
    spec = create_artifact(task_id=TASK_ID, artifact_id=SPEC_ID, producer="orchestrator.v1",
                           producer_node="draft_task_spec", content=validate_task_spec(task_payload()))
    evidence = create_artifact(task_id=TASK_ID, producer="root-cause-analyst.v1",
                               producer_node="root_cause_analysis",
                               content=validate_evidence_bundle(evidence_payload()))
    inputs = [
        ("draft_task_spec", DraftTaskSpecInput, {
            "request": "Create the requested application", "repository": task_payload()["repository"],
            "data_policy": task_payload()["data_policy"], "language": "zh-CN"}),
        ("root_cause_analysis", AnalystInput, {"task_spec": spec.model_dump(mode="json")}),
        ("generate_plan", GeneratePlanInput, {
            "task_spec": spec.model_dump(mode="json"), "evidence": evidence.model_dump(mode="json")}),
    ]
    for stage, model, old_input in inputs:
        assert model.model_validate(old_input).model_dump(mode="json") == old_input
        explicit_none = {**old_input, "project_context": None}
        assert model.model_validate(explicit_none).model_dump(mode="json") == old_input
        bootstrap_input = {**old_input, "project_context": CONTEXT}
        assert model.model_validate(bootstrap_input).model_dump(mode="json") == bootstrap_input
        Draft202012Validator(input_schema(stage)).validate(bootstrap_input)


def test_old_nonempty_artifact_keeps_exact_content_and_hash():
    artifact = create_artifact(task_id=TASK_ID, producer="root-cause-analyst.v1",
                               producer_node="root_cause_analysis",
                               content=EvidenceBundle.model_validate(evidence_payload()))
    old_payload = deepcopy(artifact.model_dump(mode="json"))
    restored = validate_artifact(json.dumps(old_payload))
    assert restored.content_sha256 == old_payload["content_sha256"]
    assert restored.model_dump(mode="json") == old_payload


def test_bootstrap_schemas_and_manifest_are_exported_with_the_package():
    assert schema_drift() == ()
    manifest = json.loads((SCHEMA_DIRECTORY / "manifest.json").read_text(encoding="utf-8"))
    for stage in ("root-cause-analysis", "impact-test-analysis"):
        name = f"agent-{stage}-bootstrap-output.v1.schema.json"
        path = SCHEMA_DIRECTORY / name
        assert manifest["files"][name] == sha256(path.read_bytes()).hexdigest()
        Draft202012Validator(json.loads(path.read_text(encoding="utf-8"))).validate(EMPTY_EVIDENCE)
    script = (Path(__file__).resolve().parents[2] / "scripts/Package-Windows.ps1").read_text(encoding="utf-8-sig")
    assert "'--add-data', ((Join-Path $root 'resources\\schemas') + ':resources/schemas')" in script


def test_frozen_package_resolves_schema_resources_from_its_bundle(monkeypatch, tmp_path):
    import sys

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert schema_resource_directory() == tmp_path / "resources/schemas"
