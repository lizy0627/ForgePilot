"""HTTP settings for MCP servers and repository code indexes."""
import asyncio
import json
from time import monotonic

from fastapi import Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.datastructures import Headers

from ..api_models import (
    ErrorResponse, MCPDeleted, MCPEnableInput, MCPPresetList, MCPProbeInput,
    MCPProbeResponse, MCPSaveInput, MCPServerDetail, MCPServerID, MCPServerList,
    MCPTestInput, RagIndexDeleted, RagIndexRequest, RagIndexStatusResponse,
    checked_rag_repository_path,
)
from ..errors import ForgePilotError
from ..mcp_tools.protocol import decode

MAX_MANAGEMENT_BODY = 524_288


class MCPRequestGuard:
    """Bound raw JSON before FastAPI parses it; never log credential-bearing bodies."""
    def __init__(self, app, error):
        self.app, self.error = app, error

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or not scope["path"].startswith("/api/v1/mcp/")
                or scope["method"] not in ("POST", "PUT", "PATCH")):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return await self.error("invalid_request", "MCP management requires application/json", 415)(scope, receive, send)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > MAX_MANAGEMENT_BODY:
                return await self.error("mcp_limit", "MCP request exceeds 512 KiB", 413)(scope, receive, send)
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        try:
            decode(body)  # Also reject duplicate object keys and NaN/Infinity.
        except (ValueError, UnicodeError, RecursionError):
            return await self.error("invalid_request", "Invalid MCP management JSON", 422)(scope, receive, send)
        delivered = False

        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def _mcp_request(request, host, operation, *args, **kwargs):
    async def disconnected():
        # Body parsing has finished. Await the actual ASGI disconnect message;
        # a polling is_disconnected cancel scope can miss it through middleware.
        while (await request.receive())["type"] != "http.disconnect":
            pass

    running = asyncio.create_task(host.run_mcp(operation, *args, **kwargs))
    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait((running, watcher), return_when=asyncio.FIRST_COMPLETED)
        if running in done:
            return await running
        raise ForgePilotError("mcp_cancelled", "MCP management request disconnected")
    finally:
        watcher.cancel()
        if not running.done():
            running.cancel()
        cleanup = asyncio.gather(running, watcher, return_exceptions=True)
        # Joining the bridge waits for the worker's HTTP/stdio owner cleanup.
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError()


def _register_mcp_routes(app, host, errors):
    service = host.mcp_service

    @app.get("/api/v1/mcp/presets", response_model=MCPPresetList, responses=errors)
    def presets():
        return {"items": service.presets()}

    @app.get("/api/v1/mcp/servers", response_model=MCPServerList, responses=errors)
    def servers():
        return {**service.list_servers(), "disabled": host.mcp_disabled}

    @app.get("/api/v1/mcp/servers/{server_id}", response_model=MCPServerDetail, responses=errors)
    def detail(server_id: MCPServerID):
        return service.get(server_id)

    @app.post("/api/v1/mcp/probe", response_model=MCPProbeResponse, responses=errors)
    async def probe(request: Request, body: MCPProbeInput):
        return await _mcp_request(request, host, "probe", body.configuration(), server_id=body.server_id,
            base_revision=body.base_revision, secret_updates=body.secret_updates)

    @app.put("/api/v1/mcp/servers/{server_id}", response_model=MCPServerDetail,
             responses={**errors, 201: {"model": MCPServerDetail, "description": "Created at the supplied UUID"}})
    async def save(server_id: MCPServerID, request: Request, response: Response, body: MCPSaveInput):
        result = await _mcp_request(request, host, "save", server_id, body.configuration(),
            base_revision=body.base_revision, catalog_hash=body.catalog_hash, secret_updates=body.secret_updates)
        response.status_code = 201 if body.base_revision == 0 else 200
        return result

    @app.patch("/api/v1/mcp/servers/{server_id}", response_model=MCPServerDetail, responses=errors)
    async def enable(server_id: MCPServerID, request: Request, body: MCPEnableInput):
        return await _mcp_request(request, host, "set_enabled", server_id, revision=body.revision, enabled=body.enabled)

    @app.post("/api/v1/mcp/servers/{server_id}/test", response_model=MCPServerDetail, responses=errors)
    async def test(server_id: MCPServerID, request: Request, body: MCPTestInput):
        return await _mcp_request(request, host, "test", server_id, revision=body.revision)

    @app.delete("/api/v1/mcp/servers/{server_id}", response_model=MCPDeleted, responses=errors)
    async def delete(server_id: MCPServerID, request: Request, revision: int = Query(ge=1, le=2**63 - 2)):
        return await _mcp_request(request, host, "delete", server_id, revision=revision)


def _checked_rag_query_path(value: str) -> str:
    try:
        return checked_rag_repository_path(value)
    except ValueError:
        raise ForgePilotError("invalid_request", "Request does not match the v1 schema") from None


def register_settings_routes(app, host, errors, *, heartbeat_seconds):
    mcp_errors = {status: {"model": ErrorResponse} for status in (413, 415, 429, 499, 504)}
    _register_mcp_routes(app, host, {**errors, **mcp_errors})

    @app.post("/api/v1/rag/index", response_model=RagIndexStatusResponse,
              status_code=202, responses=errors)
    async def start_rag_index(body: RagIndexRequest):
        return await host.run_rag("start", body.repository_path)

    @app.get("/api/v1/rag/status", response_model=RagIndexStatusResponse, responses=errors)
    async def rag_index_status(repository_path: str = Query(min_length=1, max_length=4096)):
        return await host.run_rag("status", _checked_rag_query_path(repository_path))

    @app.post("/api/v1/rag/index/cancel", response_model=RagIndexStatusResponse,
              responses=errors)
    async def cancel_rag_index(body: RagIndexRequest):
        return await host.run_rag("cancel", body.repository_path)

    @app.delete("/api/v1/rag/index", response_model=RagIndexDeleted, responses=errors)
    async def delete_rag_index(repository_path: str = Query(min_length=1, max_length=4096)):
        return await host.run_rag("clear", _checked_rag_query_path(repository_path))

    @app.get("/api/v1/rag/index/events", responses={**errors,
        200: {"description": "Repository-scoped code index progress SSE snapshots",
              "content": {"text/event-stream": {"schema": {"type": "string"}}}},
        204: {"description": "No active or newer index progress"}})
    async def rag_index_events(request: Request,
                               repository_path: str = Query(min_length=1, max_length=4096),
                               last_event_id: str | None = Header(default=None)):
        initial = await host.run_rag("status", _checked_rag_query_path(repository_path))
        operation_id = initial.get("operation_id")
        if operation_id is None:
            return Response(status_code=204)
        cursor = 0
        if last_event_id:
            prefix, separator, revision = last_event_id.partition(":")
            if (separator != ":" or prefix != operation_id or not revision.isascii()
                    or not revision.isdecimal()):
                raise ForgePilotError("invalid_event_id", "Last-Event-ID format is invalid")
            cursor = int(revision)
            if cursor > initial["revision"]:
                raise ForgePilotError("event_cursor_ahead", "Event cursor is ahead of index progress")
        if not initial["running"] and cursor >= initial["revision"]:
            return Response(status_code=204)

        async def stream():
            last_revision = cursor
            snapshot = initial
            last_heartbeat = monotonic()
            yield "retry: 1000\n\n"
            while True:
                revision = snapshot["revision"]
                if revision > last_revision:
                    event_id = f"{snapshot['operation_id']}:{revision}"
                    payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
                    yield f"id: {event_id}\nevent: rag_index_progress\ndata: {payload}\n\n"
                    last_revision = revision
                if not snapshot["running"] or await request.is_disconnected():
                    return
                await asyncio.sleep(min(0.25, heartbeat_seconds))
                snapshot = await host.rag_snapshot(snapshot["repository_id"])
                if monotonic() - last_heartbeat >= heartbeat_seconds:
                    yield ": heartbeat\n\n"
                    last_heartbeat = monotonic()

        return StreamingResponse(stream(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
        })
