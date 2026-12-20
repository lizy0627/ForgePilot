"""Version-bound workbench decisions and validation of the resulting task candidate."""
import asyncio
from functools import partial
import re
from uuid import uuid4

from ..errors import ForgePilotError
from ..orchestration.workspace import WorkspaceSnapshot
from .change_review import MissionChangeReview


def _changed():
    return ForgePilotError("comparison_changed", "候选内容已变化，请刷新任务变更")


def _candidate_snapshot(review):
    checkpoint, revision = review.checkpoints[-1], review.revision
    head = revision["head_commit"] if revision else checkpoint.head_commit
    hashes = revision["file_hashes"] if revision else checkpoint.file_hashes
    if review.changed_versions(hashes) != review.versions:
        raise _changed()
    return WorkspaceSnapshot(checkpoint.workspace_id, review.task_id, head, hashes)


def _selected_text(text, selection):
    # Match ChangeLines' CR/LF/CRLF grammar. Python splitlines also treats
    # e.g. U+2028 as a terminator, which would shift the displayed coordinates.
    invalid = ForgePilotError("invalid_request", "请在新文件中重新选择有效的代码片段")
    lines = list(re.finditer(r"[^\r\n]*(?:\r\n?|\n|$)", text))

    def position(side):
        line, column = selection[side + "_line"], selection[side + "_column"]
        if not 1 <= line < len(lines):
            raise invalid
        match = lines[line - 1]
        raw = match.group().rstrip("\r\n").encode("utf-16-le")
        if column * 2 > len(raw):
            raise invalid
        try:
            return match.start() + len(raw[:column * 2].decode("utf-16-le"))
        except UnicodeDecodeError:
            raise invalid from None  # A column cannot split a surrogate pair.

    selected = text[position("start"):position("end")]
    if not selected.strip():
        raise invalid
    return selected


class MissionChangeDecisions:
    async def revise_changes(self, task_id, **selection):
        return await self.runtime.submit(self._execute_control(self._revise_changes, task_id, selection))

    async def _revise_changes(self, task_id, selection):
        async with self._control(task_id):
            self._reconcile_delivery(task_id, holding_control=True)
            with self.store.missions.graph_view(task_id) as view:
                review = MissionChangeReview(self, task_id, "task", None, None, *view)
                if selection["candidate_id"] != review.candidate_id or not any(
                        f["path"] == selection["path"] and f["version_id"] == selection["version_id"]
                        for f in review.index):
                    raise _changed()
                if not review.listing()["can_revise"]:
                    raise ForgePilotError("invalid_state", "请在本轮结束后确认选区并提交")
                file, cached = review.selected(selection["path"], review.comparison_id)
            detail = await asyncio.to_thread(review.detail, file, cached)
            if detail["availability"] != "full" or not detail["after"]["exists"]:
                raise ForgePilotError("invalid_request", "当前文件没有可选的新版本源码")
            selected = _selected_text(detail["after"]["text"], selection)
            if not all(self.store.redactor.permits_file_text(s) for s in (selected, selection["requirement"])):
                raise ForgePilotError("permission_denied", "选区或要求包含受保护内容")
            expected = _candidate_snapshot(review)
            workspace = self._workspace(task_id)
            # A pending delivery can have the same HEAD and file hashes. It
            # still owns this candidate until delivery recovery settles.
            if workspace.record(task_id)["status"] != "active":
                raise ForgePilotError("invalid_state", "工作树尚未就绪，请先完成当前操作")
            if await asyncio.to_thread(workspace.inspect_task, task_id) != expected:
                raise _changed()
            previous = review.revision
            number = previous["number"] + 1 if previous else 1
            checkpoint_id = previous["checkpoint_id"] if previous else review.checkpoints[-1].checkpoint_id
            revision = dict(number=number, status="editing", writer_node=f"candidate_{number}_implementer",
                attempt=1, checkpoint_id=checkpoint_id, workspace_id=expected.workspace_id,
                head_commit=expected.head_commit, file_hashes=dict(expected.file_hashes), paths=[],
                feedback=dict(selection, task_id=task_id, selected_text=selected))
            self._publish_candidate(task_id, revision)
            return self.change_files(task_id, "task", None, None)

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
                expected = _candidate_snapshot(review)
                paths = [entry["path"] for entry in selected]
                revision = dict(number=revision["number"] + 1 if revision else 1, status="applying",
                    checkpoint_id="review-" + uuid4().hex, workspace_id=expected.workspace_id,
                    before_head=expected.head_commit, before_files=dict(expected.file_hashes), paths=paths,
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
        def checkpoint_edit(checkpoint):
            baseline = next(cp for cp in self.store.checkpoints.list_for_task(task_id)
                            if cp.checkpoint_type == "plan_approved")
            revision.update(status="empty" if checkpoint.file_hashes == baseline.file_hashes else "validating",
                checkpoint_id=checkpoint.checkpoint_id, head_commit=checkpoint.head_commit,
                file_hashes=dict(checkpoint.file_hashes))

        async def run():
            self.capacity.acquire("mission_candidate", task_id, message="Mission capacity reached")
            try:
                workflow = self._workflow(task_id)
                if revision["status"] == "editing":
                    try:
                        checkpoint = await workflow.edit_candidate(task_id, revision)
                    except asyncio.CancelledError:
                        # The shielded writer has drained. A checkpoint can win
                        # the shutdown race; retain it without replaying the model.
                        checkpoint = self.store.checkpoints.for_attempt(
                            task_id, revision["writer_node"], revision["attempt"])
                        if checkpoint:
                            checkpoint_edit(checkpoint)
                        else:
                            revision.update(status="edit_failed", error_code="application_interrupted")
                        self.store.missions.save_review_revision(task_id, revision)
                        raise
                    if checkpoint is None:
                        revision.update(status="awaiting_scope")
                    else:
                        checkpoint_edit(checkpoint)
                    self.store.missions.save_review_revision(task_id, revision)
                    if revision["status"] != "validating":
                        return
                bundle = await workflow.revalidate_candidate(task_id, checkpoint_id=revision["checkpoint_id"],
                    head_commit=revision["head_commit"], file_hashes=revision["file_hashes"],
                    attempt=revision.get("validation_attempt", 1))
            finally:
                self.capacity.release("mission_candidate", task_id)
            self.store.missions.save_review_revision(task_id, {**revision, "status": "ready", "bundle_id": bundle})

        def failed(code):
            status = "edit_failed" if revision["status"] == "editing" else "failed"
            self.store.missions.save_review_revision(task_id, {**revision, "status": status, "error_code": code})

        # A reader must not see "validating" without its worker and mistake
        # the transition for an interrupted validation.
        with self.store.missions.consistent_view():
            self.store.missions.save_review_revision(task_id, revision)
            if revision["status"] in {"editing", "validating"}:
                self._launch(task_id, run(), on_failure=failed)

    async def revalidate_changes(self, task_id, candidate_id):
        return await self.runtime.submit(self._execute_control(self._retry_candidate, task_id, candidate_id))

    async def _retry_candidate(self, task_id, candidate_id):
        async with self._control(task_id):
            listing = self.change_files(task_id, "task", None, None)
            if listing["candidate_id"] != candidate_id:
                raise _changed()
            if listing["candidate_status"] not in {"failed", "edit_failed", "interrupted"} or not listing["can_undo"]:
                raise ForgePilotError("invalid_state", "当前候选不可重新验证")
            revision = self.store.missions.review_revision(task_id)
            revision.update(status="validating", error_code=None,
                            validation_attempt=revision.get("validation_attempt", 1) + 1)
            self._publish_candidate(task_id, revision)
            return self.change_files(task_id, "task", None, None)
