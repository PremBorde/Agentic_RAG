"""STDIO transport runner for the Agentic RAG MCP server."""
import json
import os
import sys

from backend.mcp.rag_adapter import create_rag_mcp_server


def main() -> None:
    server = create_rag_mcp_server()
    actor_id = os.getenv("MCP_ACTOR_ID") or None

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err_resp) + "\n")
            sys.stdout.flush()
            continue

        resp = server.handle_request(payload, actor_id=actor_id)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, default=str, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
