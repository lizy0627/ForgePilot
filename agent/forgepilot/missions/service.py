"""Workbench Mission queries and commands backed by the shared runtime owner."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..mission_host import MissionHost


class MissionService:
    def __init__(self, host: MissionHost):
        self._host = host

    async def preview(self, **fields):
        return await self._host.preview(**fields)

    async def create(self, **fields):
        return await self._host.create(**fields)

    async def discard_preview(self, token: str):
        await self._host.discard_preview(token)

    def list_page(self, limit: int = 20, before: str | None = None, *,
                  repository_path: str | None = None, status: str | None = None):
        return self._host.list_page(limit, before, repository_path=repository_path, status=status)

    def get(self, task_id: str):
        return self._host.get(task_id)

    def graph(self, task_id: str):
        return self._host.graph(task_id)

    def observability(self, task_id: str):
        return self._host.observability(task_id)

    def mission_skills(self, task_id: str):
        return self._host.mission_skills(task_id)

    def artifacts(self, task_id: str):
        return self._host.artifacts(task_id)

    def diff(self, task_id: str):
        return self._host.diff(task_id)

    def validation(self, task_id: str):
        return self._host.validation(task_id)

    def scope_expansion(self, task_id: str):
        return self._host.scope_expansion(task_id)

    def artifact(self, task_id: str, artifact_id: str):
        return self._host.artifact(task_id, artifact_id)

    async def approve(self, task_id: str, **fields):
        return await self._host.approve(task_id, **fields)

    async def cancel(self, task_id: str, *, expected_revision: int):
        return await self._host.cancel(task_id, expected_revision=expected_revision)

    async def retry(self, task_id: str, *, expected_revision: int, node_id: str | None = None):
        return await self._host.retry(task_id, expected_revision=expected_revision, node_id=node_id)

    async def resume(self, task_id: str, *, expected_revision: int, recovery_token: str | None = None):
        return await self._host.resume(task_id, expected_revision=expected_revision, recovery_token=recovery_token)

    async def delivery(self, task_id: str, *, expected_revision: int, mode: str = "preview",
                       token: str | None = None, target_branch: str | None = None):
        return await self._host.delivery(task_id, expected_revision=expected_revision, mode=mode,
                                         token=token, target_branch=target_branch)
