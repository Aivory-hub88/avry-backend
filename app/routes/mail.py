"""
Aivory Mail, as the dashboard sees it.

    GET  /api/v1/mail/status   what the signed-in user has bought + addresses they own
    POST /api/v1/mail/claim    {local_part} -> claim local_part@aivorymail.com

What was paid for is recorded in `billing.mail_entitlements` (written by the
grant in entitlements.py). The mailbox itself lives in avry-mail; claims are
forwarded to its internal tenant API (app/services/mail_sync.py), and Mail is
the authority on quota, uniqueness and reserved names -- this route only
authenticates the caller, checks they have a live plan, and relays.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.routes.deps import current_payload
from app.routes.entitlements import MAIL_BASE_MAILBOXES, _connect, _ensure_schema
from app.services import mail_sync

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/mail", tags=["mail"])

# Conservative shape check before anything is forwarded; Mail re-validates.
_LOCAL_PART = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,62}[a-z0-9])?$")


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


@router.get("/status")
def mail_status(payload: dict = Depends(current_payload)):
    """Plan, quota and owned addresses. Quota is ours; addresses come from Mail.

    If Mail can't be reached the paid state is still returned, with
    `mailboxes: null` and `mail_service: "unavailable"`, so the page can show
    what the user bought instead of failing as a whole.
    """
    user_id = _caller_id(payload)
    state = _read_entitlement(user_id)

    mailboxes: Optional[list] = None
    service = "ok"
    try:
        tenant = mail_sync.get_tenant(user_id)
        mailboxes = tenant.get("mailboxes", [])
    except mail_sync.MailRejected as e:
        if e.status == 404:
            mailboxes = []  # no tenant yet: nothing bought, or not synced
        else:
            service = "unavailable"
    except mail_sync.MailUnavailable:
        service = "unavailable"

    return {"ok": True, **state, "mailboxes": mailboxes, "mail_service": service}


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
            detail="Use 1-64 letters, digits, dots, hyphens or underscores, starting and ending with a letter or digit.",
        )

    state = _read_entitlement(user_id)
    if not state["plan_active"]:
        raise HTTPException(status_code=402, detail="An active Aivory Mail plan is required.")

    try:
        result = mail_sync.claim_mailbox(user_id, local_part)
    except mail_sync.MailRejected as e:
        # 409 taken, 422/400 reserved or invalid, 403/402 over quota: relay as is.
        detail = e.detail.get("detail", e.detail) if isinstance(e.detail, dict) else e.detail
        raise HTTPException(status_code=e.status, detail=detail)
    except mail_sync.MailUnavailable:
        raise HTTPException(status_code=503, detail="Mail service unavailable")

    return {"ok": True, "result": result}
