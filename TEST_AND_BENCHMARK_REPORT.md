# Test and Benchmark Report

## 1. Automated Test Suite Results (Zero Gemini Calls)

- **Baseline before upgrade:** `123/124` passing (`1` failure in `test_image_search.py:L118` due to live DuckDuckGo rate-limit returning 0 images).
- **Post-upgrade test suite (`unittest discover -s tests -p "test_*.py"`):**
  - **Total tests:** `151` tests (`+27` new tests across `test_gmail_service.py`, `test_phase1_security_and_graph.py`, `test_phase2_guardrails_and_hitl.py`, `test_phase3_caching_and_cost.py`, `test_phase6_e2e_scenarios.py`).
  - **Passed:** `151/151` (`0` failures, `0` skipped).
  - **Frontend Build (`cd frontend && npm run build`):** `tsc && vite build` passed in `2.00s` (0 errors).

## 2. Isolated RAG Benchmark Results (`evaluation/run_all.py`, 0 Gemini Calls)

Evaluated on an **isolated in-memory FAISS + BM25 + FlashRank index** built from `data/sample_documents/cs_core_fundamentals.md` across `111` verifiable queries (`81` CS Fundamentals + `35` out-of-corpus; `94` queries referencing the external private `LP-III practical detail list.pdf` omitted because that PDF is not in the repository).

| Configuration | MRR | P@1 | P@4 | R@4 | NDCG@4 | p50 Latency | Peak Mem |
|---|---:|---:|---:|---:|---:|---:|---:|
| Existing FAISS Baseline *(Historical)* | 0.6500 | 44.0% | 25.0% | 35.0% | 0.4850 | 83.06 ms | 12.40 MB |
| Improved FAISS Dense | 0.6599 | 64.0% | 30.4% | 98.7% | 0.9786 | 249.74 ms | 1.42 MB |
| Pure BM25 Lexical | 0.6652 | 64.9% | 28.8% | 98.2% | 0.9854 | 2.05 ms | 0.03 MB |
| Hybrid FAISS + BM25 (RRF) | **0.6802** | **67.6%** | **29.9%** | **98.7%** | **0.9942** | 62.98 ms | 0.19 MB |
| Hybrid + FlashRank Reranker | **0.6802** | **67.6%** | 29.5% | 98.2% | **0.9942** | 17.95 ms | 0.16 MB |

### Additional Benchmark Metrics (`evaluation/run_all.py`)
- **Deterministic Intent Router Accuracy:** `96.00%` (`p50: 0.389 ms`, `p95: 0.778 ms`)
- **Zero-LLM Greeting Latency (p50):** `0.019 ms`
- **Tool Selection & Argument Extraction Accuracy:** `100.00%` / `100.00%`
- **Multi-Step Workflow Detection & HITL Safety Compliance:** `100.00%` / `100.00%`
- **Security & Guardrails (`evaluation/security_eval.py`):** Injection Filter Rate `100.0%`, HITL Duplicate Block `True`, Cross-User Isolation `True`
- **Universal RAG + OKF (`tests/test_universal_rag_okf.py`):** Hit Rate@K `100.0%` (`14/14`), MRR `1.000`, Mean Term Precision `98.2%`, Citation Accuracy `100.0%`

## 3. Minimal Live Gemini Verification (Budget: Max 5 Calls)

- **Total attempted Gemini API calls:** `4 / 5` (`quota_hit: false`, retries and fallback disabled during check).
- **Results:**
  1. **General Knowledge (`astream:gemini-2.5-flash`):** Passed (`ok: true`).
  2. **Document Query (`astream:gemini-2.5-flash`):** Passed (`ok: true`, `calls_used: 1`). *Note: During this run, a stale `vector_store` reference bug after `clear_vector_store()` was caught (`doc_count=0` routed to `GENERAL_KNOWLEDGE` instead of `DOCUMENT_RAG`) and immediately fixed in `chat_service.py` and `graph.py` via `vs_module.vector_store`.*
  3. **Repeat Identical Query (`response_cache`):** Passed (`cached: true`, **0 additional Gemini calls**).
  4. **Structured Output (`RouterFallbackOutput` via `invoke`):** Passed (`ok: true`, `intent: "gmail"`).
  5. **Ambiguous Tool Routing Fallback (`_maybe_llm_tool_fallback`):** Passed (`ok: true`, `source: "Gmail"`).

## 4. Google Workspace Verification (No Gemini Calls)
- **Read-only live check (`mavrick9880@gmail.com`):** Local DB token failed decryption (`[Crypto] Failed to decrypt stored OAuth token; re-authentication required.`), and `search_emails` / `list_calendar_events` safely returned `not_connected` without crashing.
- **Mocked sensitive write + HITL approval:** `first_approve: true`, `duplicate_blocked: true`.

## 5. Verification Coverage & Remaining Unverified Items
- **Verified Offline:** All 151 tests (LangGraph routing, 11 intents, zero-LLM fast paths, FAISS/BM25/RRF/FlashRank, OKF, caching & invalidation, user/guest isolation, rate limiting, injection defense, Pydantic schemas, atomic HITL, token/cost math, SSE streaming, simulated retry/fallback).
- **Live-Tested:** 4 Gemini API calls (streaming, RAG, structured output, fallback) + response cache hit (`0` calls).
- **Remaining Unverified:** Live Gmail/Calendar OAuth read/write against an active Google token (requires user re-auth in browser), and the 94 `LP-III practical detail list.pdf` queries not present in the repository.
