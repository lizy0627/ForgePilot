"""Application operations for the local skill library and its private drafts."""
from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import TYPE_CHECKING, Literal

from anyio.to_thread import run_sync

from ..skill_models import SkillDraft, SkillGenerationAttempt, SkillIdentity, SkillVersion
from ..skill_rollout import require_skill_entries, skill_entries_enabled
from .recommendations import recommend_skills

if TYPE_CHECKING:
    from .jobs import SkillDraftJobs


class SkillService:
    """Recommend reviewed skills and manage drafts, generation attempts and publication.

    Generation commands return the current draft and the attempt belonging to the
    request. On replay the draft may already have a newer latest_attempt.
    """

    def __init__(self, store, draft_jobs: SkillDraftJobs):
        self._store = store
        self._skills = store.skills
        self._jobs = draft_jobs

    def recommend(self, *, description: str, task_type: str = "auto", project_tags: Sequence[str] = ()) -> list[dict]:
        if not skill_entries_enabled(self._store):
            return []
        return recommend_skills(self._skills, description=description, task_type=task_type, project_tags=project_tags)

    async def create_draft(self, task_id: str, *, generation_mode: Literal["manual", "model"] = "manual",
                           developer_note: str = "", request_id: str | None = None) -> tuple[SkillDraft, str | None]:
        require_skill_entries(self._store)
        if generation_mode == "model":
            return await self._jobs.create(task_id, developer_note=developer_note, request_id=request_id)
        create = partial(self._skills.create_mission_draft, task_id, developer_note=developer_note, request_id=request_id)
        draft = await run_sync(create)
        return draft, None

    async def regenerate(self, draft_id: str, *, expected_revision: int, request_id: str) -> tuple[SkillDraft, str]:
        require_skill_entries(self._store)
        return await self._jobs.regenerate(draft_id, expected_revision=expected_revision, request_id=request_id)

    def list_draft_page(self, *, source_mission_id: str | None = None, limit: int = 20, offset: int = 0) -> dict:
        return self._skills.list_draft_page(source_mission_id=source_mission_id, limit=limit, offset=offset)

    def get_draft(self, draft_id: str) -> SkillDraft:
        return self._skills.get_draft(draft_id)

    def get_attempt(self, draft_id: str, attempt_id: str) -> SkillGenerationAttempt:
        return self._skills.get_attempt(draft_id, attempt_id)

    async def cancel(self, draft_id: str, attempt_id: str) -> SkillGenerationAttempt:
        return await self._jobs.cancel(draft_id, attempt_id)

    def save_draft(self, draft_id: str, *, expected_revision: int, changes: dict) -> SkillDraft:
        return self._skills.patch_draft(draft_id, expected_revision=expected_revision, changes=changes)

    def publish(self, draft_id: str, *, expected_revision: int, request_id: str) -> SkillVersion:
        return self._skills.publish_local(draft_id, expected_revision=expected_revision, request_id=request_id)

    def list_skill_page(self, *, limit: int = 20, offset: int = 0) -> dict:
        return self._skills.list_skill_page(limit=limit, offset=offset)

    def get_version(self, skill_id: str, version: int) -> SkillVersion:
        return self._skills.get_version(skill_id, version)

    def disable(self, skill_id: str, *, expected_revision: int) -> SkillIdentity:
        return self._skills.disable(skill_id, expected_revision=expected_revision)

    def draft_from_version(self, skill_id: str, version: int, *, request_id: str) -> SkillDraft:
        require_skill_entries(self._store)
        return self._skills.draft_from_version(skill_id, version, request_id=request_id)
