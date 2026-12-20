"""Mission delivery previews, confirmations and durable receipt reconciliation."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

from ..errors import ForgePilotError
from ..mission_events import safe_event_data
from ..orchestration.models import NodeStatus, TERMINAL_NODE_STATUSES
from ..workspace_manager import WorkspaceManager


class MissionDelivery:
    def _workspace(self, task_id):
        workflow = self._services.get(task_id)
        if workflow is not None:
            return workflow.workspace
        record = self.graphs.workspace_record(task_id)
        if record is None:
            raise ForgePilotError("workspace_state", "Mission has no registered workspace")
        return WorkspaceManager(Path(record["worktree_path"]).parents[2], artifacts=self.store.artifacts,
                                git_executable=self.git_executable)

    def _reconcile_delivery(self, task_id, *, holding_control=False):
        """Complete an outbox intent from WorkspaceManager's durable outcome.

        Git and SQLite cannot share a transaction. The intent is committed before
        Git runs; after a crash the manager's verified journal remains authority.
        Reconciliation publishes an outcome and never repeats the Git operation.
        """
        with self.store.missions.delivery_reconciliation(task_id) as row:
            if row is None or row["event_type"] != "workspace.delivery_requested":
                return
            control = self._controls.get(task_id)
            if not holding_control and control is not None and control.locked():
                return
            intent = json.loads(row["payload_json"])
            try:
                workspace = self._workspace(task_id)
                result = workspace.delivery_receipt(
                    task_id, operation_id=intent.get("operation_id"), mode=intent["mode"])
            except (ForgePilotError, OSError):
                # Inspection remains available if execution tools/configuration
                # are temporarily unavailable. The durable intent is retained.
                return
            if result is None:
                return
            self.store.missions.record_delivery_outcome(task_id, intent["mode"], result=result, recovered=True)

    async def delivery(self, task_id, *, expected_revision, mode="preview", token=None, target_branch=None):
        return await self.runtime.submit(self._execute_control(self._delivery, task_id, expected_revision, mode, token, target_branch))

    async def _delivery(self, task_id, revision, mode, token, target_branch):
        async with self._control(task_id):
            # A retry can arrive before a GET has published the previous receipt.
            self._reconcile_delivery(task_id, holding_control=True)
            snapshot = self._check_revision(task_id, revision)
            candidate = self.store.missions.review_revision(task_id)
            if candidate and candidate["status"] == "awaiting_scope":
                raise ForgePilotError("invalid_state", "请先处理选区修改的扩围申请")
            if mode == "abandon" and not candidate and snapshot.status not in TERMINAL_NODE_STATUSES:
                raise ForgePilotError("mission_cancel_required", "Cancel the mission before abandoning its workspace")
            self._idle(task_id)
            bundle = None
            if mode != "abandon" and not candidate and snapshot.status is not NodeStatus.SUCCEEDED:
                raise ForgePilotError("invalid_state", "Delivery requires a successfully validated mission")
            workspace = self._workspace(task_id)
            if mode != "abandon" and candidate:
                if candidate["status"] != "ready":
                    raise ForgePilotError("invalid_state", "当前候选尚无可交付的验证与审查结果")
                bundle = self.store.missions.owned_artifact(task_id, candidate["bundle_id"]).content
                current = await asyncio.to_thread(workspace.inspect_task, task_id)
                if bundle.commit != candidate["head_commit"] or current.head_commit != bundle.commit:
                    raise ForgePilotError("delivery_changed", "当前候选已变化，请重新验证")
            if mode == "recover" and token is None:
                result = await asyncio.to_thread(workspace.delivery_recovery_preview, task_id, approved=True)
            elif mode == "preview" or token is None:
                result = await asyncio.to_thread(workspace.delivery_preview, task_id, target_branch)
            else:
                if mode == "bundle" and bundle is None:
                    bundles = [item for item in self.store.artifacts.list_for_task(task_id) if item.artifact_type == "DeliveryBundle"]
                    bundle = bundles[-1].content if bundles else None
                operation_id = uuid4().hex
                self.store.missions.request_delivery(task_id, revision, mode, operation_id)
                try:
                    if mode == "recover":
                        result = await asyncio.to_thread(workspace.resolve_delivery, task_id,
                            approved=True, token=token, operation_id=operation_id)
                    else:
                        result = await asyncio.to_thread(workspace.deliver, task_id, mode,
                            approved=True, token=token, bundle=bundle, operation_id=operation_id)
                except ForgePilotError as exc:
                    self.store.missions.record_delivery_outcome(task_id, mode, error_code=exc.code)
                    raise
                self.store.missions.record_delivery_outcome(task_id, mode, result=result)
            delivery = safe_event_data(self.store.redactor, result)
            if isinstance(result, dict) and "token" in result:
                # This freshly generated one-time approval capability must reach
                # the user for the next request. It is never persisted or emitted
                # in mission events; all other response fields remain sanitized.
                delivery["token"] = result["token"]
            return {"mission": self.get(task_id), "delivery": delivery}
