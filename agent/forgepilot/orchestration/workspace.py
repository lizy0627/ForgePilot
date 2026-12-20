"""Fail-closed worktree boundary for node checkpoints and recovery.

The production ``forgepilot.workspace_manager.WorkspaceManager`` implements this
contract with local Git and durable writer ownership. It is injected explicitly;
the unavailable default cannot touch files. A snapshot's file map is the
complete controlled-file manifest, including explicit ``None`` tombstones when
the manager tracks a deleted file. Comparing selected files is insufficient.

Manager implementations must atomically compare ``expected`` immediately before
changing a worktree, retain checkpoint IDs across process restarts, and make the
same checkpoint/restore request repeatable after an uncertain outcome. Inspection
must identify the task's isolated worktree, its HEAD, and unknown/unowned files;
an unverifiable state must fail closed. None of these methods grants user approval.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from types import MappingProxyType
from typing import Any, NoReturn, Protocol, runtime_checkable

from ..errors import ForgePilotError
from ..path_identity import path_key
from .models import IDENTIFIER, SHA256


_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_WINDOWS_RESERVED = frozenset({
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
})


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"Invalid {label}")
    return value


def _manifest(values: Mapping[str, str | None]) -> Mapping[str, str | None]:
    if not isinstance(values, Mapping):
        raise ValueError("File hashes must be a complete mapping")
    result: dict[str, str | None] = {}
    canonical: set[str] = set()
    for path, digest in values.items():
        if not isinstance(path, str) or not path or len(path) > 4096:
            raise ValueError("Invalid controlled file path")
        components = path.split("/")
        if ("\\" in path or any(ord(character) < 32 or ord(character) == 127
                                for character in path)
                or any(component in {"", ".", ".."} or component.casefold() == ".git"
                       or component.endswith((" ", "."))
                       or any(character in component for character in ':*?"<>|')
                       or component.split(".", 1)[0].casefold() in _WINDOWS_RESERVED
                       for component in components)):
            raise ValueError("Invalid controlled file path")
        if path_key(path) in canonical:
            raise ValueError("Controlled file paths have a case collision")
        canonical.add(path_key(path))
        if digest is not None and (not isinstance(digest, str) or not SHA256.fullmatch(digest)):
            raise ValueError("Invalid controlled file SHA256")
        result[path] = digest
    present = {path_key(path) for path, digest in result.items() if digest is not None}
    if any("/".join(path.split("/")[:index]) in present
           for path in present for index in range(1, len(path.split("/")))):
        raise ValueError("Controlled file paths contain a file/directory collision")
    return MappingProxyType(dict(sorted(result.items())))


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    workspace_id: str
    task_id: str
    head_commit: str | None
    file_hashes: Mapping[str, str | None]
    known: bool = True

    def __post_init__(self) -> None:
        _identifier(self.workspace_id, "workspace ID")
        _identifier(self.task_id, "task ID")
        if not isinstance(self.known, bool):
            raise ValueError("Workspace known flag must be boolean")
        if (self.head_commit is not None
                and (not isinstance(self.head_commit, str)
                     or not _COMMIT.fullmatch(self.head_commit))):
            raise ValueError("Invalid worktree HEAD commit")
        if self.known and self.head_commit is None:
            raise ValueError("Known worktree requires a verified HEAD commit")
        object.__setattr__(self, "file_hashes", _manifest(self.file_hashes))


@runtime_checkable
class WorkspaceBackend(Protocol):
    """Task-isolated worktree operations; implementations must not merge changes."""

    def inspect(self, record: Mapping[str, Any]) -> WorkspaceSnapshot: ...

    def checkpoint(self, record: Mapping[str, Any], checkpoint_id: str,
                   expected: WorkspaceSnapshot) -> WorkspaceSnapshot: ...

    def restore(self, record: Mapping[str, Any], checkpoint_id: str, *,
                expected: WorkspaceSnapshot) -> WorkspaceSnapshot: ...

    def verify_checkpoint(self, record: Mapping[str, Any], checkpoint_id: str,
                          head_commit: str, file_hashes: Mapping[str, str | None]) -> None: ...


class UnavailableWorkspaceBackend:
    """Default until a real WorktreeManager is explicitly connected."""

    @staticmethod
    def _unavailable() -> NoReturn:
        raise ForgePilotError("workspace_unavailable", "WorktreeManager is not connected")

    def inspect(self, record: Mapping[str, Any]) -> WorkspaceSnapshot:
        self._unavailable()

    def checkpoint(self, record: Mapping[str, Any], checkpoint_id: str,
                   expected: WorkspaceSnapshot) -> WorkspaceSnapshot:
        self._unavailable()

    def restore(self, record: Mapping[str, Any], checkpoint_id: str, *,
                expected: WorkspaceSnapshot) -> WorkspaceSnapshot:
        self._unavailable()

    def verify_checkpoint(self, record: Mapping[str, Any], checkpoint_id: str,
                          head_commit: str, file_hashes: Mapping[str, str | None]) -> None:
        self._unavailable()


__all__ = [
    "UnavailableWorkspaceBackend",
    "WorkspaceBackend", "WorkspaceSnapshot",
]
