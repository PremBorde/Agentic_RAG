"""Modular MCP (Model Context Protocol) server, client, and adapter package."""
from backend.mcp.protocol import MCPServer, MCP_PROTOCOL_VERSION
from backend.mcp.client import MCPClient, MCPHttpClient, MCPInProcessClient, MCPStdioClient
from backend.mcp.rag_adapter import create_rag_mcp_server

__all__ = [
    "MCPServer",
    "MCP_PROTOCOL_VERSION",
    "MCPClient",
    "MCPHttpClient",
    "MCPInProcessClient",
    "MCPStdioClient",
    "create_rag_mcp_server",
]
