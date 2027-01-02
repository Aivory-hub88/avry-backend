"""Unit tests for SuiteMcpClient (Aivory Suite Rust MCP HTTP client)."""

from __future__ import annotations

import io
import json
import unittest
from unittest.mock import patch

from app.services.suite_mcp_client import SuiteMcpClient, SuiteMcpError


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._buf = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._buf

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class TestSuiteMcpClient(unittest.TestCase):
    def test_requires_agent_key(self) -> None:
        client = SuiteMcpClient(base_url="http://aivory-suite:8096", agent_key="")
        with self.assertRaises(SuiteMcpError):
            client.list_tools(user_email="alice@example.test")

    def test_list_tools_sends_headers_and_jsonrpc(self) -> None:
        client = SuiteMcpClient(base_url="http://aivory-suite:8096/", agent_key="test-key")
        captured = {}

        def fake_urlopen(req, timeout=15.0):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "suite_list_docs"}]}})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            tools = client.list_tools(user_email="alice@example.test", agent_id="cervo")

        self.assertEqual(captured["url"], "http://aivory-suite:8096/api/v1/mcp")
        self.assertEqual(captured["headers"]["x-aivory-agent-key"], "test-key")
        self.assertEqual(captured["headers"]["x-aivory-user-email"], "alice@example.test")
        self.assertEqual(captured["headers"]["x-aivory-agent-id"], "cervo")
        self.assertEqual(captured["body"]["method"], "tools/list")
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "suite_list_docs")

    def test_call_tool_returns_structured_content(self) -> None:
        client = SuiteMcpClient(base_url="http://aivory-suite:8096", agent_key="test-key")

        def fake_urlopen(req, timeout=15.0):
            return _FakeResp(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "content": [{"type": "text", "text": "ok"}],
                        "structuredContent": {"docs": [{"id": "d1", "title": "SOP"}]},
                    },
                }
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = client.list_docs(user_email="alice@example.test", kind="paper", query="SOP")

        self.assertEqual(res, {"docs": [{"id": "d1", "title": "SOP"}]})

    def test_rpc_error_raises_suite_mcp_error(self) -> None:
        client = SuiteMcpClient(base_url="http://aivory-suite:8096", agent_key="test-key")

        def fake_urlopen(req, timeout=15.0):
            return _FakeResp({"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "bad args"}})

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(SuiteMcpError) as ctx:
                client.read_doc(user_email="alice@example.test", doc_id="missing")

        self.assertIn("-32602", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
