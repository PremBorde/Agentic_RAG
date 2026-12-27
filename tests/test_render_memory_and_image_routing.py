import os
import unittest
from unittest.mock import patch

from backend.embeddings import (
    LocalFastEmbeddings,
    get_embedding_batch_size,
    get_onnx_threads,
    get_shared_text_embedding,
)
from backend.prompts import conv_prompt, gen_prompt
from backend.tools import detect_image_search_intent


class TestRenderMemoryAndImageRouting(unittest.TestCase):
    def test_embedding_defaults_and_singleton(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EMBEDDING_BATCH_SIZE", None)
            os.environ.pop("FASTEMBED_THREADS", None)
            self.assertEqual(get_embedding_batch_size(), 8)
            self.assertEqual(get_onnx_threads(), 1)

        with patch.dict(os.environ, {"EMBEDDING_BATCH_SIZE": "4", "FASTEMBED_THREADS": "2"}):
            self.assertEqual(get_embedding_batch_size(), 4)
            self.assertEqual(get_onnx_threads(), 2)

        m1 = get_shared_text_embedding("BAAI/bge-small-en-v1.5")
        m2 = get_shared_text_embedding("BAAI/bge-small-en-v1.5")
        self.assertIs(m1, m2)

        e1 = LocalFastEmbeddings()
        e2 = LocalFastEmbeddings()
        self.assertIs(e1.model, e2.model)

    def test_contextual_image_search_with_modifiers(self):
        history = "User: Who is Shah Rukh Khan?\nAssistant: Shah Rukh Khan is an Indian actor."
        res = detect_image_search_intent("Just individual img of him", chat_history_str=history)
        self.assertIsNotNone(res)
        intent, params = res
        self.assertEqual(intent, "image_search")
        self.assertEqual(params.get("search_query"), "Shah Rukh Khan")

        res2 = detect_image_search_intent("only solo photo of Shah Rukh Khan")
        self.assertIsNotNone(res2)
        self.assertEqual(res2[0], "image_search")
        self.assertEqual((res2[1].get("search_query") or "").lower(), "shah rukh khan")

    def test_prompts_forbid_markdown_image_hallucination(self):
        self.assertIn("![alt](url)", gen_prompt.template)
        self.assertIn("![alt](url)", conv_prompt.template)

    def test_resume_and_attachment_recheck_route_to_document_rag(self):
        from backend.services.router import QueryIntent, classify_query

        d1 = classify_query("Whose Resume is this?", doc_count=1)
        self.assertEqual(d1.intent, QueryIntent.DOCUMENT_RAG)
        self.assertTrue(d1.rag_invoked)

        d2 = classify_query(
            "I have attach do check again",
            doc_count=1,
            chat_history_str="User: Whose Resume is this?\nAssistant: It looks like you didn't include or attach a resume!",
        )
        self.assertEqual(d2.intent, QueryIntent.DOCUMENT_RAG)
        self.assertTrue(d2.rag_invoked)

    def test_mail_motive_typo_and_pdf_clarification_do_not_route_to_gmail(self):
        from backend.services.router import QueryIntent, classify_query

        d1 = classify_query("Summarize this what exactly is the mail motive for this ?", doc_count=1)
        self.assertNotEqual(d1.intent, QueryIntent.GMAIL)

        d2 = classify_query("Summarize this what exactly is the mail motive for this ? i was talking about the PDF", doc_count=1)
        self.assertEqual(d2.intent, QueryIntent.DOCUMENT_RAG)
        self.assertTrue(d2.rag_invoked)


if __name__ == "__main__":
    unittest.main()
