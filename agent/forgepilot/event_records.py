"""Committed log entries shared by storage readers and HTTP adapters."""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class StoredEvent:
    task_id: str
    sequence: int
    event_type: str
    timestamp: str
    payload: dict[str, Any]

    @property
    def event_id(self) -> str:
        return f"{self.task_id}:{self.sequence}"


@dataclass(frozen=True, slots=True)
class StoredMissionEvent(StoredEvent):
    revision: int
    node_id: str | None
    attempt: int | None
    state: str | None
    actor: str
