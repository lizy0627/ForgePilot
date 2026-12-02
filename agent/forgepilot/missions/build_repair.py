"""Explicit, revision-bound repair of a broken source baseline in its own worktree."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from hashlib import sha256
import json
import logging
from pathlib import Path
from uuid import uuid4

from ..artifacts.canonical import canonical_json_bytes, content_sha256
from ..config_repair_validation import capture_failure, original_failure_at, verify_repair
from ..build_process import build_environment
from ..errors import ForgePilotError
from ..orchestration.models import FailureKind, NodeStatus
from ..presets import Presets
from ..repository import excluded
from ..workspace_safety import Guard
from .build_repair_plan import prepare_patch


STEPS = ("重新解析所选源码目录和构建预设", "核对文件差异、既有测试与登记",
         "在新目录执行 CMake configure、build", "采集 CTest 清单并与修前证据核对",
         "执行全部 CTest 并验证非空测试报告")


def _eligible(snapshot, metadata):
    return (snapshot.status is NodeStatus.RETRYABLE
            and metadata.get("build_selection") is not None
            and not metadata.get("locked_authorization_ref")
            and "locked" not in snapshot.graph_id
            and any(node.node_id == "baseline_capture" and node.status is NodeStatus.RETRYABLE
                    and node.result and node.result.failure_kind is FailureKind.BUILD_CONFIGURATION
                    for node in snapshot.nodes))


def _read(service, task_id):
    revision, receipt = service.store.missions.build_repair_receipt(task_id)
    if not receipt:
        return None, None
    digest = receipt["document_sha256"]
    guard = Guard(service.store.artifacts.root)
    raw = guard.read(f"{task_id}/build-repair/{digest}.json", max_bytes=16_777_216)
    if sha256(raw).hexdigest() != digest:
        raise ForgePilotError("checkpoint_integrity", "Build repair record has changed")
    state = json.loads(raw)
    if state["task_id"] != task_id or state["status"] != receipt["status"]:
        raise ForgePilotError("checkpoint_integrity", "Build repair receipt belongs to another decision")
    return revision, state


def _publish(service, state, revision, *, actor):
    task_id = state["task_id"]
    raw = canonical_json_bytes(state)
    digest = sha256(raw).hexdigest()
    folder = f"{task_id}/build-repair"
    guard = Guard(service.store.artifacts.root)
    guard.mkdir(folder)
    path = f"{folder}/{digest}.json"
    if not guard.path(path, missing=True).exists():
        guard.write(path, raw, overwrite=False)
    service.store.missions.publish_build_repair(task_id, revision, {
        "status": state["status"], "document_sha256": digest, "plan_hash": state.get("plan_hash"),
        "scope_hash": state.get("scope_hash"), "approval_revision": state.get("approval_revision"),
        "continued_task_id": state.get("continued_task_id")}, actor=actor)


def _visible_evidence(evidence):
    if evidence is None:
        return None
    files = evidence.get("pre_files", evidence.get("file_hashes", {}))
    fields = {k: v for k, v in evidence.items() if k not in {"pre_files", "file_hashes"}}
    relevant = evidence.get("allowed_files")
    if relevant is None:
        name = (Path(evidence["cmake_source_dir"]) / "CMakeLists.txt").as_posix()
        relevant = [path for path in files if path in (name, evidence.get("fault_path")) or (
            path.lower().endswith((".cmake", "/cmakelists.txt")) and path in evidence.get("summary", ""))]
    fields["relevant_file_hashes"] = {path: files[path] for path in relevant if path in files}
    return fields


def _current_diagnosis(service, task_id):
    active = service._services.get(task_id)
    root = service.store.artifacts.root / "mission-workspaces" / "validation"
    guard = active.validator.guard if active else Guard(root) if root.is_dir() else None
    failure = original_failure_at(guard, task_id) if guard else None
    if failure:
        fault = failure.get("fault_path")
        if fault and any(excluded(part) for part in Path(fault).parts):
            return {**failure, "repairable": False, "scope_reason": "诊断指向仅供主机读取的配置文件"}
        return failure
    return None


def detail(service, task_id):
    with service.store.missions.consistent_view():
        metadata = service._metadata(task_id)
        snapshot = service.graphs.snapshot(task_id)
        published_revision, state = _read(service, task_id)
    eligible = _eligible(snapshot, metadata)
    state = state or {}
    if state.get("status") == "pending" and published_revision != snapshot.revision:
        # The old receipt remains auditable. Project the current attempt in
        # full so its diagnostic and availability refer to the same failure.
        state = {}
    evidence = state.get("evidence")
    if not evidence and eligible:
        evidence = _current_diagnosis(service, task_id)
    status = state.get("status", "available" if eligible and evidence else "unavailable")
    if evidence and not evidence["repairable"] and status == "available":
        status = "unavailable"
    if status == "running" and task_id not in service._running:
        status = "interrupted"
    if not eligible and status not in {"continued", "rejected", "failed"}:
        status = "unavailable"
    return {"task_id": task_id, "revision": snapshot.revision, "status": status,
            "evidence": _visible_evidence(evidence), "allowed_files": state.get("allowed_files", []),
            "validation_steps": state.get("validation_steps", []), "patch": state.get("patch", ""),
            "plan_hash": state.get("plan_hash"), "scope_hash": state.get("scope_hash"),
            "result": state.get("result"), "continued_task_id": state.get("continued_task_id")}


def _binding(service, task_id):
    run = service.store.missions.get_graph_run(task_id)
    spec = service.store.artifacts.get(run["task_spec_artifact_id"])
    plan = service.store.artifacts.get(run["plan_artifact_id"])
    node = next(node for node in service.graphs.snapshot(task_id).nodes if node.node_id == "baseline_capture")
    return {"definition_hash": run["definition_hash"], "baseline_attempt": node.attempt, "task_spec_id": spec.artifact_id,
            "task_spec_hash": spec.content_sha256, "plan_id": plan.artifact_id,
            "plan_hash": plan.content_sha256, "scope_hash": run["scope_hash"]}, spec


async def _discard_draft(service, workspace, state):
    """Release an unapproved proposal only while its worktree still has the original bytes."""
    repair_id = state["repair_id"]
    try:
        snapshot = await asyncio.to_thread(workspace.inspect_task, repair_id)
        if (snapshot.head_commit == state["evidence"]["pre_head"]
                and dict(snapshot.file_hashes) == state["evidence"]["pre_files"]):
            await service._git_operation(workspace.cleanup, repair_id, approved=True, expected=snapshot)
    except (ForgePilotError, OSError):
        logging.getLogger(__name__).warning("Unable to remove a superseded configuration proposal worktree: %s", repair_id)


async def _prepare(service, task_id, revision, metadata, workflow):
    binding, spec = _binding(service, task_id)
    failure = _current_diagnosis(service, task_id)
    if not failure or not failure["repairable"]:
        raise ForgePilotError("invalid_state", "No repairable configuration failure was captured")
    original = workflow.validator._workspace_check(task_id)
    config = service._build_config(metadata)
    if metadata.get("frozen_build_config") != asdict(config):
        raise ForgePilotError("build_selection_changed", "Repair requires the original trusted build configuration")
    repair_id = str(uuid4())
    workspace = workflow.workspace
    record = await service._git_operation(workspace.create, metadata["repository_path"], repair_id,
                                          base_ref=original.head_commit)
    keep = False
    try:
        evidence = await capture_failure(workflow.validator, repair_id, config, metadata["cmake_source_dir"],
            original_task_id=task_id, preset_error=(metadata.get("build_selection") or {}).get("error"))
        if evidence["pre_files"] != dict(original.file_hashes):
            raise ForgePilotError("baseline_changed", "Failed source and repair workspace have different bytes")
        state = {"task_id": task_id, "repair_id": repair_id, "binding": binding, "proposal_revision": revision,
                 "evidence": evidence, "allowed_files": [], "validation_steps": list(STEPS),
                 "patch": "", "status": "unavailable"}
        if evidence["repairable"] and evidence["allowed_files"]:
            replacements, patch = await prepare_patch(workflow, spec.content, evidence, record)
            paths = sorted(replacements)
            # Bind the exact bytes, manifest, original grant, task revision and verification plan.
            scope_hash = content_sha256({p: evidence["pre_files"][p] for p in paths})
            state.update(replacements=replacements, patch=patch, allowed_files=paths, scope_hash=scope_hash,
                         status="pending")
            state["plan_hash"] = content_sha256(state)
        _publish(service, state, revision, actor="user")
        keep = state["status"] == "pending"
    finally:
        if not keep:
            initial = await asyncio.to_thread(workspace.inspect_task, repair_id)
            await service._git_operation(workspace.cleanup, repair_id, approved=True, expected=initial)


async def _execute(service, workflow, metadata, state, revision, *, resume):
    evidence = state["evidence"]
    try:
        config = service._build_config(metadata)
        if content_sha256(asdict(config)) != evidence["build_config_sha256"]:
            raise ForgePilotError("build_selection_changed", "Configured tools differ from the approved repair plan")
        workspace, repair_id = workflow.workspace, state["repair_id"]
        checkpoint_id = "config-" + state["plan_hash"]
        checkpoint = await service._git_operation(workspace.apply_build_repair, repair_id,
            base_head=evidence["pre_head"], base_files=evidence["pre_files"], replacements=state["replacements"],
            checkpoint_id=checkpoint_id, resume=resume)
        result = await verify_repair(workflow.validator, repair_id, config,
                                     {**evidence, "allowed_files": state["allowed_files"]})
        if result["status"] == "passed":
            await asyncio.to_thread(workspace.verify_checkpoint, workspace.record(repair_id), checkpoint_id,
                                    checkpoint.head_commit, checkpoint.file_hashes)
            await asyncio.to_thread(workspace.mark_validated, repair_id, expected=checkpoint)
            delivery = await asyncio.to_thread(workspace.export_validated_patch, repair_id)
            result.update(patch_sha256=delivery["sha256"], patch_path=delivery["path"],
                          checkpoint_id=checkpoint_id, approved_plan_hash=state["plan_hash"])
        status = "verified" if result["status"] == "passed" else "failed"
    except asyncio.CancelledError:
        # Startup projects an unfinished approved receipt as interrupted.
        raise
    except (ForgePilotError, OSError, ValueError) as exc:
        result = {"status": "failed", "summary": service.store.redactor.text(str(exc))[:2048]}
        status = "failed"
    except Exception as exc:
        logging.getLogger(__name__).error("Configuration repair verification failed (%s)", type(exc).__name__)
        result = {"status": "failed", "summary": "Configuration repair could not finish verification"}
        status = "failed"
    _publish(service, {**state, "status": status, "result": result}, revision, actor="workspace-manager")


async def _continue(service, task_id, metadata, workflow, state, revision):
    child = service.store.missions.build_repair_successor(task_id, state["plan_hash"])
    if child is None:
        result, workspace = state["result"], workflow.workspace
        repair_id = state["repair_id"]
        snapshot = await asyncio.to_thread(workspace.inspect_task, repair_id)
        if snapshot.head_commit != result["head_commit"]:
            raise ForgePilotError("workspace_changed", "Verified configuration checkpoint changed")
        workspace.verify_checkpoint(workspace.record(repair_id), result["checkpoint_id"],
                                    snapshot.head_commit, snapshot.file_hashes)
        keys = ("repository_path", "request", "task_type", "toolchain_profile", "language", "orchestration_mode",
                "use_rag", "mcp_server_ids", "selected_skills", "cmake_source_dir",
                "configure_preset", "build_preset", "test_preset")
        fields = {key: metadata[key] for key in keys if key in metadata}
        fields.update(base_ref=snapshot.head_commit, baseline_paths=[], build_repair_parent=task_id,
                      build_repair_plan_hash=state["plan_hash"])
        config = service._build_config(fields)
        verified_root = Path(workspace.record(repair_id)["worktree_path"])
        resolved = Presets(verified_root, build_environment(), cmake_source_dir=fields["cmake_source_dir"]).resolve_mission(config)
        if content_sha256(workflow.validator.redactor.data(resolved.to_dict())) != content_sha256(result["selection"]):
            raise ForgePilotError("build_selection_changed", "Verified configuration or toolchain changed")
        preview = await service._preview(fields)
        # The same immutable preset files may expand sourceDir into different
        # absolute paths in the successor. The new preview resolves those paths.
        selection = preview.get("build") or {}
        if (not preview["preview_token"] or preview["base_commit"] != snapshot.head_commit
                or any(content_sha256(selection.get(key)) != content_sha256(resolved.to_dict().get(key))
                       for key in ("source", "cmake_source_dir", "trusted_config_sha256", "tool_files",
                                   "configure_preset", "build_preset", "test_preset", "preset_files"))):
            if preview.get("preview_token"):
                await service._discard_preview(preview["preview_token"])
            raise ForgePilotError("build_selection_changed", "Actual build selection differs from verified configuration")
        mission = await service._admit({**fields, "preview_token": preview["preview_token"]})
        child = mission["task_id"]
    _publish(service, {**state, "status": "continued", "continued_task_id": child}, revision, actor="user")


async def control(service, task_id, *, action, expected_revision, plan_hash=None, scope_hash=None):
    return await service.runtime.submit(service._execute_control(_control, service, task_id, action,
                                                                 expected_revision, plan_hash, scope_hash))


async def _control(service, task_id, action, revision, plan_hash, scope_hash):
    async with service._control(task_id):
        snapshot = service._check_revision(task_id, revision)
        metadata = service._metadata(task_id)
        if not _eligible(snapshot, metadata):
            raise ForgePilotError("invalid_state", "Build repair requires a failed nonempty baseline before implementation")
        service._idle(task_id)
        published_revision, state = _read(service, task_id)
        workflow = service._workflow(task_id)
        status = state["status"] if state else "available"
        if action == "propose" and status in {"available", "pending", "rejected", "failed", "unavailable"}:
            await _prepare(service, task_id, revision, metadata, workflow)
            if status == "pending":
                await _discard_draft(service, workflow.workspace, state)
            return detail(service, task_id)
        if not state or not plan_hash or (state.get("plan_hash"), state.get("scope_hash")) != (plan_hash, scope_hash):
            raise ForgePilotError("mission_approval_conflict", "Review the current configuration repair plan and exact scope")
        if state["binding"] != _binding(service, task_id)[0]:
            raise ForgePilotError("mission_approval_conflict", "The original task plan or scope changed")
        if action in {"approve", "reject"} and status == "pending":
            if published_revision != revision:
                raise ForgePilotError("mission_approval_conflict", "Proposal expired; prepare it against the current revision")
            if action == "reject":
                _publish(service, {**state, "status": "rejected"}, revision, actor="user")
                await _discard_draft(service, workflow.workspace, state)
                return detail(service, task_id)
        elif action == "continue" and status == "verified":
            await _continue(service, task_id, metadata, workflow, state, revision)
            return detail(service, task_id)
        elif action != "resume" or status != "running":
            raise ForgePilotError("invalid_state", "This configuration repair action is not available")
        expected = state["evidence"]
        original = workflow.validator._workspace_check(task_id)
        if original.head_commit != expected["pre_head"] or dict(original.file_hashes) != expected["pre_files"]:
            raise ForgePilotError("baseline_changed", "Original task files changed after the repair proposal")
        if action == "approve":
            prepared = workflow.validator._workspace_check(state["repair_id"])
            if (prepared.workspace_id != expected["workspace_id"] or prepared.head_commit != expected["pre_head"]
                    or dict(prepared.file_hashes) != expected["pre_files"]):
                raise ForgePilotError("baseline_changed", "Configuration repair workspace changed before approval")
        state = {**state, "status": "running", "approval_revision": state.get("approval_revision", revision)}
        _publish(service, state, revision, actor="user")
        service._launch(task_id, _execute(service, workflow, metadata, state, revision + 1, resume=action == "resume"))
        return detail(service, task_id)
