"""Host-owned project initialization context frozen with the task graph."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import Field, model_validator

from ..artifacts.models import ArtifactModel, Sha256Text
from ..path_identity import path_key


_STARTER_FILES = frozenset({
    "readme", "readme.md", "readme.rst", "readme.txt",
    "license", "license.md", "license.txt", "copying", "copying.md", "copying.txt",
    ".gitignore", ".gitattributes", ".editorconfig",
})


def is_starter_path(path: str) -> bool:
    return path.casefold() in _STARTER_FILES


class ProjectContext(ArtifactModel):
    mode: Literal["bootstrap"]
    base_commit: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    initial_file_count: Annotated[int, Field(ge=0)]
    initial_file_hashes: dict[str, Sha256Text] = Field(default_factory=dict, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def check_inventory(self):
        paths = self.initial_file_hashes
        if (len(paths) != self.initial_file_count or any(not is_starter_path(path) for path in paths)
                or len({path_key(path) for path in paths}) != len(paths)):
            raise ValueError("Bootstrap inventory must identify each preserved starter file")
        return self


def is_bootstrap(project_context: ProjectContext | Mapping | None) -> bool:
    """Only a complete host-frozen context can select the bootstrap contract."""
    if project_context is None:
        return False
    if isinstance(project_context, Mapping):
        project_context = dict(project_context)
    ProjectContext.model_validate(project_context)
    return True
