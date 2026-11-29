"""Host-owned project initialization context frozen with the task graph."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Literal

from pydantic import Field, field_validator

from ..artifacts.models import ArtifactModel


class ProjectContext(ArtifactModel):
    mode: Literal["bootstrap"]
    base_commit: Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
    initial_file_count: Literal[0]

    @field_validator("initial_file_count", mode="before")
    @classmethod
    def exact_empty_count(cls, value):
        if type(value) is not int or value != 0:
            raise ValueError("Bootstrap requires an exact zero initial file count")
        return value


def is_bootstrap(project_context: ProjectContext | Mapping | None) -> bool:
    """Only a complete host-frozen context can select the bootstrap contract."""
    if project_context is None:
        return False
    if isinstance(project_context, Mapping):
        project_context = dict(project_context)
    ProjectContext.model_validate(project_context)
    return True
