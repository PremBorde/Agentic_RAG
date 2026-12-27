"""
Domain-agnostic MCP (JSON-RPC 2.0) server core.
Reusable across projects (e.g., Agentic RAG and AIOps) by registering any ToolRegistry.
"""
import json
import logging
from typing import Any, Dict, List, Optional, Union
from pydantic import BaseModel, Field, ValidationError

from backend.utils.tool_registry import RegisteredTool, ToolRegistry

logger = logging.getLogger("agentic_studio.mcp")

MCP_PROTOCOL_VERSION = "2024-11-05"


class JSONRPCError(BaseModel):
    code: int
    message: str
    data: Optional[Any] = None


class JSONRPCRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: Optional[Union[str, int]] = None
    method: str
    params: Dict[str, Any] = Field(default_factory=dict)


class JSONRPCResponse(BaseModel):
    jsonrpc: str = "2.0"
    id: Optional[Union[str, int]] = None
    result: Optional[Any] = None
    error: Optional[JSONRPCError] = None


class MCPServer:
    """
    Lightweight MCP JSON-RPC 2.0 server wrapping a ToolRegistry.
    Handles initialize, ping, tools/list, and tools/call with Pydantic validation.
    """

    def __init__(
        self,
        registry: ToolRegistry,
        server_name: str = "agentic-rag-mcp",
        server_version: str = "1.0.0",
    ) -> None:
        self.registry = registry
        self.server_name = server_name
        self.server_version = server_version

    @staticmethod
    def _tool_to_mcp_schema(tool: RegisteredTool) -> Dict[str, Any]:
        if tool.input_schema is not None:
            schema = tool.input_schema.model_json_schema()
        else:
            schema = {"type": "object", "properties": {}, "additionalProperties": False}
        return {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": schema,
            "annotations": {
                "requiresApproval": tool.requires_approval,
                "isExternal": tool.is_external,
            },
        }

    def list_tools(self) -> List[Dict[str, Any]]:
        """Returns MCP-formatted tool definitions for all tools with bound handlers."""
        return [
            self._tool_to_mcp_schema(t)
            for t in self.registry.list_tools()
            if t.handler is not None
        ]

    def call_tool(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
        actor_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validates arguments and executes a registered tool, returning an MCP CallToolResult."""
        tool = self.registry.get(name)
        if not tool or tool.handler is None:
            raise KeyError(f"Unknown or unbound MCP tool: '{name}'")

        raw_args = arguments if isinstance(arguments, dict) else {}
        if tool.input_schema is not None:
            validated = tool.input_schema(**raw_args)
            call_kwargs = validated.model_dump()
        else:
            call_kwargs = dict(raw_args)

        try:
            output = tool.handler(actor_id=actor_id, **call_kwargs)
            serialized = json.dumps(output, default=str, ensure_ascii=False)
            return {
                "content": [{"type": "text", "text": serialized}],
                "structuredContent": output,
                "isError": False,
            }
        except ValueError as ve:
            return {
                "content": [{"type": "text", "text": f"Validation/Policy error: {ve}"}],
                "isError": True,
            }
        except Exception as exc:
            logger.warning(f"[MCP] Tool '{name}' execution failed: {exc}")
            return {
                "content": [{"type": "text", "text": f"Tool execution error: {exc}"}],
                "isError": True,
            }

    def handle_request(
        self,
        payload: Dict[str, Any],
        actor_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Processes a single JSON-RPC 2.0 request dict and returns a response dict (or None for notifications)."""
        try:
            req = JSONRPCRequest(**payload)
        except ValidationError as exc:
            return JSONRPCResponse(
                id=payload.get("id") if isinstance(payload, dict) else None,
                error=JSONRPCError(code=-32600, message="Invalid Request", data=exc.errors()),
            ).model_dump(exclude_none=True)

        if req.jsonrpc != "2.0":
            return JSONRPCResponse(
                id=req.id,
                error=JSONRPCError(code=-32600, message="Invalid JSON-RPC version; expected '2.0'"),
            ).model_dump(exclude_none=True)

        # Notifications (no id) do not expect a response
        if req.id is None and req.method.startswith("notifications/"):
            return None

        if req.method == "initialize":
            return JSONRPCResponse(
                id=req.id,
                result={
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": self.server_name, "version": self.server_version},
                },
            ).model_dump(exclude_none=True)

        if req.method == "ping":
            return JSONRPCResponse(id=req.id, result={}).model_dump(exclude_none=True)

        if req.method == "tools/list":
            return JSONRPCResponse(
                id=req.id,
                result={"tools": self.list_tools()},
            ).model_dump(exclude_none=True)

        if req.method == "tools/call":
            tool_name = req.params.get("name")
            if not tool_name or not isinstance(tool_name, str):
                return JSONRPCResponse(
                    id=req.id,
                    error=JSONRPCError(code=-32602, message="Missing required parameter 'name'"),
                ).model_dump(exclude_none=True)
            arguments = req.params.get("arguments")
            if arguments is not None and not isinstance(arguments, dict):
                return JSONRPCResponse(
                    id=req.id,
                    error=JSONRPCError(code=-32602, message="Parameter 'arguments' must be an object"),
                ).model_dump(exclude_none=True)
            try:
                result = self.call_tool(tool_name, arguments=arguments, actor_id=actor_id)
                return JSONRPCResponse(id=req.id, result=result).model_dump(exclude_none=True)
            except KeyError as ke:
                return JSONRPCResponse(
                    id=req.id,
                    error=JSONRPCError(code=-32601, message=str(ke)),
                ).model_dump(exclude_none=True)
            except ValidationError as ve:
                return JSONRPCResponse(
                    id=req.id,
                    error=JSONRPCError(code=-32602, message="Invalid tool arguments", data=ve.errors()),
                ).model_dump(exclude_none=True)

        return JSONRPCResponse(
            id=req.id,
            error=JSONRPCError(code=-32601, message=f"Method not found: {req.method}"),
        ).model_dump(exclude_none=True)
