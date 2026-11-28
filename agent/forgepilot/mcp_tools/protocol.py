"""Shared wire limits, JSON decoding and bounded pagination for MCP transports."""
import json

from ..errors import ForgePilotError

PROTOCOL_VERSION = "2025-11-25"
MAX_MESSAGE = 262_144
MAX_TRAFFIC = 4_194_304


def decode(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON field")
            result[key] = value
        return result
    def constant(_):
        raise ValueError("Non-finite JSON")
    return json.loads(data, object_pairs_hook=unique, parse_constant=constant)


async def collect_tools(request):
    """Transport-neutral bounded pagination; schema compatibility is per tool."""
    tools, names, cursors = [], set(), set()
    cursor = None
    for _ in range(8):
        result = await request("tools/list", {} if cursor is None else {"cursor": cursor})
        page = result.get("tools")
        if not isinstance(page, list):
            raise ForgePilotError("mcp_protocol", "Invalid MCP tools/list result")
        for tool in page:
            name = tool.get("name") if isinstance(tool, dict) else None
            if not isinstance(name, str) or not 1 <= len(name) <= 128 or name in names:
                raise ForgePilotError("mcp_catalog", "MCP catalog has invalid or duplicate tool names")
            names.add(name)
            tools.append(tool)
        if len(tools) > 128:
            raise ForgePilotError("mcp_limit", "MCP tool discovery limit reached")
        if len(json.dumps(tools, ensure_ascii=False, allow_nan=False).encode("utf-8")) > MAX_MESSAGE:
            raise ForgePilotError("mcp_limit", "MCP catalog exceeds 256 KiB")
        cursor = result.get("nextCursor")
        if cursor is None:
            return tools
        if not isinstance(cursor, str) or not cursor or len(cursor) > 1024 or cursor in cursors:
            raise ForgePilotError("mcp_catalog", "Invalid MCP pagination cursor")
        cursors.add(cursor)
    raise ForgePilotError("mcp_limit", "MCP discovery page limit reached")
