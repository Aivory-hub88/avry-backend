"""Authenticated bridge for Console, Workspace, Room, and iOS to create downloadable
Aivory Suite documents (.xlsx, .docx, .pdf, .csv, .tsv, .html, .rtf, .md, .txt, .json).

Delegates directly to Aivory Suite's MCP server (`suite_create_doc`) using the caller's
own verified email so all document rendering and download links come from one engine.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.database import pg_service
from app.routes.agent_actions import get_current_user_payload, require_internal_token
from app.services.suite_mcp_client import SuiteMcpError, suite_mcp_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/suite-exports", tags=["suite-exports"])

_PUBLIC_SUITE_URL = os.getenv("AIVORY_SUITE_PUBLIC_URL", "https://suite.aivory.uk").rstrip("/")

_SHEET_FORMATS = {"xlsx", "csv", "tsv", "pdf", "html", "htm", "json", "md", "markdown", "txt", "text"}
_PAPER_FORMATS = {"docx", "pdf", "html", "htm", "rtf", "md", "markdown", "txt", "text", "json"}


class CreateSuiteExportRequest(BaseModel):
    kind: Literal["sheet", "paper"]
    title: str = Field(min_length=1, max_length=200)
    format: Optional[str] = Field(default=None, max_length=16)
    folder: str = Field(default="My Drive", max_length=120)
    payload: Optional[dict[str, Any]] = None
    agent_id: str = Field(default="cervo", max_length=64)


def _default_format(kind: str) -> str:
    return "xlsx" if kind == "sheet" else "docx"


def _resolve_format(kind: str, requested: Optional[str]) -> str:
    if not requested or not requested.strip():
        return _default_format(kind)
    fmt = requested.strip().lower()
    allowed = _SHEET_FORMATS if kind == "sheet" else _PAPER_FORMATS
    if fmt not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported format '{requested}' for {kind}. Allowed: {', '.join(sorted(allowed))}",
        )
    return fmt


@router.post("/create")
async def create_suite_export(
    body: CreateSuiteExportRequest,
    user: dict[str, Any] = Depends(get_current_user_payload),
) -> dict[str, Any]:
    email = str(user.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(status_code=401, detail="Authenticated user email is required")
    return _create(body, email)


class InternalCreateRequest(CreateSuiteExportRequest):
    user_id: str = Field(min_length=1, max_length=128)


@router.post("/internal/create", dependencies=[Depends(require_internal_token)])
async def internal_create_suite_export(body: InternalCreateRequest) -> dict[str, Any]:
    """The same for an agent: the caller names the tenant, the email is looked up here."""
    user = await pg_service.get_user_by_id(body.user_id)
    if not user or not user.get("is_active") or not user.get("email"):
        raise HTTPException(status_code=404, detail="User not found")
    return await asyncio.to_thread(_create, body, user["email"].strip().lower())


def _create(body: CreateSuiteExportRequest, email: str) -> dict[str, Any]:
    fmt = _resolve_format(body.kind, body.format)
    try:
        res = suite_mcp_client.create_doc(
            user_email=email,
            kind=body.kind,
            title=body.title.strip(),
            folder=body.folder.strip() or "My Drive",
            payload=body.payload,
            format=fmt,
            agent_id=body.agent_id.strip() or "cervo",
        )
    except SuiteMcpError as exc:
        logger.warning("suite_exports create failed for %s: %s", body.kind, exc)
        # Suite's own wording for an account without a plan; worth passing on.
        if "plan" in str(exc).lower():
            raise HTTPException(status_code=403, detail="An Aivory Suite plan is needed to create documents") from exc
        raise HTTPException(status_code=502, detail="Could not create document in Aivory Suite") from exc

    dl = res.get("download") if isinstance(res.get("download"), dict) else {}
    download_path = str(dl.get("download_path") or "")
    download_url = f"{_PUBLIC_SUITE_URL}{download_path}" if download_path.startswith("/") else download_path
    return {
        "doc_id": res.get("id") or res.get("doc_id"),
        "kind": body.kind,
        "title": res.get("title") or body.title.strip(),
        "format": dl.get("format") or fmt,
        "filename": dl.get("filename"),
        "download_path": download_path or None,
        "download_url": download_url or None,
        "expires_in_secs": dl.get("expires_in_secs"),
    }
