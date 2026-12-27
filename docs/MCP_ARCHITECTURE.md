# MCP Server Integration & AIOps Reuse Guide

## 1. What Was Implemented in Agentic RAG

The MCP integration is implemented as a lightweight, zero-extra-dependency JSON-RPC 2.0 layer (`backend/mcp/`) that wraps the existing `ToolRegistry` without duplicating business logic or bypassing security/HITL controls:

- **Registry & Schema Extension ([`backend/utils/tool_registry.py`](../backend/utils/tool_registry.py)):**
  - Extended `RegisteredTool` with optional `input_schema: Optional[Type[BaseModel]]` and `handler: Optional[Callable]`, plus `ToolRegistry.bind()`.
  - Preserves all 9 native tool registrations (`document_rag`, `gmail_read`, `gmail_send`, `calendar_read`, `calendar_write`, `task_manager`, `memory_store`, `web_search`, `image_search`).
- **Domain-Agnostic MCP Protocol Core ([`backend/mcp/protocol.py`](../backend/mcp/protocol.py)):**
  - Implements `MCPServer` supporting `initialize`, `ping`, `notifications/initialized`, `tools/list`, and `tools/call` (`MCP_PROTOCOL_VERSION = "2024-11-05"`).
  - Automatically exports Pydantic `model_json_schema()` as MCP `inputSchema` and validates tool arguments before execution.
  - Returns structured JSON-RPC errors (`-32600`, `-32601`, `-32602`) and tool execution errors (`isError: True`).
- **Agentic RAG Adapter ([`backend/mcp/rag_adapter.py`](../backend/mcp/rag_adapter.py)):**
  - Thin delegation handlers reusing existing services:
    - `document_rag` -> `hybrid_retriever.hybrid_search(..., user_id=actor_id)`
    - `gmail_read` -> `google_service.search_emails(..., user_id=actor_id)`
    - `gmail_send` -> `approval_service.propose_action("send_email", ...)` *(HITL approval enforced)*
    - `calendar_read` -> `google_service.list_calendar_events(..., user_id=actor_id)`
    - `calendar_write` -> `approval_service.propose_action("create_calendar_event", ...)` *(HITL approval enforced)*
    - `task_manager` -> `database.list_tasks` / `database.create_task`
    - `memory_store` -> `database.list_memories` / `database.add_memory`
    - `web_search` -> `web_search_service.search_web_structured`
    - `image_search` -> `image_search_service.search_web_images`
- **MCP Client Transports ([`backend/mcp/client.py`](../backend/mcp/client.py)):**
  - `MCPInProcessClient`: Direct in-process calls.
  - `MCPHttpClient`: JSON-RPC 2.0 over HTTP (`POST /mcp`).
  - `MCPStdioClient`: Subprocess JSON-RPC 2.0 over `stdin`/`stdout` (`python -m backend.mcp.stdio_server`).
- **FastAPI Endpoints ([`backend/routes/mcp.py`](../backend/routes/mcp.py)):**
  - `POST /mcp` and `GET /mcp/tools` with `resolve_actor_id()` tenant isolation and `enforce_rate_limits()`.

---

## 2. How to Reuse This Architecture in Your AIOps Project

`backend/mcp/protocol.py` (`MCPServer`) and `backend/mcp/client.py` (`MCPClient`, `MCPHttpClient`, `MCPStdioClient`) have **zero dependency** on RAG, FAISS, Gmail, or Calendar.

To reuse them in an AIOps multi-agent system:
1. Copy `backend/utils/tool_registry.py`, `backend/mcp/protocol.py`, and `backend/mcp/client.py` (or package them as a shared internal module).
2. Create an `aiops_adapter.py` that instantiates a `ToolRegistry` and registers AIOps tools with Pydantic schemas:
   - `query_logs` (service, level, time range, trace_id)
   - `query_metrics` (metric_name, aggregation, window)
   - `query_traces` (trace_id, service_name, min_duration_ms)
   - `get_incident_history` (service, severity, limit)
3. Instantiate `MCPServer(aiops_registry, server_name="aiops-mcp")` and expose it over `/mcp` or STDIO so your Log Agent, Metric Agent, and Incident Triage Agent discover and call shared tools uniformly.

## 3. What Remains for AIOps Integration (Not Yet Implemented Here)

The following AIOps-specific components are **not** implemented in this repository (which only contains Agentic RAG):
- Concrete AIOps backends/connectors (e.g., Prometheus/OpenTelemetry/ELK/Loki/PagerDuty clients).
- AIOps Pydantic schemas and handlers for `logs`, `metrics`, `traces`, and `incident_history`.
- Service-level RBAC/auth scoping tailored to infrastructure clusters/namespaces.
