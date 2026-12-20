"""Wire envelopes, replay and terminal responses for v1 task and v2 Mission SSE."""
import asyncio
import re
from threading import RLock
from time import monotonic
from typing import Any

from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ..api_models import EventPayload
from ..errors import ForgePilotError
from ..event_records import StoredEvent
from ..mission_events import EVENT_PATTERN, TERMINAL_MISSION_STATUSES


STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def task_event_payload(event: StoredEvent) -> EventPayload:
    return EventPayload(event=event.event_type, task_id=event.task_id, timestamp=event.timestamp, data=event.payload)


def _task_cursor(task_id, last_event_id, maximum):
    if not last_event_id:
        return 0
    prefix, _, number = last_event_id.partition(":")
    if prefix != task_id or not re.fullmatch(r"[1-9][0-9]{0,9}", number):
        raise ForgePilotError("invalid_event_id", "Last-Event-ID must be an emitted ID belonging to this task")
    after = int(number)
    if after > maximum:
        raise ForgePilotError("event_cursor_ahead", "Last-Event-ID is newer than this task's event stream")
    return after


async def task_events_response(store, task_id, request, last_event_id, heartbeat_seconds):
    maximum = await asyncio.to_thread(store.event_high_water, task_id)
    cursor = _task_cursor(task_id, last_event_id, maximum)
    available, closed = await asyncio.to_thread(store.read, task_id, cursor)
    if closed and not available:
        return Response(status_code=204)

    async def stream():
        nonlocal cursor
        heartbeat_at = monotonic()
        yield "retry: 1000\n\n"
        while True:
            try:
                batch, closed = await asyncio.to_thread(store.read, task_id, cursor)
            except ForgePilotError as exc:
                if exc.code in {'unknown_task', 'storage_unavailable'}:
                    return
                raise
            for event in batch:
                payload = task_event_payload(event)
                yield f"id: {event.event_id}\nevent: {event.event_type}\ndata: {payload.model_dump_json()}\n\n"
                cursor = event.sequence
            if batch:
                continue  # Drain all chunks, including when the terminal stream has >64 events.
            if closed or await request.is_disconnected():
                return
            if monotonic() - heartbeat_at >= heartbeat_seconds:
                yield ": heartbeat\n\n"
                heartbeat_at = monotonic()
            try:
                await store.wait(task_id, cursor, heartbeat_seconds)
            except ForgePilotError as exc:
                if exc.code in {'unknown_task', 'storage_unavailable'}:
                    return
                raise

    return StreamingResponse(stream(), media_type="text/event-stream", headers=STREAM_HEADERS)


class MissionEvent(BaseModel):
    """Wire-only v2 envelope; no dependency on the v1 EventPayload model."""

    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra={
        "if": {"properties": {"event_type": {"const": "workspace.file_changed"}}},
        "then": {
            "required": ["node_id", "data"],
            "properties": {
                "node_id": {"type": "string", "minLength": 1},
                "data": {
                    "type": "object", "additionalProperties": False,
                    "required": ["path", "attempt", "after_sha256"],
                    "properties": {
                        "path": {"type": "string", "minLength": 1},
                        "attempt": {"type": "integer", "minimum": 1},
                        "after_sha256": {"type": ["string", "null"], "pattern": "^[a-f0-9]{64}$"},
                    },
                },
            },
        },
    })

    event_id: str = Field(min_length=3, max_length=300)
    task_id: str = Field(min_length=1, max_length=256)
    task_revision: int = Field(ge=1)
    timestamp: str = Field(min_length=1, max_length=64)
    event_type: str = Field(pattern=EVENT_PATTERN)
    node_id: str | None = Field(default=None, max_length=256)
    actor: str | None = Field(default=None, max_length=256)
    data: dict[str, Any] = Field(default_factory=dict)

    def frame(self) -> str:
        return f"id: {self.event_id}\nevent: {self.event_type}\ndata: {self.model_dump_json()}\n\n"


def _wire_kind(kind, state):
    if re.fullmatch(EVENT_PATTERN, kind):
        return kind
    if kind == "graph_created":
        return "task.graph_created"
    if kind == "graph_finished":
        return "task.completed" if state == "succeeded" else "task." + (state or "finished")
    if kind == "graph_cancelled":
        return "task.cancelled"
    if kind == "node_started":
        return "node.started"
    if kind == "node_finished":
        return "approval.required" if state == "awaiting_human" else "node.completed" if state == "succeeded" else "node." + (state or "finished")
    if kind.startswith("execution_") or kind.startswith("human_"):
        return "approval." + kind.removeprefix("execution_").removeprefix("human_")
    if kind.startswith("node_"):
        return "node." + kind.removeprefix("node_")
    if kind.startswith("recovery_"):
        return "task." + kind
    return "task.state_changed"


class MissionEventStream:
    def __init__(self, missions, *, heartbeat_seconds=15.0, poll_seconds=0.05,
                 max_subscribers=8, max_total_subscribers=128, page_size=64):
        if not 1 <= page_size <= 256 or not 1 <= max_subscribers <= 128:
            raise ValueError("Invalid mission stream bounds")
        if heartbeat_seconds <= 0 or poll_seconds <= 0:
            raise ValueError("Stream intervals must be positive")
        if not 1 <= max_total_subscribers <= 1024:
            raise ValueError("Invalid global subscriber bound")
        self.missions = missions
        self.heartbeat_seconds = heartbeat_seconds
        self.poll_seconds = poll_seconds
        self.max_subscribers = max_subscribers
        self.max_total_subscribers = max_total_subscribers
        self.page_size = page_size
        self._subscribers = {}
        self._lock = RLock()

    def cursor(self, task_id, last_event_id=None):
        after = 0
        if last_event_id is not None:
            if (not isinstance(last_event_id, str) or len(last_event_id) > 300
                    or not re.fullmatch(re.escape(task_id) + r":[1-9][0-9]{0,18}", last_event_id)):
                raise ForgePilotError("invalid_event_id", "Last-Event-ID is not a mission cursor")
            after = int(last_event_id.rsplit(":", 1)[1])
        maximum = self.missions.event_high_water(task_id)
        if after > maximum:
            raise ForgePilotError("event_cursor_ahead", "Last-Event-ID is ahead of the committed event log")
        return after

    def subscribe(self, task_id, last_event_id=None):
        after = self.cursor(task_id, last_event_id)
        with self._lock:
            count = self._subscribers.get(task_id, 0)
            if count >= self.max_subscribers or sum(self._subscribers.values()) >= self.max_total_subscribers:
                raise ForgePilotError("mission_stream_capacity", "Mission subscriber limit reached")
            self._subscribers[task_id] = count + 1
        return MissionSubscription(self, task_id, after)

    def subscriber_count(self, task_id):
        with self._lock:
            return self._subscribers.get(task_id, 0)

    def _release(self, task_id):
        with self._lock:
            count = self._subscribers.get(task_id, 0)
            if count <= 1:
                self._subscribers.pop(task_id, None)
            else:
                self._subscribers[task_id] = count - 1


class MissionSubscription:
    def __init__(self, stream, task_id, after):
        self.stream, self.task_id, self.after = stream, task_id, after
        self.closed = False

    def read(self):
        """Peek at one bounded page without advancing the acknowledged cursor."""
        run, records, maximum = self.stream.missions.event_page(self.task_id, self.after, self.stream.page_size)
        events = []
        for record in records:
            payload = dict(record.payload)
            if record.state is not None:
                payload.setdefault("state", record.state)
            if record.attempt is not None:
                payload.setdefault("attempt", record.attempt)
            events.append(MissionEvent(
                event_id=record.event_id, task_id=record.task_id, task_revision=record.revision,
                timestamp=record.timestamp, event_type=_wire_kind(record.event_type, record.state),
                node_id=record.node_id, actor=record.actor, data=payload))
        end = records[-1].sequence if records else self.after
        finished = end >= maximum and (
            (run["status"] in TERMINAL_MISSION_STATUSES and run.get("candidate_status") != "editing")
            or any(event.event_type == "task.deleted" for event in events))
        return tuple(events), finished

    async def frames(self, request=None, *, initial=None):
        try:
            yield "retry: 1000\n\n"
            heartbeat_at = monotonic() + self.stream.heartbeat_seconds
            batch = initial
            while not self.closed:
                if request is not None and await request.is_disconnected():
                    return
                events, finished = self.read() if batch is None else batch
                batch = None
                for event in events:
                    if request is not None and await request.is_disconnected():
                        return
                    yield event.frame()
                    self.after = int(event.event_id.rsplit(":", 1)[1])
                if finished:
                    return
                if events:
                    continue
                if monotonic() >= heartbeat_at:
                    yield ": heartbeat\n\n"
                    heartbeat_at = monotonic() + self.stream.heartbeat_seconds
                # No per-event queue or retained task: a slow reader holds one page.
                await asyncio.sleep(self.stream.poll_seconds)
        finally:
            self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.stream._release(self.task_id)


def mission_events_response(service, streams, task_id, request, last_event_id):
    if len(request.headers.getlist("last-event-id")) > 1:
        raise ForgePilotError("invalid_event_id", "Supply a single Last-Event-ID")
    accept = request.headers.get("accept", "*/*")
    if "text/event-stream" not in accept and "*/*" not in accept:
        raise ForgePilotError("invalid_request", "Mission events require text/event-stream")
    service.get(task_id)
    subscription = streams.subscribe(task_id, last_event_id)
    try:
        initial = subscription.read()
    except BaseException:
        subscription.close()
        raise
    if initial[1] and not initial[0]:
        subscription.close()
        return Response(status_code=204)
    return StreamingResponse(subscription.frames(request, initial=initial), media_type="text/event-stream",
        headers=STREAM_HEADERS)
