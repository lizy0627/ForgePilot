"""Workbench Mission commands backed by the shared runtime owner."""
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

    async def approve(self, task_id: str, **fields):
        return await self._host.approve(task_id, **fields)
