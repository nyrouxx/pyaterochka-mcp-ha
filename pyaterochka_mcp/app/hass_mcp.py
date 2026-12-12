"""Expose the upstream Pyaterochka MCP tool set through HA's MCP server."""

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pyaterochka_mcp import server

HA_PATH = "/api/mcp"


def build_ha_mcp(host: str, port: int) -> FastMCP:
    ha_mcp = FastMCP(
        "pyaterochka",
        instructions=server.MCP_INSTRUCTIONS,
        streamable_http_path=HA_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=[f"{host}:{port}"]),
    )
    for tool in server.mcp._tool_manager._tools.values():
        ha_mcp.add_tool(
            tool.fn,
            name=tool.name,
            description=tool.description,
            annotations=tool.annotations,
        )
    return ha_mcp
