"""Mission v2 transport contracts, deliberately separate from the v1 models."""
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.experimental.missing_sentinel import MISSING

from .agents.project_context import ProjectContext
from .skills.models import (
    FROZEN_SKILL_SELECTION_LIMIT, MISSION_SKILL_SELECTION_LIMIT, SelectedSkill, SkillDraft,
    SkillDraftContent, SkillIdentity, SkillStage,
)
from .skills.suggestion import EditedLesson


MissionID = Annotated[str, Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")]
MissionHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MissionRevision = Annotated[int, Field(ge=1, le=2**63 - 2)]
MissionNodeID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")]
MissionTaskType = Literal["auto", "bug_fix", "feature"]


def _source_directory(value: str) -> str:
    from .errors import ForgePilotError
    from .presets import validated_cmake_source_dir
    try:
        return validated_cmake_source_dir(value)
    except ForgePilotError as exc:
        raise ValueError(exc.message) from None


CMakeSourceDir = Annotated[str, Field(min_length=1, max_length=4096,
    description="Repository-relative CMake source directory, using '.' for the Git root."),
    AfterValidator(_source_directory)]


class MissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    @field_validator("*", check_fields=False)
    @classmethod
    def unicode_scalars(cls, value):
        if isinstance(value, str):
            value.encode("utf-8", errors="strict")
        return value


class PreviewMission(MissionRequest):
    repository_path: str = Field(min_length=1, max_length=4096)
    cmake_source_dir: CMakeSourceDir | None = None
    base_ref: str = Field(default="HEAD", min_length=1, max_length=256)
    baseline_paths: list[str] = Field(default_factory=list, max_length=1000)
    configure_preset: str | None = Field(default=None, min_length=1, max_length=256)
    build_preset: str | None = Field(default=None, min_length=1, max_length=256)
    test_preset: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("baseline_paths")
    @classmethod
    def baseline_selection(cls, value):
        for path in value:
            path.encode("utf-8", errors="strict")
        if len(value) != len(set(value)) or any(not path or len(path)>4096 or "\x00" in path for path in value):
            raise ValueError("Select distinct bounded baseline paths")
        return value

    @field_validator("repository_path")
    @classmethod
    def local_absolute_path(cls, value):
        return CreateMission.local_absolute_path(value)

    @field_validator("base_ref")
    @classmethod
    def bounded_git_ref(cls, value):
        return CreateMission.bounded_git_ref(value)


class ProjectInitialization(BaseModel):
    target_path: str
    original_branch: str | None
    preserved_files: list[str]
    operations: list[Literal["git_init", "empty_commit"]]
    kind: Literal["directory", "unborn", "starter", "existing"]


class MissionSourcePreview(BaseModel):
    preview_token: MissionHash | None
    cmake_source_dir: CMakeSourceDir | None
    cmake_source_candidates: list[CMakeSourceDir]
    base_commit: str
    source_head: str
    baseline_paths: list[str]
    changed_files: list[str]
    patch: str
    build: dict[str, Any] | None
    initialization: ProjectInitialization | None = None


class CreateMission(MissionRequest):
    repository_path: str = Field(min_length=1, max_length=4096)
    cmake_source_dir: CMakeSourceDir | None = None
    request: str = Field(min_length=1, max_length=8192)
    task_type: MissionTaskType = "auto"
    orchestration_mode: Literal["multi_agent"] = "multi_agent"
    base_ref: str = Field(default="HEAD", min_length=1, max_length=256)
    toolchain_profile: str = Field(default="auto", pattern=r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$", max_length=128)
    language: str = Field(default="zh-CN", pattern=r"^[a-z]{2,3}(?:-[A-Z]{2})?$", max_length=12)
    mcp_server_ids: list[MissionID] = Field(default_factory=list, max_length=4)
    use_rag: bool = False
    selected_skills: list[SelectedSkill] = Field(default_factory=list, max_length=MISSION_SKILL_SELECTION_LIMIT,
        description="Exact reviewed versions to freeze. Omit for a mission without skill guidance.")
    baseline_paths: list[str] = Field(default_factory=list, max_length=1000)
    preview_token: MissionHash | None = None
    baseline_confirmed: bool = False
    initialization_confirmed: bool = False
    configure_preset: str | None = Field(default=None, min_length=1, max_length=256)
    build_preset: str | None = Field(default=None, min_length=1, max_length=256)
    test_preset: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("baseline_paths")
    @classmethod
    def baseline_selection(cls, value):
        return PreviewMission.baseline_selection(value)

    @field_validator("mcp_server_ids")
    @classmethod
    def unique_mcp_servers(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("MCP server selection contains duplicates")
        return value

    @field_validator("selected_skills")
    @classmethod
    def unique_skills(cls, value):
        if len({skill.skill_id for skill in value}) != len(value):
            raise ValueError("Select each skill ID at most once")
        return value

    @field_validator("repository_path")
    @classmethod
    def local_absolute_path(cls, value):
        windows = PureWindowsPath(value)
        if (not (windows.is_absolute() or PurePosixPath(value).is_absolute())
                or value.startswith(("\\\\", "//"))
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
                or ":" in value[len(windows.drive):]
                or any(part in {".", ".."} for part in value.replace("\\", "/").split("/"))):
            raise ValueError("Repository must be a local absolute path")
        return value

    @field_validator("request")
    @classmethod
    def nonblank_request(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("Request must be nonblank and contain no NUL")
        return value

    @field_validator("base_ref")
    @classmethod
    def bounded_git_ref(cls, value):
        if (not value.strip() or value.startswith("-")
                or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
                or any(char in value for char in ("\x00", "\\", ":"))):
            raise ValueError("Invalid base ref")
        return value


class SkillRecommendationRequest(MissionRequest):
    description: str = Field(min_length=1, max_length=8192)
    task_type: MissionTaskType = Field(default="auto", description="Auto leaves the task type unspecified.")
    project_tags: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=32, description="Known project tags. Omit when unknown.")

    @field_validator("description")
    @classmethod
    def nonblank_description(cls, value):
        return CreateMission.nonblank_request(value)

    @field_validator("project_tags")
    @classmethod
    def valid_tags(cls, tags):
        for tag in tags:
            tag.encode("utf-8", errors="strict")
            if not tag.strip() or "\x00" in tag:
                raise ValueError("Project tags must be nonblank and contain no NUL")
        return tags


class SkillRecommendation(BaseModel):
    skill_id: str
    version: int = Field(ge=1)
    content_sha256: MissionHash
    name: str
    summary: str
    reasons: list[str] = Field(min_length=1)


class SkillRecommendations(BaseModel):
    recommendations: list[SkillRecommendation] = Field(max_length=3)


SkillRequestID = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]


class CreateSkillDraft(MissionRequest):
    generation_mode: Literal["manual", "model"] = Field(
        default="manual", description="Choose model explicitly to start one asynchronous generation attempt.")
    developer_note: str = Field(default="", max_length=4096, description="Private developer observation.")
    request_id: SkillRequestID | None = Field(default=None, description="Reuse this ID when retrying creation.")


class RegenerateSkillDraft(MissionRequest):
    """Start another attempt for an open Mission draft at its current editor revision."""

    expected_revision: MissionRevision
    request_id: SkillRequestID


class CancelSkillGeneration(MissionRequest):
    """The URL identifies the exact attempt to stop."""


class SaveSkillDraft(MissionRequest):
    """Send one or more edited fields. Omitted fields retain their stored values."""

    model_config = ConfigDict(json_schema_extra={"minProperties": 2})
    expected_revision: MissionRevision
    name: str = Field(default="", max_length=128)
    content: SkillDraftContent = Field(default_factory=SkillDraftContent, description="Complete replacement of the editable guidance.")
    developer_note: str = Field(default="", max_length=4096)
    pending_inference: str = Field(default="", max_length=4096)
    edited_lesson: EditedLesson | None = Field(default=None, description="Private revision of the cited suggestion.")

    @model_validator(mode="after")
    def require_edit(self):
        if self.model_fields_set == {"expected_revision"}:
            raise ValueError("Include at least one editable field")
        return self


class PublishLocalSkill(MissionRequest):
    """Approve the exact saved draft revision. A retry must reuse the request ID and revision."""

    expected_revision: MissionRevision
    request_id: SkillRequestID


class CreateSkillRevisionDraft(MissionRequest):
    version: MissionRevision
    request_id: SkillRequestID


class DisableSkill(MissionRequest):
    expected_revision: MissionRevision
    enabled: Literal[False]

    @field_validator("enabled", mode="before")
    @classmethod
    def require_boolean_false(cls, value):
        if value is not False:
            raise ValueError("Set enabled to false to disable a skill")
        return value


class SkillDraftPage(BaseModel):
    drafts: list[SkillDraft] = Field(max_length=100)
    next_offset: int | None = Field(ge=0)


class SkillListItem(SkillIdentity):
    name: str = Field(min_length=1, max_length=128)


class SkillPage(BaseModel):
    skills: list[SkillListItem] = Field(max_length=100)
    next_offset: int | None = Field(ge=0)


class SkillInjection(SelectedSkill):
    node_id: Literal[SkillStage, "analyze_task"]
    attempt: int = Field(ge=1)


class MissionSkills(BaseModel):
    task_id: MissionID
    selected_skills: list[SelectedSkill] = Field(max_length=FROZEN_SKILL_SELECTION_LIMIT)
    injections: list[SkillInjection]


class MissionControl(MissionRequest):
    expected_revision: MissionRevision


class MissionApproval(MissionControl):
    approval_type: Literal["execution", "scope_expansion"] = "execution"
    task_spec_hash: MissionHash
    plan_hash: MissionHash
    scope_hash: MissionHash
    decision: Literal["approved", "rejected"]


class MissionRetry(MissionControl):
    node_id: MissionNodeID | None = None


class MissionResume(MissionControl):
    recovery_token: MissionHash | None = None


class MissionDelivery(MissionControl):
    """For an interrupted squash, use recover to inspect the recorded target branch.

    Confirm a completed or restored outcome with the returned token and revision.
    A manual_inspection preview includes the reason for further inspection.
    """

    mode: Literal["preview", "squash", "keep_branch", "patch", "bundle", "abandon", "recover"] = "preview"
    token: MissionHash | None = None
    target_branch: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("target_branch")
    @classmethod
    def branch_name(cls, value):
        if value is not None and (value.startswith("-") or any(char.isspace() or ord(char) < 32 for char in value)):
            raise ValueError("Invalid target branch")
        return value


class MissionError(BaseModel):
    code: str
    message: str
    details: list[dict[str, Any]] = Field(default_factory=list)
    task_id: str | None = None


class MissionErrorResponse(BaseModel):
    error: MissionError


class MissionReview(BaseModel):
    task_id: str
    revision: int
    task_spec_artifact_id: str
    task_spec_hash: MissionHash
    plan_artifact_id: str
    plan_hash: MissionHash
    scope_hash: MissionHash
    review_hash: MissionHash


class MissionResponse(BaseModel):
    task_id: str
    status: str
    current_revision: int
    graph_id: str
    graph_version: int
    created_at: str
    updated_at: str
    finished_at: str | None
    repository_path: str
    request: str
    task_type: str
    orchestration_mode: str
    base_ref: str
    toolchain_profile: str
    review: MissionReview | None
    last_event_id: str | None
    recovery_required: bool
    source_baseline: dict[str, Any] | None = None
    build_selection: dict[str, Any] | None = None
    project_context: ProjectContext | None = None
    use_rag: bool = False
    mcp_server_ids: list[str] = Field(default_factory=list)
    tool_context: dict[str, Any] = Field(default_factory=dict)


class MissionNode(BaseModel):
    node_id: str
    node_type: str
    status: str
    attempt: int
    result: dict[str, Any] | None
    pending_action: Literal["execution", "scope_expansion"] | None = Field(
        default=None, description="Approval available for this node attempt at the graph response's current_revision. "
                                  "Null means no pending approval. Older services may omit this field.")
    retry_actions: list[Literal["retry", "resume"]] | MISSING = Field(
        default=MISSING, json_schema_extra={"uniqueItems": True},
        description="Retry or recovery actions offered for this node at the graph's current_revision. "
                    "An empty array means no action is available. Older services may omit this field.")

    @field_validator("retry_actions")
    @classmethod
    def distinct_retry_actions(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Retry actions must be distinct")
        return value


class MissionSummary(BaseModel):
    task_id: str
    status: str
    current_revision: int
    created_at: str
    updated_at: str
    finished_at: str | None
    repository_path: str
    request: str
    task_type: str
    orchestration_mode: str
    recovery_required: bool


class MissionPage(BaseModel):
    items: list[MissionSummary]
    total: int
    next_cursor: str | None


class MissionDeleted(BaseModel):
    task_id: MissionID
    deleted: Literal[True]


class MissionGraph(BaseModel):
    task_id: str
    graph_id: str
    graph_version: int
    definition_hash: str
    status: str
    current_revision: int
    nodes: list[MissionNode]
    definition: dict[str, Any]


class MissionArtifacts(BaseModel):
    task_id: str
    items: list[dict[str, Any]]


class MissionDiff(BaseModel):
    task_id: str
    patch: str
    change_sets: list[dict[str, Any]]


MissionChangeScope = Literal["task", "node"]
MissionChangeType = Literal["added", "modified", "deleted"]


class MissionChangeQuery(BaseModel):
    scope: MissionChangeScope = Field(default="task", description=(
        "Task compares the frozen baseline, including selected uncommitted edits, with the current candidate. "
        "Node compares one implementation or repair attempt with its own input. "
        "A delivery attempt compares its published candidate with the frozen baseline."))
    node_id: MissionNodeID | None = Field(default=None, description="Required for node scope only.")
    attempt: int | None = Field(default=None, ge=1, le=2**63 - 1, description="Required for node scope only.")

    @model_validator(mode="after")
    def select_attempt(self):
        if self.scope == "node":
            if self.node_id is None or self.attempt is None:
                raise ValueError("Select a node and attempt")
        elif self.node_id is not None or self.attempt is not None:
            raise ValueError("Node and attempt apply only to node scope")
        return self


class MissionChangeFileQuery(MissionChangeQuery):
    path: str = Field(min_length=1, max_length=1024, description="Exact path from the selected change list.")
    comparison_id: str = Field(min_length=1, max_length=256, description="Opaque version from the selected change list.")


class MissionChangeDecision(MissionRequest):
    action: Literal["keep", "undo"]
    path: str | None = Field(default=None, min_length=1, max_length=1024)
    version_id: MissionHash | None = None
    candidate_id: MissionHash | None = None

    @model_validator(mode="after")
    def bind_selection(self):
        if self.path is None:
            if self.candidate_id is None or self.version_id is not None:
                raise ValueError("Select the displayed candidate")
        elif self.version_id is None or self.candidate_id is not None:
            raise ValueError("Select the displayed file version")
        return self


class MissionCandidateSelection(MissionRequest):
    candidate_id: MissionHash


class MissionSelectionFeedback(MissionCandidateSelection):
    """Right-hand source coordinates. Lines are one-based, columns count UTF-16
    code units from zero and the end position is exclusive.
    """
    version_id: MissionHash
    path: str = Field(min_length=1, max_length=1024)
    start_line: int = Field(ge=1)
    start_column: int = Field(ge=0)
    end_line: int = Field(ge=1)
    end_column: int = Field(ge=0)
    requirement: str = Field(min_length=1, max_length=8192, pattern=r"\S")


class MissionSelectionRecord(MissionSelectionFeedback):
    task_id: MissionID
    number: int
    selected_text: str


class MissionChangedFile(BaseModel):
    path: str
    change_type: MissionChangeType
    before_sha256: MissionHash | None
    after_sha256: MissionHash | None
    version_id: MissionHash
    kept: bool


class MissionChangeFiles(BaseModel):
    task_id: MissionID
    scope: MissionChangeScope
    node_id: MissionNodeID | None
    attempt: int | None
    comparison_id: str
    candidate_id: MissionHash
    can_keep: bool
    can_undo: bool
    can_revise: bool
    pending_scope_node: MissionNodeID | None
    feedback_history: list[MissionSelectionRecord]
    undo_busy: bool
    undo_pending: bool
    bundle_id: MissionID | None = None
    candidate_status: Literal["original", "applying", "validating", "failed", "ready", "empty", "interrupted",
                              "editing", "awaiting_scope", "edit_failed"]
    empty_candidate: bool
    files: list[MissionChangedFile]


class MissionFileVersion(BaseModel):
    exists: bool = Field(description="An existing empty file has an empty text string when available. An absent file has null text and hash.")
    sha256: MissionHash | None
    text: str | None = Field(description="Exact UTF-8 text, including the final newline if present. Null for an absent or unavailable version.")


class MissionChangeDetail(BaseModel):
    path: str
    change_type: MissionChangeType
    comparison_id: str
    availability: Literal["full", "historical_patch_only"] = Field(description=(
        "Full provides verified text for every existing side. For historical_patch_only, "
        "display the recorded unified_diff without treating unavailable text as an empty file."))
    before: MissionFileVersion
    after: MissionFileVersion
    unified_diff: str | None = Field(description="Recorded patch when the historical full text cannot be verified.")


class MissionScopeFile(BaseModel):
    path: str
    reason: str
    plan_step_id: str
    acceptance_criteria_ids: list[str]


class MissionScopeExpansion(BaseModel):
    """Latest writer request, including partial work and the terms of a replay.

    Submit its revision and proposed hashes to /approvals with scope_expansion.
    """

    task_id: str
    revision: MissionRevision
    node_id: MissionNodeID
    attempt: int
    status: Literal["pending", "approved", "rejected"]
    files: list[MissionScopeFile]
    previous_max_changed_files: int
    max_changed_files: int
    task_spec_artifact_id: str
    task_spec_hash: MissionHash
    plan_artifact_id: str
    plan_hash: MissionHash
    scope_hash: MissionHash
    checkpoint_id: str
    partial_change_set_artifact_id: str | None
    partial_patch: str
    replay_behavior: str


class MissionValidation(MissionArtifacts):
    latest: dict[str, Any] | None


class MissionRecoveryResponse(BaseModel):
    mission: MissionResponse
    recovery: dict[str, Any] | None


class MissionDeliveryResponse(BaseModel):
    mission: MissionResponse
    delivery: dict[str, Any]
