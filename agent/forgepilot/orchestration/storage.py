"""Persistence operations used by graph execution and recovery."""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, ContextManager, Mapping, Protocol

from ..artifacts.store import ArtifactStore
from .execution import ExecutionCoordinator, coordinator_for_storage
from .graph import ValidatedGraph
from .models import GraphEvent, GraphSnapshot, NodeResult, NodeStatus, PolicyAction


class GraphRepository(Protocol):
    def publication_boundary(self) -> ContextManager[None]: ...
    def recovery_boundary(self) -> ContextManager[None]: ...
    def snapshot(self, task_id: str) -> GraphSnapshot: ...
    def create_run(self, task_id: str, graph: ValidatedGraph, *,
                   inputs: tuple[tuple[str, str], ...] = (),
                   policy_hash: str | None = None) -> GraphSnapshot: ...
    def graph_events(self, task_id: str, *, after_sequence: int = 0) -> tuple[GraphEvent, ...]: ...
    def initial_inputs(self, task_id: str) -> tuple[tuple[str, str], ...]: ...
    def successful_result(self, key: str) -> NodeResult | None: ...
    def transition(self, task_id: str, node_id: str, *, expected_revision: int,
                   source: NodeStatus, target: NodeStatus, event_type: str = "node_state_changed",
                   payload: Mapping[str, Any] | None = None, graph_status: NodeStatus | None = None,
                   attempt: int | None = None, idempotency_key: str | None = None,
                   input_hash: str | None = None, agent_id: str | None = None,
                   result: NodeResult | None = None, policy_action: PolicyAction | None = None,
                   checkpoint_id: str | None = None,
                   input_artifacts: tuple[tuple[str, str], ...] = ()) -> GraphSnapshot: ...
    def approve(self, task_id: str, node_id: str, *, expected_revision: int,
                result: NodeResult, checkpoint_id: str | None = None,
                approval: Mapping[str, Any] | None = None) -> GraphSnapshot: ...
    def cancel(self, task_id: str, *, expected_revision: int, rejected_approval=None) -> GraphSnapshot: ...
    def finish_graph(self, task_id: str, *, expected_revision: int, status: NodeStatus) -> GraphSnapshot: ...
    def is_cancelled(self, task_id: str, node_id: str) -> bool: ...
    def recovery_required(self, task_id: str) -> bool: ...
    def run_record(self, task_id: str) -> dict: ...
    def attempt_record(self, task_id: str, node_id: str, attempt: int) -> dict | None: ...
    def frozen_inputs(self, task_id: str, node_id: str, attempt: int) -> tuple[tuple[str, str], ...] | None: ...
    def workspace_record(self, task_id: str) -> dict | None: ...
    def assert_recovery_storage(self) -> None: ...
    def verify_recovery_integrity(self) -> None: ...
    def reconcile_events(self, task_id: str, *, repair: bool = True) -> None: ...
    def save_recovery_plan(self, task_id: str, *, expected_revision: int, plan: dict) -> None: ...
    def apply_recovery(self, task_id: str, *, expected_revision: int, token: str,
                       changes: tuple[dict, ...]) -> GraphSnapshot: ...


@dataclass(frozen=True, slots=True)
class CheckpointRecord:
    checkpoint_id: str
    task_id: str
    node_id: str
    attempt: int
    checkpoint_type: str
    result: NodeResult
    workspace_id: str | None
    head_commit: str | None
    file_hashes: Mapping[str, str | None]
    input_artifacts: tuple[tuple[str, str], ...]
    output_artifacts: tuple[tuple[str, str], ...]
    idempotency_key: str
    ordinal: int
    created_at: str
    data_sha256: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "file_hashes", MappingProxyType(dict(self.file_hashes)))

    @property
    def data_hash(self) -> str:
        return self.data_sha256

    def to_dict(self) -> dict:
        return {
            "checkpoint_id": self.checkpoint_id, "task_id": self.task_id,
            "node_id": self.node_id, "attempt": self.attempt,
            "checkpoint_type": self.checkpoint_type, "result": self.result.to_dict(),
            "workspace_id": self.workspace_id, "head_commit": self.head_commit,
            "file_hashes": dict(self.file_hashes),
            "input_artifacts": [list(pair) for pair in self.input_artifacts],
            "output_artifacts": [list(pair) for pair in self.output_artifacts],
            "idempotency_key": self.idempotency_key, "ordinal": self.ordinal,
            "created_at": self.created_at,
        }


class CheckpointRepository(Protocol):
    def checkpoint_id_for(self, task_id: str, node_id: str, attempt: int) -> str: ...
    def save_intent(self, task_id: str, node_id: str, attempt: int, payload: dict) -> dict: ...
    def intent_for_attempt(self, task_id: str, node_id: str, attempt: int) -> dict | None: ...
    def intents_for_task(self, task_id: str) -> tuple[dict, ...]: ...
    def create(self, task_id: str, node_id: str, attempt: int, checkpoint_type: str,
               result: NodeResult, *, workspace_id: str | None = None,
               head_commit: str | None = None, file_hashes: Mapping[str, str | None] | None = None,
               input_artifacts=(), output_artifacts=(),
               idempotency_key: str | None = None) -> CheckpointRecord: ...
    def for_attempt(self, task_id: str, node_id: str, attempt: int) -> CheckpointRecord | None: ...
    def latest(self, task_id: str) -> CheckpointRecord | None: ...
    def list_for_task(self, task_id: str) -> tuple[CheckpointRecord, ...]: ...
    def verify(self, record: CheckpointRecord) -> None: ...


@dataclass(frozen=True)
class GraphStorage:
    graphs: GraphRepository
    checkpoints: CheckpointRepository
    artifacts: ArtifactStore


class GraphStorageOwner(Protocol):
    graph_storage: GraphStorage


def resolve_graph_storage(
    source: GraphStorage | GraphStorageOwner, coordinator: ExecutionCoordinator | None,
) -> tuple[GraphStorage, ExecutionCoordinator]:
    """Adapt legacy event-store callers to the same repositories and execution slot."""
    if isinstance(source, GraphStorage):
        if coordinator is None:
            raise TypeError("Inject the storage owner's shared execution coordinator with GraphStorage")
        return source, coordinator
    return source.graph_storage, coordinator if coordinator is not None else coordinator_for_storage(source)
