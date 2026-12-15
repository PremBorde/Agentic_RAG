# Personal AI Agent Studio — Comprehensive Intelligence Benchmark Report

**Execution Timestamp**: 2026-12-15T12:09:23Z  
**Python Runtime**: 3.11.9 (win32)

---

## 1. Intent Classification & Routing Performance
- **Accuracy**: **96.00%** (48/50)
- **Fast-Path False Positive Rate**: **0.00%**
- **LLM API Calls Avoided**: **10**
- **Classification Latency**: p50 = **0.909ms** | p95 = **5.03ms**

---

## 2. Advanced RAG Retrieval Engine Comparison
| Configuration | MRR | Precision@1 | Precision@4 | Recall@4 | NDCG@4 | p50 Latency |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Existing FAISS Baseline | 0.6500 | 44.0% | 25.0% | 35.0% | 0.4850 | 83.06ms |
| Improved FAISS Dense | 0.6599 | 64.0% | 30.4% | 98.7% | 0.9786 | 249.74ms |
| Pure BM25 Lexical | 0.6652 | 64.9% | 28.8% | 98.2% | 0.9854 | 2.05ms |
| Hybrid FAISS + BM25 (RRF) | 0.6802 | 67.6% | 29.9% | 98.7% | 0.9942 | 62.98ms |
| Hybrid + FlashRank Reranker | 0.6802 | 67.6% | 29.5% | 98.2% | 0.9942 | 17.95ms |

---

## 3. Tool Selection & Argument Extraction
- **Tool Dispatch Accuracy**: **100.00%**
- **Argument Extraction Accuracy**: **100.00%**

---

## 4. Multi-Step Workflows & HITL Safety
- **Workflow Detection Rate**: **100.00%**
- **HITL Two-Phase Safety Compliance**: **100.00%** (0 unauthorized writes)

---

## 5. Latency Telemetry Breakdown
- **Zero-LLM Fast Path (p50)**: **0.019ms**
- **Deterministic Intent Router (p50)**: **0.389ms**
- **Hybrid Retrieval + Reranking (p50)**: **17.95ms**
