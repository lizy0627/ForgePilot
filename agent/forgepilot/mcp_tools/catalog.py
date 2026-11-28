"""Catalog validation and identity shared by settings and frozen tool sessions."""
from copy import deepcopy
from hashlib import sha256
import json
from uuid import UUID

from ..errors import ForgePilotError
from ..policy import FORBIDDEN_TOOLS
from .config import MAX_CATALOG_BYTES
from .schema import checked_schema


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return "sha256:" + sha256(canonical(value).encode("utf-8")).hexdigest()


def tool_fingerprint(tool):
    """Identify the exact definition approved at discovery and checked on connection."""
    return digest({"name": tool["name"], "description": tool.get("description", ""),
        "title": tool.get("title"), "inputSchema": tool.get("inputSchema"), "outputSchema": tool.get("outputSchema"),
        "execution": tool.get("execution", {}), "annotations": tool.get("annotations", {})})


def bounded_json(value, limit):
    if len(canonical(value).encode("utf-8")) > limit:
        raise ForgePilotError("mcp_limit", "MCP catalog/response exceeds its byte limit; reduce the catalog")
    return value


def tool_alias(server_id, remote_tool_name):
    return "mcp_" + UUID(str(server_id)).hex + "__" + sha256(remote_tool_name.encode("utf-8")).hexdigest()[:16]


def inspect_tool(tool):
    """Return compatibility and a fixed, safe reason without failing other tools."""
    entry = {"name": tool.get("name"), "title": tool.get("title"),
             "description": tool.get("description", ""), "compatible": False, "reason": None,
             "input_schema": None, "output_schema": None, "execution": tool.get("execution", {}),
             "annotations": tool.get("annotations", {})}
    try:
        if (not isinstance(entry["name"], str) or not 1 <= len(entry["name"]) <= 128
                or not isinstance(entry["description"], str) or len(entry["description"]) > 4096
                or (entry["title"] is not None and not isinstance(entry["title"], str))):
            raise ForgePilotError("mcp_schema_unsupported", "Invalid tool name/title/description")
        execution, annotations = entry["execution"], tool.get("annotations", {})
        if (not isinstance(execution, dict) or not isinstance(execution.get("taskSupport", "forbidden"), str)
                or execution.get("taskSupport", "forbidden")
                not in {"forbidden", "optional"}):
            raise ForgePilotError("mcp_schema_unsupported", "Required task execution is unsupported")
        if not isinstance(annotations, dict) or ("readOnlyHint" in annotations and type(annotations["readOnlyHint"]) is not bool):
            raise ForgePilotError("mcp_schema_unsupported", "Invalid read-only annotation")
        if (entry["name"].casefold() in FORBIDDEN_TOOLS
                or annotations.get("readOnlyHint") is not True
                or annotations.get("destructiveHint", False) is not False):
            raise ForgePilotError("mcp_read_only", "Tool must explicitly declare read-only, non-destructive effects")
        entry["input_schema"] = checked_schema(tool.get("inputSchema"))
        if "outputSchema" in tool:
            entry["output_schema"] = checked_schema(tool["outputSchema"])
        entry["compatible"] = True
    except ForgePilotError as exc:
        entry["reason"] = str(exc).replace("mcp_schema:", "mcp_schema_unsupported:", 1)
    return deepcopy(entry)


def build_catalog(raw_tools, redactor):
    bounded_json(raw_tools, MAX_CATALOG_BYTES)
    if not isinstance(raw_tools, list) or len(raw_tools) > 128:
        raise ForgePilotError("mcp_limit", "MCP discovery exceeds 128 tools")
    entries, names = [], set()
    for tool in raw_tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or tool["name"] in names:
            raise ForgePilotError("mcp_catalog", "MCP catalog contains invalid or duplicate names")
        names.add(tool["name"])
        entry = inspect_tool(tool)
        structural = {key: tool[key] for key in ("name", "inputSchema", "outputSchema", "execution", "annotations") if key in tool}
        sensitive = redactor.data(structural) != structural
        if sensitive:
            entry.update(compatible=False, reason="mcp_schema_unsupported: Tool definition contains sensitive content",
                         input_schema=None, output_schema=None)
        entry["name"] = redactor.text(tool["name"])
        entry["execution"] = redactor.data(entry["execution"])
        entry["annotations"] = redactor.data(tool.get("annotations", {}))
        entry["description"] = redactor.text(entry["description"])[:4096] if isinstance(entry["description"], str) else ""
        entry["title"] = redactor.text(entry["title"])[:2048] if isinstance(entry["title"], str) else None
        # Locally generated structure must never be substring-redacted.
        entry["fingerprint"] = tool_fingerprint(tool)
        entries.append(entry)
    entries.sort(key=lambda entry: entry["name"])
    return bounded_json(entries, MAX_CATALOG_BYTES)
