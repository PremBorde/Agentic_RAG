# Interview-Ready Project Context — Personal AI Agent Studio

## 1. Project Introduction
**Personal AI Agent Studio** is a production-hardened Agentic RAG and Workspace Assistant built with FastAPI, LangChain, LangGraph, FAISS + BM25 hybrid retrieval, local ONNX embeddings (`BAAI/bge-small-en-v1.5`), and a React/TypeScript SSE streaming UI. It answers grounded document questions with citations, executes web/image searches, manages tasks/memory in SQLite, and integrates with Gmail and Google Calendar behind a two-phase Human-in-the-Loop (HITL) approval gate.

## 2. Technical Stack
- **Backend:** Python 3.11, FastAPI, LangGraph (`StateGraph`), LangChain (`langchain-google-genai`), SQLite (WAL mode), Cryptography (Fernet).
- **RAG & Retrieval:** FastEmbed (`BAAI/bge-small-en-v1.5`), FAISS, `rank-bm25`, Reciprocal Rank Fusion (RRF), FlashRank (`ms-marco-TinyBERT-L-2-v2`), OKF v0.2 concept graph.
- **Frontend:** React 19, TypeScript, Vite, SSE streaming (`fetch` ReadableStream).

## 3. Key Technical Challenges & Solutions
1. **Unifying LangGraph with Real-Time SSE Streaming:** Compiled `prep_app` (routing + tools/RAG) and `rag_app` (full sync graph) from the same `StateGraph` nodes so `/api/chat/stream` and `/api/chat` share one orchestration path without losing token-by-token streaming or zero-LLM fast paths.
2. **Preventing Duplicate Sensitive Writes:** Implemented atomic SQLite state transitions (`UPDATE pending_actions SET status='executing' WHERE id=? AND status='pending'`) with 30-minute TTL expiration and audit logs.
3. **Tenant Isolation in a Shared Vector Store:** Tagged every chunk with `user_id` (authenticated or `guest_<uuid>`) and filtered FAISS/BM25 candidates before RRF fusion.
4. **Cost & Latency Control:** Deterministic `QueryIntent` routing avoids LLM calls on greetings and simple tool dispatch; bounded TTL caches eliminate redundant embedding, retrieval, and repeated read-only LLM calls.

## 4. Interview Q&A & Claims Discipline
- **Q: Why deterministic routing + controlled LLM fallback instead of ReAct on every turn?**
  - *A:* Deterministic routing runs in <1ms with zero LLM cost for 95%+ of queries, while `RouterFallbackOutput` via `with_structured_output` handles ambiguous phrasing without burning Gemini quota.
- **MCP Claim Guidance:**
  - *What to claim:* Custom, zero-dependency MCP tools protocol server/client (`backend/mcp/`) exposing all 9 registered tools (`document_rag`, `gmail_read`, `gmail_send`, `calendar_read`, `calendar_write`, `task_manager`, `memory_store`, `web_search`, `image_search`) over STDIO (`backend.mcp.stdio_server`) and HTTP JSON-RPC (`POST /mcp`, `GET /mcp/tools`), with Pydantic schema validation, server-side `actor_id` isolation, and HITL `propose_action` enforcement on write tools.
  - *Limits NOT to overclaim:* Implements the tools subset (`initialize`, `ping`, `tools/list`, `tools/call` on `MCP_PROTOCOL_VERSION = "2024-11-05"`) only—no MCP `resources` or `prompts` primitives, no Streamable HTTP SSE session transport, and no live external third-party MCP servers or AIOps connectors.
- **Other Claims NOT to make:** Do not claim live multi-node Redis caching or multi-role enterprise RBAC — those were intentionally evaluated and kept lean/single-process.
