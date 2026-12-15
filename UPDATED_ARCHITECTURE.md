# Updated System Architecture

## 1. End-to-End Architecture

```mermaid
flowchart TD
    Client["React SPA (App.tsx)"] -->|"POST /api/chat/stream (SSE) or /api/chat"| Guard["chat.py: validate_user_input + resolve_actor_id + enforce_rate_limits"]
    Guard -->|"Read-only cache hit (user_id + corpus_version)"| RespCache["BoundedTTLCache (response_cache)"]
    RespCache -->|"Cache Hit"| SSE["SSE Stream + RequestTelemetry"]

    Guard -->|"Cache Miss"| Router["router.py: classify_query (11 QueryIntents)"]
    Router -->|"prep_app / rag_app (graph.py StateGraph)"| Nodes

    subgraph Nodes["Unified LangGraph Nodes"]
        Conv["conversation_node (Zero-LLM greeting or LLM tool fallback)"]
        RAG["retrieve_node (query_processor + hybrid_retriever + OKF)"]
        Gmail["gmail_node (search_emails batch + _extract_email_body)"]
        Cal["calendar_node (list_events / find_slots / create_event)"]
        Task["task_node (SQLite tasks scoped by actor_id)"]
        Mem["memory_node (SQLite memories scoped by actor_id)"]
        Web["web_search_node / image_search_node"]
        Orch["orchestrate_node (Multi-step)"]
    end

    RAG --> Sanitize["guardrails.py: sanitize_untrusted_context"]
    Gmail --> Sanitize
    Web --> Sanitize

    Gmail -->|"send_email"| HITL["approval_service.py: propose_action (TTL + Audit Log)"]
    Cal -->|"create_event"| HITL
    HITL -->|"POST /api/actions/{id}/approve"| Atomic["database.py: claim_pending_action_for_execution"]

    Sanitize --> Gen["gen_prompt / conv_prompt -> astream_with_backoff"]
    Gen --> Redact["redact_sensitive_output + sanitize_citations"]
    Redact --> SSE
```

## 2. LangGraph Node & Edge Architecture
- **`prep_app`** (`START -> route_start -> <node> -> END`): Executes deterministic routing, retrieval, tool calls, and HITL proposals for `/api/chat/stream` without blocking token streaming.
- **`rag_app`** (`START -> route_start -> <node> -> route_after_node -> [generate | END]`): Executes full synchronous requests on `/api/chat`, skipping `generate` whenever `skip_llm=True` (greetings, errors, HITL proposals).

## 3. Security Boundaries & Caching
- **Tenant Isolation:** `resolve_actor_id(request)` assigns `user_id` or `guest_<uuid>`, enforced on conversations, tasks, memories, pending actions, document listings, and pre-fusion FAISS/BM25 chunk filtering.
- **Cache Invalidation:** `bump_corpus_version()` clears `retrieval_cache` and `response_cache` on every document add, delete, or clear.
