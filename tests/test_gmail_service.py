import asyncio
import base64
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from backend.services import google_service
from backend.services.chat_service import stream_chat_events


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("utf-8")


class TestGmailService(unittest.TestCase):
    def test_extract_nested_multipart_text_plain(self):
        payload = {
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": _b64("Hello from nested plain text")}},
                        {"mimeType": "text/html", "body": {"data": _b64("<p>Hello HTML</p>")}},
                    ],
                },
                {"mimeType": "application/pdf", "body": {"attachmentId": "att-1"}},
            ],
        }
        self.assertEqual(google_service._extract_email_body(payload), "Hello from nested plain text")

    def test_extract_html_only_fallback(self):
        payload = {
            "mimeType": "multipart/alternative",
            "parts": [
                {
                    "mimeType": "text/html",
                    "body": {"data": _b64("<html><style>.x{}</style><body><h1>Update</h1><p>Meeting at 3pm.</p></body></html>")},
                }
            ],
        }
        body = google_service._extract_email_body(payload)
        self.assertIn("Update", body)
        self.assertIn("Meeting at 3pm.", body)
        self.assertNotIn("<h1", body)
        self.assertNotIn(".x{}", body)

    def test_get_connection_status_none_user_never_uses_token_file(self):
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            tf.write(b"{}")
            temp_path = tf.name
        try:
            with patch.object(google_service, "TOKEN_FILE", temp_path):
                status = google_service.get_connection_status(None)
                self.assertFalse(status["connected"])
                self.assertIsNone(status["email"])
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_exchange_code_rejects_missing_gmail_scope(self):
        mock_flow = MagicMock()
        mock_creds = MagicMock()
        mock_creds.scopes = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
        mock_flow.credentials = mock_creds

        with patch.object(google_service, "get_client_config", return_value={"web": {"client_id": "id", "client_secret": "sec"}}):
            with patch.object(google_service.Flow, "from_client_config", return_value=mock_flow):
                res = google_service.exchange_code_for_user("fake_code")
                self.assertFalse(res["success"])
                self.assertIn("Gmail read permission was not granted", res["error"])

    def test_search_emails_batches_metadata(self):
        mock_service = MagicMock()
        mock_service.users().messages().list().execute.return_value = {
            "messages": [{"id": "m1"}, {"id": "m2"}]
        }

        added = []

        class FakeBatch:
            def __init__(self, callback):
                self.callback = callback

            def add(self, req, request_id):
                added.append(request_id)

            def execute(self):
                for rid in added:
                    self.callback(
                        rid,
                        {
                            "threadId": f"t_{rid}",
                            "snippet": f"Snippet {rid}",
                            "payload": {
                                "headers": [
                                    {"name": "From", "value": f"user_{rid}@example.com"},
                                    {"name": "Subject", "value": f"Subject {rid}"},
                                    {"name": "Date", "value": "Mon, 7 Dec 2026"},
                                ]
                            },
                        },
                        None,
                    )

        mock_service.new_batch_http_request.side_effect = lambda callback: FakeBatch(callback)

        with patch.object(google_service, "get_gmail_service", return_value=mock_service):
            emails = google_service.search_emails(query="", max_results=2, user_id="u1")
            self.assertEqual(len(emails), 2)
            self.assertEqual(emails[0]["sender"], "user_m1@example.com")
            self.assertEqual(emails[1]["subject"], "Subject m2")

    def test_search_emails_surfaces_batch_subrequest_error(self):
        mock_service = MagicMock()
        mock_service.users().messages().list().execute.return_value = {"messages": [{"id": "m1"}]}

        class ErrorBatch:
            def __init__(self, callback):
                self.callback = callback

            def add(self, req, request_id):
                pass

            def execute(self):
                self.callback("m1", None, Exception("403 insufficientPermissions"))

        mock_service.new_batch_http_request.side_effect = lambda callback: ErrorBatch(callback)
        with patch.object(google_service, "get_gmail_service", return_value=mock_service):
            emails = google_service.search_emails(query="", max_results=1, user_id="u1")
            self.assertEqual(len(emails), 1)
            self.assertEqual(emails[0]["status"], "error")

    def test_chat_stream_surfaces_gmail_error_instead_of_none_fields(self):
        async def _collect():
            events = []
            with patch("backend.graph.get_connection_status", return_value={"connected": True, "email": "u1@example.com"}):
                with patch("backend.graph.search_emails", return_value=[{"status": "error", "message": "Permission Denied: Gmail API disabled"}]):
                    async for ev in stream_chat_events("Read my recent 5 emails", "gemini-2.5-flash", "t_test", user_id="u1"):
                        events.append(ev)
            return "".join(events)

        output = asyncio.run(_collect())
        self.assertIn("Permission Denied: Gmail API disabled", output)
        self.assertNotIn("**From:** None", output)


if __name__ == "__main__":
    unittest.main()
