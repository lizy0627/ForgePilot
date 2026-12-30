"""Read version-one manifests and recognize the complete built-in contracts in frozen graphs."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import Field

from .definitions import (
    AGENT_SCHEMA_VERSION, AgentDefinition as CurrentDefinition, AgentLimits as CurrentLimits, LegacyAgentRole,
)


# Keep the published v1 schema names and field semantics, including the optional
# limits in hand-authored manifests. Graph snapshots serialized every field.
class AgentLimits(CurrentLimits):
    max_input_tokens: int | None = Field(default=None, ge=1)
    max_output_tokens: int | None = Field(default=None, ge=1)

    def current(self) -> CurrentLimits:
        return CurrentLimits.model_validate(self.model_dump(include=set(CurrentLimits.model_fields)))


class AgentDefinition(CurrentDefinition):
    """Data-only Agent contract; it cannot name Python modules, callables, or entry points."""

    schema_version: Literal["1.0"] = "1.0"
    role: LegacyAgentRole
    limits: AgentLimits

    def current(self) -> CurrentDefinition:
        return CurrentDefinition.model_validate({
            **self.model_dump(exclude={"limits"}),
            "schema_version": AGENT_SCHEMA_VERSION,
            "limits": self.limits.current(),
        })


def read_legacy_limits(raw: Mapping) -> CurrentLimits:
    """Validate the complete writer settings serialized by a v1 graph."""
    if not isinstance(raw, Mapping) or set(raw) != AgentLimits.model_fields.keys():
        raise ValueError("Incomplete version-one Agent limit snapshot")
    return AgentLimits.model_validate(dict(raw)).current()


def legacy_builtin_limits(definition: CurrentDefinition) -> AgentLimits:
    """Reconstruct the limits in the published v1 built-in contract."""
    analysis = definition.role in {"orchestrator", "root_cause_analyst", "impact_test_analyst"}
    return AgentLimits(**definition.limits.model_dump(), max_input_tokens=80_000 if analysis else 64_000,
                       max_output_tokens=12_000)


def legacy_builtin_hash(definition: CurrentDefinition) -> str:
    payload = definition.model_dump(mode="json")
    payload["schema_version"] = "1.0"
    payload["limits"] = legacy_builtin_limits(definition).model_dump()
    return AgentDefinition.model_validate(payload).definition_hash
