"""
Agentic RAG MCP Adapter.
Exposes existing ToolRegistry tools over MCP by delegating directly to existing services
without duplicating business logic or bypassing HITL/security policies.
"""
from typing import Any, Dict, Literal, Optional
from pydantic import BaseModel, Field

from backend.mcp.protocol import MCPServer
from backend.utils.schemas import CalendarEventExtraction, EmailActionParams, TaskExtraction
from backend.utils.tool_registry import tool_registry


# ── Pydantic Input Schemas for MCP Tool Discovery & Validation ───────────────

class DocumentRAGInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
    k: int = Field(default=4, ge=1, le=12)
    doc_filter: Optional[str] = Field(default=None, max_length=200)


class GmailReadInput(BaseModel):
    query: str = Field(default="", max_length=500)
    max_results: int = Field(default=5, ge=1, le=20)


class CalendarReadInput(BaseModel):
    time_min: Optional[str] = None
    time_max: Optional[str] = None
    max_results: int = Field(default=10, ge=1, le=25)


class TaskManagerInput(BaseModel):
    action: Literal["list", "create"] = "list"
    title: Optional[str] = Field(default=None, max_length=300)
    description: str = Field(default="", max_length=1000)
    priority: Literal["low", "medium", "high"] = "medium"
    category: str = Field(default="general", max_length=64)
    status: Optional[Literal["pending", "completed"]] = None


class MemoryStoreInput(BaseModel):
    action: Literal["list", "add"] = "list"
    content: Optional[str] = Field(default=None, max_length=2000)
    category: str = Field(default="preference", max_length=64)


class WebSearchInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    max_results: int = Field(default=5, ge=1, le=10)


class ImageSearchInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    max_results: int = Field(default=6, ge=1, le=12)
    prefer_diagrams: bool = False


# ── Thin Delegation Handlers (Reuse Existing Services) ───────────────────────

def _handle_document_rag(
    query: str,
    k: int = 4,
    doc_filter: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.hybrid_retriever import hybrid_retriever

    docs = hybrid_retriever.hybrid_search(
        query=query,
        k=k,
        doc_filter=doc_filter,
        user_id=actor_id,
    )
    return {
        "count": len(docs),
        "chunks": [
            {
                "text": getattr(d, "page_content", ""),
                "metadata": getattr(d, "metadata", {}),
            }
            for d in docs
        ],
    }


def _handle_gmail_read(
    query: str = "",
    max_results: int = 5,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.google_service import search_emails

    emails = search_emails(query=query, max_results=max_results, user_id=actor_id)
    return {"count": len(emails), "emails": emails}


def _handle_gmail_send(
    to: str,
    subject: str = "Update",
    body: str = "",
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    # Always enforces HITL approval via propose_action — never sends directly
    from backend.services.approval_service import propose_action

    payload = {"to": to, "subject": subject, "body": body, "user_id": actor_id}
    return propose_action(
        action_type="send_email",
        summary=f"Send email to {to} ({subject})",
        payload=payload,
    )


def _handle_calendar_read(
    time_min: Optional[str] = None,
    time_max: Optional[str] = None,
    max_results: int = 10,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.google_service import list_calendar_events

    events = list_calendar_events(
        time_min=time_min,
        time_max=time_max,
        max_results=max_results,
        user_id=actor_id,
    )
    return {"count": len(events), "events": events}


def _handle_calendar_write(
    summary: str,
    start_time: str,
    end_time: str,
    description: str = "",
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    # Always enforces HITL approval via propose_action — never writes directly
    from backend.services.approval_service import propose_action

    payload = {
        "summary": summary,
        "start_time": start_time,
        "end_time": end_time,
        "description": description,
        "user_id": actor_id,
    }
    return propose_action(
        action_type="create_calendar_event",
        summary=f"Schedule '{summary}' ({start_time} -> {end_time})",
        payload=payload,
    )


def _handle_task_manager(
    action: str = "list",
    title: Optional[str] = None,
    description: str = "",
    priority: str = "medium",
    category: str = "general",
    status: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.database import create_task, list_tasks

    if action == "create":
        validated = TaskExtraction(
            title=title or "",
            description=description,
            priority=priority,  # type: ignore[arg-type]
            category=category,
        )
        task = create_task(
            title=validated.title,
            description=validated.description,
            priority=validated.priority,
            category=validated.category,
            user_id=actor_id,
        )
        return {"action": "create", "task": task}

    tasks = list_tasks(status=status, user_id=actor_id)
    return {"action": "list", "count": len(tasks), "tasks": tasks}


def _handle_memory_store(
    action: str = "list",
    content: Optional[str] = None,
    category: str = "preference",
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.database import add_memory, list_memories

    if action == "add":
        if not content or not content.strip():
            raise ValueError("Memory 'content' is required when action='add'.")
        mem = add_memory(content=content, category=category, user_id=actor_id)
        return {"action": "add", "memory": mem}

    memories = list_memories(category=None if category == "preference" else category, user_id=actor_id)
    return {"action": "list", "count": len(memories), "memories": memories}


def _handle_web_search(
    query: str,
    max_results: int = 5,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.web_search_service import search_web_structured

    return search_web_structured(query, max_results=max_results)


def _handle_image_search(
    query: str,
    max_results: int = 6,
    prefer_diagrams: bool = False,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.image_search_service import search_web_images

    return search_web_images(query, max_results=max_results, prefer_diagrams=prefer_diagrams)


def bind_rag_tools() -> None:
    """Binds all existing ToolRegistry entries to their existing service handlers."""
    tool_registry.bind("document_rag", _handle_document_rag, DocumentRAGInput)
    tool_registry.bind("gmail_read", _handle_gmail_read, GmailReadInput)
    tool_registry.bind("gmail_send", _handle_gmail_send, EmailActionParams)
    tool_registry.bind("calendar_read", _handle_calendar_read, CalendarReadInput)
    tool_registry.bind("calendar_write", _handle_calendar_write, CalendarEventExtraction)
    tool_registry.bind("task_manager", _handle_task_manager, TaskManagerInput)
    tool_registry.bind("memory_store", _handle_memory_store, MemoryStoreInput)
    tool_registry.bind("web_search", _handle_web_search, WebSearchInput)
    tool_registry.bind("image_search", _handle_image_search, ImageSearchInput)


def create_rag_mcp_server() -> MCPServer:
    """Creates an MCPServer instance backed by the bound Agentic RAG ToolRegistry."""
    bind_rag_tools()
    return MCPServer(
        registry=tool_registry,
        server_name="agentic-rag-mcp",
        server_version="1.0.0",
    )
