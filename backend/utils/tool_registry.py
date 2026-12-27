from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Type
from pydantic import BaseModel


@dataclass(frozen=True)
class RegisteredTool:
    name: str
    description: str
    requires_approval: bool = False
    is_external: bool = False
    input_schema: Optional[Type[BaseModel]] = None
    handler: Optional[Callable[..., Any]] = None


class ToolRegistry:
    """
    Lightweight native tool registry and MCP extension point.
    Supports both direct native invocation and MCP protocol exposure.
    """

    def __init__(self) -> None:
        self._tools: Dict[str, RegisteredTool] = {}

    def register(self, tool: RegisteredTool) -> None:
        self._tools[tool.name] = tool

    def list_tools(self) -> List[RegisteredTool]:
        return list(self._tools.values())

    def get(self, name: str) -> Optional[RegisteredTool]:
        return self._tools.get(name)

    def bind(
        self,
        name: str,
        handler: Callable[..., Any],
        input_schema: Optional[Type[BaseModel]] = None,
    ) -> None:
        """Attaches an execution handler and optional Pydantic input schema to a registered tool."""
        existing = self._tools.get(name)
        if not existing:
            raise KeyError(f"Tool '{name}' is not registered in ToolRegistry.")
        self._tools[name] = RegisteredTool(
            name=existing.name,
            description=existing.description,
            requires_approval=existing.requires_approval,
            is_external=existing.is_external,
            input_schema=input_schema or existing.input_schema,
            handler=handler,
        )


tool_registry = ToolRegistry()
for _t in (
    RegisteredTool("document_rag", "Hybrid FAISS + BM25 + OKF document retrieval"),
    RegisteredTool("gmail_read", "Search and read user Gmail messages", is_external=True),
    RegisteredTool("gmail_send", "Send an email via Gmail (HITL approval required)", requires_approval=True, is_external=True),
    RegisteredTool("calendar_read", "List calendar events and find free slots", is_external=True),
    RegisteredTool("calendar_write", "Create/update/delete calendar events (HITL approval required)", requires_approval=True, is_external=True),
    RegisteredTool("task_manager", "Create, list, and complete personal tasks"),
    RegisteredTool("memory_store", "Store and retrieve persistent user preferences"),
    RegisteredTool("web_search", "DuckDuckGo live web search", is_external=True),
    RegisteredTool("image_search", "Web image and diagram search", is_external=True),
):
    tool_registry.register(_t)
