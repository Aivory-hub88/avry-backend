"""
Cross-device Console conversation history sync (Web Dashboard <-> iOS App).

Table: product.console_conversations (avry-postgres).
Dashboard-facing (JWT auth):
    GET    /api/v1/console/conversations               -> list up to 50 conversations for user
    PUT    /api/v1/console/conversations/{session_id}  -> upsert one conversation thread
    DELETE /api/v1/console/conversations/{session_id}  -> delete one conversation thread

``updatedAt`` is also the version of a thread. A client sends the version its copy is
based on (``baseUpdatedAt``); if the thread changed since, nothing is written and the
current thread is returned so the client can merge. A deleted thread keeps an empty
row, so a device that still holds a copy cannot bring it back.
"""

import json
import logging
import os
import re
import time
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
ALTER TABLE product.console_conversations ADD COLUMN IF NOT EXISTS deleted_at BIGINT;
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
    # Version this copy is based on; 0 = never synced. Older clients omit it.
    baseUpdatedAt: Optional[int] = Field(default=None, ge=0)


def _to_conversation(row) -> Dict[str, Any]:
    return {
        "id": row[0],
        "title": row[1],
        "agentType": row[2],
        "messages": row[3] if isinstance(row[3], list) else [],
        "createdAt": int(row[4]),
        "updatedAt": int(row[5]),
    }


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
                WHERE user_id = %s AND deleted_at IS NULL
                ORDER BY updated_at DESC
                LIMIT 50
                """,
                (user_id,),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                SELECT session_id FROM product.console_conversations
                WHERE user_id = %s AND deleted_at IS NOT NULL
                ORDER BY deleted_at DESC
                LIMIT 500
                """,
                (user_id,),
            )
            deleted = cur.fetchall()
        conn.commit()
    return {
        "conversations": [_to_conversation(r) for r in rows],
        "deletedIds": [r[0] for r in deleted],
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
                    updated_at = GREATEST(product.console_conversations.updated_at + 1, EXCLUDED.updated_at)
                WHERE product.console_conversations.deleted_at IS NULL
                  AND CASE WHEN %s::bigint IS NULL
                           THEN EXCLUDED.updated_at >= product.console_conversations.updated_at
                           ELSE product.console_conversations.updated_at = %s::bigint
                      END
                RETURNING updated_at
                """,
                (
                    user_id,
                    sid,
                    (body.title or "New conversation")[:200],
                    body.agentType,
                    json.dumps(cleaned_msgs),
                    body.createdAt,
                    body.updatedAt,
                    body.baseUpdatedAt,
                    body.baseUpdatedAt,
                ),
            )
            saved = cur.fetchone()
            current = None
            if not saved:
                cur.execute(
                    """
                    SELECT session_id, title, agent_type, messages, created_at, updated_at, deleted_at
                    FROM product.console_conversations
                    WHERE user_id = %s AND session_id = %s
                    """,
                    (user_id, sid),
                )
                current = cur.fetchone()
        conn.commit()
    if saved:
        return {"ok": True, "id": sid, "updatedAt": int(saved[0])}
    # 200 on purpose: older clients ignore the answer, and nothing went wrong.
    if current is None or current[6] is not None:
        return {"ok": False, "id": sid, "reason": "deleted"}
    return {"ok": False, "id": sid, "reason": "conflict", "conversation": _to_conversation(current)}


@router.delete("/conversations/{session_id}")
def delete_conversation(
    session_id: str,
    user: dict = Depends(get_current_user_payload),
):
    sid = _validate_session_id(session_id)
    user_id = user["user_id"]
    now = int(time.time() * 1000)
    with _connect() as conn:
        with conn.cursor() as cur:
            _ensure_schema(cur)
            cur.execute(
                """
                INSERT INTO product.console_conversations
                    (user_id, session_id, title, messages, created_at, updated_at, deleted_at)
                VALUES (%s, %s, '', '[]'::jsonb, %s, %s, %s)
                ON CONFLICT (user_id, session_id) DO UPDATE SET
                    title = '', agent_type = NULL, messages = '[]'::jsonb, deleted_at = EXCLUDED.deleted_at
                """,
                (user_id, sid, now, now, now),
            )
        conn.commit()
    return {"ok": True, "id": sid}
