"""
Proxy routes for avry-sandbox (Full-Rust PDF/Invoice, XLSX Sheets, and Thumbnail renderer).

Dashboard/iOS clients never talk to avry-sandbox directly (port 8097 is internal-only).
"""

import os
import re
from pathlib import Path
from typing import Any, Dict

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse

from app.routes.agent_actions import get_current_user_payload

router = APIRouter(prefix="/api/v1/sandbox", tags=["sandbox"])

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_TIMEOUT = httpx.Timeout(30.0)


def _agent_files_dir() -> Path:
    """Files the VPS bridge publishes for agent replies, mounted read-only.

    ``<id>.png`` are page previews; ``files/<user_id>/<id>.pdf`` belong to that user.
    """
    return Path(os.getenv("AGENT_FILES_DIR", "/app/obscura-thumbs"))


def _sandbox_url() -> str:
    return os.getenv("AVRY_SANDBOX_URL", "http://avry-sandbox:8097").rstrip("/")


def _sandbox_headers() -> Dict[str, str]:
    key = os.getenv("SANDBOX_API_KEY", "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _validate_id(item_id: str) -> str:
    if not _UUID_RE.match(item_id):
        raise HTTPException(status_code=400, detail="Invalid artifact id")
    return item_id


def _rewrite_urls(data: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(data)
    if out.get("artifact_id"):
        out["artifact_url"] = f"/api/v1/sandbox/artifacts/{out['artifact_id']}"
    if out.get("thumbnail_id"):
        out["thumbnail_url"] = f"/api/v1/sandbox/thumbnails/{out['thumbnail_id']}"
    return out


@router.get("/health")
async def sandbox_health():
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
            resp = await client.get(f"{_sandbox_url()}/health")
        return JSONResponse(status_code=resp.status_code, content=resp.json())
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Sandbox unavailable: {exc}")


@router.post("/render/document")
async def render_document(body: Dict[str, Any], user: dict = Depends(get_current_user_payload)):
    _ = user
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            f"{_sandbox_url()}/render/document",
            json=body,
            headers=_sandbox_headers(),
        )
    data = resp.json()
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=data.get("error", "Render failed"))
    return _rewrite_urls(data)


@router.post("/render/sheet")
async def render_sheet(body: Dict[str, Any], user: dict = Depends(get_current_user_payload)):
    _ = user
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.post(
            f"{_sandbox_url()}/render/sheet",
            json=body,
            headers=_sandbox_headers(),
        )
    data = resp.json()
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail=data.get("error", "Sheet render failed"))
    return _rewrite_urls(data)


async def _proxy_binary(kind_path: str, item_id: str) -> Response:
    _validate_id(item_id)
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        resp = await client.get(
            f"{_sandbox_url()}/{kind_path}/{item_id}",
            headers=_sandbox_headers(),
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code, detail="Artifact not found")
    headers = {}
    if "content-disposition" in resp.headers:
        headers["Content-Disposition"] = resp.headers["content-disposition"]
    return Response(
        content=resp.content,
        media_type=resp.headers.get("content-type", "application/octet-stream"),
        headers=headers,
    )


@router.get("/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str, user: dict = Depends(get_current_user_payload)):
    _validate_id(artifact_id)
    # Only the caller's own folder is searched, so another user's id is just "not found".
    user_id = str(user["user_id"])
    if _SAFE_SEGMENT_RE.fullmatch(user_id):
        own_file = _agent_files_dir() / "files" / user_id / f"{artifact_id.lower()}.pdf"
        if own_file.is_file():
            return Response(
                content=own_file.read_bytes(),
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f'attachment; filename="aivory-{artifact_id[:8].lower()}.pdf"',
                    "Cache-Control": "private, no-store",
                },
            )
    return await _proxy_binary("artifacts", artifact_id)


@router.get("/thumbnails/{thumbnail_id}")
async def get_thumbnail(thumbnail_id: str, user: dict = Depends(get_current_user_payload)):
    _ = user
    _validate_id(thumbnail_id)
    local_thumb = _agent_files_dir() / f"{thumbnail_id}.png"
    if local_thumb.is_file():
        return Response(
            content=local_thumb.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=3600"},
        )
    return await _proxy_binary("thumbnails", thumbnail_id)
