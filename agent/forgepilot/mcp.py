"""Compatibility entry point for the original MCP stdio transport."""
from .mcp_tools.protocol import MAX_MESSAGE, MAX_TRAFFIC, PROTOCOL_VERSION, collect_tools, decode
from .mcp_tools.stdio import MCPClient

__all__ = ["MCPClient", "MAX_MESSAGE", "MAX_TRAFFIC", "PROTOCOL_VERSION", "collect_tools", "decode"]
