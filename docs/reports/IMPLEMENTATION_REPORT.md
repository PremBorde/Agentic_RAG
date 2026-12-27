# Implementation Report — Agentic RAG Production Architecture Upgrade

## 1. Summary of Implemented Improvements

### Phase 1: Critical Security & Architecture Fixes
1. **Secure Credential Management** (`backend/utils/crypto.py`, `server.py`, `.env.example`)
   - **Previous Problem:** `crypto.py` fell back to a hardcoded default secret (`"agentic-rag-studio-default-key-32b"`), and `server.py` generated an ephemeral key in production if `SECRET_KEY` was missing.
   - **Implemented Solution:** Added `validate_crypto_config()` and `_resolve_raw_secret()` that fail closed (`RuntimeError`) in `ENVIRONMENT=production` when `TOKEN_ENCRYPTION_KEY`/`ENCRYPTION_KEY`/`SECRET_KEY` is missing or a placeholder, while preserving backward-compatible decryption for legacy SHA-256 keys and plaintext tokens.
2. **Strict User & Guest Data Isolation** (`backend/utils/auth.py`, `backend/routes/documents.py`, `backend/routes/tasks.py`, `backend/routes/memory.py`, `backend/routes/actions.py`, `backend/routes/conversations.py`, `backend/services/chunking.py`, `backend/services/document_service.py`, `backend/services/hybrid_retriever.py`, `backend/vector_store.py`, `backend/services/database.py`)
   - **Previous Problem:** Unauthenticated visitors (`user_id=None`) shared global documents and tasks; FAISS/BM25 retrieval did not filter by `user_id`; `tasks.user_id` had a foreign key to `users(id)` preventing `guest_*` isolation.
   - **Implemented Solution:** Added `resolve_actor_id(request)` for deterministic per-session `guest_<uuid>` isolation, migrated `tasks` non-destructively to drop the `users(id)` FK, tagged every chunk with `metadata["user_id"]`, and enforced pre-fusion filtering in `HybridRetriever.hybrid_search(..., user_id=...)`.
3. **Unified LangGraph Orchestration** (`backend/graph.py`, `backend/services/chat_service.py`, `backend/routes/chat.py`)
   - **Previous Problem:** `graph.py` missed the `"generate"` conditional edge (`KeyError: 'generate'`), and `/api/chat/stream` bypassed LangGraph with ~970 lines of duplicated logic.
   - **Implemented Solution:** Fixed `_ROUTE_MAP` (including `"generate"` and `"image_search"`), compiled both `prep_app` (routing + tools/RAG) and `rag_app` (full sync graph) from the same `StateGraph` nodes, and routed `/api/chat/stream` through `prep_app` while streaming `generate` tokens via `astream_with_backoff`.
4. **Gmail & Auth Integration Fixes** (`backend/services/google_service.py`, `backend/routes/auth.py`)
   - **Previous Problem:** Batch metadata sub-request errors returned `[]` silently; `/api/auth/status` falsely returned `connected: True` after refresh failure cleared `google_access_token`; `read_email` missed nested `multipart/*` bodies; `exchange_code_for_user` ignored missing `gmail.readonly` scopes.
   - **Implemented Solution:** Propagated batch errors, delegated `/api/auth/status` directly to `get_connection_status`, added recursive `_extract_email_body()` with HTML fallback, verified granted `gmail.readonly` scope, and added `_not_connected_response()` for expired tokens.

### Phase 2: Production Reliability & Guardrails
- **Rate Limiting & Resource Caps** (`backend/utils/guardrails.py`, `backend/routes/chat.py`, `backend/config.py`): Sliding-window per-actor (`RATE_LIMIT_RPM=30`) and per-IP (`IP_RATE_LIMIT_RPM=60`) limiters, `MAX_INPUT_CHARS=4000`, and `MAX_OUTPUT_TOKENS=2048`.
- **Layered Guardrails** (`backend/utils/guardrails.py`): `sanitize_untrusted_context()` neutralizes indirect prompt-injection directives in retrieved chunks/emails/web results; `redact_sensitive_output()` redacts leaked API keys/tokens; `check_tool_execution_policy()` validates tool payloads.
- **Structured Schemas** (`backend/utils/schemas.py`): Added Pydantic models `CalendarEventExtraction`, `EmailActionParams`, `TaskExtraction`, and `RouterFallbackOutput`.
- **Atomic HITL Approvals** (`backend/services/database.py`, `backend/services/approval_service.py`): Added `expires_at` (30-min default TTL), `audit_log_json`, and atomic SQLite `claim_pending_action_for_execution()` to block race conditions and duplicate approvals.

### Phase 3: RAG Quality, Caching & Cost Management
- **Conditional FlashRank Reranking** (`backend/services/hybrid_retriever.py`): Added `_should_conditionally_rerank()` (`ENABLE_CONDITIONAL_RERANK=true`) for comparative, multi-doc, or closely-ranked RRF candidates.
- **Bounded TTL Caching** (`backend/utils/cache.py`, `backend/embeddings.py`, `backend/services/hybrid_retriever.py`, `backend/services/chat_service.py`, `backend/vector_store.py`): Added thread-safe `BoundedTTLCache` for query embeddings, retrieval results, and read-only responses with `user_id` isolation and automatic `bump_corpus_version()` invalidation.
- **Token & Cost Telemetry** (`backend/utils/telemetry.py`): Added `RequestTelemetry`, `estimate_tokens`, and `calculate_cost_usd`.

### Phase 4 & Phase 5: Observability, Evaluation, Hybrid Tool Calling, MCP & RBAC
- **Observability & Evaluation** (`backend/utils/telemetry.py`, `server.py`, `evaluation/security_eval.py`, `evaluation/run_all.py`): Request-level JSON telemetry logging, `/health` cache/LangSmith indicators, and `[6/6]` security/guardrail evaluation.
- **Controlled LLM Tool-Calling Fallback** (`backend/graph.py`, `backend/utils/tool_registry.py`): `_maybe_llm_tool_fallback()` uses `with_structured_output(RouterFallbackOutput)` only on ambiguous workspace queries.
- **MCP & RBAC Decisions (Initial Report):** At the time of the initial 6-phase upgrade, MCP was deferred (`ToolRegistry` served as an extension point). Ownership-based isolation is used instead of artificial RBAC roles.
- **Update (2026-12-27) — MCP Server & Client Implemented:** Added a custom, zero-dependency MCP tools protocol layer (`backend/mcp/`, `POST /mcp`, `GET /mcp/tools`, and `backend.mcp.stdio_server`) exposing all 9 registered tools (`document_rag`, `gmail_read`, `gmail_send`, `calendar_read`, `calendar_write`, `task_manager`, `memory_store`, `web_search`, `image_search`) over STDIO and HTTP JSON-RPC, with HITL `propose_action` enforcement on write tools and server-side `actor_id` isolation (`tests/test_mcp_integration.py`).

## 2. Modified & Newly Created Files
- **Modified:** `server.py`, `.env.example`, `backend/config.py`, `backend/embeddings.py`, `backend/graph.py`, `backend/prompts.py`, `backend/vector_store.py`, `backend/routes/actions.py`, `backend/routes/auth.py`, `backend/routes/chat.py`, `backend/routes/conversations.py`, `backend/routes/documents.py`, `backend/routes/memory.py`, `backend/routes/tasks.py`, `backend/services/approval_service.py`, `backend/services/chat_service.py`, `backend/services/chunking.py`, `backend/services/database.py`, `backend/services/document_service.py`, `backend/services/google_service.py`, `backend/services/hybrid_retriever.py`, `backend/utils/auth.py`, `backend/utils/crypto.py`, `evaluation/run_all.py`.
- **Created:** `backend/utils/guardrails.py`, `backend/utils/schemas.py`, `backend/utils/cache.py`, `backend/utils/telemetry.py`, `backend/utils/tool_registry.py`, `evaluation/security_eval.py`, `tests/test_gmail_service.py`, `tests/test_phase1_security_and_graph.py`, `tests/test_phase2_guardrails_and_hitl.py`, `tests/test_phase3_caching_and_cost.py`, `tests/test_phase6_e2e_scenarios.py`.

## 3. New Environment Variables
- `TOKEN_ENCRYPTION_KEY`, `RATE_LIMIT_RPM`, `IP_RATE_LIMIT_RPM`, `MAX_INPUT_CHARS`, `MAX_OUTPUT_TOKENS`, `MAX_TOOL_CALLS_PER_TURN`, `CACHE_TTL_SECONDS`, `ENABLE_CONDITIONAL_RERANK`, `ENABLE_LLM_TOOL_FALLBACK`, `LANGCHAIN_TRACING_V2`, `LANGCHAIN_API_KEY`.

## 4. Manual Configuration & Remaining Limitations
- **Manual steps:** Set `GEMINI_API_KEY` (`AIzaSy...`), `SECRET_KEY`, and `ENCRYPTION_KEY` in Render; ensure **Gmail API** is enabled in Google Cloud Console for your OAuth Client ID.
- **Limitations:** In-memory caches and `SlidingWindowRateLimiter` are per-process (designed for single-worker Render deployment; multi-worker scaling would require Redis).
