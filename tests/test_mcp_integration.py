import os
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.documents import Document
from pydantic import BaseModel, Field

from backend.mcp import (
    MCP_PROTOCOL_VERSION,
    MCPHttpClient,
    MCPInProcessClient,
    MCPServer,
    MCPStdioClient,
    create_rag_mcp_server,
)
from backend.mcp.client import MCPClientError
from backend.utils.tool_registry import RegisteredTool, ToolRegistry


class TestMCPIntegration(unittest.TestCase):
    def setUp(self):
        self.server = create_rag_mcp_server()
        self.client = MCPInProcessClient(self.server, actor_id="mcp_test_user_1")

    def test_initialize_ping_and_discover_all_9_tools(self):
        init_res = self.client.initialize()
        self.assertEqual(init_res["protocolVersion"], MCP_PROTOCOL_VERSION)
        self.assertEqual(init_res["serverInfo"]["name"], "agentic-rag-mcp")
        self.assertEqual(self.client.ping(), {})

        tools = self.client.list_tools()
        names = {t["name"] for t in tools}
        self.assertEqual(
            names,
            {
                "document_rag",
                "gmail_read",
                "gmail_send",
                "calendar_read",
                "calendar_write",
                "task_manager",
                "memory_store",
                "web_search",
                "image_search",
            },
        )
        for t in tools:
            self.assertIn("inputSchema", t)
            self.assertIn("annotations", t)

    def test_validation_and_unknown_tool_errors(self):
        with self.assertRaises(MCPClientError) as ctx1:
            self.client.call_tool("document_rag", {"query": ""})
        self.assertIn("-32602", str(ctx1.exception))

        with self.assertRaises(MCPClientError) as ctx2:
            self.client.call_tool("gmail_send", {"to": "invalid-email", "subject": "Hi"})
        self.assertIn("-32602", str(ctx2.exception))

        with self.assertRaises(MCPClientError) as ctx3:
            self.client.call_tool("non_existent_tool", {})
        self.assertIn("-32601", str(ctx3.exception))

    def test_document_rag_reuses_hybrid_retriever_with_actor_isolation(self):
        fake_docs = [Document(page_content="MCP isolates tool schemas.", metadata={"source": "notes.md", "user_id": "mcp_test_user_1"})]
        with patch("backend.services.hybrid_retriever.hybrid_retriever.hybrid_search", return_value=fake_docs) as mock_search:
            res = self.client.call_tool("document_rag", {"query": "What is MCP?", "k": 2})
            self.assertFalse(res["isError"])
            self.assertEqual(res["structuredContent"]["count"], 1)
            mock_search.assert_called_once_with(
                query="What is MCP?",
                k=2,
                doc_filter=None,
                user_id="mcp_test_user_1",
            )

    def test_write_tools_enforce_hitl_approval_via_propose_action(self):
        res_email = self.client.call_tool(
            "gmail_send",
            {"to": "alice@example.com", "subject": "MCP Test", "body": "Hello"},
        )
        self.assertFalse(res_email["isError"])
        self.assertEqual(res_email["structuredContent"]["status"], "pending")
        self.assertEqual(res_email["structuredContent"]["action_type"], "send_email")

        res_cal = self.client.call_tool(
            "calendar_write",
            {
                "summary": "AIOps Sync",
                "start_time": "2026-12-28T10:00:00",
                "end_time": "2026-12-28T10:30:00",
            },
        )
        self.assertFalse(res_cal["isError"])
        self.assertEqual(res_cal["structuredContent"]["status"], "pending")
        self.assertEqual(res_cal["structuredContent"]["action_type"], "create_calendar_event")

    def test_task_manager_create_and_list(self):
        created = self.client.call_tool(
            "task_manager",
            {"action": "create", "title": "MCP Task Verification", "priority": "high"},
        )
        self.assertFalse(created["isError"])
        self.assertEqual(created["structuredContent"]["task"]["title"], "MCP Task Verification")

        listed = self.client.call_tool("task_manager", {"action": "list"})
        self.assertFalse(listed["isError"])
        titles = [t["title"] for t in listed["structuredContent"]["tasks"]]
        self.assertIn("MCP Task Verification", titles)

    def test_http_transport_endpoint_and_client(self):
        from server import app

        test_http = TestClient(app)
        get_res = test_http.get("/mcp/tools")
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(len(get_res.json()["tools"]), 9)

        http_client = MCPHttpClient("/mcp", http_client=test_http)
        init_res = http_client.initialize()
        self.assertEqual(init_res["serverInfo"]["name"], "agentic-rag-mcp")
        tools = http_client.list_tools()
        self.assertEqual(len(tools), 9)

    def test_stdio_transport_roundtrip(self):
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with MCPStdioClient(
            command=[sys.executable, "-m", "backend.mcp.stdio_server"],
            cwd=root_dir,
        ) as stdio_client:
            init_res = stdio_client.initialize()
            self.assertEqual(init_res["protocolVersion"], MCP_PROTOCOL_VERSION)
            tools = stdio_client.list_tools()
            self.assertEqual(len(tools), 9)
            list_res = stdio_client.call_tool("task_manager", {"action": "list"})
            self.assertFalse(list_res["isError"])

    def test_modular_reuse_for_aiops_registry(self):
        class LogQueryInput(BaseModel):
            service: str = Field(..., min_length=1)
            level: str = Field(default="ERROR")

        aiops_registry = ToolRegistry()
        aiops_registry.register(
            RegisteredTool("query_logs", "Query service logs", is_external=True)
        )
        aiops_registry.bind(
            "query_logs",
            lambda service, level="ERROR", actor_id=None: {
                "service": service,
                "level": level,
                "hits": 3,
            },
            LogQueryInput,
        )
        aiops_server = MCPServer(aiops_registry, server_name="aiops-mcp", server_version="0.1.0")
        aiops_client = MCPInProcessClient(aiops_server)
        self.assertEqual([t["name"] for t in aiops_client.list_tools()], ["query_logs"])
        res = aiops_client.call_tool("query_logs", {"service": "auth-api", "level": "ERROR"})
        self.assertFalse(res["isError"])
        self.assertEqual(res["structuredContent"]["hits"], 3)


if __name__ == "__main__":
    unittest.main()
