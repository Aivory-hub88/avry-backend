"""
Aivory Mail, as the dashboard sees it.

    GET  /api/v1/mail/status   what the signed-in user has bought + addresses they own
    POST /api/v1/mail/claim    {local_part} -> claim local_part@aivorymail.com
    GET  /api/v1/mail/availability?local_part=  -> {available, message?}

What was paid for is recorded in `billing.mail_entitlements` (written by the
grant in entitlements.py). The mailbox itself lives in avry-mail; claims are
forwarded to its internal account API (app/services/mail_sync.py), and Mail is
the authority on quota, uniqueness and reserved names -- this route only
authenticates the caller, checks they have a live plan, and relays.

Mail has no internal read endpoint (its GET /v1/account needs a mailbox
session), so the addresses shown by /status are the ones claimed through here,
kept in `billing.mail_claims`. Addresses created or renamed in Mail by other
means (domain migration, direct claims) are not reflected.
"""

import logging
import re
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.routes.deps import current_payload
from app.routes.entitlements import MAIL_BASE_MAILBOXES, _connect, _ensure_schema
from app.services import mail_sync

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/mail", tags=["mail"])

# Mail's shape (3-32 chars, a-z 0-9 . _ -, alphanumeric ends); Mail re-validates
# and also refuses reserved names and `..`.
_LOCAL_PART = re.compile(r"^[a-z0-9][a-z0-9._-]{1,30}[a-z0-9]$")


_BAD_NAME = "Use 3-32 letters, digits, dots, hyphens or underscores, starting and ending with a letter or digit."


def _caller_id(payload: dict) -> str:
    user_id = payload.get("user_id") or payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")
    return user_id


def _read_entitlement(user_id: str) -> dict:
    try:
        conn = _connect()
    except Exception as e:
        logger.error("Mail entitlement lookup failed for %s: %s", user_id, e)
        raise HTTPException(status_code=503, detail="Entitlement service unavailable")
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT extra_mailboxes, plan_expires_at, assistant_expires_at "
                "FROM billing.mail_entitlements WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
    except Exception as e:
        logger.error("Mail entitlement lookup failed for %s: %s", user_id, e)
        raise HTTPException(status_code=503, detail="Entitlement service unavailable")
    finally:
        conn.close()

    now = datetime.now(timezone.utc)
    extra, plan_exp, asst_exp = row if row else (0, None, None)

    def _live(ts) -> bool:
        return ts is not None and ts > now

    return {
        "plan_active": _live(plan_exp),
        "plan_expires_at": plan_exp.isoformat() if plan_exp else None,
        "assistant_active": _live(asst_exp),
        "assistant_expires_at": asst_exp.isoformat() if asst_exp else None,
        "max_mailboxes": MAIL_BASE_MAILBOXES + int(extra) if row else 0,
        "extra_mailboxes": int(extra),
    }


def _read_claims(user_id: str) -> list:
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT address FROM billing.mail_claims WHERE user_id = %s ORDER BY claimed_at",
                (user_id,),
            )
            return [{"address": r[0]} for r in cur.fetchall()]
    except Exception as e:
        logger.error("Mail claims lookup failed for %s: %s", user_id, e)
        raise HTTPException(status_code=503, detail="Entitlement service unavailable")
    finally:
        conn.close()


def _record_claim(user_id: str, address: str) -> None:
    """Best effort: Mail already created the mailbox, so never fail the claim over this."""
    try:
        conn = _connect()
        try:
            _ensure_schema(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO billing.mail_claims (address, user_id) VALUES (%s, %s) "
                    "ON CONFLICT (address) DO NOTHING",
                    (address, user_id),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        logger.error("Could not record claimed address for %s: %s", user_id, e)


@router.get("/status")
def mail_status(payload: dict = Depends(current_payload)):
    """Plan, quota and the addresses claimed through the dashboard."""
    user_id = _caller_id(payload)
    state = _read_entitlement(user_id)
    mailboxes = _read_claims(user_id)
    return {"ok": True, **state, "mailboxes": mailboxes, "used_mailboxes": len(mailboxes)}


@router.get("/availability")
def check_availability(local_part: str = "", payload: dict = Depends(current_payload)):
    """
    Can `local_part` be claimed? `{available: true}` or `{available: false, message}`.

    Needs Mail PR #86 deployed (until then Mail answers 404 and this is a 503).
    Claims nothing and uses no seat.
    """
    user_id = _caller_id(payload)
    name = local_part.strip().lower()
    if not _LOCAL_PART.match(name):
        return {"available": False, "message": _BAD_NAME}

    if not _read_entitlement(user_id)["plan_active"]:
        raise HTTPException(status_code=402, detail="An active Aivory Mail plan is required.")

    try:
        result = mail_sync.check_availability(user_id, name)
    except mail_sync.MailRejected as e:
        if e.status == 404:
            # Mail has no such route (#86 not deployed) or no account yet.
            raise HTTPException(status_code=503, detail="Mail service unavailable")
        raise HTTPException(status_code=e.status, detail=e.detail)
    except mail_sync.MailUnavailable:
        raise HTTPException(status_code=503, detail="Mail service unavailable")

    if isinstance(result, dict) and result.get("available") is True:
        return {"available": True}
    message = result.get("error") if isinstance(result, dict) else None
    return {"available": False, "message": message or "That address is not available."}


class ClaimRequest(BaseModel):
    local_part: str


@router.post("/claim")
def claim_address(body: ClaimRequest, payload: dict = Depends(current_payload)):
    """Claim `local_part@aivorymail.com`. Needs a live Mail plan."""
    user_id = _caller_id(payload)
    local_part = body.local_part.strip().lower()
    if not _LOCAL_PART.match(local_part):
        raise HTTPException(
            status_code=400,
            detail=_BAD_NAME,
        )

    state = _read_entitlement(user_id)
    if not state["plan_active"]:
        raise HTTPException(status_code=402, detail="An active Aivory Mail plan is required.")

    try:
        result = mail_sync.claim_mailbox(user_id, local_part)
    except mail_sync.MailRejected as e:
        # 400 invalid/reserved, 403 inactive, 404 no account yet, 409 taken or
        # over quota, 429 throttled: relay Mail's status and message as is.
        raise HTTPException(status_code=e.status, detail=e.detail)
    except mail_sync.MailUnavailable:
        raise HTTPException(status_code=503, detail="Mail service unavailable")

    address = result.get("address") if isinstance(result, dict) else None
    if address:
        _record_claim(user_id, address)
    # `imap_password` is shown once by Mail; it is relayed and never logged here.
    return {
        "ok": True,
        "address": address,
        "imap_password": result.get("imap_password") if isinstance(result, dict) else None,
    }
