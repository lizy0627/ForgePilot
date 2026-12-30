"""Strict analysis-stage contracts layered over backwards-compatible v1 artifacts.

The stored v1 models remain readable for existing tasks. Newly generated analysis
artifacts cross these stricter model/schema boundaries before publication.
"""
from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator, model_validator

from ..artifacts.models import (
    IMPLEMENTER_STEP_OWNERS, AcceptanceCriterion, ArtifactModel, DataPolicy, EvidenceBundle,
    EvidenceBundleArtifact, EvidenceItem, ExecutionPlan, RepositorySpec, TaskSpec,
    TaskSpecArtifact, TestPolicy, Text,
)
from ..artifacts.validation import ArtifactRelationshipError, validate_plan_coverage
from .project_context import ProjectContext, is_bootstrap


class AnalysisCriterion(AcceptanceCriterion):
    id: Annotated[str, Field(pattern=r"^AC-[1-9][0-9]*$", max_length=32)]
    description: Annotated[str, Field(min_length=8, max_length=2_048)]

    @field_validator("description")
    @classmethod
    def observable_outcome(cls, value):
        if value.casefold().strip(".。!！ ") in {
            "功能正常", "工作正常", "works correctly", "works as expected",
            "everything works", "all requirements met",
        }:
            raise ValueError("Acceptance criteria must describe an observable outcome")
        return value


class AnalysisTaskSpec(TaskSpec):
    task_type: Literal["bug_fix", "feature"]
    acceptance_criteria: tuple[AnalysisCriterion, ...] = Field(min_length=2, max_length=64)
    forbidden_scope: tuple[Annotated[str, Field(min_length=1, max_length=512)], ...] = Field(min_length=1, max_length=64)
    test_policy: TestPolicy
    data_policy: DataPolicy
    assumptions: tuple[Text, ...] = Field(max_length=32)
    risks: tuple[Text, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def verifiable_task(self):
        methods = {item.verification for item in self.acceptance_criteria}
        if "build" not in methods or not methods & {"test", "ctest", "protected_test"}:
            raise ValueError("TaskSpec requires build and test acceptance criteria")
        if self.task_type == "bug_fix":
            if not self.problem.reproduction_steps:
                raise ValueError("Bug fixes require reproduction steps")
        elif self.problem.expected_behavior == self.problem.observed_behavior:
            raise ValueError("Features must identify new expected behavior")
        return self


class AnalysisEvidenceItem(EvidenceItem):
    claim: Annotated[str, Field(min_length=1, max_length=2_048)]
    reason: Annotated[str, Field(min_length=1, max_length=512)]
    path: Annotated[str, Field(min_length=1, max_length=1_024)]
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    file_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    symbol: Annotated[str, Field(min_length=1, max_length=512)]
    source: Literal["local_repository", "rag", "external"]


class AnalysisEvidenceBundle(EvidenceBundle):
    items: tuple[AnalysisEvidenceItem, ...] = Field(min_length=1, max_length=128)
    summary: Annotated[str, Field(min_length=1, max_length=2_048)]


class BootstrapEvidenceBundle(AnalysisEvidenceBundle):
    items: tuple[AnalysisEvidenceItem, ...] = Field(max_length=128)


class AnalyzeTaskInput(ArtifactModel):
    request: Annotated[Text, StringConstraints(strip_whitespace=False, pattern=r"\S")]
    requested_task_type: Literal["bug_fix", "feature"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    language: Annotated[str, Field(min_length=1, max_length=128)] = "en"
    project_context: ProjectContext | None = Field(default=None, exclude_if=lambda value: value is None)


class DraftTaskSpecInput(AnalyzeTaskInput):
    repository: RepositorySpec
    data_policy: DataPolicy


class AnalystInput(ArtifactModel):
    task_spec: TaskSpecArtifact
    project_context: ProjectContext | None = Field(default=None, exclude_if=lambda value: value is None)


class GeneratePlanInput(ArtifactModel):
    task_spec: TaskSpecArtifact
    evidence: EvidenceBundleArtifact
    project_context: ProjectContext | None = Field(default=None, exclude_if=lambda value: value is None)


class PlanTaskInput(AnalyzeTaskInput):
    evidence: EvidenceBundle


class TaskProposal(ArtifactModel):
    """The complete package. Its model-facing schema omits host-owned fields."""
    task_spec: AnalysisTaskSpec
    execution_plan: ExecutionPlan


def approved_task_context(spec: TaskSpec, *, repair=False) -> dict:
    """Keep the approved behavior, reproduction inputs and constraints."""
    fields = {"objective", "acceptance_criteria", "allowed_scope", "forbidden_scope", "test_policy"}
    if not repair:
        fields.update({"problem", "assumptions", "risks"})
    return spec.model_dump(mode="json", include=fields, exclude_defaults=True)


def evidence_context(artifacts) -> list[dict]:
    """Keep distinct findings and their complete source locations across bundles."""
    findings = dict.fromkeys(item for artifact in artifacts for item in artifact.content.items)
    return [item.model_dump(mode="json", exclude_none=True) for item in findings]


_INPUTS = {
    "analyze_task": AnalyzeTaskInput,
    "plan_task": PlanTaskInput,
    "draft_task_spec": DraftTaskSpecInput,
    "root_cause_analysis": AnalystInput,
    "impact_test_analysis": AnalystInput,
    "generate_plan": GeneratePlanInput,
    "generalist_analysis": AnalystInput,
    "generalist_plan": GeneratePlanInput,
}
_OUTPUTS = {
    "analyze_task": AnalysisEvidenceBundle,
    "plan_task": TaskProposal,
    "draft_task_spec": AnalysisTaskSpec,
    "root_cause_analysis": AnalysisEvidenceBundle,
    "impact_test_analysis": AnalysisEvidenceBundle,
    "generate_plan": ExecutionPlan,
    "generalist_analysis": AnalysisEvidenceBundle,
    "generalist_plan": ExecutionPlan,
}


def _schema(model, stage, direction):
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://forgepilot.local/schemas/agent-{stage.replace('_', '-')}-{direction}.v1.schema.json",
        **model.model_json_schema(),
    }


def input_schema(stage: str) -> dict:
    try:
        return _schema(_INPUTS[stage], stage, "input")
    except KeyError:
        raise ValueError("Unknown analysis stage") from None


def output_schema(stage: str, *, task_spec: TaskSpec | None = None, requested_task_type: str | None = None,
                  project_context: ProjectContext | dict | None = None) -> dict:
    try:
        model = _OUTPUTS[stage]
    except KeyError:
        raise ValueError("Unknown analysis stage") from None
    bootstrap = is_bootstrap(project_context) and model is AnalysisEvidenceBundle
    schema = _schema(BootstrapEvidenceBundle if bootstrap else model,
                     f"{stage}_bootstrap" if bootstrap else stage, "output")
    if stage in {"draft_task_spec", "plan_task"}:
        spec = schema
        if stage == "plan_task":
            definitions = schema["$defs"]
            spec = definitions["AnalysisTaskSpec"]
            plan = definitions["ExecutionPlan"]
            for field in ("repository", "data_policy", "test_policy"):
                reference = spec["properties"].pop(field)["$ref"]
                del definitions[reference.rsplit("/", 1)[1]]
                spec["required"].remove(field)
            if requested_task_type is not None:
                del spec["properties"]["task_type"]
                spec["required"].remove("task_type")
            del plan["properties"]["task_spec_artifact_id"]
            plan["required"].remove("task_spec_artifact_id")
            # Steps already reference criteria. The host can derive their methods
            # while still checking any explicit verification supplied by a model.
            step = definitions["PlanStep"]
            step["required"].remove("verification")
            step["properties"]["verification"]["uniqueItems"] = True
            criterion = definitions["AnalysisCriterion"]
            criterion["properties"]["manual_request"] = {"type": "string", "pattern": r"\S"}
            criterion["if"] = {"properties": {"verification": {"const": "manual"}}}
            criterion["then"] = {"required": ["manual_request"]}
            criterion["else"] = {"not": {"required": ["manual_request"]}}
        # Express required verification modes in JSON Schema so format repair
        # happens inside the same bounded gateway budget.
        spec["properties"]["acceptance_criteria"]["allOf"] = [
            {"contains": {"properties": {"verification": {"const": "build"}},
                          "required": ["verification"]}},
            {"contains": {"properties": {"verification": {"enum": ["test", "ctest", "protected_test"]}},
                          "required": ["verification"]}},
        ]
        reproduction = {"properties": {
            "problem": {"properties": {"reproduction_steps": {"minItems": 1}},
                        "required": ["reproduction_steps"]},
        }}
        if requested_task_type == "bug_fix":
            spec["allOf"] = [reproduction]
        elif requested_task_type is None:
            spec["allOf"] = [{
                "if": {"properties": {"task_type": {"const": "bug_fix"}}},
                "then": reproduction,
            }]
    elif stage in {"generate_plan", "generalist_plan"} and task_spec is not None:
        schema["$defs"]["PlanStep"]["properties"]["acceptance_criteria_ids"]["items"]["enum"] = [
            item.id for item in task_spec.acceptance_criteria]
        schema["properties"]["steps"]["allOf"] = [
            {"contains": {"properties": {
                "acceptance_criteria_ids": {"contains": {"const": item.id}},
                "verification": {"contains": {"const": item.verification}},
            }, "required": ["acceptance_criteria_ids", "verification"]}}
            for item in task_spec.acceptance_criteria
        ]
    return deepcopy(schema)


def validate_task_spec(spec: TaskSpec | dict) -> TaskSpec:
    payload = spec.model_dump(mode="json") if isinstance(spec, TaskSpec) else spec
    checked = AnalysisTaskSpec.model_validate(payload)
    return TaskSpec.model_validate(checked.model_dump(mode="json"))


def validate_evidence_bundle(bundle: EvidenceBundle | dict, *,
                             project_context: ProjectContext | dict | None = None) -> EvidenceBundle:
    payload = bundle.model_dump(mode="json") if isinstance(bundle, EvidenceBundle) else bundle
    contract = BootstrapEvidenceBundle if is_bootstrap(project_context) else AnalysisEvidenceBundle
    checked = contract.model_validate(payload)
    return EvidenceBundle.model_validate(checked.model_dump(mode="json"))


def validate_execution_plan(spec: TaskSpec, plan: ExecutionPlan | dict) -> ExecutionPlan:
    checked = ExecutionPlan.model_validate(plan)
    validate_plan_coverage(spec, checked)
    for step in checked.steps:
        if (step.expected_files or step.adds_tests) and step.owner not in IMPLEMENTER_STEP_OWNERS:
            change = (f"declares a change to {step.expected_files[0]!r}" if step.expected_files
                      else "declares adds_tests=true")
            raise ArtifactRelationshipError(
                f"{step.step_id} {change} with owner {step.owner!r}. Assign the write step to implementer.")
        if step.adds_tests and not step.expected_files:
            raise ArtifactRelationshipError(
                f"{step.step_id} declares adds_tests=true with expected_files=[]. "
                "List the files this step will write in expected_files.")
    for criterion in spec.acceptance_criteria:
        if not any(criterion.id in step.acceptance_criteria_ids
                   and criterion.verification in step.verification for step in checked.steps):
            raise ArtifactRelationshipError(
                f"ExecutionPlan does not verify {criterion.id} using {criterion.verification}")
    return checked


def contract_schemas(*, include_generalist=False, include_bootstrap=False) -> dict[str, dict]:
    result = {
        f"agent-{stage.replace('_', '-')}-{direction}.v1.schema.json": factory(stage)
        for stage in _INPUTS if include_generalist or not stage.startswith("generalist_")
        for direction, factory in (("input", input_schema), ("output", output_schema))
    }
    if include_bootstrap:
        context = ProjectContext(mode="bootstrap", base_commit="0" * 40, initial_file_count=0)
        result.update({
            f"agent-{stage.replace('_', '-')}-bootstrap-output.v1.schema.json": output_schema(
                stage, project_context=context)
            for stage, model in _OUTPUTS.items() if model is AnalysisEvidenceBundle
            and (include_generalist or not stage.startswith("generalist_"))
        })
    return result


__all__ = [
    "AnalysisTaskSpec", "AnalysisEvidenceBundle", "BootstrapEvidenceBundle", "AnalysisEvidenceItem", "AnalyzeTaskInput", "DraftTaskSpecInput",
    "AnalystInput", "GeneratePlanInput", "PlanTaskInput", "TaskProposal", "contract_schemas", "input_schema", "output_schema",
    "approved_task_context", "evidence_context", "validate_task_spec", "validate_evidence_bundle", "validate_execution_plan",
]
