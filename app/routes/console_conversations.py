"""
Cross-device Console conversation history sync (Web Dashboard <-> iOS App).

Table: product.console_conversations (avry-postgres).
Dashboard-facing (JWT auth):
    GET    /api/v1/console/conversations               -> list up to 50 conversations for user
    PUT    /api/v1/console/conversations/{session_id}  -> upsert one conversation thread
    DELETE /api/v1/console/conversations/{session_id}  -> delete one conversation thread
"""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.routes.agent_actions import get_current_user_payload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/console", tags=["console-conversations"])

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS product.console_conversations (
    user_id     TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT 'New conversation',
    agent_type  TEXT,
    messages    JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at  BIGINT NOT NULL,
    updated_at  BIGINT NOT NULL,
    PRIMARY KEY (user_id, session_id)
);
CREATE INDEX IF NOT EXISTS console_conversations_user_updated_idx
    ON product.console_conversations (user_id, updated_at DESC);
"""

_schema_ready = False
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _connect():
    import psycopg2

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL not set")
    return psycopg2.connect(dsn, connect_timeout=5)


def _ensure_schema(cur) -> None:
    global _schema_ready
    if _schema_ready:
        return
    cur.execute(_SCHEMA_SQL)
    _schema_ready = True


def _validate_session_id(session_id: str) -> str:
    sid = (session_id or "").strip()
    if not _SESSION_ID_RE.match(sid):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    return sid


class UpsertConversationRequest(BaseModel):
    title: str = Field(default="New conversation", max_length=200)
    agentType: Optional[str] = Field(default=None, max_length=80)
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    createdAt: int = Field(..., ge=0)
    updatedAt: int = Field(..., ge=0)


@router.get("/conversations")
def list_conversations(user: dict = Depends(get_current_user_payload)):
    user_id = user["user_id"]
    with _connect() as conn:
        with conn.cursor() as cur:
            _ensure_schema(cur)
            cur.execute(
                """
                SELECT session_id, title, agent_type, messages, created_at, updated_at
                FROM product.console_conversations
                WHERE user_id = %s
                ORDER BY updated_at DESC
                LIMIT 50
                """,
                (user_id,),
            )
            rows = cur.fetchall()
        conn.commit()
    return {
        "conversations": [
            {
                "id": r[0],
                "title": r[1],
                "agentType": r[2],
                "messages": r[3] if isinstance(r[3], list) else [],
                "createdAt": int(r[4]),
                "updatedAt": int(r[5]),
            }
            for r in rows
        ]
    }


@router.put("/conversations/{session_id}")
def upsert_conversation(
    session_id: str,
    body: UpsertConversationRequest,
    user: dict = Depends(get_current_user_payload),
):
    sid = _validate_session_id(session_id)
    user_id = user["user_id"]
    # Keep last 100 messages and drop huge inline base64 attachments so Postgres stays lean
    cleaned_msgs: List[Dict[str, Any]] = []
    for m in body.messages[-100:]:
        if not isinstance(m, dict):
            continue
        item = {k: v for k, v in m.items() if k not in ("isStreaming", "statusText")}
        if isinstance(item.get("attachments"), list):
            item["attachments"] = [
                {ak: av for ak, av in a.items() if ak != "content" or (isinstance(av, str) and len(av) < 4096)}
                for a in item["attachments"]
                if isinstance(a, dict)
            ]
        cleaned_msgs.append(item)

    with _connect() as conn:
        with conn.cursor() as cur:
            _ensure_schema(cur)
            cur.execute(
                """
                INSERT INTO product.console_conversations
                    (user_id, session_id, title, agent_type, messages, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT (user_id, session_id) DO UPDATE SET
                    title = EXCLUDED.title,
                    agent_type = EXCLUDED.agent_type,
                    messages = EXCLUDED.messages,
                    updated_at = GREATEST(product.console_conversations.updated_at, EXCLUDED.updated_at)
                """,
                (
                    user_id,
                    sid,
                    (body.title or "New conversation")[:200],
                    body.agentType,
                    json.dumps(cleaned_msgs),
                    body.createdAt,
                    body.updatedAt,
                ),
            )
        conn.commit()
    return {"ok": True, "id": sid}


@router.delete("/conversations/{session_id}")
def delete_conversation(
    session_id: str,
    user: dict = Depends(get_current_user_payload),
):
    sid = _validate_session_id(session_id)
    user_id = user["user_id"]
    with _connect() as conn:
        with conn.cursor() as cur:
            _ensure_schema(cur)
            cur.execute(
                "DELETE FROM product.console_conversations WHERE user_id = %s AND session_id = %s",
                (user_id, sid),
            )
        conn.commit()
    return {"ok": True, "id": sid}
