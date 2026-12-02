"""Workbench review and controls for repairing a failed project build baseline."""
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..api_v2_models import MissionControl, MissionErrorResponse, MissionHash, MissionID, MissionRevision


class ProposeBuildRepair(MissionControl):
    action: Literal["propose"]


class DecideBuildRepair(MissionControl):
    action: Literal["approve", "reject", "resume", "continue"]
    plan_hash: MissionHash
    scope_hash: MissionHash


class BuildRepairCommand(BaseModel):
    model_config = ConfigDict(extra="allow")
    executed: bool
    output_summary: str
    phase: str | None = None
    executable: str | None = None
    args: list[str] = Field(default_factory=list)
    cwd: str | None = None
    exit_code: int | None = None
    log_artifact_id: MissionID | None = None
    stdout: str | None = None
    stderr: str | None = None


class BuildRepairTestProtection(BaseModel):
    model_config = ConfigDict(extra="allow")
    inventory_status: Literal["unavailable"]
    test_files: dict[str, MissionHash]
    static_names: list[str]
    dynamic: bool
    trusted_names: list[str]
    trusted_source: str | None
    reference_sha256: MissionHash | None = None


class BuildRepairEvidence(BaseModel):
    model_config = ConfigDict(extra="allow")
    phase: str
    repairable: bool
    summary: str
    command: BuildRepairCommand
    cmake_source_dir: str
    toolchain_profile: str
    relevant_file_hashes: dict[str, MissionHash]
    test_protection: BuildRepairTestProtection | None = None


class BuildRepairTests(BaseModel):
    names: list[str]
    passed: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(ge=0)


class BuildRepairResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    status: Literal["passed", "failed"]
    summary: str
    commands: list[BuildRepairCommand] = Field(default_factory=list)
    selection: dict[str, Any] | None = None
    tests: BuildRepairTests | None = None
    head_commit: str | None = Field(default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    approved_plan_hash: MissionHash | None = None
    patch_sha256: MissionHash | None = None
    patch_path: str | None = None


class BuildRepairDetails(BaseModel):
    task_id: MissionID
    revision: MissionRevision
    status: Literal["unavailable", "available", "pending", "running", "interrupted", "failed",
                    "rejected", "verified", "continued"]
    evidence: BuildRepairEvidence | None
    allowed_files: list[str]
    validation_steps: list[str]
    patch: str
    plan_hash: MissionHash | None
    scope_hash: MissionHash | None
    result: BuildRepairResult | None
    continued_task_id: MissionID | None

    @model_validator(mode="after")
    def review_evidence(self):
        if self.status == "pending":
            if (not self.evidence or not self.plan_hash or not self.scope_hash or not self.patch.strip()
                    or not self.validation_steps or not self.allowed_files
                    or not set(self.allowed_files).issubset(self.evidence.relevant_file_hashes)):
                raise ValueError("Pending repairs require a bound patch, file preimages and validation steps")
        if self.status in {"verified", "continued"}:
            result = self.result
            if (not result or result.status != "passed" or not result.head_commit or not result.patch_sha256
                    or not self.plan_hash or result.approved_plan_hash != self.plan_hash):
                raise ValueError("Verified repairs require a checkpoint and patch tied to the approved plan")
            phases = ["cmake_configure", "cmake_build", "ctest_inventory", "run_tests"]
            if ([cmd.phase for cmd in result.commands] != phases or
                    any(not cmd.executed or cmd.exit_code != 0 or not cmd.log_artifact_id for cmd in result.commands)):
                raise ValueError("Verified repairs require successful configure, build, inventory and CTest logs")
            tests = result.tests
            if not tests or not tests.names or tests.passed != len(tests.names) or tests.failed or tests.skipped:
                raise ValueError("Verified repairs require a nonempty passing test inventory")
        return self


def register_build_repair_routes(app, service):
    path = "/api/v2/missions/{task_id}/build-repair"
    errors = {status: {"model": MissionErrorResponse} for status in (403, 404, 409, 422, 503)}

    @app.get(path, response_model=BuildRepairDetails, responses=errors)
    def build_repair_details(task_id: MissionID):
        from ..missions.build_repair import detail
        return detail(service, task_id)

    @app.post(path, response_model=BuildRepairDetails, responses=errors)
    async def build_repair_control(task_id: MissionID, body: ProposeBuildRepair | DecideBuildRepair):
        from ..missions.build_repair import control
        return await control(service, task_id, **body.model_dump())
