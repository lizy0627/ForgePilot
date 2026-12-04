"""Trusted, serializable model settings containing credential references only."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..errors import ForgePilotError
from ..windows_secrets import unprotect_secrets

_ID = r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$"
_REF = r"^(?:env:[A-Z][A-Z0-9_]{0,127}|dpapi:[a-z][a-z0-9._-]{0,127})$"
Identifier = Annotated[str, Field(pattern=_ID, max_length=128)]
MAX_CONFIGURATION_BYTES = 1_048_576


class ModelProfile(BaseModel):
    """A provider configuration, never an Agent permission grant."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True,
                              revalidate_instances="always", hide_input_in_errors=True)
    profile_id: Identifier
    provider: Literal["openai-compatible"] = "openai-compatible"
    base_url: str = Field(min_length=1, max_length=2_048, repr=False)
    api_key_ref: str = Field(pattern=_REF, max_length=134, repr=False)
    model: str = Field(min_length=1, max_length=256)
    family: Identifier
    supports_streaming: bool = True
    supports_tool_calling: bool = True
    timeout_seconds: float = Field(default=60.0, gt=0, le=600, allow_inf_nan=False)
    temperature: float = Field(default=0.1, ge=0, le=2, allow_inf_nan=False)

    @field_validator("base_url")
    @classmethod
    def valid_endpoint(cls, value):
        try:
            url = httpx.URL(value)
        except (httpx.InvalidURL, ValueError):
            raise ValueError("Invalid model API root") from None
        if (url.scheme not in ("http", "https") or not url.host or url.userinfo
                or url.query or url.fragment or any(ord(c) < 32 for c in value)):
            raise ValueError("Model API root must be HTTP(S) without credentials, query or fragment")
        return str(url).rstrip("/")

    @field_validator("model")
    @classmethod
    def valid_model(cls, value):
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Invalid model identifier")
        return value.strip()


class ModelRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True,
                              revalidate_instances="always", hide_input_in_errors=True)
    route_id: Identifier
    primary: Identifier
    fallback: Identifier | None = None
    role: Literal["orchestrator", "root_cause_analyst", "impact_test_analyst",
                  "implementer", "reviewer", "repair", "generalist"] | None = None

    @model_validator(mode="after")
    def distinct_profiles(self):
        if self.primary == self.fallback:
            raise ValueError("Fallback must name a different model profile")
        return self


def _unique_json_pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("Duplicate JSON field")
        value[key] = item
    return value


class ModelConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True,
                              revalidate_instances="always", hide_input_in_errors=True)
    schema_version: Literal["1.0"] = "1.0"
    profiles: tuple[ModelProfile, ...] = Field(min_length=1, max_length=64)
    routes: tuple[ModelRoute, ...] = Field(min_length=1, max_length=128)
    enforce_review_family_separation: bool = True

    @field_validator("profiles", "routes", mode="before")
    @classmethod
    def arrays(cls, value):
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def valid_routes(self):
        profiles = {profile.profile_id: profile for profile in self.profiles}
        if len(profiles) != len(self.profiles):
            raise ValueError("Model profile identifiers must be unique")
        if len({(route.route_id, route.role) for route in self.routes}) != len(self.routes):
            raise ValueError("Model routes must be unique by use case and role")
        for route in self.routes:
            if route.primary not in profiles or route.fallback and route.fallback not in profiles:
                raise ValueError("Model route references an unknown profile")
        if self.enforce_review_family_separation:
            review = set()
            implementation = set()
            for route in self.routes:
                families = {profiles[name].family for name in (route.primary, route.fallback) if name}
                if route.role == "reviewer" or route.route_id == "review" and route.role is None:
                    review.update(families)
                if route.role == "implementer" or route.route_id == "implementation" and route.role is None:
                    implementation.update(families)
            if review & implementation:
                raise ValueError("Reviewer and Implementer primary/fallback model families must differ")
        return self

    def profile(self, profile_id: str) -> ModelProfile:
        for profile in self.profiles:
            if profile.profile_id == profile_id:
                return profile
        raise ForgePilotError("llm_config", "Unknown model profile")

    def router(self):
        from .routing import ModelRouter
        return ModelRouter(self)

    @classmethod
    def for_mission_roles(cls, *, base_url: str, models: Mapping[str, str],
                          review_model: str, task_family: str, review_family: str, timeout: float):
        """Build the strict mission configuration for the selected task and optional chat roles."""
        selected = {**models, "review": review_model}
        profiles = tuple(ModelProfile(
            profile_id="desktop-" + purpose, base_url=base_url,
            api_key_ref="env:FORGEPILOT_API_KEY", model=model,
            family=review_family if purpose == "review" else task_family,
            timeout_seconds=timeout,
        ) for purpose, model in selected.items())
        routes = [ModelRoute(route_id=route, primary="desktop-task")
                  for route in ("task", "orchestration", "analysis", "implementation", "repair")]
        routes.extend(ModelRoute(route_id=purpose, primary="desktop-" + purpose)
                      for purpose in selected if purpose != "task")
        return cls(profiles=profiles, routes=tuple(routes), enforce_review_family_separation=True)

    @classmethod
    def from_json(cls, raw: str | bytes):
        configuration, _ = parse_model_configuration(raw)
        return configuration

    @classmethod
    def load(cls, path: str | Path):
        try:
            with Path(path).open("rb") as stream:
                raw = stream.read(MAX_CONFIGURATION_BYTES + 1)
            return cls.from_json(raw)
        except OSError:
            raise ForgePilotError("llm_config", "Cannot read model configuration") from None


def parse_model_configuration(raw: str | bytes) -> tuple[ModelConfiguration, dict[str, int | None]]:
    """Read a route file and return any explicit v1 limits separately from runtime profiles."""
    try:
        if len(raw.encode("utf-8") if isinstance(raw, str) else raw) > MAX_CONFIGURATION_BYTES:
            raise ValueError("Configuration too large")
        data = json.loads(raw, object_pairs_hook=_unique_json_pairs)
        limits = {}
        if isinstance(data, dict) and isinstance(data.get("profiles"), list):
            for profile in data["profiles"]:
                if isinstance(profile, dict) and "max_output_tokens" in profile:
                    limit = profile.pop("max_output_tokens")
                    if limit is not None and (type(limit) is not int or limit < 1):
                        raise ValueError("Invalid legacy output limit")
                    limits[profile["profile_id"]] = limit
        return ModelConfiguration.model_validate(data), limits
    except (KeyError, ValueError, TypeError, RecursionError):
        raise ForgePilotError("llm_config", "Invalid model configuration") from None


def legacy_configuration_payload(configuration: ModelConfiguration,
                                 limits: Mapping[str, int | None]) -> dict:
    """Reproduce the v1 approval/ledger identity, including the original field order."""
    payload = configuration.model_dump(mode="json")
    for profile in payload["profiles"]:
        temperature = profile.pop("temperature")
        profile["max_output_tokens"] = limits.get(profile["profile_id"])
        profile["temperature"] = temperature
    return payload


class SecretResolver:
    """Resolve existing runtime environment keys or a trusted current-user DPAPI store.

    The DPAPI lookup receives only the configured name and returns an encrypted
    blob created by ``windows_secrets.protect_secrets({'api_key': ...})``. It never
    accepts paths from model output. Desktop launches can continue to unwrap their
    existing PowerShell DPAPI file into ``env:FORGEPILOT_API_KEY``.
    """

    def __init__(self, *, environment: Mapping[str, str] | None = None,
                 dpapi_lookup: Callable[[str], bytes] | None = None):
        self._environment = os.environ if environment is None else environment
        self._dpapi_lookup = dpapi_lookup

    def __call__(self, reference: str) -> str:
        import re
        try:
            if not isinstance(reference, str) or re.fullmatch(_REF, reference) is None:
                raise ValueError("Invalid credential reference")
            kind, name = reference.split(":", 1)
            if kind == "env":
                secret = self._environment.get(name)
            elif self._dpapi_lookup is not None:
                secret = unprotect_secrets(self._dpapi_lookup(name)).get("api_key")
            else:
                secret = None
            if (not isinstance(secret, str) or not secret.strip() or len(secret) > 4_096
                    or any(ord(c) < 32 or ord(c) == 127 for c in secret)):
                raise ValueError("Missing model credential")
            return secret
        except Exception:
            raise ForgePilotError("llm_config", "Cannot resolve model credential reference") from None
