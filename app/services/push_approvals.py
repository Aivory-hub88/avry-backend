"""
Push when an agent is waiting for an approval.

Approvals are created inside the Cerveau gateway, which has no way to call back
into this backend, so this sweeper asks the same question the dashboard asks
(`GET /api/v1/agent-approvals`, via the route's own code) for every user who has
an active push device with "approvals" switched on, and pushes the ones it has
not told that user about yet.

- First sight of a user is a baseline: whatever is already pending is recorded
  as notified without sending anything, so switching notifications on does not
  fire a push for every old approval.
- `product.push_notified (user_id, kind, ref_id)` is the memory; one row per
  approval, pruned after 30 days.
- The notification never contains the tool's arguments: a lock screen is not the
  place for the body of an email. It names the action ("Gmail — Send email").
- One sweeper at a time (Postgres advisory lock).
- Off unless PUSH_APPROVAL_SWEEPER_ENABLED=true, and a no-op until APNs is
  configured (see push_service). Interval: PUSH_APPROVAL_SWEEP_SECONDS (default 30, min 10).
"""

import asyncio
import logging
import os
import re
from typing import Awaitable, Callable, Optional

from app.routes import agent_approvals, push_devices
from app.services import push_actions, push_service

logger = logging.getLogger(__name__)

_LOCK_KEY = 7_021_004_002
_KIND = "approvals"
_KEEP_DAYS = 30
_MAX_ACTIONABLE = 3
_CATEGORY = "APPROVAL"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS product.push_notified (
    user_id     TEXT NOT NULL,
    kind        TEXT NOT NULL,
    ref_id      TEXT NOT NULL,
    notified_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, kind, ref_id)
);
"""
_schema_ready = False


def describe_tool(tool_name: str) -> str:
    """'tenant_composio-gmail__GMAIL_SEND_EMAIL' -> 'Gmail — Send email' (mirrors lib/agentApprovals.ts)."""
    if "__" in tool_name:
        server, action = tool_name.split("__", 1)
    else:
        server, action = None, tool_name
    bare = server
    if bare and bare.startswith("tenant_"):
        bare = re.sub(r"^aivory-", "", bare[len("tenant_"):])
    name = None
    if bare:
        name = re.sub(r"-[a-z]+$", "", re.sub(r"^composio-", "", bare))
    toolkit = None
    if name:
        toolkit = name if name == "n8n" else name[:1].upper() + name[1:]
    readable = re.sub(r"^[A-Z]+_", "", action).lower().replace("_", " ")
    readable = readable[:1].upper() + readable[1:]
    return f"{toolkit} — {readable}" if toolkit else readable


def message_for(new_rows: list[dict]) -> tuple[str, str]:
    """Title and body for one push covering these newly pending approvals."""
    if len(new_rows) == 1:
        return "Approval needed", describe_tool(str(new_rows[0].get("tool_name") or "an action"))
    first = describe_tool(str(new_rows[0].get("tool_name") or "an action"))
    return f"{len(new_rows)} approvals waiting", f"{first} and {len(new_rows) - 1} more"


def _actions_for(row: dict, user_id: str) -> tuple[Optional[dict], Optional[str]]:
    """Payload keys + category for the Approve / Deny buttons; (None, None) when no key is configured."""
    agent_type = str(row.get("_agent_type") or "")
    token = push_actions.make_token(str(row["id"]), user_id, agent_type) if agent_type else None
    if not token:
        return None, None
    return {"approval_id": str(row["id"]), "action_token": token}, _CATEGORY


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with conn.cursor() as cur:
        cur.execute(_SCHEMA_SQL)
    conn.commit()
    _schema_ready = True


def _users_to_check(cur) -> list[str]:
    cur.execute(
        "SELECT DISTINCT user_id FROM product.push_devices"
        " WHERE status = 'active' AND %s = ANY(kinds)",
        (_KIND,),
    )
    return [r[0] for r in cur.fetchall()]


def _record_new(cur, user_id: str, ids: list[str]) -> tuple[list[str], bool]:
    """Remember these approval ids; returns (ids never seen before, whether this user was brand new)."""
    cur.execute("SELECT 1 FROM product.push_notified WHERE user_id = %s AND kind = %s LIMIT 1", (user_id, _KIND))
    first_sight = cur.fetchone() is None
    if first_sight and not ids:
        # Mark this user as baselined even when 0 approvals are pending, so the
        # very first real approval that arrives later is pushed instead of swallowed.
        cur.execute(
            "INSERT INTO product.push_notified (user_id, kind, ref_id) VALUES (%s, %s, %s)"
            " ON CONFLICT DO NOTHING",
            (user_id, _KIND, "__baseline__"),
        )
        return [], True
    fresh: list[str] = []
    for ref in ids:
        cur.execute(
            "INSERT INTO product.push_notified (user_id, kind, ref_id) VALUES (%s, %s, %s)"
            " ON CONFLICT DO NOTHING RETURNING ref_id",
            (user_id, _KIND, ref),
        )
        if cur.fetchone():
            fresh.append(ref)
    return fresh, first_sight


async def _pending_for(user_id: str) -> list[dict]:
    out = await agent_approvals.list_pending_approvals({"user_id": user_id})
    return out.get("approvals", [])


async def sweep_once(
    conn,
    pending_fn: Callable[[str], Awaitable[list[dict]]] = _pending_for,
    notify_fn: Callable[..., dict] = push_devices.notify_user,
) -> dict:
    """One pass. Returns {'users': n, 'pushed': n}. Holds the advisory lock for the pass."""
    stats = {"users": 0, "pushed": 0}
    _ensure_schema(conn)
    # product.push_devices is created lazily by the first registration; the sweeper must not
    # fail (and poison the transaction) while it does not exist yet.
    push_devices._ensure_schema(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK_KEY,))
        if not cur.fetchone()[0]:
            return stats  # another worker is sweeping
    try:
        with conn.cursor() as cur:
            users = _users_to_check(cur)
        for user_id in users:
            stats["users"] += 1
            try:
                rows = [r for r in await pending_fn(user_id) if r.get("id")]
            except Exception as exc:  # one user's gateway failure must not stop the rest
                logger.warning("push approvals: could not list for a user: %s", exc)
                continue
            with conn.cursor() as cur:
                fresh_ids, first_sight = _record_new(cur, user_id, [str(r["id"]) for r in rows])
            conn.commit()
            if first_sight or not fresh_ids:
                continue
            new_rows = [r for r in rows if str(r["id"]) in fresh_ids]
            if len(new_rows) <= _MAX_ACTIONABLE:
                # One push per approval so each carries its own Approve / Deny buttons.
                for row in new_rows:
                    title, body = message_for([row])
                    data, category = _actions_for(row, user_id)
                    la = {"title": title, "detail": body, "approval_id": data["approval_id"], "action_token": data["action_token"]} if data else None
                    await asyncio.to_thread(notify_fn, user_id, _KIND, title, body, url="/inbox", data=data, category=category, thread_id=f"approval-{row['id']}", live_activity=la)
                    stats["pushed"] += 1
                continue
            title, body = message_for(new_rows)
            # A burst: one summary that opens the Inbox (buttons for a pile of decisions would be a trap).
            await asyncio.to_thread(notify_fn, user_id, _KIND, title, body, url="/inbox")
            stats["pushed"] += 1
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM product.push_notified WHERE kind = %s AND ref_id <> '__baseline__' AND notified_at < now() - make_interval(days => %s)",
                (_KIND, _KEEP_DAYS),
            )
        conn.commit()
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
        conn.commit()
    return stats


def enabled() -> bool:
    return os.getenv("PUSH_APPROVAL_SWEEPER_ENABLED", "").lower() == "true" and push_service.configured()


def _interval() -> int:
    try:
        return max(10, int(os.getenv("PUSH_APPROVAL_SWEEP_SECONDS", "30")))
    except ValueError:
        return 30


async def run_poller(sleep: Optional[Callable[[float], Awaitable[None]]] = None) -> None:
    """Started once from main.py's lifespan; never returns."""
    logger.info("Push approval sweeper started (enabled=%s, interval=%ds)", enabled(), _interval())
    sleep = sleep or asyncio.sleep
    while True:
        if enabled():
            conn = None
            try:
                conn = await asyncio.to_thread(push_devices._connect)
                stats = await sweep_once(conn)
                if stats["pushed"]:
                    logger.info("push approvals: pushed to %d user(s)", stats["pushed"])
            except Exception as exc:
                logger.error("Push approval sweep failed: %s", exc)
            finally:
                if conn is not None:
                    conn.close()
        await sleep(_interval())
