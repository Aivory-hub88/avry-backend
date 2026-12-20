"""
WhatsApp deployable-agent API endpoints (Kapso transport, shared Aivory number).

Dashboard-facing (JWT auth):
    POST   /api/v1/whatsapp/deploy-link        -> one-time LINK code + wa.me deep link (QR)
    GET    /api/v1/whatsapp/link-status/{tok}  -> pending|connected|expired|not_found
    GET    /api/v1/whatsapp/bindings           -> list connected numbers
    DELETE /api/v1/whatsapp/bindings/{id}      -> disconnect a number

Dashboard server-to-server (X-Agent-Turn-Token, same secret as /telegram/internal/agent-turn):
    POST   /api/v1/whatsapp/inbound            -> a Kapso message forwarded by the dashboard webhook
    PUT    /api/v1/whatsapp/internal/addon     -> switch the WhatsApp add-on on/off for a tenant
    GET    /api/v1/whatsapp/internal/contacts?tenant_user_id=&agent_type= -> contacts an agent may message (no numbers)
    POST   /api/v1/whatsapp/internal/outbound  -> send an approved message to one of the tenant's contacts
    PUT    /api/v1/whatsapp/internal/outbound/pause -> pause/resume outbound for every tenant (kill switch)

Dashboard-facing, contacts an agent may message (JWT auth; see docs/whatsapp-outbound-contacts-design.md):
    GET    /api/v1/whatsapp/contacts           -> the tenant's contacts (numbers masked)
    POST   /api/v1/whatsapp/contacts           -> add a contact; the owner confirms the person agreed
    DELETE /api/v1/whatsapp/contacts/{id}      -> remove a contact
    PUT    /api/v1/whatsapp/outbound/agents/{agent_type} -> switch an agent's outbound sending on/off (off by default)
"""

import logging
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.routes.telegram import (
    db_service,
    get_current_user_payload,
    require_agent_turn_token,
    _require_paid_agents,
)
from app.services.whatsapp_outbound import WhatsAppOutbound
from app.services.whatsapp_service import AddonRequired, WhatsAppService, normalize_wa_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/whatsapp", tags=["whatsapp"])

whatsapp_service = WhatsAppService(db_service)
outbound = WhatsAppOutbound(whatsapp_service)
whatsapp_service.chat_decision_hook = outbound.try_chat_decision

ADDON_REQUIRED_CODE = "whatsapp_addon_required"


class DeployLinkRequest(BaseModel):
    agent_type: str


@router.post("/deploy-link")
def create_deploy_link(body: DeployLinkRequest, user: dict = Depends(get_current_user_payload)):
    """One-time LINK code + wa.me deep link (the dashboard renders it as a QR)."""
    _require_paid_agents(user["user_id"])
    try:
        return whatsapp_service.create_link_token(user["user_id"], body.agent_type)
    except AddonRequired as e:
        raise HTTPException(status_code=402, detail={"code": ADDON_REQUIRED_CODE, "message": str(e)})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except RuntimeError as e:
        logger.error("WhatsApp not configured: %s", e)
        raise HTTPException(status_code=503, detail="WhatsApp integration is not configured")


@router.get("/link-status/{token}")
def link_status(token: str, user: dict = Depends(get_current_user_payload)):
    return whatsapp_service.get_link_status(token, user["user_id"])


@router.get("/bindings")
def list_bindings(user: dict = Depends(get_current_user_payload)):
    out = []
    for b in whatsapp_service.list_bindings(user["user_id"]):
        wa = b.get("wa_id") or ""
        out.append({
            "binding_id": b.get("binding_id"),
            "agent_type": b.get("agent_type"),
            "agent_name": b.get("agent_name"),
            "wa_name": b.get("wa_name"),
            # The number is the user's own, but keep it masked in list payloads.
            "masked_number": f"+{wa[:2]}{'•' * max(len(wa) - 6, 0)}{wa[-4:]}" if len(wa) >= 7 else None,
            "created_at": b.get("created_at"),
        })
    return {"bindings": out}


@router.delete("/bindings/{binding_id}")
def delete_binding(binding_id: str, user: dict = Depends(get_current_user_payload)):
    binding = whatsapp_service.delete_binding(binding_id, user["user_id"])
    if not binding:
        raise HTTPException(status_code=404, detail="Binding not found")
    whatsapp_service.send_text(binding["wa_id"], "👋 Agent diputus dari dashboard Aivory kamu.")
    return {"success": True}


class InboundMessage(BaseModel):
    message_id: str = Field(min_length=1, max_length=200)
    # Sender number, digits (the dashboard strips "+" and spaces).
    from_: str = Field(alias="from", min_length=7, max_length=32)
    name: Optional[str] = Field(default=None, max_length=200)
    type: str = Field(default="text", max_length=32)
    text: str = Field(default="", max_length=12000)
    media_id: Optional[str] = Field(default=None, max_length=128)
    mime_type: Optional[str] = Field(default=None, max_length=128)
    filename: Optional[str] = Field(default=None, max_length=255)
    duration: Optional[int] = Field(default=None, ge=0, le=86400)

    model_config = {"populate_by_name": True}


@router.post("/inbound", dependencies=[Depends(require_agent_turn_token)])
def inbound(body: InboundMessage, background: BackgroundTasks):
    """
    Decide who owns a message the dashboard received from Kapso.

    - `not_handled`: the number is not bound to an agent. The dashboard keeps its CRM flow.
    - `duplicate`:   already processed (provider retry). The dashboard should do nothing.
    - `handled`:     a link code was redeemed, or a bound number's message is running through
                     its agent. The agent turn can take minutes, so it runs after this returns.
    """
    msg = body.model_dump(by_alias=True)
    decision = whatsapp_service.classify_inbound(msg)
    if decision["reply"]:
        whatsapp_service.send_text(normalize_wa_id(msg["from"]), decision["reply"])
    if decision["status"] == "not_handled" and not decision["binding"]:
        # Not an agent chat: if the sender is someone an owner added as a contact, keep their 24h window
        # open and honor STOP. The message still goes on to the CRM (status stays not_handled).
        stop_reply = outbound.on_inbound(msg["from"], msg.get("text") or "")
        if stop_reply:
            whatsapp_service.send_text(normalize_wa_id(msg["from"]), stop_reply)
    if decision["binding"]:
        background.add_task(whatsapp_service.run_turn, decision["binding"], msg)
    return {"status": decision["status"]}


class AddonRequest(BaseModel):
    tenant_user_id: str = Field(min_length=1, max_length=128)
    active: bool
    expires_at: Optional[str] = Field(default=None, max_length=40)  # ISO-8601 UTC, or null for no expiry


@router.put("/internal/addon", dependencies=[Depends(require_agent_turn_token)])
def set_addon(body: AddonRequest):
    """Called by the dashboard's billing flow when the add-on is bought, renewed or lapses."""
    return whatsapp_service.set_addon(body.tenant_user_id, body.active, body.expires_at)


# ---- contacts an agent may message --------------------------------------------------------------------


def _mask(wa: str) -> str:
    return f"+{wa[:2]}{'•' * max(len(wa) - 6, 0)}{wa[-4:]}" if len(wa) >= 7 else "•••"


def _public_contact(c: dict) -> dict:
    return {
        "contact_id": c["contact_id"],
        "name": c.get("name"),
        "masked_number": _mask(c.get("wa_id") or ""),
        "opted_out": bool(c.get("opted_out")),
        # `window_open_until` is a misnomer kept for the dashboard that already reads it: it is the time of the
        # last inbound message, not an expiry. Prefer `last_inbound_at` / `window_open`.
        "window_open_until": c.get("last_inbound_at"),
        "last_inbound_at": c.get("last_inbound_at"),
        "window_open": outbound.window_open(c),
        "created_at": c.get("created_at"),
    }


class ContactRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    number: str = Field(min_length=7, max_length=32)
    # The owner's statement that this person agreed to receive messages from their agent.
    opt_in_attested: bool


@router.get("/contacts")
def list_contacts(user: dict = Depends(get_current_user_payload)):
    return {"contacts": [_public_contact(c) for c in outbound.list_contacts(user["user_id"])]}


@router.post("/contacts")
def add_contact(body: ContactRequest, user: dict = Depends(get_current_user_payload)):
    _require_paid_agents(user["user_id"])
    try:
        return _public_contact(outbound.add_contact(user["user_id"], body.name, body.number, body.opt_in_attested))
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except OverflowError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/contacts/{contact_id}")
def delete_contact(contact_id: str, user: dict = Depends(get_current_user_payload)):
    if not outbound.delete_contact(user["user_id"], contact_id):
        raise HTTPException(status_code=404, detail="Contact not found")
    return {"success": True}


@router.get("/outbound/agents")
def get_outbound_agents(user: dict = Depends(get_current_user_payload)):
    """Which of the owner's agents may send to contacts. Missing = off."""
    return {"agents": outbound.agents_enabled(user["user_id"])}


@router.get("/outbound/log")
def get_outbound_log(limit: int = 50, user: dict = Depends(get_current_user_payload)):
    """The caller's own send log, newest first. No message text and no number."""
    return {"entries": outbound.log_entries(user["user_id"], max(1, min(limit, 200)))}


@router.get("/outbound/state")
def get_outbound_state(user: dict = Depends(get_current_user_payload)):
    """Whether sending is paused for everyone (read-only; the switch itself is internal and staff-only)."""
    return outbound.pause_state()


class OutboundAgentRequest(BaseModel):
    enabled: bool


@router.put("/outbound/agents/{agent_type}")
def set_outbound_agent(agent_type: str, body: OutboundAgentRequest, user: dict = Depends(get_current_user_payload)):
    _require_paid_agents(user["user_id"])
    try:
        rec = outbound.set_agent_enabled(user["user_id"], agent_type, body.enabled)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"agent_type": agent_type, "enabled": rec["agents"][agent_type]}


class TemplateSend(BaseModel):
    name: str = Field(min_length=1, max_length=512)
    language: str = Field(min_length=2, max_length=10)
    params: list[str] = Field(default_factory=list, max_length=10)


class OutboundRequest(BaseModel):
    tenant_user_id: str = Field(min_length=1, max_length=128)
    agent_type: str = Field(min_length=1, max_length=64)
    contact_id: str = Field(min_length=1, max_length=64)
    text: Optional[str] = Field(default=None, max_length=12000)
    template: Optional[TemplateSend] = None
    # The approval row this send claims. The approver is read from that row; `approved_by` is accepted for old
    # callers and ignored: nothing the caller says about who approved is trusted.
    approved_by: Optional[str] = Field(default=None, max_length=128)
    approval_id: Optional[str] = Field(default=None, max_length=128)


@router.post("/internal/outbound", dependencies=[Depends(require_agent_turn_token)])
def send_outbound(body: OutboundRequest):
    """One approved message to one of the tenant's contacts. 200 with `status` sent | rejected | failed and a
    stable `code`; the caller reports the truth to the owner. Never sends without an approval."""
    return outbound.send(
        tenant_user_id=body.tenant_user_id,
        agent_type=body.agent_type,
        contact_id=body.contact_id,
        text=body.text,
        template=body.template.model_dump() if body.template else None,
        approval_id=body.approval_id,
    )


@router.get("/internal/contacts", dependencies=[Depends(require_agent_turn_token)])
def internal_contacts(tenant_user_id: str = Query(min_length=1, max_length=128), agent_type: str = Query(min_length=1, max_length=64)):
    """The contacts an agent may message: contact_id, name, window_open, opted_out. No number, masked or not.
    `status` is `ok` or `rejected` (add-on off / agent not enabled), like the send endpoints."""
    return outbound.agent_contacts(tenant_user_id, agent_type)


class ApprovalRequest(BaseModel):
    tenant_user_id: str = Field(min_length=1, max_length=128)
    agent_type: str = Field(min_length=1, max_length=64)
    contact_id: str = Field(min_length=1, max_length=64)
    text: Optional[str] = Field(default=None, max_length=12000)
    template: Optional[TemplateSend] = None


@router.post("/internal/outbound/approvals", dependencies=[Depends(require_agent_turn_token)])
def request_outbound_approval(body: ApprovalRequest):
    """The agent proposes a message to one of the tenant's contacts. Creates a pending approval and shows it to the
    owner (contact name, message, estimate). Nothing is sent. Reply `status` is `pending` or `rejected`; the caller
    tells the model "waiting for approval", never "sent"."""
    return outbound.create_approval(
        tenant_user_id=body.tenant_user_id,
        agent_type=body.agent_type,
        contact_id=body.contact_id,
        text=body.text,
        template=body.template.model_dump() if body.template else None,
    )


def _public_approval(row: dict) -> dict:
    return outbound.public_approval(row)


@router.get("/outbound/approvals")
def list_outbound_approvals(user: dict = Depends(get_current_user_payload)):
    return {"approvals": [_public_approval(r) for r in outbound.list_approvals(user["user_id"])]}


class ApprovalDecision(BaseModel):
    decision: str = Field(pattern="^(approve|reject|edit)$")
    text: Optional[str] = Field(default=None, max_length=12000)  # only with decision=edit


@router.post("/outbound/approvals/{approval_id}/decision")
def decide_outbound_approval(approval_id: str, body: ApprovalDecision, user: dict = Depends(get_current_user_payload)):
    """The owner (from the JWT, never the body) approves, rejects or edits. Approve sends right away; the answer
    carries the true result (`sent`, `rejected` with a code, or `failed`) and `reply`, which is also pushed to
    their chat. Edit keeps the card pending with the new text; they approve again."""
    uid = user["user_id"]
    if body.decision == "edit":
        try:
            row = outbound.edit_approval(uid, approval_id, body.text or "")
        except LookupError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"status": "pending", "approval": _public_approval(row)}
    if not outbound.get_approval(uid, approval_id):
        raise HTTPException(status_code=404, detail="Approval not found.")
    return outbound.decide(uid, approval_id, body.decision)


class PauseRequest(BaseModel):
    paused: bool
    reason: Optional[str] = Field(default=None, max_length=200)


@router.put("/internal/outbound/pause", dependencies=[Depends(require_agent_turn_token)])
def pause_outbound(body: PauseRequest):
    """Kill switch for every tenant. Phase 6 flips it from the number-quality webhook; an operator can too."""
    return outbound.set_paused(body.paused, body.reason)
