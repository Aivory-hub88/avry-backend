"""
Devices that receive push notifications (the Aivory iOS app).

Table: product.push_devices (avry-postgres). The device token is the address
APNs delivers to, so it is stored as-is, unique across the table (a token
belongs to one app install: if another account signs in on the same phone,
the row moves to that account).

Dashboard-facing (JWT auth):
    PUT    /api/v1/push/devices          -> register/refresh this device (idempotent)
    POST   /api/v1/push/devices/revoke   -> stop pushing to this device (sign out, toggle off)
    GET    /api/v1/push/devices          -> this account's active devices (token never returned)

Dashboard server-to-server (X-Agent-Turn-Token, the same secret as /telegram/internal/agent-turn):
    POST   /api/v1/push/internal/whatsapp -> push "new WhatsApp message / reply draft" to a tenant's devices
"""

import logging
import os
import re
import secrets
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.routes.agent_actions import get_current_user_payload
from app.services import push_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/push", tags=["push"])

KINDS = ("approvals", "mentions", "runs", "whatsapp")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS product.push_devices (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      TEXT NOT NULL,
    token        TEXT NOT NULL,
    environment  TEXT NOT NULL DEFAULT 'production',
    platform     TEXT NOT NULL DEFAULT 'ios',
    kinds        TEXT[] NOT NULL DEFAULT ARRAY['approvals','mentions','runs','whatsapp'],
    status       TEXT NOT NULL DEFAULT 'active',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at   TIMESTAMPTZ,
    CONSTRAINT push_devices_status_check CHECK (status IN ('active','revoked')),
    CONSTRAINT push_devices_env_check CHECK (environment IN ('sandbox','production'))
);
-- Kinds were added after devices registered ("whatsapp" is v2). A device below the current version gets
-- the new kind once; its owner can switch it off afterwards (registering stamps the current version, so
-- the backfill never runs again for that row). A device with every kind switched off stays off.
ALTER TABLE product.push_devices ADD COLUMN IF NOT EXISTS kinds_v INT NOT NULL DEFAULT 1;
UPDATE product.push_devices
   SET kinds = kinds || ARRAY['whatsapp'], kinds_v = 2
 WHERE kinds_v < 2 AND cardinality(kinds) > 0 AND NOT ('whatsapp' = ANY(kinds));
UPDATE product.push_devices SET kinds_v = 2 WHERE kinds_v < 2;
ALTER TABLE product.push_devices ADD COLUMN IF NOT EXISTS la_start_token TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS push_devices_token_idx ON product.push_devices (token);
CREATE INDEX IF NOT EXISTS push_devices_user_idx ON product.push_devices (user_id) WHERE status = 'active';
"""

_schema_ready = False
# APNs device tokens are 32 bytes in hex today; allow room for longer ones Apple may issue.
_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32,200}$")


def _connect():
    import psycopg2

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL not set — push devices require Postgres")
    return psycopg2.connect(dsn, connect_timeout=5)


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with conn.cursor() as cur:
        cur.execute(_SCHEMA_SQL)
    conn.commit()
    _schema_ready = True


def _check_token(token: str) -> str:
    token = token.strip().lower()
    if not _TOKEN_RE.match(token):
        raise HTTPException(status_code=422, detail="Invalid device token")
    return token


class RegisterDevice(BaseModel):
    token: str
    environment: str = Field(default="production", pattern="^(sandbox|production)$")
    platform: str = Field(default="ios", pattern="^(ios|macos)$")
    kinds: Optional[List[str]] = None


class RevokeDevice(BaseModel):
    token: str


@router.put("/devices")
def register_device(body: RegisterDevice, user: dict = Depends(get_current_user_payload)):
    token = _check_token(body.token)
    kinds = list(KINDS) if body.kinds is None else [k for k in body.kinds if k in KINDS]
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO product.push_devices (user_id, token, environment, platform, kinds, kinds_v)
                VALUES (%s, %s, %s, %s, %s, 2)
                ON CONFLICT (token) DO UPDATE
                   SET user_id = EXCLUDED.user_id,
                       environment = EXCLUDED.environment,
                       platform = EXCLUDED.platform,
                       kinds = EXCLUDED.kinds,
                       kinds_v = 2,
                       status = 'active',
                       revoked_at = NULL,
                       last_seen_at = now()
                """,
                (user["user_id"], token, body.environment, body.platform, kinds),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "kinds": kinds}


class LiveActivityToken(BaseModel):
    token: str  # this device's APNs token (identifies the row)
    live_activity_token: str  # the push-to-start token iOS issued for approval Live Activities


@router.put("/devices/live-activity")
def register_live_activity_token(body: LiveActivityToken, user: dict = Depends(get_current_user_payload)):
    token = _check_token(body.token)
    la = _check_token(body.live_activity_token)
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE product.push_devices SET la_start_token = %s, last_seen_at = now()"
                " WHERE token = %s AND user_id = %s AND status = 'active'",
                (la, token, user["user_id"]),
            )
            found = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    if not found:
        raise HTTPException(status_code=404, detail="Device not registered")
    return {"ok": True}


@router.post("/devices/revoke")
def revoke_device(body: RevokeDevice, user: dict = Depends(get_current_user_payload)):
    token = _check_token(body.token)
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            # Only the owner can switch a device off; an unknown token is not an error.
            cur.execute(
                "UPDATE product.push_devices SET status = 'revoked', revoked_at = now()"
                " WHERE token = %s AND user_id = %s AND status = 'active'",
                (token, user["user_id"]),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


@router.get("/devices")
def list_devices(user: dict = Depends(get_current_user_payload)):
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, environment, platform, kinds, created_at, last_seen_at"
                " FROM product.push_devices WHERE user_id = %s AND status = 'active'"
                " ORDER BY last_seen_at DESC",
                (user["user_id"],),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return {
        "devices": [
            {
                "id": str(r[0]),
                "environment": r[1],
                "platform": r[2],
                "kinds": list(r[3] or []),
                "created_at": r[4].isoformat(),
                "last_seen_at": r[5].isoformat(),
            }
            for r in rows
        ]
    }


def _start_live_activities(devices: list, la: dict) -> dict:
    """Start the approval Live Activity on every device that has a push-to-start token. The normal alert was
    already sent, so a failure here costs only the Lock Screen buttons, never the notification."""
    out = {"started": 0, "failed": 0}
    targets = [d for d in devices if d.get("la")]
    if not targets:
        return out
    payload = push_service.build_live_activity_start(la["title"], la["detail"], la["approval_id"], la["action_token"])
    import httpx

    client = httpx.Client(http2=True, timeout=10.0)
    try:
        for d in targets:
            try:
                ok, reason = push_service.send_live_activity_start(client, d["la"], d.get("environment", "production"), payload)
            except Exception as exc:
                logger.warning("push: live activity start failed: %s", exc)
                out["failed"] += 1
                continue
            if ok:
                out["started"] += 1
            else:
                out["failed"] += 1
                logger.warning("push: APNs refused a live activity start (%s): %s", d.get("environment"), reason)
    finally:
        client.close()
    return out


def notify_user(user_id: str, kind: str, title: str, body: str, url: Optional[str] = None, data: Optional[dict] = None, category: Optional[str] = None, thread_id: Optional[str] = None, live_activity: Optional[dict] = None) -> dict:
    """Push to every active device of `user_id` that has `kind` switched on. Never raises:
    a failed push must not break the action that caused it."""
    if kind not in KINDS:
        raise ValueError(f"unknown push kind: {kind}")
    if not push_service.configured():
        return {"sent": 0, "failed": 0, "dead_tokens": [], "skipped": "not_configured"}
    try:
        conn = _connect()
    except Exception as exc:
        logger.warning("push: no database, nothing sent: %s", exc)
        return {"sent": 0, "failed": 0, "dead_tokens": [], "skipped": "no_database"}
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT token, environment, la_start_token, platform FROM product.push_devices"
                " WHERE user_id = %s AND status = 'active' AND %s = ANY(kinds)",
                (user_id, kind),
            )
            devices = [{"token": t, "environment": e, "la": la, "platform": p} for t, e, la, p in cur.fetchall()]
        extra = {**({"url": url} if url else {}), **(data or {})}
        payload = push_service.build_payload(title, body, extra or None, thread_id=thread_id or kind, category=category)
        result = push_service.send_to_devices(devices, payload)
        if live_activity and result.get("skipped") != "not_configured":
            result["live_activities"] = _start_live_activities(devices, live_activity)
        if result["dead_tokens"]:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE product.push_devices SET status = 'revoked', revoked_at = now()"
                    " WHERE token = ANY(%s)",
                    (result["dead_tokens"],),
                )
            conn.commit()
        return result
    except Exception as exc:
        logger.warning("push: notify_user failed: %s", exc)
        return {"sent": 0, "failed": 0, "dead_tokens": [], "skipped": "error"}
    finally:
        conn.close()


# ---- server-to-server: WhatsApp CRM ------------------------------------------------------------------


def require_internal_token(x_agent_turn_token: Optional[str] = Header(None)) -> None:
    """Same shared secret the dashboard uses for /telegram/internal/agent-turn."""
    expected = os.getenv("DASHBOARD_AGENT_TURN_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="Agent turn token not configured")
    if not x_agent_turn_token or not secrets.compare_digest(x_agent_turn_token, expected):
        raise HTTPException(status_code=403, detail="Forbidden")


class WhatsAppNotify(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=80)
    # A short line, never the whole message: APNs payloads pass through Apple.
    body: str = Field(min_length=1, max_length=140)
    # An in-app path only (no scheme, no host), so a push can never open an outside site.
    url: Optional[str] = Field(default=None, max_length=300)

    @field_validator("url")
    @classmethod
    def _in_app_path(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        if not v.startswith("/") or v.startswith("//") or re.search(r"\s", v):
            raise ValueError("url must be an in-app path")
        return v


@router.post("/internal/whatsapp", dependencies=[Depends(require_internal_token)])
def notify_whatsapp(body: WhatsAppNotify):
    """Push to the tenant's devices that have the `whatsapp` kind on. Counts only: the device tokens
    stay on the server."""
    result = notify_user(body.user_id, "whatsapp", body.title, body.body, body.url)
    return {
        "sent": result.get("sent", 0),
        "failed": result.get("failed", 0),
        "skipped": result.get("skipped"),
    }


class DecideApproval(BaseModel):
    decision: str  # "approve" | "deny"
    token: str


@router.post("/approvals/{approval_id}/decide")
async def decide_approval(approval_id: str, body: DecideApproval):
    """Approve / deny from a notification's buttons. No login: the signed token in the push is the
    credential (see app/services/push_actions.py); the gateway's own ownership check still applies."""
    from app.routes import agent_approvals
    from app.services import push_actions

    if body.decision not in ("approve", "deny"):
        raise HTTPException(status_code=400, detail='decision must be "approve" or "deny"')
    claims = push_actions.verify_token(body.token, approval_id)
    if claims is None:
        raise HTTPException(status_code=403, detail="This notification can no longer decide that approval.")
    return await agent_approvals.resolve_approval(
        approval_id,
        agent_approvals.ApprovalDecision(decision=body.decision, agent_type=claims["t"]),
        {"user_id": claims["u"]},
    )
