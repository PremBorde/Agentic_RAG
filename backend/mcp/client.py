"""
Lightweight MCP Client supporting In-Process, Streamable HTTP, and STDIO transports.
Reusable across Agentic RAG and future AIOps multi-agent orchestrators.
"""
import json
import subprocess
import sys
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional
import httpx

from backend.mcp.protocol import MCPServer


class MCPClientError(RuntimeError):
    """Raised when an MCP JSON-RPC request returns an error or transport failure."""


class MCPClient(ABC):
    """Abstract MCP Client interface for tool discovery and execution."""

    def __init__(self) -> None:
        self._req_id = 0

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    @abstractmethod
    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Sends a JSON-RPC 2.0 request and returns the parsed result dict."""

    def initialize(self) -> Dict[str, Any]:
        return self.request("initialize", {"clientInfo": {"name": "agentic-mcp-client", "version": "1.0.0"}})

    def ping(self) -> Dict[str, Any]:
        return self.request("ping")

    def list_tools(self) -> List[Dict[str, Any]]:
        res = self.request("tools/list")
        return res.get("tools", [])

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})


class MCPInProcessClient(MCPClient):
    """Zero-overhead in-process MCP client for local orchestration and unit testing."""

    def __init__(self, server: MCPServer, actor_id: Optional[str] = None) -> None:
        super().__init__()
        self.server = server
        self.actor_id = actor_id

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
        }
        resp = self.server.handle_request(payload, actor_id=self.actor_id) or {}
        if "error" in resp and resp["error"]:
            raise MCPClientError(f"MCP error {resp['error'].get('code')}: {resp['error'].get('message')}")
        return resp.get("result", {})


class MCPHttpClient(MCPClient):
    """HTTP JSON-RPC 2.0 MCP client targeting a /mcp endpoint."""

    def __init__(
        self,
        endpoint_url: str,
        timeout: float = 15.0,
        headers: Optional[Dict[str, str]] = None,
        http_client: Optional[httpx.Client] = None,
    ) -> None:
        super().__init__()
        self.endpoint_url = endpoint_url
        self.timeout = timeout
        self.headers = headers or {}
        self._external_client = http_client

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
        }
        if self._external_client is not None:
            resp = self._external_client.post(
                self.endpoint_url,
                json=payload,
                headers=self.headers,
                timeout=self.timeout,
            )
        else:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(self.endpoint_url, json=payload, headers=self.headers)
        resp.raise_for_status()
        data = resp.json()
        if "error" in data and data["error"]:
            raise MCPClientError(f"MCP error {data['error'].get('code')}: {data['error'].get('message')}")
        return data.get("result", {})


class MCPStdioClient(MCPClient):
    """STDIO subprocess MCP client communicating via newline-delimited JSON-RPC 2.0."""

    def __init__(self, command: Optional[List[str]] = None, cwd: Optional[str] = None) -> None:
        super().__init__()
        self.command = command or [sys.executable, "-m", "backend.mcp.stdio_server"]
        self.cwd = cwd
        self._proc: Optional[subprocess.Popen[str]] = None

    def __enter__(self) -> "MCPStdioClient":
        self._proc = subprocess.Popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=self.cwd,
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._proc is not None:
            try:
                for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                    if stream:
                        stream.close()
                self._proc.terminate()
                self._proc.wait(timeout=3)
            except Exception:
                self._proc.kill()
            finally:
                self._proc = None

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self._proc is None or self._proc.stdin is None or self._proc.stdout is None:
            raise MCPClientError("MCPStdioClient must be used inside a 'with' context manager.")
        payload = {
            "jsonrpc": "2.0",
            "id": self._next_id(),
            "method": method,
            "params": params or {},
        }
        self._proc.stdin.write(json.dumps(payload) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            stderr_out = self._proc.stderr.read() if self._proc.stderr else ""
            raise MCPClientError(f"MCP STDIO server closed stream unexpectedly. {stderr_out}".strip())
        data = json.loads(line)
        if "error" in data and data["error"]:
            raise MCPClientError(f"MCP error {data['error'].get('code')}: {data['error'].get('message')}")
        return data.get("result", {})
