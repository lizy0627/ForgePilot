"""Only a frozen, approved empty source baseline skips pre-write CMake."""
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from uuid import uuid4

import pytest

from forgepilot.agents.project_context import ProjectContext
from forgepilot.artifacts.canonical import content_sha256
from forgepilot.artifacts.models import TaskSpec
from forgepilot.build_process import CommandResult
from forgepilot.errors import ForgePilotError
from forgepilot.toolchain import ToolchainProfile
from forgepilot.validation import ValidationService
from forgepilot.workspace_manager import WorkspaceManager
import test_validation_service
from test_workspace_manager import git


validator_case = test_validation_service.validator_case


@pytest.fixture
def empty_baseline(tmp_path, git_exe):
    source = tmp_path / "source"
    source.mkdir()
    git(git_exe, source, "init", "-q", "-b", "main")
    git(git_exe, source, "config", "user.name", "Fixture")
    git(git_exe, source, "config", "user.email", "fixture@example.invalid")
    git(git_exe, source, "commit", "-q", "--allow-empty", "-m", "empty baseline")
    manager = WorkspaceManager(tmp_path / "workspace", git_executable=git_exe)
    task = uuid4().hex[:12]
    record = manager.create(source, task)
    initial = manager.inspect_task(task)
    context = ProjectContext(mode="bootstrap", base_commit=initial.head_commit, initial_file_count=0)
    manager.approve_plan(task, approved=True, expected=initial)
    approved = manager.checkpoint_commit(task, kind="plan_approved", expected=manager.inspect_task(task))
    checkpoint = SimpleNamespace(checkpoint_type="plan_approved", task_id=task,
        workspace_id=approved.workspace_id, head_commit=approved.head_commit,
        file_hashes=approved.file_hashes, data_sha256=content_sha256({
            "head": approved.head_commit, "files": dict(approved.file_hashes)}))
    profile = ToolchainProfile(shutil.which("cmake"), shutil.which("ctest"))
    calls = []

    async def process(argv, cwd, **kwargs):
        calls.append(argv)
        return CommandResult(argv, str(cwd), 1, "No CMakeLists.txt", "", 1, "failed")

    build = tmp_path / "validation"
    validator = ValidationService(manager, profile, build_root=build, oracle=None, process_runner=process)
    spec = TaskSpec.model_validate({
        "task_type": "feature", "title": "Initialize project", "objective": "Create a tested project",
        "repository": {"base_ref": "HEAD", "toolchain_profile": profile.profile_id},
        "problem": {"observed_behavior": "Empty project", "expected_behavior": "Builds and passes tests",
                    "reproduction_steps": []},
        "acceptance_criteria": [{"id": "AC-1", "description": "CTest passes", "verification": "ctest"}],
        "allowed_scope": {"path_patterns": ["src/**", "tests/**", "CMakeLists.txt"], "max_changed_files": 4},
        "risk_level": "low",
    })
    return SimpleNamespace(manager=manager, task=task, root=Path(record["worktree_path"]),
        build=build, validator=validator, spec=spec, context=context, checkpoint=checkpoint, calls=calls)


@pytest.mark.asyncio
async def test_approved_empty_capture_skips_processes_and_survives_restart(empty_baseline):
    case = empty_baseline
    assert case.context.base_commit != case.checkpoint.head_commit  # Approval is a new Git checkpoint.
    baseline = await case.validator.capture(case.task, case.spec, require_oracle=False,
        approval_checkpoint=case.checkpoint, project_context=case.context)
    assert baseline["test_files"] == baseline["ctest_names"] == baseline["registrations"] == []
    assert baseline["test_count"] == 0 and baseline["ctest_inventory_source"] == "ctest"
    raw = json.loads(case.validator.guard.read(case.task + "/integrity.json"))
    assert raw["file_hashes"] == raw["files"] == {}
    assert raw["approval_checkpoint_hash"] == case.checkpoint.data_sha256
    assert raw["project_context_sha256"] == content_sha256(case.context)
    restarted = ValidationService(case.manager, case.validator.profile, build_root=case.build,
                                  oracle=None, process_runner=case.validator.process_runner)
    assert await restarted.capture(case.task, case.spec, require_oracle=False,
        approval_checkpoint=case.checkpoint, project_context=case.context) == baseline
    assert case.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["missing_approval", "approval_type", "approval_task", "approval_workspace", "base_commit"])
async def test_bootstrap_requires_the_approved_empty_source_identity(empty_baseline, invalid):
    case = empty_baseline
    checkpoint, context = case.checkpoint, case.context
    if invalid == "missing_approval":
        checkpoint = None
    elif invalid.startswith("approval_"):
        field = {"approval_type": "checkpoint_type", "approval_task": "task_id",
                 "approval_workspace": "workspace_id"}[invalid]
        checkpoint = SimpleNamespace(**{**vars(checkpoint), field: "different"})
    else:
        context = context.model_copy(update={"base_commit": "0" * 40})
    with pytest.raises(ForgePilotError, match="approved empty source baseline"):
        await case.validator.capture(case.task, case.spec, require_oracle=False,
            approval_checkpoint=checkpoint, project_context=context)
    assert case.calls == []
    assert not case.validator.guard.path(case.task + "/integrity.json", missing=True).exists()


@pytest.mark.asyncio
async def test_missing_cmake_does_not_infer_bootstrap(empty_baseline):
    case = empty_baseline
    with pytest.raises(ForgePilotError, match="CMake/CTest inventory"):
        await case.validator.capture(case.task, case.spec, require_oracle=False,
                                     approval_checkpoint=case.checkpoint)
    assert len(case.calls) == 1
    assert "--show-only=json-v1" not in case.calls[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [{"mode": "bootstrap"},
    {"mode": "bootstrap", "base_commit": "0" * 40, "initial_file_count": False}])
async def test_partial_or_boolean_bootstrap_context_is_rejected(empty_baseline, value):
    case = empty_baseline
    with pytest.raises(ForgePilotError, match="Frozen project context is invalid"):
        await case.validator.capture(case.task, case.spec, require_oracle=False,
            approval_checkpoint=case.checkpoint, project_context=value)
    assert case.calls == []


@pytest.mark.asyncio
async def test_existing_project_keeps_configure_then_inventory(validator_case):
    _, task, _, validator, spec, _, _ = validator_case
    calls = []

    async def process(argv, cwd, **kwargs):
        inventory = "--show-only=json-v1" in argv
        calls.append("inventory" if inventory else "configure")
        output = json.dumps({"tests": [{"name": "public"}]}) if inventory else ""
        return CommandResult(argv, str(cwd), 0, output, "", 1, "succeeded")

    validator.process_runner = process
    assert (await validator.capture(task, spec))["test_count"] == 1
    assert calls == ["configure", "inventory"]


@pytest.mark.asyncio
async def test_existing_project_cannot_select_empty_baseline(validator_case):
    manager, task, _, validator, spec, _, _ = validator_case
    snapshot = manager.inspect_task(task)
    checkpoint = SimpleNamespace(checkpoint_type="plan_approved", task_id=task,
        workspace_id=snapshot.workspace_id, head_commit=snapshot.head_commit,
        file_hashes=snapshot.file_hashes, data_sha256="0" * 64)
    context = ProjectContext(mode="bootstrap", base_commit=manager.record(task)["base_ref"], initial_file_count=0)
    with pytest.raises(ForgePilotError, match="approved empty source baseline"):
        await validator.capture(task, spec, approval_checkpoint=checkpoint, project_context=context)


@pytest.mark.asyncio
async def test_empty_saved_baseline_accepts_new_tests_after_restart_and_repairs(empty_baseline):
    case = empty_baseline
    await case.validator.capture(case.task, case.spec, require_oracle=False,
        approval_checkpoint=case.checkpoint, project_context=case.context)
    with case.manager.writer(case.task, expected=case.manager.inspect_task(case.task)) as root:
        (root / "src").mkdir()
        (root / "tests").mkdir()
        (root / "src/value.cpp").write_text("int value() { return 0; }\n")
        (root / "tests/value_test.cpp").write_text("int main() { return 0; }\n")
        (root / "CMakeLists.txt").write_text("enable_testing()\nadd_test(NAME value COMMAND value_test)\n")
    case.manager.checkpoint_commit(case.task, kind="implementation", expected=case.manager.inspect_task(case.task))
    restarted = ValidationService(case.manager, case.validator.profile, build_root=case.build, oracle=None)
    record = case.manager.record(case.task)
    monitor = restarted._load_baseline(case.task, record, case.spec, case.root)
    assert monitor.verify(ctest_names=("value",))["status"] == "passed"
    assert monitor._baseline == {} and monitor.snapshot.test_count == 0
    # A repair changes newly added source bytes while retaining the original empty baseline.
    with case.manager.writer(case.task, expected=case.manager.inspect_task(case.task)) as root:
        (root / "src/value.cpp").write_text("int value() { return 1; }\n")
    case.manager.checkpoint_commit(case.task, kind="repair", repair_round=1,
                                   expected=case.manager.inspect_task(case.task))
    assert restarted._load_baseline(case.task, record, case.spec, case.root).verify(
        ctest_names=("value",))["status"] == "passed"
    raw = json.loads(restarted.guard.read(case.task + "/integrity.json"))
    assert raw["file_hashes"] == raw["files"] == {}


@pytest.mark.asyncio
async def test_saved_bootstrap_baseline_cannot_drop_frozen_context(empty_baseline):
    case = empty_baseline
    await case.validator.capture(case.task, case.spec, require_oracle=False,
        approval_checkpoint=case.checkpoint, project_context=case.context)
    with pytest.raises(ForgePilotError, match="project context differs"):
        await case.validator.capture(case.task, case.spec, require_oracle=False,
                                     approval_checkpoint=case.checkpoint)
    assert case.calls == []
