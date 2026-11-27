"""HTTP operations for reviewed skills, Mission drafts and generation attempts."""
import logging
from typing import Annotated

from fastapi import Path, Query, Response

from ..api_v2_models import (
    CancelSkillGeneration, CreateSkillDraft, CreateSkillRevisionDraft, DisableSkill,
    MissionErrorResponse, MissionID, PublishLocalSkill, RegenerateSkillDraft,
    SaveSkillDraft, SkillDraftPage, SkillPage, SkillRecommendationRequest, SkillRecommendations,
)
from ..skill_api_contract import skill_responses
from ..skill_models import SkillDraft, SkillGenerationAttempt, SkillIdentity, SkillVersion
from ..skills import SkillService


SkillID = Annotated[str, Path(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,255}$")]
PageSize = Annotated[int, Query(ge=1, le=100)]
PageOffset = Annotated[int, Query(ge=0, le=2**63 - 2)]
GENERATION_ACCEPTED = {
    "model": SkillDraft,
    "description": "Model generation request persisted. Location identifies the attempt for this request ID.",
    "headers": {"Location": {"description": "Attempt status URL.", "schema": {"type": "string"}}},
}


def register_skill_routes(app, service: SkillService):
    errors = {status: {"model": MissionErrorResponse} for status in (400, 401, 403, 413, 415, 422, 500, 503)}

    def accepted(response, draft, attempt_id):
        response.status_code = 202
        response.headers["Location"] = f"/api/v2/skill-drafts/{draft.draft_id}/attempts/{attempt_id}"
        return draft

    @app.post("/api/v2/skills/recommendations", response_model=SkillRecommendations, responses=errors)
    def skill_recommendations(body: SkillRecommendationRequest):
        """Return up to three enabled, reviewed skills for the task description.

        Exclusion phrases veto a match. A symptom phrase or a complete keyword group
        qualifies a candidate. Rank by counts of matched symptoms, complete groups and
        project tags, in that order. Break ties by ascending skill ID.
        """
        matches = service.recommend(**body.model_dump())
        logging.getLogger("forgepilot.api_v2").info(
            "Skill recommendation count=%d", len(matches), extra={"recommendation_count": len(matches)})
        return {"recommendations": matches}

    @app.post("/api/v2/missions/{task_id}/skill-drafts", response_model=SkillDraft, status_code=201,
              responses={202: GENERATION_ACCEPTED,
                         **skill_responses("unknown_mission", "mission_not_terminal", "skill_request_conflict",
                                           "invalid_skill_evidence", "skill_entries_disabled", write=True)})
    async def create_mission_skill_draft(task_id: MissionID, body: CreateSkillDraft, response: Response):
        """Freeze the terminal Mission revision and private evidence in a local draft.

        Succeeded, historical completed, failed and cancelled Missions can supply up to eight
        evidence items. A skipped Mission accepts a note only. Interrupted and retryable
        Missions return mission_not_terminal. No model configuration is required.

        Manual creation returns 201. Choose generation_mode=model to create a draft and
        an attempt atomically (202). Poll the draft by ID for the outcome. When evidence,
        policy or the configured route cannot support generation, the note is still editable.
        Reuse request_id on retries. Omitting the ID creates a new draft on each call.
        """
        draft, attempt_id = await service.create_draft(task_id, **body.model_dump())
        if attempt_id is not None:
            return accepted(response, draft, attempt_id)
        return draft

    @app.post("/api/v2/skill-drafts/{draft_id}/regenerate", response_model=SkillDraft, status_code=202,
              responses={202: GENERATION_ACCEPTED,
                         **skill_responses("skill_draft_not_found", "skill_revision_conflict", "skill_request_conflict",
                                         "invalid_skill_evidence", "skill_entries_disabled", write=True)})
    async def regenerate_skill_draft(draft_id: MissionID, body: RegenerateSkillDraft, response: Response):
        """Explicitly request one new suggestion using the draft's frozen evidence.

        Poll GET /api/v2/skill-drafts/{draft_id}. Generation writes to its attempt and preserves
        editor fields. Repeat the request ID and expected revision to replay the same operation.
        """
        draft, attempt_id = await service.regenerate(draft_id, **body.model_dump())
        return accepted(response, draft, attempt_id)

    @app.get("/api/v2/skill-drafts", response_model=SkillDraftPage, responses=skill_responses("invalid_skill_evidence"))
    def list_skill_drafts(limit: PageSize = 20, offset: PageOffset = 0, source_mission_id: MissionID | None = None):
        """List local drafts and their review receipts, most recently edited first."""
        return service.list_draft_page(source_mission_id=source_mission_id, limit=limit, offset=offset)

    @app.get("/api/v2/skill-drafts/{draft_id}", response_model=SkillDraft,
             responses=skill_responses("skill_draft_not_found", "invalid_skill_evidence"))
    def get_skill_draft(draft_id: MissionID):
        """Reopen the saved draft. An artifact locator is a JSON Pointer relative to the
        source Mission artifact's content. A verified result describes the recorded validation
        outcome at that locator. All private references stay with the draft after review.
        """
        return service.get_draft(draft_id)

    @app.get("/api/v2/skill-drafts/{draft_id}/attempts/{attempt_id}", response_model=SkillGenerationAttempt,
             responses=skill_responses("skill_attempt_not_found"))
    def get_skill_generation_attempt(draft_id: MissionID, attempt_id: MissionID):
        """Read the outcome for one attempt, even after the developer requests another."""
        return service.get_attempt(draft_id, attempt_id)

    @app.post("/api/v2/skill-drafts/{draft_id}/attempts/{attempt_id}/cancel", response_model=SkillGenerationAttempt,
              responses=skill_responses("skill_attempt_not_found", write=True))
    async def cancel_skill_generation(draft_id: MissionID, attempt_id: MissionID, body: CancelSkillGeneration):
        """Stop the identified attempt. Repeated cancellation returns its stored outcome."""
        return await service.cancel(draft_id, attempt_id)

    @app.patch("/api/v2/skill-drafts/{draft_id}", response_model=SkillDraft,
               responses=skill_responses("skill_draft_not_found", "skill_revision_conflict",
                                         "invalid_skill_evidence", write=True))
    def save_skill_draft(draft_id: MissionID, body: SaveSkillDraft):
        """Save editor fields at expected_revision. Saving leaves recommendations unchanged.

        Omitted top-level fields keep their values. Sending content replaces the complete
        guidance document. Use edited_lesson to keep a private, editable copy of the six
        suggested fields and the developer's evidence assessment alongside the original
        attempt. Review reusable guidance in content before publishing. Repeating the
        last successful save returns the saved revision.
        On skill_revision_conflict retain local edits and reload the draft before merging.
        """
        return service.save_draft(draft_id, expected_revision=body.expected_revision,
                                  changes=body.model_dump(exclude_unset=True, exclude={"expected_revision"}))

    @app.post("/api/v2/skill-drafts/{draft_id}/publish-local", response_model=SkillVersion,
              responses=skill_responses("skill_draft_not_found", "skill_request_conflict", "skill_revision_conflict",
                                        "skill_draft_incomplete", "invalid_skill_evidence", write=True))
    def publish_local_skill(draft_id: MissionID, body: PublishLocalSkill):
        """Approve the saved revision. Replay the same request_id and revision for the committed version."""
        return service.publish(draft_id, **body.model_dump())

    @app.get("/api/v2/skills", response_model=SkillPage, responses=skill_responses())
    def list_skills(limit: PageSize = 20, offset: PageOffset = 0):
        """List local library identities, including disabled skills and their current revisions."""
        return service.list_skill_page(limit=limit, offset=offset)

    @app.get("/api/v2/skills/{skill_id}/versions/{version}", response_model=SkillVersion,
             responses=skill_responses("skill_not_found"))
    def get_skill_version(skill_id: SkillID, version: Annotated[int, Path(ge=1, le=2**63 - 2)]):
        """Read the immutable reviewed content of an exact version."""
        return service.get_version(skill_id, version)

    @app.patch("/api/v2/skills/{skill_id}", response_model=SkillIdentity,
               responses=skill_responses("skill_not_found", "skill_revision_conflict", write=True))
    def disable_skill(skill_id: SkillID, body: DisableSkill):
        """Disable the skill at its current revision. Existing version details remain available."""
        return service.disable(skill_id, expected_revision=body.expected_revision)

    @app.post("/api/v2/skills/{skill_id}/drafts", response_model=SkillDraft, status_code=201,
              responses=skill_responses("skill_not_found", "skill_request_conflict", "skill_entries_disabled", write=True))
    def create_skill_revision_draft(skill_id: SkillID, body: CreateSkillRevisionDraft):
        """Open a revision draft from the exact base version. Publish checks that the base is still current."""
        return service.draft_from_version(skill_id, **body.model_dump())
