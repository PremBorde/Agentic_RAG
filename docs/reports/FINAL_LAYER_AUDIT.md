# Final 8-Layer Architecture Audit

| Layer | Status | Source-Code Evidence | Active Execution Path | Remaining Limitations |
|---|---|---|---|---|
| **1. LLM Integration** | Implemented | `backend/config.py`, `backend/utils/retry.py`, `backend/utils/telemetry.py` | `get_llm()` + `astream_with_backoff()` + token/cost tracking | Pricing table in `telemetry.py` is static config |
| **2. System Prompts** | Implemented | `backend/prompts.py` (`PROMPT_VERSION = "v3.1"`), `backend/utils/schemas.py` | `gen_prompt` / `conv_prompt` + Pydantic action validation | General chat remains free-form markdown |
| **3. RAG** | Implemented | `backend/embeddings.py`, `backend/services/hybrid_retriever.py`, `backend/services/chunking.py`, `backend/services/okf_retriever.py` | `retrieve_node` -> FAISS + BM25 + RRF + conditional FlashRank + OKF | Single shared FAISS index filtered by `user_id` metadata |
| **4. Tools & MCP** | Implemented (Native) / Intentionally Omitted (MCP) | `backend/tools.py`, `backend/services/google_service.py`, `backend/utils/tool_registry.py` | Deterministic `QueryIntent` + controlled `RouterFallbackOutput` | External MCP servers not connected (extension point only) |
| **5. RBAC & OAuth** | Implemented (Ownership Auth + OAuth2) | `backend/utils/auth.py`, `backend/utils/crypto.py`, `backend/routes/auth.py` | `resolve_actor_id` + Fernet OAuth token encryption + scope check | Single-tier ownership model (no admin/viewer roles) |
| **6. Guardrails** | Implemented | `backend/utils/guardrails.py`, `backend/services/approval_service.py`, `backend/services/database.py` | Rate limiter, length cap, injection filter, secret redaction, atomic HITL | Regex injection filter is defense-in-depth, not ML classifier |
| **7. Cache & Router** | Implemented | `backend/services/router.py`, `backend/graph.py`, `backend/utils/cache.py` | `classify_query` -> unified `prep_app`/`rag_app` + 3 TTL caches | Caches are per-process in-memory (single-worker Render) |
| **8. Observability & Eval** | Implemented | `backend/utils/telemetry.py`, `evaluation/run_all.py`, `evaluation/security_eval.py` | `RequestTelemetry` JSON logs + `/health` metrics + 6-part eval | Live LLM-as-judge eval not run without API quota |
