"""Version-bound workbench decisions and validation of the resulting task candidate."""
import asyncio
from functools import partial
from uuid import uuid4

from ..errors import ForgePilotError
from ..orchestration.workspace import WorkspaceSnapshot
from .change_review import MissionChangeReview


def _changed():
    return ForgePilotError("comparison_changed", "候选内容已变化，请刷新任务变更")


class MissionChangeDecisions:
    async def decide_changes(self, task_id, *, action, path=None, version_id=None, candidate_id=None):
        return await self.runtime.submit(self._execute_control(
            self._decide_changes, task_id, action, path, version_id, candidate_id))

    async def _decide_changes(self, task_id, action, path, version_id, candidate_id):
        async with self._control(task_id):
            self._reconcile_delivery(task_id, holding_control=True)
            # Pair the read with the keep receipt under the same lock used by
            # writer observations. Unrelated Mission progress needn't match.
            with self.store.missions.consistent_view():
                with self.store.missions.graph_view(task_id) as view:
                    review = MissionChangeReview(self, task_id, "task", None, None, *view)
                    listing = review.listing()
                selected = [f for f in review.index if path is None or path == f["path"]]
                if path is None:
                    if candidate_id != review.candidate_id:
                        raise _changed()
                elif not selected or selected[0]["version_id"] != version_id:
                    raise _changed()
                if action == "keep":
                    if not listing["can_keep"]:
                        raise ForgePilotError("invalid_state", "当前候选不可保留")
                    if listing["undo_busy"]:
                        self.store.missions.keep_versions(task_id, selected)
                        return self.change_files(task_id, "task", None, None)
            workspace = self._workspace(task_id)
            if action == "keep":
                # The task control lock excludes a new execution. Check for edits
                # outside the writer without holding SQLite during Git I/O.
                actual = await asyncio.to_thread(workspace.inspect_task, task_id)
                if path is None:
                    if review.changed_versions(actual.file_hashes) != review.versions:
                        raise _changed()
                elif actual.file_hashes.get(path) != selected[0]["after_sha256"]:
                    raise _changed()
                self.store.missions.keep_versions(task_id, selected)
                return self.change_files(task_id, "task", None, None)
            if not listing["can_undo"] or (listing["undo_pending"] and path is not None):
                raise ForgePilotError("invalid_state", "本轮执行结束后可撤销" if listing["undo_busy"]
                                      else "当前候选不可撤销")
            revision = review.revision
            on_admitted = None
            if listing["undo_pending"]:
                expected = WorkspaceSnapshot(revision["workspace_id"], task_id, revision["before_head"],
                                             revision["before_files"])
            else:
                checkpoint = review.checkpoints[-1]
                head = revision["head_commit"] if revision else checkpoint.head_commit
                hashes = revision["file_hashes"] if revision else checkpoint.file_hashes
                expected = WorkspaceSnapshot(checkpoint.workspace_id, task_id, head, hashes)
                if review.changed_versions(hashes) != review.versions:
                    raise _changed()
                paths = [entry["path"] for entry in selected]
                revision = dict(number=revision["number"] + 1 if revision else 1, status="applying",
                    checkpoint_id="review-" + uuid4().hex, workspace_id=expected.workspace_id,
                    before_head=head, before_files=dict(hashes), paths=paths,
                    baseline_targets={p: review.baseline.file_hashes.get(p) for p in paths})
                on_admitted = partial(self.store.missions.save_review_revision, task_id, revision)
            # Readers follow the last confirmed view, including on a resumed batch.
            self._applying_reviews[task_id] = review.versions
            try:
                after = await self._git_operation(workspace.revert_review_files, task_id, expected=expected,
                    paths=revision["paths"], baseline_targets=revision["baseline_targets"],
                    checkpoint_id=revision["checkpoint_id"], resume=listing["undo_pending"], on_admitted=on_admitted)
                revision.pop("before_files")
                empty = after.file_hashes == review.baseline.file_hashes
                revision.update(status="empty" if empty else "validating", head_commit=after.head_commit,
                                file_hashes=dict(after.file_hashes))
                self._publish_candidate(task_id, revision)
            finally:
                del self._applying_reviews[task_id]
            return self.change_files(task_id, "task", None, None)

    def _publish_candidate(self, task_id, revision):
        async def validate():
            self.capacity.acquire("mission_candidate", task_id, message="Mission capacity reached")
            try:
                workflow = self._workflow(task_id)
                bundle = await workflow.revalidate_candidate(task_id, checkpoint_id=revision["checkpoint_id"],
                    head_commit=revision["head_commit"], file_hashes=revision["file_hashes"],
                    attempt=revision.get("validation_attempt", 1))
            finally:
                self.capacity.release("mission_candidate", task_id)
            self.store.missions.save_review_revision(task_id, {**revision, "status": "ready", "bundle_id": bundle})

        def failed(code):
            self.store.missions.save_review_revision(task_id, {**revision, "status": "failed", "error_code": code})

        # A reader must not see "validating" without its worker and mistake
        # the transition for an interrupted validation.
        with self.store.missions.consistent_view():
            self.store.missions.save_review_revision(task_id, revision)
            if revision["status"] == "validating":
                self._launch(task_id, validate(), on_failure=failed)

    async def revalidate_changes(self, task_id, candidate_id):
        return await self.runtime.submit(self._execute_control(self._retry_candidate, task_id, candidate_id))

    async def _retry_candidate(self, task_id, candidate_id):
        async with self._control(task_id):
            listing = self.change_files(task_id, "task", None, None)
            if listing["candidate_id"] != candidate_id:
                raise _changed()
            if listing["candidate_status"] not in {"failed", "interrupted"} or not listing["can_undo"]:
                raise ForgePilotError("invalid_state", "当前候选不可重新验证")
            revision = self.store.missions.review_revision(task_id)
            revision.update(status="validating", error_code=None,
                            validation_attempt=revision.get("validation_attempt", 1) + 1)
            self._publish_candidate(task_id, revision)
            return self.change_files(task_id, "task", None, None)
