import os
import unittest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

from backend.utils import crypto
from backend.services.document_service import process_custom_text
from backend.services.hybrid_retriever import hybrid_retriever
from backend.vector_store import clear_vector_store, indexed_documents
from backend.graph import route_start
from server import app


class TestPhase1SecurityAndGraph(unittest.TestCase):
    def test_crypto_fails_closed_in_production_without_secret(self):
        with patch.dict(
            os.environ,
            {
                "ENVIRONMENT": "production",
                "TOKEN_ENCRYPTION_KEY": "",
                "ENCRYPTION_KEY": "your_fernet_encryption_key_here",
                "SECRET_KEY": "",
                "SESSION_SECRET_KEY": "",
            },
            clear=False,
        ):
            with self.assertRaises(RuntimeError):
                crypto.validate_crypto_config()

    def test_crypto_roundtrip_and_legacy_migration(self):
        with patch.dict(os.environ, {"ENVIRONMENT": "development", "ENCRYPTION_KEY": "strong-test-secret-32b"}, clear=False):
            token = "ya29.test_access_token"
            enc = crypto.encrypt_token(token)
            self.assertNotEqual(enc, token)
            self.assertEqual(crypto.decrypt_token(enc), token)
            # Plaintext legacy migration
            self.assertEqual(crypto.decrypt_token("plain_legacy_token"), "plain_legacy_token")

    def test_cross_user_faiss_and_bm25_retrieval_isolation(self):
        clear_vector_store()
        try:
            process_custom_text("Alpha Secret", "Project Alpha launch code is ZEPHYR-99.", user_id="user_alpha")
            process_custom_text("Beta Secret", "Project Beta launch code is ORION-42.", user_id="user_beta")

            docs_alpha = hybrid_retriever.hybrid_search("launch code", k=4, user_id="user_alpha")
            self.assertTrue(len(docs_alpha) >= 1)
            for d in docs_alpha:
                self.assertEqual(d.metadata.get("user_id"), "user_alpha")
                self.assertNotIn("ORION-42", d.page_content)

            docs_beta = hybrid_retriever.hybrid_search("launch code", k=4, user_id="user_beta")
            self.assertTrue(len(docs_beta) >= 1)
            for d in docs_beta:
                self.assertEqual(d.metadata.get("user_id"), "user_beta")
                self.assertNotIn("ZEPHYR-99", d.page_content)
        finally:
            clear_vector_store()

    def test_cross_guest_api_document_and_task_isolation(self):
        clear_vector_store()
        client_a = TestClient(app)
        client_b = TestClient(app)
        try:
            res_a = client_a.post("/api/documents/add", json={"title": "Guest A Doc", "content": "Secret content for Guest A only."})
            self.assertEqual(res_a.status_code, 200)
            doc_a_id = res_a.json()["document"]["id"]

            # Guest B must not see Guest A's document
            list_b = client_b.get("/api/documents").json()
            self.assertEqual(len(list_b["documents"]), 0)

            # Guest B must not be able to delete Guest A's document
            del_b = client_b.delete(f"/api/documents/{doc_a_id}")
            self.assertEqual(del_b.status_code, 403)

            # Guest B clearing their own documents must not delete Guest A's document
            client_b.post("/api/documents/clear")
            list_a = client_a.get("/api/documents").json()
            self.assertEqual(len(list_a["documents"]), 1)

            # Task isolation between guests
            t_a = client_a.post("/api/tasks", json={"title": "Guest A Private Task"}).json()
            tasks_b = client_b.get("/api/tasks").json()
            self.assertFalse(any(t["id"] == t_a["id"] for t in tasks_b))
            self.assertEqual(client_b.get(f"/api/tasks/{t_a['id']}").status_code, 403)
            client_a.delete(f"/api/tasks/{t_a['id']}")
        finally:
            clear_vector_store()

    def test_langgraph_generate_conditional_edge_valid(self):
        route = route_start({"question": "What is the capital of France?", "chat_history": ""})
        self.assertEqual(route, "generate")

        # Verify /api/chat invokes unified graph without KeyError: 'generate'
        client = TestClient(app)
        mock_llm = MagicMock()
        mock_llm.invoke.return_value = "Paris"
        with patch("backend.graph.get_llm", return_value=mock_llm):
            # StrOutputParser on MagicMock needs AIMessage or string
            from langchain_core.messages import AIMessage
            mock_llm.return_value = AIMessage(content="Paris")
            resp = client.post("/api/chat", json={"message": "What is the capital of France?"})
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("Unable to Complete Request", resp.json().get("answer", ""))


if __name__ == "__main__":
    unittest.main()
