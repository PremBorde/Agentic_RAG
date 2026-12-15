import asyncio
import time
import unittest
from unittest.mock import patch

from langchain_core.documents import Document
from langchain_core.messages import AIMessageChunk

from backend.embeddings import embeddings
from backend.services.chat_service import stream_chat_events
from backend.services.document_service import process_custom_text
from backend.services.hybrid_retriever import hybrid_retriever
from backend.utils.cache import BoundedTTLCache, bump_corpus_version, embedding_cache, response_cache, retrieval_cache
from backend.utils.telemetry import RequestTelemetry, calculate_cost_usd
from backend.vector_store import clear_vector_store


class TestPhase3CachingAndCost(unittest.TestCase):
    def test_bounded_ttl_cache_eviction_and_expiration(self):
        c = BoundedTTLCache(max_size=2, ttl_seconds=60)
        c.set("k1", "v1")
        c.set("k2", "v2")
        self.assertEqual(c.get("k1"), "v1")
        c.set("k3", "v3")  # Evicts k2 (LRU)
        self.assertIsNone(c.get("k2"))
        self.assertEqual(c.get("k1"), "v1")
        c.set("short", "val", ttl_override=1)
        time.sleep(1.05)
        self.assertIsNone(c.get("short"))

    def test_embedding_and_retrieval_cache_with_invalidation(self):
        clear_vector_store()
        embedding_cache.clear()
        retrieval_cache.clear()
        try:
            process_custom_text("Cache Doc", "Dijkstra algorithm computes shortest paths in weighted graphs.", user_id="u_cache")
            hits_before = embedding_cache.hits
            v1 = embeddings.embed_query("shortest paths weighted graphs")
            v2 = embeddings.embed_query("shortest paths weighted graphs")
            self.assertEqual(v1, v2)
            self.assertGreater(embedding_cache.hits, hits_before)

            r_hits_before = retrieval_cache.hits
            d1 = hybrid_retriever.hybrid_search("Dijkstra shortest paths", k=2, user_id="u_cache")
            d2 = hybrid_retriever.hybrid_search("Dijkstra shortest paths", k=2, user_id="u_cache")
            self.assertEqual(len(d1), len(d2))
            self.assertGreater(retrieval_cache.hits, r_hits_before)

            # Invalidation on corpus change
            bump_corpus_version()
            self.assertEqual(len(retrieval_cache._data), 0)
        finally:
            clear_vector_store()

    def test_response_cache_user_isolation(self):
        response_cache.clear()

        async def _fake_astream(*args, **kwargs):
            yield AIMessageChunk(content="Cached answer for user A")

        async def _run(uid: str):
            events = []
            with patch("backend.services.chat_service.astream_with_backoff", side_effect=_fake_astream):
                with patch("backend.services.chat_service.get_llm", return_value=object()):
                    async for ev in stream_chat_events("What is QuickSort?", "gemini-2.5-flash", "t_1", user_id=uid):
                        events.append(ev)
            return "".join(events)

        # 1st call for user A misses cache and populates it
        out_a1 = asyncio.run(_run("user_a"))
        self.assertIn("Cached answer for user A", out_a1)
        self.assertNotIn('"cached": true', out_a1)

        # 2nd call for user A hits cache (even if LLM would fail) and persists to SQLite
        async def _run_cached(uid: str):
            events = []
            with patch("backend.services.chat_service.astream_with_backoff", side_effect=RuntimeError("Should not call LLM")):
                async for ev in stream_chat_events("What is QuickSort?", "gemini-2.5-flash", "t_cache_persist", user_id=uid):
                    events.append(ev)
            return "".join(events)

        out_a2 = asyncio.run(_run_cached("user_a"))
        self.assertIn('"cached": true', out_a2)
        self.assertIn("Cached answer for user A", out_a2)
        from backend.services.database import get_conversation_with_messages
        convo = get_conversation_with_messages("t_cache_persist")
        self.assertIsNotNone(convo)
        self.assertGreaterEqual(len(convo["messages"]), 2)
        self.assertEqual(convo["messages"][-1]["text"], "Cached answer for user A")

        # User B must NOT hit User A's cache
        out_b = asyncio.run(_run("user_b"))
        self.assertNotIn('"cached": true', out_b)

    def test_conditional_rerank_triggers_for_comparative_or_close_scores(self):
        d1 = Document(page_content="A", metadata={"rrf_score": 0.015})
        d2 = Document(page_content="B", metadata={"rrf_score": 0.014})
        self.assertTrue(hybrid_retriever._should_conditionally_rerank("compare A and B", [d1, d2]))
        self.assertTrue(hybrid_retriever._should_conditionally_rerank("what is A", [d1, d2]))

        d3 = Document(page_content="C", metadata={"rrf_score": 0.050})
        d4 = Document(page_content="D", metadata={"rrf_score": 0.010})
        self.assertFalse(hybrid_retriever._should_conditionally_rerank("what is C", [d3, d4]))

    def test_cost_and_telemetry_calculation(self):
        cost = calculate_cost_usd("gemini-2.5-flash", input_tokens=1000, output_tokens=500)
        self.assertGreater(cost, 0.0)
        tel = RequestTelemetry(actor_id="u1", intent="document_rag", input_tokens=1000, output_tokens=500)
        rec = tel.finalize("gemini-2.5-flash")
        self.assertEqual(rec["estimated_cost_usd"], cost)
        self.assertIn("request_id", rec)


if __name__ == "__main__":
    unittest.main()
