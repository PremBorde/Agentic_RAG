"""FastAPI Streamable HTTP MCP routes (/mcp)."""
from typing import Any, Dict
from fastapi import APIRouter, Body, Request, Response

from backend.mcp.rag_adapter import create_rag_mcp_server
from backend.utils.auth import resolve_actor_id
from backend.utils.guardrails import enforce_rate_limits

router = APIRouter(tags=["mcp"])
_mcp_server = create_rag_mcp_server()


@router.post("/mcp")
def mcp_jsonrpc_endpoint(request: Request, payload: Dict[str, Any] = Body(...)):
    """Handles MCP JSON-RPC 2.0 requests (initialize, ping, tools/list, tools/call)."""
    actor_id = resolve_actor_id(request)
    enforce_rate_limits(request, actor_id)
    resp = _mcp_server.handle_request(payload, actor_id=actor_id)
    if resp is None:
        return Response(status_code=202)
    return resp


@router.get("/mcp/tools")
def mcp_list_tools_endpoint(request: Request):
    """Convenience HTTP GET endpoint listing MCP-exposed tool schemas."""
    actor_id = resolve_actor_id(request)
    enforce_rate_limits(request, actor_id)
    return {
        "server": _mcp_server.server_name,
        "version": _mcp_server.server_version,
        "tools": _mcp_server.list_tools(),
    }
