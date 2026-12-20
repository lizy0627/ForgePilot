"""Revision-bound Mission approvals, cancellation, retry and recovery on the shared host."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from functools import partial
from uuid import uuid4

from ..errors import ForgePilotError
from ..mission_events import safe_event_data
from ..orchestration.models import NodeStatus
from ..orchestration.recovery import node_retry_action


def revision_conflict():
    return ForgePilotError("mission_revision_conflict",
        "Mission revision changed; refresh the mission before retrying")


def _approval_conflict():
    return ForgePilotError("mission_approval_conflict",
        "TaskSpec, Plan or Scope changed; review the current approval package")


class MissionControl:
    def _check_execution_revision(self, task_id, revision):
        snapshot = self._check_revision(task_id, revision)
        if self.store.missions.review_revision(task_id):
            raise ForgePilotError("invalid_state", "此执行图已归档，请在当前任务候选中继续")
        return snapshot

    async def approve(self, task_id, **fields):
        return await self.runtime.submit(self._execute_control(self._approve, task_id, fields))

    async def approve_existing_tests(self, task_id, *, expected_revision,
                                     task_spec_hash, plan_hash, scope_hash,
                                     exact_paths, authorization_source,
                                     authorization_ref, approved_by):
        """Separate trusted approval of named existing tests before execution.

        This is deliberately absent from HTTP mission creation and execution
        approval. A benchmark adapter must explicitly bind the frozen manifest's
        exact paths and review hashes; a TaskSpec alone grants no test edits.
        """
        return await self.runtime.submit(self._execute_control(self._approve_existing_tests, task_id,
            expected_revision=expected_revision, task_spec_hash=task_spec_hash,
            plan_hash=plan_hash, scope_hash=scope_hash, exact_paths=exact_paths,
            authorization_source=authorization_source,
            authorization_ref=authorization_ref, approved_by=approved_by))

    async def _approve_existing_tests(self, task_id, *, expected_revision,
                                      task_spec_hash, plan_hash, scope_hash,
                                      exact_paths, authorization_source,
                                      authorization_ref, approved_by):
        async with self._control(task_id):
            self._check_execution_revision(task_id, expected_revision)
            self._idle(task_id)
            workflow = self._workflow(task_id)
            workflow.load_frozen_graph(task_id)
            with self.store.missions.consistent_view():
                review = workflow.review(task_id)
                if review.revision != expected_revision:
                    raise revision_conflict()
                if (task_spec_hash != review.task_spec_hash or plan_hash != review.plan_hash
                        or scope_hash != review.scope_hash):
                    raise _approval_conflict()
                spec = self.store.artifacts.get(review.task_spec_artifact_id).content
                named = tuple(spec.test_policy.modifiable_existing_test_patterns)
                if (not isinstance(exact_paths, (tuple, list)) or tuple(exact_paths) != named
                        or not named or any(any(char in path for char in "*?[") for path in named)):
                    raise ForgePilotError("test_approval_required", "Exact named test paths must match the frozen TaskSpec")
                locked_ref = self._metadata(task_id).get("locked_authorization_ref")
                if (authorization_source != "locked_benchmark_manifest"
                        or authorization_ref != locked_ref or not locked_ref
                        or approved_by != "benchmark-evaluator/" + locked_ref):
                    raise ForgePilotError("test_approval_required", "Test approval lacks the locked manifest authorization")
                if (self.locked_approval_authority is None or
                        self.locked_approval_authority(spec, authorization_source,
                            authorization_ref, approved_by) is not True):
                    raise ForgePilotError("test_approval_required", "No trusted authority verified the locked test grant")
                approval = workflow.approve_existing_tests(review, approved_by=approved_by,
                    audit_event={"event_type": "approval.existing_tests", "data": {
                        "paths": list(named), "review_hash": review.review_hash,
                        "authorization_source": authorization_source,
                        "authorization_ref": authorization_ref, "approved_by": approved_by},
                        "actor": "benchmark-evaluator"})
            return safe_event_data(self.store.redactor, approval)

    async def _approve(self, task_id, fields):
        async with self._control(task_id):
            revision = fields["expected_revision"]
            decision_type = fields.get("approval_type", "execution")
            if (decision_type not in ("execution", "scope_expansion")
                    or fields.get("decision") not in ("approved", "rejected")):
                raise ForgePilotError("invalid_request", "Unknown mission approval type or decision")
            if decision_type == "scope_expansion":
                self._check_revision(task_id, revision)
                return await self._decide_scope_expansion(task_id, fields)
            self._check_execution_revision(task_id, revision)
            self._idle(task_id)
            workflow = self._workflow(task_id)
            definition = workflow.load_frozen_graph(task_id)
            with self.store.missions.consistent_view():
                review = workflow.review(task_id)
                if review.revision != revision:
                    raise revision_conflict()
                if any(fields[name] != getattr(review, name) for name in ("task_spec_hash", "plan_hash", "scope_hash")):
                    self.store.missions.record_security_event(event_id=str(uuid4()), task_id=task_id,
                        event_type="approval_denied", severity="warning",
                        attributes={"code": "mission_approval_conflict", "boundary": "execution_approval",
                                    "node_id": "execution_approval"}, publish_event=False)
                    raise _approval_conflict()
                workflow.check_review(review)
                requested = self._metadata(task_id)["task_type"]
                spec = self.store.artifacts.get(review.task_spec_artifact_id)
                if requested != "auto" and spec.content.task_type != requested:
                    self.store.missions.record_security_event(event_id=str(uuid4()), task_id=task_id,
                        event_type="approval_denied", severity="warning",
                        attributes={"code": "mission_approval_conflict", "boundary": "execution_approval",
                                    "node_id": "execution_approval"}, publish_event=False)
                    raise ForgePilotError("mission_approval_conflict", "TaskSpec does not match the requested task type")
            if fields["decision"] == "rejected":
                self.graphs.cancel(task_id, expected_revision=revision,
                    rejected_approval={**asdict(review), "approval_id": str(uuid4())})
                await self._release_workflow(task_id)
                return self.get(task_id)
            loop = asyncio.get_running_loop()
            admission = loop.create_future()
            def admitted():
                loop.call_soon_threadsafe(lambda: admission.set_result(None) if not admission.done() else None)
            operation = workflow.approve_execution(review, definition, on_approved=admitted)
            self._launch(task_id, operation, admission=admission)
            await admission
            return self.get(task_id)

    async def _decide_scope_expansion(self, task_id, fields):
        # A paused result becomes visible just before the runner releases its writer lease.
        proposal = self.scope_expansions.preview(task_id)
        if proposal["status"] != "pending":
            raise ForgePilotError("mission_approval_conflict", "This scope expansion has already been decided")
        running = self._running.get(task_id)
        if running is not None and not running.done():
            await asyncio.shield(running)
        approved = fields["decision"] == "approved"
        candidate = self.store.missions.review_revision(task_id)
        if candidate and (candidate["status"] != "awaiting_scope" or candidate["writer_node"] != proposal["node_id"]):
            raise _approval_conflict()
        workflow = self._workflow(task_id) if approved else None
        before_approve = None
        if approved:
            before_approve = (partial(workflow.approve_candidate_scope, revision=candidate)
                              if candidate else workflow.restore_scope_checkpoint)
        await asyncio.to_thread(self.scope_expansions.decide, task_id,
            **{name: fields[name] for name in ("expected_revision", "task_spec_hash", "plan_hash", "scope_hash")},
            approved=approved, before_approve=before_approve)
        if candidate:
            if approved:
                candidate.update(status="editing", attempt=candidate["attempt"] + 1)
            else:
                candidate.update(status="edit_failed", error_code="scope_rejected")
            self._publish_candidate(task_id, candidate)
        elif approved:
            self._launch(task_id, workflow.run(task_id))
        return self.get(task_id)

    async def delete(self, task_id, *, expected_revision):
        return await self.runtime.submit(self._execute_control(self._delete, task_id, expected_revision))

    async def _delete(self, task_id, expected_revision):
        async with self._control(task_id):
            self._idle(task_id)
            self._reconcile_delivery(task_id, holding_control=True)
            self.store.missions.delete(task_id, expected_revision)
            await self._release_workflow(task_id)

    async def cancel(self, task_id, *, expected_revision):
        return await self.runtime.submit(self._execute_control(self._cancel, task_id, expected_revision))

    async def _cancel(self, task_id, expected_revision):
        async with self._control(task_id):
            self._check_execution_revision(task_id, expected_revision)
            # An unloaded mission can be cancelled without restoring its frozen tools.
            self._services.get(task_id, self.graphs).cancel(task_id, expected_revision=expected_revision)
            running = self._running.get(task_id)
            if running is not None and not running.done():
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)
            await self._release_workflow(task_id)
            return self.get(task_id)

    async def retry(self, task_id, *, expected_revision, node_id=None):
        return await self.runtime.submit(self._execute_control(self._retry, task_id, expected_revision, node_id))

    async def _retry(self, task_id, revision, node_id):
        async with self._control(task_id):
            snapshot = self._check_execution_revision(task_id, revision)
            self._idle(task_id)
            workflow = self._workflow(task_id)
            definition = workflow.load_frozen_graph(task_id)
            if node_id is None:
                candidates = [n.node_id for n in snapshot.nodes if n.status is NodeStatus.RETRYABLE]
                if len(candidates) != 1:
                    raise ForgePilotError("invalid_state", "Select a retryable mission node")
                node_id = candidates[0]
            try:
                workflow.runner.admit_retry(task_id, definition, node_id, expected_revision=revision)
            except ForgePilotError as exc:
                if exc.code == "recovery_confirmation_required":
                    raise ForgePilotError("recovery_required", exc.message) from None
                if exc.code == "unknown_node":
                    raise ForgePilotError("invalid_state", "Select a retryable mission node") from None
                raise
            self._launch(task_id, workflow.run(task_id))
            return self.get(task_id)

    async def resume(self, task_id, *, expected_revision, recovery_token=None):
        return await self.runtime.submit(self._execute_control(self._resume, task_id, expected_revision, recovery_token))

    async def _resume(self, task_id, revision, token):
        async with self._control(task_id):
            snapshot = self._check_execution_revision(task_id, revision)
            if snapshot.status is NodeStatus.AWAITING_HUMAN and not self.store.missions.paused_recovery_nodes(task_id):
                raise ForgePilotError("invalid_state", "This pause has no recovery action; inspect the current node")
            self._idle(task_id)
            workflow = self._workflow(task_id)
            graph = workflow.load_frozen_graph(task_id)
            if token is None:
                recover_storage = getattr(workflow, "recover_storage_failure", None)
                if snapshot.status is NodeStatus.FAILED and recover_storage is not None:
                    recovered = await asyncio.to_thread(recover_storage, task_id, expected_revision=revision)
                    if recovered:
                        snapshot = self.graphs.snapshot(task_id)
                        revision = snapshot.revision
                # A node that already requires confirmation can be inspected
                # without requesting another gate or advancing the revision.
                read_only = self.graphs.recovery_required(task_id) or any(
                    node_retry_action(state, graph.node(state.node_id), graph_status=snapshot.status,
                                      recovery_required=False) == "resume"
                    for state in snapshot.nodes if state.status in {NodeStatus.RETRYABLE, NodeStatus.INTERRUPTED})
                if not read_only and snapshot.status not in {NodeStatus.SUCCEEDED, NodeStatus.FAILED, NodeStatus.CANCELLED}:
                    self.store.missions.request_recovery(task_id, revision)
                plan = await asyncio.to_thread(workflow.runner.prepare_recovery, task_id, graph, read_only=read_only)
                return {"mission": self.get(task_id), "recovery": plan.to_dict()}
            await asyncio.to_thread(workflow.runner.confirm_recovery, task_id, graph,
                                    token=token, expected_revision=revision)
            self._launch(task_id, workflow.run(task_id))
            return {"mission": self.get(task_id), "recovery": None}
