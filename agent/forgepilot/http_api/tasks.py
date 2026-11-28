"""HTTP routes for v1 task execution, review, trace, and events."""

from fastapi import Body, Header, Query, Request

from ..api_models import (
    ApproveTask, CancelTask, CreateTask, PlanFeedback, TaskList, TaskResponse, TraceDetail, TracePage,
)
from ..tasks import TaskHost
from .events import task_events_response


def register_task_routes(app, host: TaskHost, errors, *, heartbeat_seconds):
    @app.post("/api/v1/tasks", response_model=TaskResponse, status_code=202, responses=errors)
    async def create_task(body: CreateTask):
        return await host.create(body.repository_path, body.prompt, use_rag=body.use_rag)

    @app.get("/api/v1/tasks", response_model=TaskList, responses=errors)
    def list_tasks(limit: int = Query(default=20, ge=1, le=100), before: str | None = Query(default=None, max_length=512),
                   conversation_id: str | None = Query(default=None, max_length=36)):
        return host.store.list_page(limit, before, conversation_id)

    @app.get("/api/v1/tasks/{task_id}", response_model=TaskResponse, responses=errors)
    def get_task(task_id: str):
        return host.store.get(task_id)

    @app.get("/api/v1/tasks/{task_id}/trace", response_model=TracePage, responses=errors)
    def trace_page(task_id: str, after: int = Query(default=0, ge=0), limit: int = Query(default=50, ge=1, le=100)):
        return host.store.trace_page(task_id, after, limit)

    @app.get("/api/v1/tasks/{task_id}/trace/{sequence}", response_model=TraceDetail, responses=errors)
    def trace_detail(task_id: str, sequence: int):
        return host.store.trace_detail(task_id, sequence)

    @app.post("/api/v1/tasks/{task_id}/approve", response_model=TaskResponse, status_code=202, responses=errors)
    async def approve(task_id: str, body: ApproveTask):
        return await host.approve(task_id, body.plan_version, approved_test_files=body.approved_test_files)

    @app.post("/api/v1/tasks/{task_id}/feedback", response_model=TaskResponse, status_code=202, responses=errors)
    async def feedback(task_id: str, body: PlanFeedback):
        return await host.feedback(task_id, body.plan_version, body.feedback)

    @app.post("/api/v1/tasks/{task_id}/cancel", response_model=TaskResponse, responses=errors)
    async def cancel(task_id: str, body: CancelTask = Body(default=CancelTask())):
        return await host.cancel(task_id, reason=body.reason, plan_version=body.plan_version)

    @app.get("/api/v1/tasks/{task_id}/events", responses={**errors,
        200: {"description": "Ordered SSE stream; JSON EventPayload in data, task-scoped sequence in id",
              "content": {"text/event-stream": {"schema": {"type": "string"}}}},
        204: {"description": "Terminal stream already fully acknowledged"}})
    async def events(task_id: str, request: Request, last_event_id: str | None = Header(default=None)):
        return await task_events_response(host.store, task_id, request, last_event_id, heartbeat_seconds)
