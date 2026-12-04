"""Integrity checks on the graph representation stored at task admission."""
import json

from ..artifacts.canonical import content_sha256, unique_json_pairs
from ..errors import ForgePilotError
from .models import GraphDefinition


def read_frozen_graph(run) -> GraphDefinition:
    """Check the complete stored representation before interpreting its Agent contracts."""
    try:
        payload = json.loads(run["definition_json"], object_pairs_hook=unique_json_pairs)
        graph = GraphDefinition.from_dict(payload)
        if (graph.graph_id != run["graph_id"] or graph.version != run["graph_version"]
                or graph.definition_hash != run["definition_hash"]
                or content_sha256(payload) != content_sha256(graph.to_dict())):
            raise ValueError("Invalid frozen definition")
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
        raise ForgePilotError("graph_definition", "Frozen graph definition or hash changed") from None
    return graph
