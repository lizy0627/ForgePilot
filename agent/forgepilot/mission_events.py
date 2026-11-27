"""Redaction and transactional publication for the Mission event log."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re

from .errors import ForgePilotError


EVENT_PATTERN = r"^(task|node|artifact|approval|tool|model|validation|workspace|security)\.[a-z][a-z0-9_.]{0,95}$"
_EVENT_RE = re.compile(EVENT_PATTERN)
TERMINAL_MISSION_STATUSES = frozenset({"succeeded", "completed", "failed", "cancelled", "skipped"})
_PRIVATE_FIELDS = frozenset({
    "reasoning", "reasoning_content", "chain_of_thought", "hidden_thoughts", "thoughts",
    "hidden_test_source", "hidden_test_sources", "oracle_source", "environment", "env",
    "repository_contents", "repository_source", "dpapi", "dpapi_plaintext",
})


def safe_event_data(redactor, value):
    """Remove prohibited observability fields before JSON serialization."""
    def clean(item, depth=0):
        if depth > 24:
            return "[REDACTED]"
        if isinstance(item, dict):
            return {
                str(key): "[REDACTED]" if (
                    str(key).casefold().replace("-", "_") in _PRIVATE_FIELDS
                    or "dpapi" in str(key).casefold()
                ) else clean(content, depth + 1)
                for key, content in item.items()
            }
        if isinstance(item, (list, tuple)):
            return [clean(content, depth + 1) for content in item]
        # A tool response may contain nested JSON encoded as a string.
        if isinstance(item, str) and item.lstrip().startswith(("{", "[")):
            try:
                decoded = json.loads(item)
                if isinstance(decoded, (dict, list)):
                    return json.dumps(clean(decoded, depth + 1), ensure_ascii=False)
            except (ValueError, RecursionError):
                pass
        return item
    return redactor.data(clean(value))


def append_mission_event(store, task_id, event_type, data, *, node_id=None, actor=None):
    """Append while holding the caller's state transaction; return its sequence.

    This function deliberately refuses to create its own transaction: callers
    cannot accidentally commit a status without its associated event.
    """
    db = store._db
    if not db.in_transaction:
        raise RuntimeError("Mission events must be appended inside the state transaction")
    if not isinstance(event_type, str) or not _EVENT_RE.fullmatch(event_type):
        raise ValueError("Invalid mission event type")
    row = db.execute("SELECT current_revision FROM task_graph_runs WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise ForgePilotError("unknown_graph", "Mission does not exist")
    payload = safe_event_data(store.redactor, dict(data))
    if actor is not None:
        payload["_actor"] = store.redactor.text(actor)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > 65_536:
        raise ForgePilotError("mission_event_size", "Mission event exceeds the payload limit")
    sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM graph_events WHERE task_id=?", (task_id,)).fetchone()[0]
    revision = row[0] + 1
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    db.execute("""INSERT INTO graph_events(task_id,sequence,revision,event_type,node_id,payload_json,created_at)
                  VALUES(?,?,?,?,?,?,?)""", (task_id, sequence, revision, event_type, node_id, encoded, stamp))
    db.execute("UPDATE task_graph_runs SET current_revision=?,updated_at=? WHERE task_id=?", (revision, stamp, task_id))
    return sequence


def is_v2_mission(store, task_id):
    return store._db.execute("SELECT 1 FROM graph_events WHERE task_id=? AND event_type='task.created' LIMIT 1",
                             (task_id,)).fetchone() is not None


def append_record_event(store, task_id, event_type, data, *, node_id=None, actor=None):
    """Enable richer observability only for v2 runs, preserving legacy revisions."""
    if task_id and is_v2_mission(store, task_id):
        return append_mission_event(store, task_id, event_type, data, node_id=node_id, actor=actor)
    return None


def publish_mission_event(store, task_id, event_type, data, *, node_id=None, actor=None):
    with store._transaction():
        return append_mission_event(store, task_id, event_type, data, node_id=node_id, actor=actor)
