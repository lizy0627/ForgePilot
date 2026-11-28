"""Select the transport for one caller-owned MCP connection."""
from ..errors import ForgePilotError
from .config import MCPConfig, MCPHttpConfig


def create_mcp_connection(config):
    """Construct one owned connection; callers share it across selected tools."""
    if isinstance(config, MCPHttpConfig):
        from .http import MCPHttpClient
        return MCPHttpClient(config)
    if isinstance(config, MCPConfig):
        from .stdio import MCPClient
        return MCPClient(config)
    raise ForgePilotError("mcp_config", "Unsupported MCP connection configuration")
