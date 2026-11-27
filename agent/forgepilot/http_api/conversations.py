"""HTTP operations for v1 conversation history, requests, answer streams and memory."""
from contextlib import aclosing

from fastapi import Depends, Header, Query, Request
from fastapi.responses import Response, StreamingResponse

from ..api_models import (
    ConversationDeleted, ConversationDetail, ConversationList, ConversationMCPTools,
    ConversationRequest, ConversationRequestState, CreateConversation, MemoryCreate,
    MemoryDeleted, MemoryList, MemoryRecord, MemoryUpdate, SummaryState, SummaryUpdate,
    UpdateConversation,
)
from ..conversations import ConversationHost
from ..errors import ForgePilotError
from .events import STREAM_HEADERS


def register_conversation_routes(app, conversations: ConversationHost, errors, *, heartbeat_seconds, idle_seconds):
    @app.post("/api/v1/conversations", status_code=201, response_model=ConversationDetail, responses=errors)
    def new_conversation(body: CreateConversation):
        return conversations.create_conversation(body.title, body.repository_path)

    @app.get("/api/v1/conversations", response_model=ConversationList, responses=errors)
    def conversation_list(limit: int = Query(default=20, ge=1, le=100),
                          before: str | None = Query(default=None, max_length=512)):
        return conversations.list_conversations(limit, before)

    @app.get("/api/v1/conversations/{conversation_id}", response_model=ConversationDetail, responses=errors)
    def conversation_detail(conversation_id: str, before: int | None = Query(default=None, ge=1),
                            limit: int = Query(default=100, ge=1, le=100)):
        return conversations.conversation_detail(conversation_id, before, limit)

    @app.patch("/api/v1/conversations/{conversation_id}", response_model=ConversationDetail, responses=errors)
    def edit_conversation(conversation_id: str, body: UpdateConversation):
        return conversations.update_conversation(conversation_id, body.model_dump(exclude_unset=True))

    @app.delete("/api/v1/conversations/{conversation_id}", response_model=ConversationDeleted, responses=errors)
    async def delete_conversation(conversation_id: str, stop_active: bool = False):
        return await conversations.delete(conversation_id, stop_active)

    @app.get("/api/v1/memories", response_model=MemoryList, responses=errors)
    def memory_list(repository_path: str | None = Query(default=None, max_length=4096)):
        return conversations.list_memories(repository_path)

    @app.post("/api/v1/memories", status_code=201, response_model=MemoryRecord, responses=errors)
    async def add_memory(body: MemoryCreate):
        return await conversations.save_memory(body.model_dump())

    @app.patch("/api/v1/memories/{memory_id}", response_model=MemoryRecord, responses=errors)
    async def edit_memory(memory_id: str, body: MemoryUpdate):
        return await conversations.save_memory(body.model_dump(), memory_id)

    @app.delete("/api/v1/memories/{memory_id}", response_model=MemoryDeleted, responses=errors)
    def delete_memory(memory_id: str):
        return conversations.delete_memory(memory_id)

    @app.get("/api/v1/conversations/{conversation_id}/context", response_model=SummaryState, responses=errors)
    def get_summary(conversation_id: str):
        return conversations.summary_state(conversation_id)

    @app.patch("/api/v1/conversations/{conversation_id}/context", response_model=SummaryState, responses=errors)
    async def edit_summary(conversation_id: str, body: SummaryUpdate):
        return await conversations.edit_summary(conversation_id, **body.model_dump())

    @app.delete("/api/v1/conversations/{conversation_id}/context", response_model=SummaryState, responses=errors)
    async def delete_summary(conversation_id: str, revision: int = Query(ge=0)):
        return await conversations.edit_summary(conversation_id, revision, delete=True)

    requests = "/api/v1/conversations/{conversation_id}/requests"

    @app.post(requests, status_code=202, response_model=ConversationRequestState, responses=errors)
    async def conversation_request(conversation_id: str, body: ConversationRequest):
        return await conversations.submit(conversation_id, body.request_id, body.mode, body.prompt,
                                          body.tool_mode, body.use_rag)

    @app.get(requests + "/{request_id}", response_model=ConversationRequestState, responses=errors)
    def request_detail(conversation_id: str, request_id: str):
        return conversations.request_state(conversation_id, request_id)

    @app.get(requests + "/{request_id}/mcp-tools", response_model=ConversationMCPTools, responses=errors)
    def request_mcp_tools(conversation_id: str, request_id: str):
        return conversations.request_mcp_tools(conversation_id, request_id)

    @app.post(requests + "/{request_id}/stop", response_model=ConversationRequestState, responses=errors)
    async def stop_answer(conversation_id: str, request_id: str):
        return await conversations.stop(conversation_id, request_id)

    async def conversation_event_batches(conversation_id: str, request_id: str, request: Request,
                                         last_event_id: str | None = Header(default=None)):
        accept = request.headers.get("accept", "*/*")
        if "text/event-stream" not in accept and "*/*" not in accept:
            raise ForgePilotError("invalid_request", "此接口只提供 text/event-stream。")
        async with aclosing(conversations.event_batches(
            conversation_id, request_id, last_event_id, heartbeat_seconds=heartbeat_seconds, idle_seconds=idle_seconds,
        )) as batches:
            yield batches

    @app.get(requests + "/{request_id}/events", summary="Subscribe to one conversation answer stream",
             responses={**errors,
                        200: {"description": "Bounded, resumable conversation answer SSE stream",
                              "content": {"text/event-stream": {"schema": {"type": "string"}}}},
                        204: {"description": "Terminal stream already fully acknowledged"}})
    async def conversation_events(batches=Depends(conversation_event_batches, scope="request")):
        initial = await anext(batches, None)
        if initial is None:
            return Response(status_code=204)

        async def stream():
            yield "retry: 1000\n\n"
            for event in initial.events:
                yield event.frame()
            async for batch in batches:
                if not batch.events:
                    yield ": heartbeat\n\n"
                for event in batch.events:
                    yield event.frame()

        return StreamingResponse(stream(), media_type="text/event-stream", headers=STREAM_HEADERS)
