"""Resolve workbench comparisons from published Mission results and writer attempts."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from ..artifacts.canonical import content_sha256
from ..artifacts.models import ChangeSet, DeliveryBundle, ExecutionPlan, ValidationReport
from ..errors import ForgePilotError
from ..git import SafeGit
from ..orchestration.models import GraphDefinition, NodeStatus, NodeType
from ..orchestration.recovery import recovery_role
from ..path_identity import path_key
from ..repository import excluded
from ..workspace_safety import validate_relative


@dataclass(frozen=True)
class FileChange:
    path: str
    before_sha256: str | None
    after_sha256: str | None
    patch: str | None = None

    def metadata(self):
        kind = "modified"
        if self.before_sha256 is None:
            kind = "added"
        elif self.after_sha256 is None:
            kind = "deleted"
        return dict(path=self.path, change_type=kind, before_sha256=self.before_sha256,
                    after_sha256=self.after_sha256)


def artifact_files(changes):
    return [FileChange(file.path, file.before_sha256, file.after_sha256, file.unified_diff)
            for file in changes.content.files]


class MissionChangeReview:
    """One read snapshot, shared by the file index and the selected-file lookup."""

    def __init__(self, service, task_id, scope, node_id, attempt, metadata, run, snapshot):
        self.service = service
        self.task_id = task_id
        self.attempts = []
        self.sources = []
        self.checkpoints = service.store.checkpoints.list_for_task(task_id)
        self.baseline = next((cp for cp in self.checkpoints if cp.checkpoint_type == "plan_approved"), None)
        workspace = service.graphs.workspace_record(task_id)
        self.repository_path = workspace["repository_path"] if workspace else None
        frozen = metadata.get("source_baseline") or {}
        self.base_commit = frozen.get("task_commit") or (workspace and workspace["base_ref"])
        self.candidate_commit = None
        self.scope, self.node_id, self.attempt = scope, node_id, attempt
        self.executable = service.executable_graph(metadata, run, snapshot)
        self.revision = service.store.missions.review_revision(task_id) if scope == "task" else None
        self.undo_pending = False
        if run["definition_json"]:
            nodes = GraphDefinition.from_dict(json.loads(run["definition_json"])).nodes
            writers = {node.node_id for node in nodes if recovery_role(node) == "writer"}
            validators = {node.node_id for node in nodes if recovery_role(node) == "validator"}
        else:
            # Older databases retained node states without executable definitions.
            nodes = snapshot.nodes
            writers = {cp.node_id for cp in self.checkpoints if cp.checkpoint_type in {"implementation", "repair"}}
            validators = {cp.node_id for cp in self.checkpoints if cp.checkpoint_type == "validated"}
        deliveries = {node.node_id for node in nodes if node.node_type is NodeType.DELIVERY}
        if scope == "node":
            writers.update(cp.node_id for cp in self.checkpoints if cp.checkpoint_type == "implementation"
                           and cp.node_id.startswith("candidate_"))
            if node_id in writers and service.graphs.attempt_record(task_id, node_id, attempt):
                files, _ = self.writer_files(node_id, attempt)
            elif node_id in deliveries:
                result = service.graphs.attempt_result(task_id, node_id, attempt)
                files = None
                if result and result.status is NodeStatus.SUCCEEDED:
                    for artifact_id in result.output_artifact_ids:
                        bundle = self.owned(artifact_id)
                        if bundle.producer_node == node_id and isinstance(bundle.content, DeliveryBundle):
                            files = self.bundle_files(bundle, writers, snapshot)
                            break
                if files is None:
                    raise ForgePilotError("change_not_found", "No published bundle for this delivery attempt")
            else:
                raise ForgePilotError("change_not_found", "Change attempt does not belong to this mission")
        else:
            files = self.task_files(snapshot, writers, validators | deliveries, run["plan_artifact_id"])
            if self.revision:
                files = self.revised_files(files)
        self.net = {file.path: file for file in files if file.before_sha256 != file.after_sha256}
        self.files = {file.path: file for file in self.net.values()
                      if service.store.redactor.permits_file_text(file.path)
                      and not any(excluded(part) for part in validate_relative(file.path).split("/"))}
        self.index = [self.files[path].metadata() for path in sorted(self.files)]
        identity = [task_id, scope, node_id, attempt, self.base_commit, self.sources, self.attempts, self.index]
        self.comparison_id = content_sha256(identity)
        candidate = (self.revision["checkpoint_id"], self.revision["status"] == "applying") if self.revision else None
        if self.revision and "writer_node" in self.revision:
            # Checkpoint publication alone does not invalidate a draft written
            # against the final live bytes of this same attempt.
            candidate = (self.revision["writer_node"], self.revision["attempt"])
        self.versions = {(p, f.before_sha256, f.after_sha256) for p, f in self.net.items()}
        self.candidate_id = content_sha256([task_id, scope, self.base_commit, candidate, sorted(self.versions)])
        kept = service.store.missions.kept_versions(task_id) if scope == "task" else {}
        for entry in self.index:
            version = content_sha256([task_id, scope, self.base_commit, entry])
            entry.update(version_id=version, kept=kept.get(entry["path"]) == version)

    def revised_files(self, originals):
        revision = self.revision
        self.sources.append(revision["checkpoint_id"])
        self.candidate_commit = revision.get("head_commit") or revision["before_head"]
        if revision["status"] == "applying":
            # Never sample a batch between writes. Once interrupted, show only
            # the preimages or restored bytes actually found in the worktree.
            versions = self.service._applying_reviews.get(self.task_id)
            if versions is None:
                self.undo_pending = True
                before = revision["before_files"]
                hashes = self.service._workspace(self.task_id).inspect_task(self.task_id).file_hashes
                targets = revision["baseline_targets"]
                if any(hashes.get(p) not in (before.get(p), targets.get(p, before.get(p)))
                       for p in before.keys() | hashes.keys() | targets.keys()):
                    raise ForgePilotError("workspace_changed", "撤销中断后工作树另有改动，请检查任务工作树")
                versions = self.changed_versions(hashes)
        else:
            # The original graph remains immutable. Follow each completed edit
            # for its stored bytes, and overlay only this writer's live writes.
            self.attempts.extend((cp.node_id, cp.attempt) for cp in self.checkpoints
                                 if cp.checkpoint_type == "implementation" and cp.node_id.startswith("candidate_"))
            hashes = revision["file_hashes"]
            if revision["status"] == "editing":
                writer = revision["writer_node"], revision["attempt"]
                if writer not in self.attempts:
                    self.attempts.append(writer)
                hashes = self.service.store.missions.writer_manifest(self.task_id, *writer, hashes)
            versions = self.changed_versions(hashes)
        # Recompute against the original approval, even for successive revisions.
        # Keep historical hunks only when both endpoint hashes still match.
        patches = {(f.path, f.before_sha256, f.after_sha256): f.patch for f in originals}
        return [FileChange(*key, patch=patches.get(key)) for key in versions]

    def changed_versions(self, hashes):
        base = self.baseline.file_hashes
        return {(p, base.get(p), hashes.get(p)) for p in base.keys() | hashes.keys()
                if base.get(p) != hashes.get(p)}

    def listing(self):
        task_id, service = self.task_id, self.service
        status = self.revision["status"] if self.revision else "original"
        operation = service._running.get(task_id)
        running = operation is not None and not operation.done()
        if status in {"validating", "editing"} and not running:
            status = "interrupted"
        active = (self.scope == "task" and self.executable and self.baseline is not None
                  and not service.store.missions.was_delivered(task_id))
        applying = status == "applying"
        busy = running or (applying and not self.undo_pending)
        # A paused repair can already have an implementation checkpoint.
        # Its partial writes must first go through the writer's own recovery.
        completed = {(cp.node_id, cp.attempt) for cp in self.checkpoints
                     if cp.checkpoint_type in {"implementation", "repair"}}
        checkpointed = (bool(completed) and completed.issuperset(self.attempts)
                        and not (self.revision and self.revision["status"] in {"editing", "awaiting_scope"}))
        stable = active and not busy and bool(self.files) and checkpointed and not applying
        return dict(task_id=task_id, scope=self.scope, node_id=self.node_id, attempt=self.attempt,
                    comparison_id=self.comparison_id, candidate_id=self.candidate_id, files=self.index,
                    can_revise=stable and any(f.after_sha256 for f in self.files.values()),
                    pending_scope_node=self.revision["writer_node"] if status == "awaiting_scope" else None,
                    feedback_history=service.store.missions.feedback_history(task_id) if self.revision else [],
                    can_keep=active and bool(self.files) and not applying,
                    can_undo=stable or (active and not busy and self.undo_pending),
                    undo_busy=active and busy, undo_pending=self.undo_pending, candidate_status=status,
                    bundle_id=self.revision.get("bundle_id") if status == "ready" else None,
                    empty_candidate=status == "empty")

    def owned(self, artifact_id):
        return self.service.store.missions.owned_artifact(self.task_id, artifact_id)

    def writer_files(self, node_id, attempt):
        self.attempts.append((node_id, attempt))
        checkpoint = next((cp for cp in self.checkpoints if cp.node_id == node_id and cp.attempt == attempt), None)
        result = checkpoint.result if checkpoint else self.service.graphs.attempt_result(self.task_id, node_id, attempt)
        if result:
            for artifact_id in result.output_artifact_ids:
                artifact = self.owned(artifact_id)
                if artifact.producer_node == node_id and isinstance(artifact.content, ChangeSet):
                    self.sources.append(artifact_id)
                    return artifact_files(artifact), artifact_id
        rows = self.service.store.missions.list_review_files(self.task_id, node_id, attempt)
        return [FileChange(**row) for row in rows], None

    def validated_changes(self, report):
        parents = (self.owned(artifact_id) for artifact_id in report.parent_artifact_ids)
        matches = [item for item in parents if item.producer == "workspace.v1"
                   and isinstance(item.content, ChangeSet)]
        return matches[0] if len(matches) == 1 else None

    def bundle_files(self, bundle, writers, snapshot):
        report = self.owned(bundle.content.validation_report_artifact_id)
        candidate = self.validated_changes(report)
        if candidate and candidate.artifact_id == bundle.content.change_set_artifact_id:
            self.sources.extend([bundle.artifact_id, candidate.artifact_id])
            self.candidate_commit = bundle.content.commit
            self.attempts.extend((n.node_id, n.attempt) for n in snapshot.nodes
                                 if n.node_id in writers and n.status is NodeStatus.SUCCEEDED)
            return artifact_files(candidate)
        return None

    def task_files(self, snapshot, writers, evaluators, plan_id):
        # The published bundle binds the chosen candidate, even if other
        # artifacts were persisted by interrupted or later validation attempts.
        reports = []
        for node in snapshot.nodes:
            if not node.result or node.node_id not in evaluators:
                continue
            for artifact_id in node.result.output_artifact_ids:
                item = self.owned(artifact_id)
                if item.producer_node != node.node_id:
                    continue
                if isinstance(item.content, DeliveryBundle) and node.status is NodeStatus.SUCCEEDED:
                    files = self.bundle_files(item, writers, snapshot)
                    if files is not None:
                        return files
                if isinstance(item.content, ValidationReport):
                    reports.append(item)

        baseline = next((cp for cp in self.checkpoints if cp.head_commit == self.base_commit and cp.head_commit), None)
        if baseline is None:
            baseline = self.baseline
        net = {}
        writer_ids = set()
        unpublished = False
        for node in snapshot.nodes:
            # A failed/interrupted writer still owns its committed bytes. A
            # confirmed rollback resets the node to READY before its next claim;
            # the old attempt remains queryable in node scope only.
            if (node.node_id not in writers or not node.attempt
                    or node.status in {NodeStatus.PENDING, NodeStatus.READY, NodeStatus.SKIPPED}):
                continue
            if node.status is NodeStatus.CANCELLED and self.service.store.missions.cancelled_before_replay(
                    self.task_id, node.node_id, node.attempt):
                continue
            files, artifact_id = self.writer_files(node.node_id, node.attempt)
            if artifact_id:
                writer_ids.add(artifact_id)
            elif files:
                unpublished = True
            for file in files:
                previous = net.get(file.path)
                before = file.before_sha256
                if baseline:
                    before = baseline.file_hashes.get(file.path)
                elif previous:
                    before = previous.before_sha256
                # Keep the historical sequence of hunks when a cumulative
                # artifact is unavailable. Full views use the endpoint hashes.
                patch = (previous.patch or "") + (file.patch or "") if previous else file.patch
                net[file.path] = FileChange(file.path, before, file.after_sha256, patch)

        if not unpublished and writer_ids:
            for report in reversed(reports):
                candidate = self.validated_changes(report)
                if candidate and set(candidate.parent_artifact_ids) == (
                        writer_ids | {candidate.content.execution_plan_artifact_id}):
                    self.sources.append(candidate.artifact_id)
                    return artifact_files(candidate)
        if net or writer_ids or snapshot.status not in {NodeStatus.SUCCEEDED, NodeStatus.FAILED, NodeStatus.CANCELLED}:
            return net.values()
        return self.historical_files(snapshot, plan_id)

    def historical_files(self, snapshot, plan_id):
        # Imported history can lack node output links. Prefer the validator's
        # cumulative ChangeSet, then a unique one bound by a legacy checkpoint.
        # A completed task may have only a spec and plan. Avoid loading every
        # artifact a second time just to show an empty change list on reopen.
        artifacts = self.service.store.artifacts
        if not plan_id or artifacts.latest_metadata_for_task(self.task_id, "ChangeSet") is None:
            return []
        historical = artifacts.list_for_task(self.task_id)
        candidates = {}
        nodes = {node.node_id for node in snapshot.nodes}
        for item in historical:
            if item.producer_node in nodes and item.producer == "validator.v1" and isinstance(item.content, ValidationReport):
                candidate = self.validated_changes(item)
                if (candidate and candidate.producer_node == item.producer_node
                        and candidate.content.execution_plan_artifact_id == plan_id):
                    candidates[candidate.artifact_id] = candidate
        checkpoints = self.service.store.missions.legacy_review_checkpoints(self.task_id)
        if not candidates:
            bound = {artifact_id for artifact_id, _ in checkpoints}
            candidates = {item.artifact_id: item for item in historical
                          if item.artifact_id in bound and item.producer_node in nodes
                          and item.producer == "workspace.v1" and isinstance(item.content, ChangeSet)
                          and item.content.execution_plan_artifact_id == plan_id}
        if len(candidates) != 1:
            return []
        candidate, = candidates.values()
        plan = self.owned(plan_id).content
        if not isinstance(plan, ExecutionPlan):
            return []
        approved = {path_key(path) for step in plan.steps for path in step.expected_files}
        self.sources.append(candidate.artifact_id)
        commits = {head for artifact_id, head in checkpoints if artifact_id == candidate.artifact_id and head}
        if len(commits) == 1:
            self.candidate_commit, = commits
        return [file for file in artifact_files(candidate) if path_key(file.path) in approved]

    def selected(self, path, comparison_id):
        if comparison_id != self.comparison_id:
            raise ForgePilotError("comparison_changed", "Selected comparison has changed; reload the file list")
        if path not in self.files:
            raise ForgePilotError("change_not_found", "File does not belong to this comparison")
        cached = {}
        for node_id, attempt in self.attempts:
            row = self.service.store.missions.get_review_file(self.task_id, node_id, attempt, path)
            if row:
                for side in ("before", "after"):
                    digest, data = row[side + "_sha256"], row[side + "_bytes"]
                    if data is not None:
                        if sha256(data).hexdigest() != digest:
                            raise ForgePilotError("checkpoint_integrity", "Stored file text differs from its recorded hash")
                        cached[digest] = data
                    elif digest is not None:
                        cached[digest] = None  # Withheld at capture by the redactor.
        return self.files[path], cached

    def committed_text(self, path, digest, commits):
        """Only read immutable Git blobs, including after worktree removal."""
        versions = [oid for oid in dict.fromkeys(commits)
                    if oid and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid)]
        if not self.repository_path or not versions:
            return None
        try:
            git = SafeGit(self.repository_path, self.service.git_executable)
            for oid in versions:
                blob = git.run(["cat-file", "blob", f"{oid}:{path}"], allowed=(0, 128))
                if blob.returncode == 0 and sha256(blob.stdout).hexdigest() == digest:
                    try:
                        return blob.stdout.decode("utf-8")
                    except UnicodeDecodeError:
                        return None
        except ForgePilotError as exc:
            # The recorded writer bytes remain usable when Git is unavailable.
            if exc.code not in {"workspace_boundary", "workspace_git_busy", "git_config", "tool_missing"}:
                raise
        return None

    def detail(self, file, cached):
        def denied():
            raise ForgePilotError("permission_denied", "File content is protected by Mission review policy")

        def side(digest):
            text = None
            if digest in cached:
                # selected() verified these bytes. A live write should not need
                # a Git process for the unchanged side of every comparison.
                if cached[digest] is None:
                    denied()
                text = cached[digest].decode("utf-8")
            elif digest == sha256(b"").hexdigest():
                # An empty version is verifiable even after its blob is gone.
                text = ""
            elif digest is not None:
                commits = [cp.head_commit for cp in self.checkpoints
                           if cp.head_commit and cp.file_hashes.get(file.path) == digest]
                if self.candidate_commit and digest == file.after_sha256:
                    commits.append(self.candidate_commit)
                commits.append(self.base_commit)
                text = self.committed_text(file.path, digest, commits)
            if text is not None and not self.service.store.redactor.permits_file_text(text):
                denied()
            return dict(exists=digest is not None, sha256=digest, text=text)

        before, after = side(file.before_sha256), side(file.after_sha256)
        full = all(not part["exists"] or part["text"] is not None for part in (before, after))
        patch = None if full else file.patch
        if patch and not self.service.store.redactor.permits_file_text(patch):
            denied()
        return dict(comparison_id=self.comparison_id, path=file.path,
                    change_type=file.metadata()["change_type"], before=before, after=after,
                    availability="full" if full else "historical_patch_only",
                    unified_diff=patch)
