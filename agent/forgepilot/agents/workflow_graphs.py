"""Shared pieces of the frozen implementation and delivery graphs."""
from ..artifacts.canonical import content_sha256
from ..errors import ForgePilotError
from ..orchestration.models import GraphDefinition, NodeDefinition, NodeType
from .legacy_definitions import legacy_builtin_limits, read_legacy_limits
from .registry import legacy_definition


LEGACY_DELIVERY_GRAPH_IDS = frozenset({
    "validated-delivery.v1", "validated-delivery-single.v1", "task-analysis-delivery.v1",
    "task-analysis-delivery-locked.v1", "task-analysis-delivery-single-locked.v1",
})
_PREVIOUS_ANALYSIS_DELIVERY_IDS = frozenset(f"task-analysis-delivery.v{v}" for v in (2, 3, 4))
LEGACY_ORDINARY_ANALYSIS_IDS = _PREVIOUS_ANALYSIS_DELIVERY_IDS | {
    "task-analysis.v1", "task-analysis-implementation.v1",
}
ORDINARY_ANALYSIS_DELIVERY_IDS = _PREVIOUS_ANALYSIS_DELIVERY_IDS | {"task-analysis-delivery.v5"}
MULTI_AGENT_DELIVERY_IDS = frozenset(f"validated-delivery.v{v}" for v in (2, 3, 4))
SINGLE_AGENT_DELIVERY_IDS = frozenset(f"validated-delivery-single.v{v}" for v in (2, 3, 4))
# Locked analysis graphs retain their v2 ID even with a v3/v4 graph version.
LOCKED_ANALYSIS_DELIVERY_IDS = frozenset({
    "task-analysis-delivery-locked.v2", "task-analysis-delivery-single-locked.v2",
})
ANALYSIS_REQUEST_NODES = frozenset({"analyze_task", "draft_task_spec"})


def analysis_request_node(graph):
    """Find the host-frozen request in an ordinary, historical or locked analysis."""
    return next((node for node in graph.nodes if node.node_id in ANALYSIS_REQUEST_NODES), None)


def analysis_evidence_node(graph):
    """Find the evidence the approval gate consumes, including on a stored snapshot."""
    return next((node for node in graph.nodes if node.node_id in {"analyze_task", "join_evidence"}), None)


def execution_approval(**settings) -> NodeDefinition:
    return NodeDefinition("execution_approval", NodeType.HUMAN_GATE, "execution_approval",
                          settings={"checkpoint_type": "plan_approved", **settings})


def analysis_with_approval(analysis: GraphDefinition, gate: NodeDefinition) -> tuple[NodeDefinition, ...]:
    """Join the fragments at their shared gate, keeping the execution settings."""
    analysis_gate = analysis.node(gate.node_id)
    return (
        *(node for node in analysis.nodes if node.node_id != gate.node_id),
        gate.with_dependencies(analysis_gate.dependencies),
    )


def verify_workflow_graph(frozen: GraphDefinition, expected: GraphDefinition, message: str) -> GraphDefinition:
    """Match a complete workflow in one schema generation. Keep its original execution identity."""
    if frozen == expected and frozen.definition_hash == expected.definition_hash:
        return frozen
    # A v1 workflow stored full identities for *all* Agent nodes. Mixed schema
    # or prompt generations cannot inherit the permissions of an approved graph.
    projected = frozen.to_dict()
    for node in projected["nodes"]:
        if node["node_type"] != NodeType.AGENT.value:
            continue
        definition = legacy_definition(node["agent_id"], node["agent_definition_hash"])
        if definition is None:
            raise ForgePilotError("graph_definition", message)
        node["agent_definition_hash"] = definition.definition_hash
        settings = node["settings"]
        if "limits" in settings:
            # Only the implementer accepted host-selected limits. Every repair
            # round froze the exact built-in limits, including the retired keys.
            if node["handler"] == "repair.v1" and settings["limits"] != legacy_builtin_limits(definition).model_dump():
                raise ForgePilotError("graph_definition", message)
            try:
                settings["limits"] = read_legacy_limits(settings["limits"]).model_dump(mode="json")
            except (TypeError, ValueError):
                raise ForgePilotError("graph_definition", message) from None
    if content_sha256(projected) != content_sha256(expected.to_dict()):
        raise ForgePilotError("graph_definition", message)
    return frozen
