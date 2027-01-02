"""Python client for the Rust-based Aivory Suite MCP Server (JSON-RPC 2.0 over HTTP).

Connects Cervo agents in avry-backend to Aivory Suite over the internal Docker
network (default: http://aivory-suite:8096/api/v1/mcp) using X-Aivory-Agent-Key
and per-user tenant headers (X-Aivory-User-Email, X-Aivory-Agent-Id).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Optional

from app.config import settings


class SuiteMcpError(RuntimeError):
    """Raised when an Aivory Suite MCP call fails."""


class SuiteMcpClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        agent_key: Optional[str] = None,
        timeout: float = 15.0,
    ) -> None:
        self.base_url = (base_url or settings.aivory_suite_url).rstrip("/")
        self.agent_key = agent_key if agent_key is not None else settings.aivory_suite_agent_key
        self.timeout = timeout

    def _headers(self, user_email: str, agent_id: str = "cervo") -> dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "X-Aivory-User-Email": user_email.strip().lower(),
            "X-Aivory-Agent-Id": agent_id.strip() or "cervo",
        }
        if self.agent_key:
            hdrs["X-Aivory-Agent-Key"] = self.agent_key
        return hdrs

    def rpc(
        self,
        method: str,
        params: Optional[dict[str, Any]],
        user_email: str,
        agent_id: str = "cervo",
        request_id: int = 1,
    ) -> dict[str, Any]:
        if not self.agent_key:
            raise SuiteMcpError("AIVORY_SUITE_AGENT_KEY is not configured")
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params or {},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/v1/mcp",
            data=payload,
            headers=self._headers(user_email, agent_id),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise SuiteMcpError(f"MCP HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SuiteMcpError(f"MCP connection failed: {exc.reason}") from exc

        if "error" in body and body["error"]:
            err = body["error"]
            raise SuiteMcpError(f"MCP error {err.get('code')}: {err.get('message')}")
        return body.get("result", {})

    def list_tools(self, user_email: str, agent_id: str = "cervo") -> list[dict[str, Any]]:
        result = self.rpc("tools/list", {}, user_email=user_email, agent_id=agent_id)
        tools = result.get("tools", [])
        return tools if isinstance(tools, list) else []

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        user_email: str,
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        result = self.rpc(
            "tools/call",
            {"name": name, "arguments": arguments},
            user_email=user_email,
            agent_id=agent_id,
        )
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        return result

    # Convenience wrappers for Cervo agents
    def list_docs(
        self,
        user_email: str,
        *,
        kind: Optional[str] = None,
        folder: Optional[str] = None,
        query: Optional[str] = None,
        include_binned: bool = False,
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"include_binned": include_binned}
        if kind:
            args["kind"] = kind
        if folder:
            args["folder"] = folder
        if query:
            args["query"] = query
        return self.call_tool("suite_list_docs", args, user_email=user_email, agent_id=agent_id)

    def read_doc(self, user_email: str, doc_id: str, agent_id: str = "cervo") -> dict[str, Any]:
        return self.call_tool("suite_read_doc", {"doc_id": doc_id}, user_email=user_email, agent_id=agent_id)

    def create_doc(
        self,
        user_email: str,
        kind: str,
        title: str,
        folder: str = "My Drive",
        payload: Optional[dict[str, Any]] = None,
        format: Optional[str] = None,
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"kind": kind, "title": title, "folder": folder}
        if payload is not None:
            args["payload"] = payload
        if format:
            args["format"] = format
        # Creating has its own route: the MCP route needs a document pass, which
        # cannot exist for a document that does not exist yet.
        token = os.getenv("SUITE_INTERNAL_TOKEN")
        if not token:
            raise SuiteMcpError("SUITE_INTERNAL_TOKEN is not configured")
        req = urllib.request.Request(
            f"{self.base_url}/api/v1/suite/internal/agent-documents",
            data=json.dumps({"email": user_email.strip().lower(), "agent": agent_id, "arguments": args}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Internal-Token": token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise SuiteMcpError(f"Suite HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise SuiteMcpError(f"Suite connection failed: {exc.reason}") from exc

    def paper_write_blocks(
        self,
        user_email: str,
        doc_id: str,
        blocks: list[dict[str, Any]],
        mode: str = "append",
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        return self.call_tool(
            "paper_write_blocks",
            {"doc_id": doc_id, "blocks": blocks, "mode": mode},
            user_email=user_email,
            agent_id=agent_id,
        )

    def sheet_set_cells(
        self,
        user_email: str,
        doc_id: str,
        updates: list[dict[str, Any]],
        tab_id: Optional[str] = None,
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"doc_id": doc_id, "updates": updates}
        if tab_id:
            args["tab_id"] = tab_id
        return self.call_tool("sheet_set_cells", args, user_email=user_email, agent_id=agent_id)

    def sheet_evaluate(
        self,
        user_email: str,
        doc_id: str,
        tab_id: Optional[str] = None,
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"doc_id": doc_id}
        if tab_id:
            args["tab_id"] = tab_id
        return self.call_tool("sheet_evaluate", args, user_email=user_email, agent_id=agent_id)

    def pdf_extract_text(
        self,
        user_email: str,
        doc_id: str,
        agent_id: str = "cervo",
    ) -> dict[str, Any]:
        return self.call_tool("pdf_extract_text", {"doc_id": doc_id}, user_email=user_email, agent_id=agent_id)


suite_mcp_client = SuiteMcpClient()
