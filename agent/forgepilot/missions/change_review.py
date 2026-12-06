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
        workspace = service.graphs.workspace_record(task_id)
        self.repository_path = workspace["repository_path"] if workspace else None
        frozen = metadata.get("source_baseline") or {}
        self.base_commit = frozen.get("task_commit") or (workspace and workspace["base_ref"])
        self.candidate_commit = None
        definition = GraphDefinition.from_dict(json.loads(run["definition_json"]))
        writers = {node.node_id for node in definition.nodes if recovery_role(node) == "writer"}
        if scope == "node":
            if node_id not in writers or service.graphs.attempt_record(task_id, node_id, attempt) is None:
                raise ForgePilotError("change_not_found", "Writer attempt does not belong to this mission")
            files, _ = self.writer_files(node_id, attempt)
        else:
            evaluators = {node.node_id for node in definition.nodes
                          if node.node_type is NodeType.DELIVERY or recovery_role(node) == "validator"}
            files = self.task_files(snapshot, writers, evaluators, run["plan_artifact_id"])
        self.files = {file.path: file for file in files if file.before_sha256 != file.after_sha256
                      and service.store.redactor.permits_file_text(file.path)
                      and not any(excluded(part) for part in validate_relative(file.path).split("/"))}
        self.index = [self.files[path].metadata() for path in sorted(self.files)]
        identity = [task_id, scope, node_id, attempt, self.base_commit, self.sources, self.attempts, self.index]
        self.comparison_id = content_sha256(identity)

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
                    report = self.owned(item.content.validation_report_artifact_id)
                    candidate = self.validated_changes(report)
                    if candidate and candidate.artifact_id == item.content.change_set_artifact_id:
                        self.sources.extend([artifact_id, candidate.artifact_id])
                        self.candidate_commit = item.content.commit
                        self.attempts.extend((n.node_id, n.attempt) for n in snapshot.nodes
                                             if n.node_id in writers and n.status is NodeStatus.SUCCEEDED)
                        return artifact_files(candidate)
                if isinstance(item.content, ValidationReport):
                    reports.append(item)

        baseline = next((cp for cp in self.checkpoints if cp.head_commit == self.base_commit and cp.head_commit), None)
        if baseline is None:
            baseline = next((cp for cp in self.checkpoints
                             if cp.checkpoint_type == "plan_approved" and cp.head_commit), None)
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
        # Imported history can lack node output links. Only a unique
        # validator -> workspace ChangeSet relation identifies a cumulative view.
        if not plan_id:
            return []
        historical = self.service.store.artifacts.list_for_task(self.task_id)
        candidates = {}
        nodes = {node.node_id for node in snapshot.nodes}
        for item in historical:
            if item.producer_node in nodes and item.producer == "validator.v1" and isinstance(item.content, ValidationReport):
                candidate = self.validated_changes(item)
                if (candidate and candidate.producer_node == item.producer_node
                        and candidate.content.execution_plan_artifact_id == plan_id):
                    candidates[candidate.artifact_id] = candidate
        if len(candidates) == 1:
            plan = self.owned(plan_id).content
            if not isinstance(plan, ExecutionPlan):
                return []
            approved = {path_key(path) for step in plan.steps for path in step.expected_files}
            self.sources.extend(candidates)
            return [file for file in artifact_files(next(iter(candidates.values()))) if path_key(file.path) in approved]
        return []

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
            if digest in cached and cached[digest] is None:
                denied()
            if digest is not None:
                commits = [cp.head_commit for cp in self.checkpoints
                           if cp.head_commit and cp.file_hashes.get(file.path) == digest]
                if self.candidate_commit and digest == file.after_sha256:
                    commits.append(self.candidate_commit)
                if commits or digest not in cached:
                    commits.append(self.base_commit)
                    text = self.committed_text(file.path, digest, commits)
                if text is None and digest in cached:
                    text = cached[digest].decode("utf-8")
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
