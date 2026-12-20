"""Own Mission execution state and schedule work on the shared runtime loop."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from inspect import signature
import logging
from typing import TYPE_CHECKING
from uuid import UUID
from weakref import WeakValueDictionary

from ..errors import ForgePilotError
from ..mission_tools import MissionToolSelection, prepare_mission_tools
from .control import MissionControl, revision_conflict
from .change_decisions import MissionChangeDecisions
from .create import MissionCreation, SourcePreview
from .delivery import MissionDelivery
from .queries import MissionQueries, missing_frozen_config
from ..orchestration.models import NodeStatus
from ..orchestration.scope_expansion import ScopeExpansionStore

if TYPE_CHECKING:
    from ..mission_factory import MissionDependencies


class MissionService(MissionCreation, MissionQueries, MissionControl, MissionDelivery, MissionChangeDecisions):
    """All Mission commands share this host's task locks, workers and workflow cache."""

    def __init__(self, task_host=None, workflow_factory=None, *, runtime=None, capacity=None,
                 store=None, mcp_service=None, mcp_disabled=None, dependencies: MissionDependencies | None = None,
                 development_config=None, locked_approval_authority=None, git_executable=None):
        # Positional TaskHost remains an in-process compatibility adapter only.
        # Production composition injects these shared components explicitly.
        self.runtime = runtime if runtime is not None else task_host.runtime
        self.capacity = capacity if capacity is not None else task_host.capacity
        self.store = store if store is not None else task_host.store
        self.mcp_service = mcp_service if mcp_service is not None else task_host.mcp_service
        self.mcp_disabled = task_host.mcp_disabled if mcp_disabled is None else mcp_disabled
        self.factory = workflow_factory
        if dependencies is not None and dependencies.events is not self.store:
            raise ValueError("Mission dependencies must use the host event store")
        self.dependencies = dependencies
        self.git_executable = dependencies.git_executable if dependencies else git_executable
        self._development_config = development_config or (lambda: dependencies)
        self.locked_approval_authority = locked_approval_authority
        self.graphs = self.store.graphs
        self.scope_expansions = ScopeExpansionStore(self.store)
        self._services = {}
        self._previews: dict[str, SourcePreview] = {}
        self._source_lock = asyncio.Lock()
        self._running = {}
        self._applying_reviews = {}
        self._admissions = set()
        self._operations = set()
        self._controls = WeakValueDictionary()
        self._stopping = False

    def _selected_mcp_snapshots(self, server_ids, expected_revisions=None):
        """Resolve exact user-selected task servers before allocating a Worktree."""
        if not isinstance(server_ids, (list, tuple)) or len(server_ids) > 4:
            raise ForgePilotError("mcp_selection", "Select at most four MCP servers")
        try:
            selected = tuple(str(UUID(value)) for value in server_ids)
        except (ValueError, TypeError, AttributeError):
            raise ForgePilotError("mcp_selection", "MCP selection requires server UUIDs") from None
        if len(selected) != len(set(selected)):
            raise ForgePilotError("mcp_selection", "Select distinct MCP servers")
        if selected and self.mcp_disabled:
            raise ForgePilotError("policy_denied", "Work-mode MCP is disabled by application policy")
        task_servers = self.mcp_service.snapshots("task", server_ids=selected) if selected else ()
        available = {item.server_id: item for item in task_servers}
        if any(server_id not in available for server_id in selected):
            raise ForgePilotError("mcp_selection", "Selected MCP server is not enabled for tasks")
        snapshots = tuple(available[server_id] for server_id in selected)
        if any(item.secret_error or not item.config.selected_tools or
               any(name not in {entry.get("name") for entry in item.catalog
                                if entry.get("compatible") is True and
                                entry.get("annotations", {}).get("readOnlyHint") is True}
                   for name in item.config.selected_tools)
               for item in snapshots):
            raise ForgePilotError("mcp_selection", "Selected MCP server is unavailable or not read-only")
        revisions = tuple(item.revision for item in snapshots)
        if expected_revisions is not None and tuple(expected_revisions) != revisions:
            raise ForgePilotError("mcp_catalog_changed", "Mission MCP selection changed; start a new mission")
        return snapshots

    def _new_workflow(self, mcp_server_ids, *, single_agent=False, expected_revisions=None):
        snapshots = self._selected_mcp_snapshots(mcp_server_ids, expected_revisions)
        if self.factory is None:
            from ..mission_factory import build_mission_workflow
            if self.dependencies is None:
                raise ForgePilotError("mission_unavailable", "Missions require the configured shared ModelGateway")
            workflow = build_mission_workflow(self.dependencies, mcp_snapshots=snapshots,
                                               single_agent=single_agent)
        else:
            kwargs = {}
            if snapshots:
                kwargs["mcp_snapshots"] = snapshots
            if single_agent:
                kwargs["single_agent"] = True
            if kwargs:
                try:
                    signature(self.factory).bind(self.store, **kwargs)
                except (TypeError, ValueError):
                    if snapshots:
                        raise ForgePilotError("mcp_selection", "Mission factory does not support selected MCP servers") from None
                    raise ForgePilotError("mission_unavailable", "Mission factory does not support the requested topology") from None
            workflow = self.factory(self.store, **kwargs)
        workflow.mission_mcp_snapshots = snapshots
        workflow.mission_mcp_revisions = tuple(item.revision for item in snapshots)
        if bool(getattr(workflow, "single_agent", False)) != bool(single_agent):
            raise ForgePilotError("mission_unavailable", "Mission workflow topology differs from the locked request")
        return workflow

    @staticmethod
    def _configure_mission_tools(workflow, task_id: str, selection: MissionToolSelection) -> dict:
        from ..agents.implementation import ImplementationService
        implementation = workflow if isinstance(workflow, ImplementationService) else None
        tools = prepare_mission_tools(implementation, task_id, selection)
        if implementation is not None:
            implementation.configure_mission_tools(tools)
        else:
            # Offline workflows can use the frozen choice in their own graph.
            workflow.mission_tool_selection = selection.to_dict()
        return tools.context

    def _workflow(self, task_id):
        if task_id in self._services:
            return self._services[task_id]
        metadata = self._metadata(task_id)
        missing = missing_frozen_config(metadata, self.graphs.snapshot(task_id))
        if missing:
            raise ForgePilotError("mission_frozen_config_missing", missing)
        server_ids = metadata.get("mcp_server_ids", ())
        revisions = metadata.get("mcp_server_revisions")
        if server_ids and revisions is None:
            raise ForgePilotError("mcp_catalog_changed", "Mission MCP selection cannot be restored")
        workflow = self._new_workflow(server_ids, expected_revisions=revisions,
            single_agent=metadata.get("orchestration_mode") == "single_agent")
        if metadata.get("source_baseline") is not None:
            from ..presets import MissionBuildSelection
            config = self._build_config(metadata)
            if not isinstance(metadata.get("build_selection"), dict):
                raise ForgePilotError("build_selection_changed", "Frozen build selection is missing; recreate this task")
            selection = MissionBuildSelection.from_dict(metadata["build_selection"])
            current, frozen = asdict(config), metadata.get("frozen_build_config")
            # Earlier hosts froze an implicit Debug as an explicit value.
            # Presets can resolve an unspecified configuration differently.
            if (selection.configuration == "Debug" and current["configuration"] in (None, "Debug")
                    and isinstance(frozen, dict) and frozen.get("configuration") in (None, "Debug")):
                current["configuration"] = frozen.get("configuration")
            if current != frozen:
                raise ForgePilotError("build_selection_changed", "Trusted build configuration changed; recreate this task")
            workflow.mission_source_baseline = metadata["source_baseline"]
            workflow.mission_build_selection = metadata["build_selection"]
            if hasattr(workflow.validator, "bind_build_selection"):
                workflow.validator.bind_build_selection(task_id, selection)
        if metadata.get("tool_selection") is not None:
            tool_selection = MissionToolSelection.from_dict(metadata["tool_selection"])
            if ([s["server_id"] for s in tool_selection.mcp_servers] != list(server_ids)
                    or tool_selection.use_rag != metadata.get("use_rag", False)):
                raise ForgePilotError("mission_frozen_config_missing", "Mission tool selection changed")
            self._configure_mission_tools(workflow, task_id, tool_selection)
        self._services[task_id] = workflow
        return workflow

    def _metadata(self, task_id):
        return self.store.missions.metadata(task_id)

    def _check_revision(self, task_id, revision):
        self._metadata(task_id)
        snapshot = self.graphs.snapshot(task_id)
        if snapshot.revision != revision:
            raise revision_conflict()
        return snapshot

    def _control(self, task_id):
        return self._controls.setdefault(task_id, asyncio.Lock())

    def _idle(self, task_id):
        operation = self._running.get(task_id)
        if operation is not None and not operation.done():
            raise ForgePilotError("task_busy", "Mission operation is still running")

    async def _execute_control(self, operation, *args, **kwargs):
        """Join accepted controls during shutdown, including work offloaded to threads."""
        if self._stopping:
            raise ForgePilotError("server_stopping", "Runtime is stopping")
        task = asyncio.current_task()
        self._operations.add(task)
        try:
            return await operation(*args, **kwargs)
        finally:
            self._operations.discard(task)

    async def _release_workflow(self, task_id):
        workflow = self._services.pop(task_id, None)
        candidate = getattr(workflow, "mission_candidate_runner", None)
        if candidate is not None:
            try:
                await asyncio.to_thread(candidate.close)
            except Exception:
                logging.getLogger(__name__).warning("Mission candidate runner cleanup failed")

    def _launch(self, task_id, operation, *, admission=None, on_failure=None):
        async def drive():
            try:
                await operation
            except asyncio.CancelledError:
                if admission is not None and not admission.done():
                    admission.cancel()
                raise
            except BaseException as exc:
                if admission is not None and not admission.done():
                    admission.set_exception(exc)
                    return
                code = exc.code if isinstance(exc, ForgePilotError) else "mission_internal"
                # Persist a stable failure, never exception strings, model text or credentials.
                if on_failure is None:
                    self.store.missions.fail_background(task_id, code)
                else:
                    on_failure(code)
                    if not isinstance(exc, ForgePilotError):
                        logging.getLogger(__name__).exception("Unexpected error verifying Mission candidate")
            finally:
                workflow = self._services.get(task_id)
                manager = getattr(workflow, "mission_mcp_manager", None)
                if manager is not None:
                    try:
                        await manager.close()
                    except (Exception, asyncio.CancelledError):
                        # Closing a selected server cannot mask the durable
                        # mission result or retain its workflow reference.
                        pass
                try:
                    if self.graphs.snapshot(task_id).status in {NodeStatus.SUCCEEDED, NodeStatus.FAILED, NodeStatus.CANCELLED}:
                        await self._release_workflow(task_id)
                except ForgePilotError:
                    pass
        running = asyncio.create_task(drive())
        self._running[task_id] = running
        def settled(completed):
            if self._running.get(task_id) is completed:
                self._running.pop(task_id, None)
            if not completed.cancelled():
                error = completed.exception()
                if error is not None:
                    code = error.code if isinstance(error, ForgePilotError) else "mission_internal"
                    logging.getLogger(__name__).warning("Mission background cleanup failed (%s)", code)
        running.add_done_callback(settled)
        return running

    async def close(self):
        if self.runtime.available:
            await self.runtime.drain(self._close())

    async def _close(self):
        self._stopping = True
        admissions = tuple(self._admissions)
        for operation in admissions:
            operation.cancel()
        await asyncio.gather(*admissions, self._drain_running(), return_exceptions=True)
        # A recovery or delivery control may still be completing to_thread work.
        # Join it before closing workflows, then drain any execution it launched.
        await asyncio.gather(*tuple(self._operations), return_exceptions=True)
        await self._drain_running()
        for token in tuple(self._previews):
            await self._discard_preview(token)
        for workflow in self._services.values():
            candidate = getattr(workflow, "mission_candidate_runner", None)
            if candidate is not None:
                await asyncio.to_thread(candidate.close)

    async def _drain_running(self):
        running = tuple(self._running.items())
        for task_id, operation in running:
            if operation.done() or operation.cancelling():
                continue
            # A published pause can precede lease release. Cancelling that
            # worker would also cancel the durable task it just paused.
            snapshot = self.graphs.snapshot(task_id)
            if any(node.status is NodeStatus.AWAITING_HUMAN and
                   (node.node_id == "implementer" or node.node_id.startswith("repair_"))
                   for node in snapshot.nodes):
                continue
            operation.cancel()
        await asyncio.gather(*(operation for _, operation in running), return_exceptions=True)


__all__ = ["MissionService"]
