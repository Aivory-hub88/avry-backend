"""
Agent -> contact WhatsApp sends (phase 1 of the outbound-contacts design).

An agent never picks a raw number. It names a `contact_id` the owner added (with an opt-in
statement) and a message a person approved; this module decides whether the send may go out
and how (free text inside the 24h window, an allow-listed template outside it).

Every refusal is a stable `code` and is written to the audit log, so the caller can tell the
owner the truth instead of pretending the message went out. Checks run in a fixed order and
the first failure stops the send:

    approval -> add-on/subscription -> agent switched on -> contact + opt-in -> not opted out
    -> message shape -> kill switch -> rate limits -> route (text / template) -> send

Storage is the same JSON-collection store the bindings use. Counters and the send itself run
under one process lock; with several API workers the daily limits are best-effort, which is
why they sit well below Meta's own caps (see docs/whatsapp-outbound-contacts-design.md).

Message bodies are never written to the log.
"""

import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from typing import Optional

from app.services.telegram_service import AGENT_TYPES
from app.services.whatsapp_service import MAX_TEXT, WINDOW_HOURS, WhatsAppService, normalize_wa_id

logger = logging.getLogger(__name__)

CONTACTS = "whatsapp_contacts"
CONTACT_INDEX = "whatsapp_contact_index"  # wa_id -> contact ids; inbound messages must not scan every contact
OPTOUTS = "whatsapp_optouts"  # wa_id -> opted out of every tenant (a STOP is about the number, not the owner)
OUTBOUND_AGENTS = "whatsapp_outbound_agents"  # tenant -> agents allowed to send (off unless switched on)
COUNTERS = "whatsapp_outbound_counters"  # one document per UTC day
STATE = "whatsapp_outbound_state"  # the global kill switch
LOG = "whatsapp_outbound_log"

_WA_ID_RE = re.compile(r"^\d{7,20}$")
_CONTACT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_TEMPLATE_NAME_RE = re.compile(r"^[a-z0-9_]{1,512}$")
_LANG_RE = re.compile(r"^[a-z]{2,3}(_[A-Za-z]{2,4})?$")

STOP_WORDS = {"stop", "berhenti", "unsubscribe", "stop all", "stopall"}
STOP_REPLY = "Kamu tidak akan menerima pesan lagi dari agent lewat nomor ini. Terima kasih."

# Rejection codes (the contract with callers; keep them stable).
APPROVAL_REQUIRED = "approval_required"
ADDON_OFF = "addon_inactive"
ACCOUNT_INACTIVE = "account_inactive"
AGENT_OFF = "agent_not_enabled"
UNKNOWN_CONTACT = "unknown_contact"
NO_OPT_IN = "no_opt_in"
OPTED_OUT = "opted_out"
BAD_MESSAGE = "bad_message"
KILL_SWITCH = "outbound_paused"
LIMIT_MESSAGES = "limit_messages_per_day"
LIMIT_CONTACTS = "limit_contacts_per_day"
LIMIT_GLOBAL = "limit_global_quota"
TEMPLATE_UNAVAILABLE = "template_unavailable"
SEND_FAILED = "send_failed"


def is_stop(text: str) -> bool:
    """`STOP`, `Berhenti.`, `unsubscribe`... the whole message, not a word inside a sentence."""
    t = re.sub(r"[^\w\s]", "", (text or "").casefold())
    return re.sub(r"\s+", " ", t).strip() in STOP_WORDS


def _int_env(name: str, default: int) -> int:
    try:
        return max(int(os.getenv(name, "")), 0)
    except ValueError:
        return default


def max_contacts_per_day() -> int:
    return _int_env("WA_OUTBOUND_MAX_CONTACTS_PER_DAY", 20)


def max_messages_per_day() -> int:
    return _int_env("WA_OUTBOUND_MAX_MESSAGES_PER_DAY", 100)


def max_contacts_per_tenant() -> int:
    return _int_env("WA_OUTBOUND_MAX_CONTACTS", 500)


def global_unique_cap() -> int:
    """Unique recipients per day across all tenants: 60% of the number's current Meta tier."""
    return int(_int_env("WA_OUTBOUND_TIER_LIMIT", 250) * 0.6)


def allowed_templates() -> dict:
    """`WHATSAPP_OUTBOUND_TEMPLATES="followup_utility|id|2;reminder|id|1"` -> {(name, lang): n_params}.

    Empty means no template may be sent (outside the window the send is refused). Meta still has the
    final word on whether a template is approved; this is the list of the ones an agent may use."""
    out = {}
    for item in (os.getenv("WHATSAPP_OUTBOUND_TEMPLATES") or "").split(";"):
        parts = [p.strip() for p in item.split("|")]
        if len(parts) == 3 and _TEMPLATE_NAME_RE.match(parts[0]) and _LANG_RE.match(parts[1]) and parts[2].isdigit():
            out[(parts[0], parts[1])] = int(parts[2])
    return out


def _now() -> datetime:
    return datetime.utcnow()


class WhatsAppOutbound:
    def __init__(self, wa: WhatsAppService):
        self.wa = wa
        self.db = wa.db
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ contacts
    def add_contact(self, user_id: str, name: str, number: str, opt_in_attested: bool) -> dict:
        """The owner adds a person who agreed to receive messages. The statement is the owner's, on record."""
        if not opt_in_attested:
            raise ValueError("Confirm that this person agreed to receive messages from your agent.")
        name = (name or "").strip()
        wa_id = normalize_wa_id(number)
        if not name or len(name) > 120:
            raise ValueError("Give the contact a name (up to 120 characters).")
        if not _WA_ID_RE.match(wa_id):
            raise ValueError("That does not look like a WhatsApp number. Use the country code, e.g. +62 812 3456 7890.")
        mine = self.list_contacts(user_id)
        if any(c["wa_id"] == wa_id for c in mine):
            raise FileExistsError("This number is already one of your contacts.")
        if len(mine) >= max_contacts_per_tenant():
            raise OverflowError("You have reached the contact limit.")
        now = _now().isoformat()
        contact = {
            "contact_id": uuid.uuid4().hex,
            "user_id": user_id,
            "name": name,
            "wa_id": wa_id,
            "opt_in": {"source": "owner_attestation", "attested_by": user_id, "at": now},
            "opted_out": bool(self.db.load_json(OPTOUTS, wa_id)),
            "last_inbound_at": None,
            "created_at": now,
        }
        self.db.save_json(CONTACTS, contact["contact_id"], contact)
        idx = self.db.load_json(CONTACT_INDEX, wa_id) or {"wa_id": wa_id, "contact_ids": []}
        idx["contact_ids"] = sorted(set(idx["contact_ids"]) | {contact["contact_id"]})
        self.db.save_json(CONTACT_INDEX, wa_id, idx)
        return contact

    def get_contact(self, contact_id: str) -> Optional[dict]:
        if not _CONTACT_ID_RE.match(contact_id or ""):
            return None
        return self.db.load_json(CONTACTS, contact_id)

    def list_contacts(self, user_id: str) -> list:
        return [c for c in (self.db.load_all_json(CONTACTS) or []) if c.get("user_id") == user_id]

    def delete_contact(self, user_id: str, contact_id: str) -> bool:
        c = self.get_contact(contact_id)
        if not c or c.get("user_id") != user_id:
            return False
        self.db.delete_json(CONTACTS, contact_id)
        idx = self.db.load_json(CONTACT_INDEX, c["wa_id"])
        if idx:
            idx["contact_ids"] = [i for i in idx["contact_ids"] if i != contact_id]
            if idx["contact_ids"]:
                self.db.save_json(CONTACT_INDEX, c["wa_id"], idx)
            else:
                self.db.delete_json(CONTACT_INDEX, c["wa_id"])
        return True

    def _contacts_by_wa_id(self, wa_id: str) -> list:
        idx = self.db.load_json(CONTACT_INDEX, wa_id) or {}
        return [c for c in (self.get_contact(i) for i in idx.get("contact_ids", [])) if c]

    # ------------------------------------------------------------------ switches
    def agent_enabled(self, user_id: str, agent_type: str) -> bool:
        rec = self.db.load_json(OUTBOUND_AGENTS, user_id) or {}
        return bool((rec.get("agents") or {}).get(agent_type))

    def set_agent_enabled(self, user_id: str, agent_type: str, enabled: bool) -> dict:
        if agent_type not in AGENT_TYPES:
            raise ValueError(f"Unknown agent_type '{agent_type}'")
        rec = self.db.load_json(OUTBOUND_AGENTS, user_id) or {"user_id": user_id, "agents": {}}
        rec["agents"][agent_type] = bool(enabled)
        rec["updated_at"] = _now().isoformat()
        self.db.save_json(OUTBOUND_AGENTS, user_id, rec)
        return rec

    def paused(self) -> Optional[str]:
        """The reason outbound is paused for everyone, or None."""
        st = self.db.load_json(STATE, "global") or {}
        return (st.get("reason") or "paused") if st.get("paused") else None

    def set_paused(self, paused: bool, reason: Optional[str] = None) -> dict:
        st = {"paused": bool(paused), "reason": (reason or "")[:200] or None, "at": _now().isoformat()}
        self.db.save_json(STATE, "global", st)
        return st

    # ------------------------------------------------------------------ inbound (STOP + window)
    def on_inbound(self, wa_id: str, text: str) -> Optional[str]:
        """A message arrived from `wa_id`. Keeps the 24h window open for contacts and honors STOP.

        Returns the confirmation to send back when the message was a STOP from a contact, else None.
        Never raises: this runs on the hot inbound path."""
        try:
            wa_id = normalize_wa_id(wa_id)
            if not _WA_ID_RE.match(wa_id):
                return None
            stop = is_stop(text)
            if stop:
                self.db.save_json(OPTOUTS, wa_id, {"wa_id": wa_id, "at": _now().isoformat(), "source": "stop"})
            contacts = self._contacts_by_wa_id(wa_id)
            now = _now().isoformat()
            for c in contacts:
                c["last_inbound_at"] = now
                if stop:
                    c["opted_out"] = True
                    c["opted_out_at"] = now
                self.db.save_json(CONTACTS, c["contact_id"], c)
            return STOP_REPLY if stop and contacts else None
        except Exception as e:  # noqa: BLE001
            logger.exception("whatsapp outbound inbound bookkeeping failed: %s", e)
            return None

    # ------------------------------------------------------------------ the send
    def _log(self, **fields) -> dict:
        rec = {"id": uuid.uuid4().hex, "created_at": _now().isoformat(), **fields}
        self.db.save_json(LOG, rec["id"], rec)
        return rec

    def _reject(self, code: str, detail: str, **ctx) -> dict:
        rec = self._log(status="rejected", code=code, **ctx)
        logger.info("whatsapp outbound rejected: %s (%s)", code, ctx.get("user_id"))
        return {"status": "rejected", "code": code, "detail": detail, "log_id": rec["id"]}

    def _counters(self) -> dict:
        day = _now().strftime("%Y-%m-%d")
        doc = self.db.load_json(COUNTERS, day) or {"date": day, "unique": [], "tenants": {}}
        return doc

    def send(
        self,
        *,
        tenant_user_id: str,
        agent_type: str,
        contact_id: str,
        text: Optional[str] = None,
        template: Optional[dict] = None,
        approved_by: Optional[str] = None,
        approval_id: Optional[str] = None,
    ) -> dict:
        ctx = {
            "user_id": tenant_user_id,
            "agent_type": agent_type,
            "contact_id": contact_id,
            "approved_by": approved_by,
            "approval_id": approval_id,
        }
        # 1. A person approved this exact send. (The gateway check that the approval is real is phase 2.)
        if not approved_by or not approval_id:
            return self._reject(APPROVAL_REQUIRED, "A person has to approve this message before it is sent.", **ctx)

        # 2. Account and add-on.
        user = self.wa.tg._load_user(tenant_user_id)
        if not user or not self.wa.tg._is_active(user):
            return self._reject(ACCOUNT_INACTIVE, "The Aivory subscription is not active.", **ctx)
        if not self.wa.addon_active(tenant_user_id):
            return self._reject(ADDON_OFF, "The WhatsApp add-on is not active for this account.", **ctx)

        # 3. The owner switched this agent on for outbound messages.
        if not self.agent_enabled(tenant_user_id, agent_type):
            return self._reject(AGENT_OFF, "Sending to contacts is switched off for this agent.", **ctx)

        # 4. The contact is the tenant's own and has an opt-in on record. A foreign contact looks like a missing one.
        contact = self.get_contact(contact_id)
        if not contact or contact.get("user_id") != tenant_user_id:
            return self._reject(UNKNOWN_CONTACT, "That contact does not exist.", **ctx)
        if not (contact.get("opt_in") or {}).get("at"):
            return self._reject(NO_OPT_IN, "This contact has no opt-in on record.", **ctx)

        # 5. They have not asked to stop (on this contact, or on the number anywhere).
        wa_id = contact["wa_id"]
        if contact.get("opted_out") or self.db.load_json(OPTOUTS, wa_id):
            return self._reject(OPTED_OUT, "This contact asked not to receive messages.", **ctx)

        # 6. Message shape.
        text = (text or "").strip() or None
        if not text and not template:
            return self._reject(BAD_MESSAGE, "There is nothing to send.", **ctx)
        if text and len(text) > MAX_TEXT:
            return self._reject(BAD_MESSAGE, f"Messages can be up to {MAX_TEXT} characters.", **ctx)

        # 7. Paused for everyone (number quality dropped, or an operator pulled the switch).
        reason = self.paused()
        if reason:
            return self._reject(KILL_SWITCH, "Sending to contacts is paused for now.", **ctx)

        with self._lock:
            # 8. Rate limits, per tenant and across all tenants (the number is shared).
            doc = self._counters()
            mine = doc["tenants"].setdefault(tenant_user_id, {"contacts": [], "messages": 0})
            if mine["messages"] >= max_messages_per_day():
                return self._reject(LIMIT_MESSAGES, "The daily message limit is reached. Try again tomorrow.", **ctx)
            if wa_id not in mine["contacts"] and len(mine["contacts"]) >= max_contacts_per_day():
                return self._reject(LIMIT_CONTACTS, "The daily limit of different contacts is reached.", **ctx)
            if wa_id not in doc["unique"] and len(doc["unique"]) >= global_unique_cap():
                return self._reject(LIMIT_GLOBAL, "WhatsApp sending is at capacity today. Try again tomorrow.", **ctx)

            # 9. Route: inside the window free text, outside it an allow-listed template.
            last = contact.get("last_inbound_at")
            window_open = bool(last) and _now() - datetime.fromisoformat(last) <= timedelta(hours=WINDOW_HOURS)
            route, tpl = "text", None
            if not (window_open and text):
                tpl, problem = self._check_template(template)
                if problem:
                    return self._reject(TEMPLATE_UNAVAILABLE, problem, **ctx)
                route = "template"

            # 10. Send.
            if route == "text":
                ok = self.wa.send_text(wa_id, text)
            else:
                ok = self.wa.send_template(wa_id, tpl["name"], tpl["language"], tpl["params"])
            if not ok:
                rec = self._log(status="failed", code=SEND_FAILED, kind=route, **ctx)
                return {"status": "failed", "code": SEND_FAILED, "detail": "WhatsApp did not accept the message.", "log_id": rec["id"]}

            mine["messages"] += 1
            if wa_id not in mine["contacts"]:
                mine["contacts"].append(wa_id)
            if wa_id not in doc["unique"]:
                doc["unique"].append(wa_id)
            self.db.save_json(COUNTERS, doc["date"], doc)

        rec = self._log(status="sent", kind=route, template=(tpl or {}).get("name"), **ctx)
        return {"status": "sent", "route": route, "log_id": rec["id"]}

    @staticmethod
    def _check_template(template: Optional[dict]):
        """-> (clean template, None) or (None, why not). Outside the window nothing else may be sent."""
        if not template:
            return None, "The 24-hour window is closed and no template was given."
        name, lang = str(template.get("name") or ""), str(template.get("language") or "")
        params = template.get("params") or []
        wanted = allowed_templates().get((name, lang))
        if wanted is None:
            return None, "That template is not on the list agents may use."
        if not isinstance(params, list) or len(params) != wanted:
            return None, f"This template needs {wanted} variable{'s' if wanted != 1 else ''}."
        clean = []
        for p in params:
            p = str(p).strip()
            # Meta rejects empty variables and line breaks, tabs or long runs of spaces inside one.
            if not p or len(p) > 1024 or re.search(r"[\n\r\t]| {4,}", p):
                return None, "A template variable is empty or has a line break."
            clean.append(p)
        return {"name": name, "language": lang, "params": clean}, None
