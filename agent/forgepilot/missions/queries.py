"""Mission history and workbench projections."""
from dataclasses import asdict
import json

from ..agents.project_context import ProjectContext
from ..agents.workflow_graphs import (ANALYSIS_REQUEST_NODES, LEGACY_DELIVERY_GRAPH_IDS, MULTI_AGENT_DELIVERY_IDS,
                                     ORDINARY_ANALYSIS_DELIVERY_IDS)
from ..mission_events import safe_event_data
from ..orchestration.analysis_review import AnalysisReviewStore
from ..orchestration.models import GraphDefinition, NodeDefinition, NodeStatus, NodeType
from ..orchestration.recovery import node_retry_action
from .change_review import MissionChangeReview


def missing_frozen_config(metadata, snapshot):
    if (metadata.get("source_baseline") is None
            and snapshot.graph_id in ORDINARY_ANALYSIS_DELIVERY_IDS | MULTI_AGENT_DELIVERY_IDS):
        return ("This historical task has no frozen source/build selection; it remains readable, "
                "but must be recreated before execution or recovery")
    if snapshot.graph_version >= 4 and metadata.get("tool_selection") is None:
        return "Frozen Mission tool selection is missing"
    return None


class MissionQueries:
    @staticmethod
    def executable_graph(metadata, run, snapshot):
        return (bool(run["definition_json"]) and snapshot.graph_id not in LEGACY_DELIVERY_GRAPH_IDS
                and not missing_frozen_config(metadata, snapshot))

    def list_page(self, limit: int = 20, before: str | None = None, *,
                  repository_path: str | None = None, status: str | None = None):
        page = self.store.missions.list_page(limit, before, repository_path=repository_path, status=status)
        page["items"] = safe_event_data(self.store.redactor, page["items"])
        return page

    def get(self, task_id):
        self._reconcile_delivery(task_id)
        metadata, run, sequence, review, tool_context = self.store.missions.mission_view(task_id)
        review = asdict(review) if review is not None else None
        result = {key: run[key] for key in ("task_id", "status", "current_revision", "graph_id",
            "graph_version", "created_at", "updated_at", "finished_at")}
        result.update({key: metadata[key] for key in ("repository_path", "request", "task_type",
            "orchestration_mode", "base_ref", "toolchain_profile")})
        result.update(review=review, last_event_id=f"{task_id}:{sequence}" if sequence else None,
                      recovery_required=bool(run["recovery_required"]))
        result.update(source_baseline=metadata.get("source_baseline"), build_selection=metadata.get("build_selection"))
        # Display the original host decision, including after restart or writes.
        # Historical graphs without this context retain the ordinary workflow.
        nodes = json.loads(run["definition_json"])["nodes"] if run["definition_json"] else ()
        source = next((node for node in nodes if node["node_id"] in ANALYSIS_REQUEST_NODES), None)
        context = source.get("settings", {}).get("request", {}).get("project_context") if source else None
        result["project_context"] = ProjectContext.model_validate(context).model_dump(mode="json") if context else None
        result.update(use_rag=metadata.get("use_rag", False), mcp_server_ids=metadata.get("mcp_server_ids", []),
                      tool_context=tool_context)
        return safe_event_data(self.store.redactor, result)

    def observability(self, task_id):
        self._metadata(task_id)
        return self.store.missions.observability(task_id)

    def mission_skills(self, task_id):
        return {"task_id": task_id, **self.store.skills.mission_usage(task_id)}

    def _pending_actions(self, snapshot, run):
        if snapshot.status is not NodeStatus.AWAITING_HUMAN:
            return {}
        # A published expansion can be decided after restart. Execution approval
        # requires recovery confirmation first.
        scope_node = self.scope_expansions.pending_node(snapshot.task_id)
        if scope_node is not None:
            return {scope_node: "scope_expansion"}
        if run["recovery_required"] or not run["scope_hash"]:
            return {}
        gate = next((node for node in snapshot.nodes if node.node_id == AnalysisReviewStore.gate_id), None)
        if (gate and gate.node_type is NodeType.HUMAN_GATE and gate.status is NodeStatus.AWAITING_HUMAN
                and gate.result and gate.result.status is NodeStatus.AWAITING_HUMAN
                and run["task_spec_artifact_id"] in gate.result.output_artifact_ids
                and run["plan_artifact_id"] in gate.result.output_artifact_ids):
            return {gate.node_id: "execution"}
        return {}

    def graph(self, task_id):
        with self.store.missions.graph_view(task_id) as (metadata, run, snapshot):
            actionable = self.executable_graph(metadata, run, snapshot) and self.store.missions.review_revision(task_id) is None
            approvals = self._pending_actions(snapshot, run) if actionable else {}
            retries = {}
            if actionable and run["recovery_required"] and snapshot.status is NodeStatus.AWAITING_HUMAN:
                retries = {node_id: ["resume"] for node_id in self.store.missions.paused_recovery_nodes(task_id)}
        if run["definition_json"]:
            definition = json.loads(run["definition_json"])
            definition_hash = snapshot.definition_hash
        else:
            # The desktop loads the graph before opening history. Show only
            # the recorded nodes, without inferring handlers or dependencies.
            history = GraphDefinition(snapshot.graph_id, snapshot.graph_version, tuple(
                NodeDefinition(n.node_id, n.node_type, "unavailable") for n in snapshot.nodes))
            definition, definition_hash = history.to_dict(), history.definition_hash
        if actionable:
            states = {state.node_id: state for state in snapshot.nodes}
            for node in GraphDefinition.from_dict(definition).nodes:
                action = node_retry_action(states[node.node_id], node, graph_status=snapshot.status,
                                           recovery_required=bool(run["recovery_required"]))
                if action:
                    retries[node.node_id] = [action]
        result = dict(task_id=task_id, graph_id=snapshot.graph_id, graph_version=snapshot.graph_version,
            definition_hash=definition_hash, status=snapshot.status.value,
            current_revision=snapshot.revision, definition=definition, nodes=[{
                "node_id": n.node_id, "node_type": n.node_type.value, "status": n.status.value,
                "attempt": n.attempt, "result": n.result.to_dict() if n.result else None,
                "pending_action": approvals.get(n.node_id), "retry_actions": retries.get(n.node_id, []),
            } for n in snapshot.nodes])
        return safe_event_data(self.store.redactor, result)

    def artifacts(self, task_id):
        self._metadata(task_id)
        return {"task_id": task_id, "items": [self._artifact(item)
            for item in self.store.artifacts.list_for_task(task_id)]}

    def _artifact(self, item):
        return safe_event_data(self.store.redactor, item.model_dump(mode="json"))

    def artifact(self, task_id, artifact_id):
        self._metadata(task_id)
        return self._artifact(self.store.missions.owned_artifact(task_id, artifact_id))

    def _candidate_artifacts(self, task_id, artifact_type):
        from ..agents.delivery import revision_node_id
        with self.store.missions.consistent_view():
            revision = self.store.missions.review_revision(task_id)
            values = [item for item in self.artifacts(task_id)["items"] if item["artifact_type"] == artifact_type]
        if revision is None:
            return values, values[-1] if values else None
        if revision["status"] in {"editing", "awaiting_scope", "edit_failed"}:
            # This is the writer's input HEAD, not a validation of its output.
            return values, None
        if revision["status"] == "ready":
            bundle = self.store.missions.owned_artifact(task_id, revision["bundle_id"]).content
            published = (bundle.change_set_artifact_id if artifact_type == "ChangeSet"
                         else bundle.validation_report_artifact_id)
            return values, next((item for item in values if item["artifact_id"] == published), None)
        head = revision.get("head_commit")
        producer = revision_node_id(head, "validation_0", revision.get("validation_attempt", 1)) if head else None
        current = next((item for item in reversed(values) if item["producer_node"] == producer), None)
        return values, current

    def diff(self, task_id):
        values, current = self._candidate_artifacts(task_id, "ChangeSet")
        patch = "".join(file["unified_diff"] for file in current["content"]["files"]) if current else ""
        return {"task_id": task_id, "patch": patch, "change_sets": values}

    def change_files(self, task_id, scope, node_id, attempt):
        with self.store.missions.graph_view(task_id) as view:
            review = MissionChangeReview(self, task_id, scope, node_id, attempt, *view)
            return review.listing()

    def change_file(self, task_id, scope, node_id, attempt, path, comparison_id):
        with self.store.missions.graph_view(task_id) as view:
            review = MissionChangeReview(self, task_id, scope, node_id, attempt, *view)
            file, cached = review.selected(path, comparison_id)
        return review.detail(file, cached)

    def validation(self, task_id):
        values, latest = self._candidate_artifacts(task_id, "ValidationReport")
        return {"task_id": task_id, "items": values, "latest": latest}

    def scope_expansion(self, task_id):
        self._metadata(task_id)
        proposal = self.scope_expansions.preview(task_id)
        partial = proposal["partial_change_set_artifact_id"]
        patch = ""
        if partial is not None:
            artifact = self.store.missions.owned_artifact(task_id, partial)
            patch = "".join(file.unified_diff for file in artifact.content.files)
        return safe_event_data(self.store.redactor, {**proposal, "partial_patch": patch})
