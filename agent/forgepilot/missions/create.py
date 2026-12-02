"""Create missions and manage the source previews used for admission."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
import re
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from ..agents.analysis import AnalysisRequest, validate_skill_bindings, validate_skill_routes
from ..agents.project_context import is_starter_path
from ..artifacts.canonical import content_sha256
from ..artifacts.models import DataPolicy, RepositorySpec
from ..errors import ForgePilotError
from ..mission_tools import MissionToolSelection
from ..orchestration.graph import validate_graph
from ..committed_preview import cmake_source_selection, committed_identity, inspect_committed
from ..skills.selection import require_selection_enabled
from ..start_state import StartState, confirm_start, inspect_start, resolve_start_build

if TYPE_CHECKING:
    from ..presets import BuildConfig, MissionBuildSelection
    from ..workspace_manager import WorkspaceManager


@dataclass(frozen=True)
class SourcePreview:
    task_id: str
    workspace: WorkspaceManager
    fields: dict[str, object]
    source_head: str
    base_commit: str
    file_hashes: dict[str, str | None]
    patch_sha256: str | None
    selection: MissionBuildSelection
    build_config: BuildConfig
    expires_at: float
    start: StartState | None
    identity: str | None


class MissionCreation:
    def _build_config(self, fields):
        from ..presets import BuildConfig
        from ..process import executable
        development = self._development_config()
        config = development.build_config if development else None
        preset_keys = ("configure_preset", "build_preset", "test_preset")
        config = config or BuildConfig(executable(None, "cmake"), executable(None, "ctest"),
            configuration=None if any(fields.get(key) for key in preset_keys) else "Debug")
        names = {key: fields.get(key) or getattr(config, key)
                 for key in preset_keys}
        if any(names.values()):
            # Explicit preset semantics replace the host's non-preset fallback flags.
            return replace(config, **names, generator=None, architecture=None, make_program=None)
        return config

    def _preview_workspace(self):
        from ..workspace_manager import WorkspaceManager
        configured = getattr(self.store, "workspace_backend", None)
        if isinstance(configured, WorkspaceManager):
            return configured
        development = self._development_config()
        return WorkspaceManager(self.store.artifacts.root / "mission-workspaces", artifacts=self.store.artifacts,
            git_executable=development.git_executable if development else None)

    @staticmethod
    def _preview_fields(fields):
        return {"repository_path": fields["repository_path"], "base_ref": fields.get("base_ref", "HEAD"),
            "baseline_paths": sorted(fields.get("baseline_paths", [])),
            "cmake_source_dir": fields.get("cmake_source_dir"),
            **{key: fields.get(key) for key in ("configure_preset", "build_preset", "test_preset")}}

    async def preview(self, **fields):
        return await self.runtime.submit(self._execute_control(self._preview, fields))

    async def _preview(self, fields):
        async with self._source_lock:
            for token, preview in tuple(self._previews.items()):
                if monotonic() >= preview.expires_at:
                    self._previews.pop(token)
            return await self._preview_locked(fields)

    async def _preview_locked(self, fields):
        if len(self._previews) >= 8:
            raise ForgePilotError("baseline_capacity", "Discard an unused source preview before creating another")
        fields = self._preview_fields(fields)
        workspace, task_id = self._preview_workspace(), str(uuid4())
        config = self._build_config(fields)
        start = await asyncio.to_thread(inspect_start, workspace, fields["repository_path"], fields["base_ref"])
        if start is not None and (not start.head or not fields["baseline_paths"]):
            if fields["baseline_paths"]:
                raise ForgePilotError("baseline_paths", "Preview the initial working files together before initialization")
            choices, directory = cmake_source_selection(start.file_hashes, {}, fields["cmake_source_dir"])
            result = {"base_commit": start.head, "source_head": start.head, "baseline_paths": [],
                "changed_files": [], "patch": "", "cmake_source_candidates": choices, "cmake_source_dir": directory,
                "initialization": start.public()}
            selection = None if directory is None else await asyncio.to_thread(
                resolve_start_build, workspace, start, task_id, directory, config)
            hashes, patch_sha, identity = start.file_hashes, None, None
        else:
            start = None
            result = await asyncio.to_thread(inspect_committed, workspace, {**fields, "_task_id": task_id}, config)
            identity = result.pop("identity")
            selection = result.pop("selection")
            hashes = result.pop("file_hashes")
            patch_sha = result.pop("patch_sha256")
            result["patch"] = self.store.redactor.text(result["patch"])
        if selection is None:
            return {**result, "preview_token": None, "build": None}
        token = UUID(task_id).hex + uuid4().hex
        self._previews[token] = SourcePreview(task_id, workspace, fields, result["source_head"], result["base_commit"],
            hashes, patch_sha, selection, config, monotonic() + 900, start, identity)
        return {**result, "preview_token": token, "build": selection.to_dict()}

    async def discard_preview(self, token):
        return await self.runtime.submit(self._execute_control(self._discard_preview, token))

    async def _discard_preview(self, token):
        async with self._source_lock:
            self._previews.pop(token, None)

    async def create(self, **fields):
        return await self.runtime.submit(self._execute_control(self._admit, fields))

    async def create_locked(self, task_spec, *, allow_locked_test_scope=False,
                            locked_authorization_ref=None, **fields):
        """Trusted in-process entry for a pre-registered TaskSpec.

        The HTTP CreateMission schema has no such field. A caller must bind the
        exact frozen content to the repository, toolchain, and task request.
        Editable named tests still require a separate plan-bound approval.
        """
        return await self.runtime.submit(self._execute_control(self._admit, fields, locked_task_spec=task_spec,
            allow_locked_test_scope=allow_locked_test_scope,
            locked_authorization_ref=locked_authorization_ref))

    async def _admit(self, fields, *, locked_task_spec=None, allow_locked_test_scope=False,
                     locked_authorization_ref=None):
        require_selection_enabled(self.store, fields.get("selected_skills"))
        token = fields.get("preview_token")
        async with self._source_lock if token else nullcontext():
            if token and not locked_task_spec and re.fullmatch(r"[0-9a-f]{64}", token):
                task_id = str(UUID(token[:32]))
                try:
                    previous = self._metadata(task_id)
                except ForgePilotError as exc:
                    if exc.code != "unknown_mission":
                        raise
                else:
                    if previous.get("creation_request_sha256") == content_sha256(fields):
                        return self.get(task_id)
                    raise ForgePilotError("baseline_changed", "The confirmed request changed; preview again")
            with self.capacity.admission("Mission capacity reached"):
                operation = asyncio.current_task()
                self._admissions.add(operation)
                try:
                    return await self._create(fields, locked_task_spec=locked_task_spec,
                        allow_locked_test_scope=allow_locked_test_scope,
                        locked_authorization_ref=locked_authorization_ref)
                finally:
                    self._admissions.discard(operation)

    @staticmethod
    async def _git_operation(operation, *args, **kwargs):
        worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            # A worktree process must settle before identity-checked cleanup.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            worker.result()
            raise

    async def _create(self, fields, *, locked_task_spec=None, allow_locked_test_scope=False,
                      locked_authorization_ref=None):
        if self._stopping or self.runtime.stopping:
            raise ForgePilotError("server_stopping", "Runtime is stopping")
        if fields["toolchain_profile"] not in {"auto", "cmake", "cmake-ctest-v1"}:
            raise ForgePilotError("invalid_toolchain_profile", "Unknown trusted toolchain profile")
        if fields["orchestration_mode"] not in {"multi_agent", "single_agent"}:
            raise ForgePilotError("invalid_mode", "Unknown mission topology")
        if fields["orchestration_mode"] == "single_agent" and locked_task_spec is None:
            raise ForgePilotError("policy_denied", "Single-Agent baseline requires a trusted locked TaskSpec")
        if allow_locked_test_scope and locked_task_spec is None:
            raise ForgePilotError("policy_denied", "Editable test scope requires a locked TaskSpec")
        if allow_locked_test_scope and (not isinstance(locked_authorization_ref, str)
                or re.fullmatch(r"[0-9a-f]{64}", locked_authorization_ref) is None):
            raise ForgePilotError("policy_denied", "Locked editable test scope requires an auditable manifest hash")
        if not allow_locked_test_scope and locked_authorization_ref is not None:
            raise ForgePilotError("policy_denied", "Manifest authorization cannot be attached to a normal mission")
        if locked_task_spec is not None:
            from ..agents.contracts import validate_task_spec
            locked_task_spec = validate_task_spec(locked_task_spec)
            if (fields["request"] != locked_task_spec.objective
                    or fields["task_type"] not in {"auto", locked_task_spec.task_type}
                    or fields["base_ref"] != locked_task_spec.repository.base_ref):
                raise ForgePilotError("policy_denied", "Locked TaskSpec does not match the mission request or base")
        token = fields.get("preview_token")
        preview = self._previews.get(token) if token else None
        start = preview.start if preview else None
        if fields.get("initialization_confirmed") and not token:
            raise ForgePilotError("baseline_approval", "Preview the project before confirming initialization")
        if start and start.operations and fields.get("initialization_confirmed") is not True:
            raise ForgePilotError("baseline_approval", "Explicitly confirm Git initialization before creating the task")
        if preview is not None:
            fields = {**fields, "creation_request_sha256": content_sha256(fields)}
        selected_skills = self.store.skills.resolve_selection(fields.pop("selected_skills", []))
        preview_fields = self._preview_fields(fields)
        if (preview and preview.fields["cmake_source_dir"] is None
                and preview_fields["cmake_source_dir"] == preview.selection.cmake_source_dir):
            # A client may echo the directory chosen automatically during preview.
            preview_fields["cmake_source_dir"] = None
        if token and (preview is None or monotonic() >= preview.expires_at or preview_fields != preview.fields):
            raise ForgePilotError("baseline_changed", "Source preview expired or selection changed; preview and confirm again")
        config = self._build_config(fields)
        config_requires_preview = any(getattr(config, key)
            for key in ("configure_preset", "build_preset", "test_preset"))
        if config_requires_preview and preview is None:
            raise ForgePilotError("baseline_approval", "Preview the resolved preset configuration before creating the task")
        if fields.get("baseline_paths") and (preview is None or fields.get("baseline_confirmed") is not True):
            raise ForgePilotError("baseline_approval", "Preview and explicitly confirm selected source changes")
        if preview is not None:
            if not preview.selection.matches_config(config):
                raise ForgePilotError("build_selection_changed", "Trusted build configuration changed; preview and confirm again")
            preview.selection.verify_tools(preview.build_config.cmake, preview.build_config.ctest)
            if start is None:
                identity = await asyncio.to_thread(committed_identity, preview.workspace, preview.fields)
                if identity != preview.identity:
                    raise ForgePilotError("baseline_changed", "Source directory, branch or index changed; preview again")
        task_id = preview.task_id if preview else str(uuid4())
        workflow = self._new_workflow(fields.get("mcp_server_ids", ()),
                                      single_agent=fields["orchestration_mode"] == "single_agent")
        workspace_claimed = False
        try:
            # Trusted profile selection never accepts executable paths or shell text.
            profile = workflow.validator.profile.profile_id
            if locked_task_spec is not None and (
                    locked_task_spec.repository.toolchain_profile != profile
                    or locked_task_spec.data_policy != getattr(workflow, "mission_data_policy", DataPolicy())):
                raise ForgePilotError("policy_denied", "Locked TaskSpec changed trusted toolchain or data policy")
            if selected_skills:
                validate_skill_routes(workflow, selected_skills, getattr(workflow, "mission_data_policy", DataPolicy()))
                workflow.mission_skills = selected_skills
            from ..presets import preview_mission_build
            from ..build_process import build_environment
            source_commit = preview.base_commit if preview else None
            if preview and workflow.workspace.root != preview.workspace.root:
                raise ForgePilotError("workspace_unavailable", "Preview and task must share the same WorkspaceManager root")
            if start is not None:
                source_commit = await self._git_operation(confirm_start, workflow.workspace, start, token)
            try:
                state = await self._git_operation(workflow.workspace.create, fields["repository_path"], task_id,
                                                  base_ref=fields["base_ref"])
            except asyncio.CancelledError:
                # The worktree was allocated before cancellation reached this caller.
                workspace_claimed = True
                raise
            workspace_claimed = True
            if preview is None:
                if locked_task_spec is None:
                    if fields["base_ref"] == "HEAD" and all(is_starter_path(name) for name in state["expected_files"]):
                        actual = await asyncio.to_thread(inspect_start, workflow.workspace, fields["repository_path"])
                        if actual is None or actual.file_hashes != state["expected_files"]:
                            raise ForgePilotError("baseline_approval", "Preview and confirm the initial working files")
                    _, directory = cmake_source_selection(state["expected_files"], {}, fields.get("cmake_source_dir"))
                    if directory is None:
                        raise ForgePilotError("cmake_source_dir", "Select a CMake source directory and preview again")
                else:
                    directory = "."
            else:
                directory = preview.selection.cmake_source_dir
                if state["base_ref"] != source_commit:
                    raise ForgePilotError("baseline_changed", "Selected source commit changed; preview again")
                if start is not None:
                    branch = "main" if start.kind == "directory" else start.original_branch
                    if state["target_branch"] != branch:
                        raise ForgePilotError("baseline_changed", "Initialized branch changed; preview again")
                    await self._git_operation(workflow.workspace.freeze_start_files, task_id, start.file_hashes,
                                            expected_index_hash=start.index_hash)
                self._previews.pop(token)
                if preview.patch_sha256 is not None:
                    prepared = await asyncio.to_thread(workflow.workspace.prepare_baseline, task_id, fields["baseline_paths"])
                    if (prepared["sha256"] != preview.patch_sha256 or prepared["source_head"] != preview.source_head
                            or prepared["file_hashes"] != preview.file_hashes):
                        raise ForgePilotError("baseline_changed", "Selected patch changed; preview and confirm again")
                    expected = await asyncio.to_thread(workflow.workspace.inspect_task, task_id)
                    applied = await asyncio.to_thread(workflow.workspace.apply_baseline, task_id,
                        preview.patch_sha256, approved=True, expected=expected)
                    await asyncio.to_thread(workflow.workspace.freeze_source_baseline, task_id,
                        preview.patch_sha256, approved=True, expected=applied)
            record = workflow.workspace.record(task_id)
            selection = await asyncio.to_thread(preview_mission_build, Path(record["worktree_path"]),
                build_environment(), config, cmake_source_dir=directory)
            if selection.source == "unresolved" and (locked_task_spec is not None or preview is None):
                raise ForgePilotError("preset_invalid", selection.error.message)
            if preview and selection.to_dict() != preview.selection.to_dict():
                raise ForgePilotError("build_selection_changed", "Resolved preset selection changed; preview and confirm again")
            if locked_task_spec is None:
                workflow.mission_source_baseline = {"version": 1,
                    "source_commit": source_commit or record["base_ref"],
                    "task_commit": record["base_ref"], "paths": sorted(start.file_hashes) if start else fields.get("baseline_paths", []),
                    "file_hashes": preview.file_hashes if preview else {},
                    "patch_sha256": preview.patch_sha256 if preview else None}
                workflow.mission_build_selection = selection.to_dict()
                if hasattr(workflow.validator, "bind_build_selection"):
                    workflow.validator.bind_build_selection(task_id, selection)
                fields = {**fields, "cmake_source_dir": directory, "source_baseline": workflow.mission_source_baseline,
                          "build_selection": selection.to_dict(), "frozen_build_config": asdict(config)}
            selected_servers = tuple({"server_id": item.server_id, "name": item.config.name,
                "tools": list(item.config.selected_tools)} for item in workflow.mission_mcp_snapshots)
            tool_selection = MissionToolSelection(fields.get("use_rag", False),
                getattr(workflow, "mission_data_policy", DataPolicy()), selected_servers)
            tool_context = self._configure_mission_tools(workflow, task_id, tool_selection)
            fields = {**fields, "use_rag": tool_selection.use_rag, "tool_selection": tool_selection.to_dict(),
                      "tool_context": tool_context}
            request_text = self.store.redactor.text(fields["request"])
            if fields["task_type"] != "auto" and locked_task_spec is None:
                request_text += "\nRequested task type: " + fields["task_type"]
            if len(request_text) > 8192:
                request_text = self.store.redactor.text(fields["request"])
            request = AnalysisRequest(request=request_text, repository=RepositorySpec(
                base_ref=record["base_ref"] if locked_task_spec is None else fields["base_ref"], toolchain_profile=profile),
                data_policy=tool_selection.data_policy,
                language=fields.get("language", "zh-CN"))
            from ..agents.implementation import ImplementationService
            if isinstance(workflow, ImplementationService):
                request = await asyncio.to_thread(workflow._freeze_analysis_request, task_id, request,
                                                  inspect_workspace=True)
            if locked_task_spec is None:
                definition = await asyncio.to_thread(workflow.build_analysis_graph, task_id, request)
            else:
                definition = await asyncio.to_thread(workflow.build_analysis_graph, task_id, request,
                                                     locked_task_spec=locked_task_spec,
                                                     allow_locked_test_scope=allow_locked_test_scope)
            if selected_skills:
                validate_skill_bindings(definition, selected_skills)
            self.graphs.create_run(task_id, validate_graph(definition),
                                  policy_hash=workflow.runner.policy.definition_hash)
            record = workflow.workspace.record(task_id)
            self.store.missions.admit_mission(task_id, record,
                {**fields, "locked_authorization_ref": locked_authorization_ref,
                 "mcp_server_revisions": list(workflow.mission_mcp_revisions)},
                selected_skills=selected_skills)
            self._services[task_id] = workflow
            self._launch(task_id, workflow.run(task_id))
            return self.get(task_id)
        except BaseException:
            try:
                self._metadata(task_id)
            except ForgePilotError:
                # Only a newly allocated, app-owned worktree is eligible. The
                # manager proves identity and refuses unknown user bytes.
                candidate = getattr(workflow, "mission_candidate_runner", None)
                if candidate is not None:
                    try:
                        await asyncio.to_thread(candidate.close)
                    except Exception:
                        pass
                try:
                    if workspace_claimed:
                        expected = await asyncio.to_thread(workflow.workspace.inspect_task, task_id)
                        await asyncio.to_thread(workflow.workspace.cleanup, task_id, approved=True, expected=expected)
                except (ForgePilotError, OSError) as cleanup_error:
                    if preview is not None:
                        raise ForgePilotError("baseline_cleanup",
                            "The source baseline could not be finalized or safely removed; inspect its controlled workspace before retrying") from cleanup_error
                finally:
                    self.store.missions.discard_unadmitted_graph(task_id)
            raise
