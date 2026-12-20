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

Approvals (phase 2). The pending-approval gateway lives in Cerveau and can only say "a person tapped yes
on tool call X": it carries no message hash, no cost estimate and no single-use guarantee, and this repo
cannot verify its row shape. So the approval for a contact send is a row the backend owns
(`whatsapp_outbound_approvals`): it is created with the exact message, shown to the owner by contact NAME,
approved only by the authenticated owner (dashboard JWT or a Ya/Batal reply in their own bound chat), and
`send()` re-verifies it server-side: same tenant, approved, not expired, same contact and agent, same message
hash, and consumed atomically (an O_EXCL marker file) right before the send, so a replay is refused.

Message bodies are never written to the log. The approval row keeps the body only while it is pending or
approved, so the owner can read it; it is wiped as soon as the approval is rejected, expired or used.
"""

import hashlib
import json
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
APPROVALS = "whatsapp_outbound_approvals"
APPROVAL_USED_DIR = "whatsapp_outbound_approval_used"  # one marker file per consumed approval (atomic claim)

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
# Approval verification (phase 2). A foreign tenant's approval is indistinguishable from a missing one.
APPROVAL_INVALID = "approval_invalid"  # no such approval for this tenant
APPROVAL_PENDING = "approval_pending"  # nobody has decided yet
APPROVAL_REJECTED = "approval_rejected"
APPROVAL_EXPIRED = "approval_expired"
APPROVAL_CONTACT_MISMATCH = "approval_contact_mismatch"  # approved for another contact / agent
APPROVAL_CONTENT_MISMATCH = "approval_content_mismatch"  # the message is not the one that was approved
APPROVAL_USED = "approval_used"  # already consumed: a retry or replay
TOO_MANY_PENDING = "too_many_pending"

# What the owner is told when a send is refused (never "sent"). Indonesian, like the rest of the chat copy.
REASON_ID = {
    APPROVAL_REQUIRED: "belum ada persetujuan untuk pesan ini",
    APPROVAL_INVALID: "persetujuannya tidak ditemukan",
    APPROVAL_PENDING: "persetujuannya belum diputuskan",
    APPROVAL_REJECTED: "persetujuannya ditolak",
    APPROVAL_EXPIRED: "persetujuannya sudah kedaluwarsa",
    APPROVAL_CONTACT_MISMATCH: "persetujuannya untuk kontak lain",
    APPROVAL_CONTENT_MISMATCH: "isi pesan berbeda dari yang disetujui",
    APPROVAL_USED: "persetujuan ini sudah dipakai",
    ACCOUNT_INACTIVE: "langganan Aivory tidak aktif",
    ADDON_OFF: "add-on WhatsApp tidak aktif",
    AGENT_OFF: "kirim ke kontak belum dinyalakan untuk agent ini",
    UNKNOWN_CONTACT: "kontaknya tidak ditemukan",
    NO_OPT_IN: "kontak ini belum tercatat setuju menerima pesan",
    OPTED_OUT: "kontak ini sudah minta berhenti menerima pesan",
    BAD_MESSAGE: "isi pesan tidak valid",
    KILL_SWITCH: "pengiriman ke kontak sedang dijeda",
    LIMIT_MESSAGES: "batas pesan harian tercapai",
    LIMIT_CONTACTS: "batas kontak berbeda per hari tercapai",
    LIMIT_GLOBAL: "kuota pengiriman WhatsApp hari ini penuh",
    TEMPLATE_UNAVAILABLE: "jendela 24 jam sudah tutup dan tidak ada template yang bisa dipakai",
}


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


def pending_ttl() -> timedelta:
    """How long a card waits for the owner."""
    return timedelta(hours=_int_env("WA_OUTBOUND_APPROVAL_TTL_HOURS", 24) or 24)


def approved_ttl() -> timedelta:
    """How long an approved message may still be sent. Short: an old yes is not a yes to a send hours later."""
    return timedelta(minutes=_int_env("WA_OUTBOUND_APPROVED_TTL_MINUTES", 30) or 30)


def max_pending_per_tenant() -> int:
    return _int_env("WA_OUTBOUND_MAX_PENDING", 10)


def cost_estimate_idr() -> float:
    """Utility / service conversation rate per delivered message (design doc). Marketing would be Rp586,33."""
    try:
        return float(os.getenv("WA_OUTBOUND_COST_IDR", "356.65"))
    except ValueError:
        return 356.65


def message_fingerprint(tenant: str, agent_type: str, contact_id: str, text: Optional[str], template: Optional[dict]) -> str:
    """Hash of everything the owner approves. Any change to the text, template, variables, contact, agent or
    tenant gives a different hash, so an approval for one message cannot send another."""
    text = (text or "").strip() or None
    tpl = None
    if template:
        tpl = {
            "name": str(template.get("name") or ""),
            "language": str(template.get("language") or ""),
            "params": [str(p) for p in (template.get("params") or [])],
        }
    blob = json.dumps(
        {"v": 1, "tenant": tenant, "agent": agent_type, "contact": contact_id, "text": text, "template": tpl},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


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

    def agent_contacts(self, tenant_user_id: str, agent_type: str) -> dict:
        """What an agent may see of the tenant's contacts: id, name, whether the 24h window is open, opted_out.
        Never the number. Refused (same shape as a send) when the add-on or the agent's outbound switch is off."""
        ctx = {"user_id": tenant_user_id, "agent_type": agent_type}
        if not self.wa.addon_active(tenant_user_id):
            return self._reject(ADDON_OFF, "The WhatsApp add-on is not active for this account.", **ctx)
        if agent_type not in AGENT_TYPES or not self.agent_enabled(tenant_user_id, agent_type):
            return self._reject(AGENT_OFF, "Sending to contacts is switched off for this agent.", **ctx)
        out = []
        for c in self.list_contacts(tenant_user_id):
            last = c.get("last_inbound_at")
            try:
                window_open = bool(last) and _now() - datetime.fromisoformat(last) <= timedelta(hours=WINDOW_HOURS)
            except ValueError:
                window_open = False
            out.append({
                "contact_id": c["contact_id"],
                "name": c.get("name"),
                "window_open": window_open,
                "opted_out": bool(c.get("opted_out")) or bool(self.db.load_json(OPTOUTS, c.get("wa_id") or "")),
            })
        return {"status": "ok", "contacts": out}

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

    def agents_enabled(self, user_id: str) -> dict:
        rec = self.db.load_json(OUTBOUND_AGENTS, user_id) or {}
        return {a: bool(v) for a, v in (rec.get("agents") or {}).items()}

    def pause_state(self) -> dict:
        st = self.db.load_json(STATE, "global") or {}
        return {"paused": bool(st.get("paused")), "reason": st.get("reason") if st.get("paused") else None, "at": st.get("at")}

    @staticmethod
    def window_open(contact: dict) -> bool:
        last = contact.get("last_inbound_at")
        try:
            return bool(last) and _now() - datetime.fromisoformat(last) <= timedelta(hours=WINDOW_HOURS)
        except ValueError:
            return False

    def log_entries(self, user_id: str, limit: int = 50) -> list:
        """The tenant's own audit rows, whitelisted field by field (nothing else in a row can leak out)."""
        rows = [r for r in (self.db.load_all_json(LOG) or []) if r.get("user_id") == user_id]
        rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        names = {c["contact_id"]: c.get("name") for c in self.list_contacts(user_id)}
        out = []
        for r in rows[:limit]:
            out.append({
                "id": r.get("id"), "created_at": r.get("created_at"), "agent_type": r.get("agent_type"),
                "contact_id": r.get("contact_id"), "contact_name": names.get(r.get("contact_id")),
                "status": r.get("status"), "code": r.get("code"), "kind": r.get("kind"), "template": r.get("template"),
            })
        return out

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

    # ------------------------------------------------------------------ approvals
    def _verify_approval(self, approval_id, tenant, agent_type, contact_id, text, template):
        """-> (row, None, None) when this exact send is approved and unspent, else (None, code, detail)."""
        row = self.db.load_json(APPROVALS, approval_id) if re.match(r"^[0-9a-f]{32}$", approval_id or "") else None
        if not row or row.get("user_id") != tenant:
            return None, APPROVAL_INVALID, "That approval does not exist."
        status = self._current_status(row)
        if status == "pending":
            return None, APPROVAL_PENDING, "The owner has not decided yet."
        if status == "rejected":
            return None, APPROVAL_REJECTED, "The owner rejected this message."
        if status == "expired":
            return None, APPROVAL_EXPIRED, "This approval has expired."
        if status == "used" or self._is_used(approval_id):
            return None, APPROVAL_USED, "This approval was already used."
        if status != "approved":  # anything unknown fails closed
            return None, APPROVAL_INVALID, "That approval does not exist."
        if row.get("contact_id") != contact_id or row.get("agent_type") != agent_type:
            return None, APPROVAL_CONTACT_MISMATCH, "This approval is for a different contact."
        if row.get("message_hash") != message_fingerprint(tenant, agent_type, contact_id, text, template):
            return None, APPROVAL_CONTENT_MISMATCH, "The message is not the one the owner approved."
        return row, None, None

    def _current_status(self, row: dict) -> str:
        """The row's status, with time applied: a pending or approved row past its deadline is expired."""
        st = row.get("status")
        if st in ("pending", "approved"):
            try:
                if _now() > datetime.fromisoformat(row["expires_at"]):
                    self._finish_approval(row["approval_id"], "expired")
                    return "expired"
            except (KeyError, ValueError):
                return "expired"
        return st or "invalid"

    def _used_marker(self, approval_id: str):
        return self.db.base_path / APPROVAL_USED_DIR / f"{approval_id}.used"

    def _is_used(self, approval_id: str) -> bool:
        return self._used_marker(approval_id).exists()

    def _consume(self, approval_id: str) -> bool:
        """Spend the approval. O_CREAT|O_EXCL is atomic on the filesystem, so of two racing sends (even from
        different workers) exactly one wins."""
        path = self._used_marker(approval_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        os.close(fd)
        return True

    def _finish_approval(self, approval_id: str, status: str) -> None:
        """Move a row to a terminal status and wipe the message body (the hash stays for audit)."""
        row = self.db.load_json(APPROVALS, approval_id)
        if not row:
            return
        row["status"] = status
        row["finished_at"] = _now().isoformat()
        row["text"] = None
        row["template"] = None
        self.db.save_json(APPROVALS, approval_id, row)

    def _set_result(self, approval_id: str, status: str, code: Optional[str]) -> None:
        row = self.db.load_json(APPROVALS, approval_id)
        if row:
            row["result"] = {"status": status, "code": code, "at": _now().isoformat()}
            self.db.save_json(APPROVALS, approval_id, row)

    def _estimate(self, contact: dict, text: Optional[str]) -> dict:
        last = contact.get("last_inbound_at")
        window_open = bool(last) and _now() - datetime.fromisoformat(last) <= timedelta(hours=WINDOW_HOURS)
        route = "text" if (window_open and text) else "template"
        return {
            "currency": "IDR",
            "amount": cost_estimate_idr(),
            "route": route,
            "note": "Per delivered message; the first 1,000 service conversations a month are free on the shared number.",
        }

    @staticmethod
    def public_approval(row: dict, contact_name: Optional[str] = None) -> dict:
        """What the owner sees: the contact's NAME, never the number."""
        return {
            "approval_id": row["approval_id"],
            "agent_type": row["agent_type"],
            "contact_id": row["contact_id"],
            "contact_name": contact_name or row.get("contact_name"),
            "status": row["status"],
            "text": row.get("text"),
            "template": row.get("template"),
            "estimate": row.get("estimate"),
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "result": row.get("result"),
        }

    def create_approval(self, *, tenant_user_id: str, agent_type: str, contact_id: str,
                        text: Optional[str] = None, template: Optional[dict] = None) -> dict:
        """The agent proposes a send; nothing is sent. Returns {"status": "pending", "approval_id", "owner_prompt"}
        or {"status": "rejected", "code", "detail"}. The caller must tell the model "waiting for approval",
        never "sent"."""
        ctx = {"user_id": tenant_user_id, "agent_type": agent_type, "contact_id": contact_id}
        if agent_type not in AGENT_TYPES or not self.agent_enabled(tenant_user_id, agent_type):
            return self._reject(AGENT_OFF, "Sending to contacts is switched off for this agent.", **ctx)
        contact = self.get_contact(contact_id)
        if not contact or contact.get("user_id") != tenant_user_id:
            return self._reject(UNKNOWN_CONTACT, "That contact does not exist.", **ctx)
        if contact.get("opted_out") or self.db.load_json(OPTOUTS, contact["wa_id"]):
            return self._reject(OPTED_OUT, "This contact asked not to receive messages.", **ctx)
        text = (text or "").strip() or None
        if not text and not template:
            return self._reject(BAD_MESSAGE, "There is nothing to send.", **ctx)
        if text and len(text) > MAX_TEXT:
            return self._reject(BAD_MESSAGE, f"Messages can be up to {MAX_TEXT} characters.", **ctx)
        estimate = self._estimate(contact, text)
        if estimate["route"] == "template":
            tpl, problem = self._check_template(template)
            if problem:
                return self._reject(TEMPLATE_UNAVAILABLE, problem, **ctx)
            template = tpl
        else:
            template = None  # inside the window the text goes out as is; a template is not part of the approval
        pending = [r for r in self.list_approvals(tenant_user_id) if r["status"] == "pending"]
        if len(pending) >= max_pending_per_tenant():
            return self._reject(TOO_MANY_PENDING, "Too many messages are waiting for approval. Decide on those first.", **ctx)

        now = _now()
        row = {
            "approval_id": uuid.uuid4().hex,
            "user_id": tenant_user_id,
            "agent_type": agent_type,
            "contact_id": contact_id,
            "contact_name": contact["name"],
            "status": "pending",
            "text": text,
            "template": template,
            "message_hash": message_fingerprint(tenant_user_id, agent_type, contact_id, text, template),
            "estimate": estimate,
            "created_at": now.isoformat(),
            "expires_at": (now + pending_ttl()).isoformat(),
            "decided_by": None,
            "decided_at": None,
            "result": None,
        }
        self.db.save_json(APPROVALS, row["approval_id"], row)
        self._log(status="approval_requested", approval_id=row["approval_id"], user_id=tenant_user_id,
                  agent_type=agent_type, contact_id=contact_id)
        prompt = self.owner_prompt(row)
        self.notify_owner(row, prompt)
        return {"status": "pending", "approval_id": row["approval_id"], "owner_prompt": prompt}

    @staticmethod
    def owner_prompt(row: dict) -> str:
        est = row.get("estimate") or {}
        body = row.get("text")
        if not body and row.get("template"):
            t = row["template"]
            body = f"[template {t['name']}] " + " | ".join(t.get("params") or [])
        return (
            f"Agent mau kirim pesan ke {row.get('contact_name')}:\n\n\u201c{body}\u201d\n\n"
            f"Estimasi biaya: Rp{est.get('amount', 0):,.2f} per pesan terkirim.\n\n"
            "Balas Ya untuk kirim, atau Batal untuk membatalkan. Untuk mengubah isi pesan, "
            "buka halaman Approvals di dashboard."
        )

    def list_approvals(self, user_id: str) -> list:
        rows = [r for r in (self.db.load_all_json(APPROVALS) or []) if r.get("user_id") == user_id]
        for r in rows:
            r["status"] = self._current_status(r)
        return sorted(rows, key=lambda r: r["created_at"], reverse=True)

    def get_approval(self, user_id: str, approval_id: str) -> Optional[dict]:
        row = self.db.load_json(APPROVALS, approval_id) if re.match(r"^[0-9a-f]{32}$", approval_id or "") else None
        if not row or row.get("user_id") != user_id:
            return None
        row["status"] = self._current_status(row)
        return row

    def edit_approval(self, user_id: str, approval_id: str, new_text: str) -> dict:
        """The owner changes the wording. It stays pending (a fresh hash, so only the new text can go out) and
        the owner has to approve again."""
        row = self.get_approval(user_id, approval_id)
        new_text = (new_text or "").strip()
        if not row or row["status"] != "pending" or not row.get("text"):
            raise LookupError("Only a pending text message can be edited.")
        if not new_text or len(new_text) > MAX_TEXT:
            raise ValueError(f"Messages can be up to {MAX_TEXT} characters.")
        row["text"] = new_text
        row["message_hash"] = message_fingerprint(user_id, row["agent_type"], row["contact_id"], new_text, row.get("template"))
        self.db.save_json(APPROVALS, approval_id, row)
        return row

    def decide(self, user_id: str, approval_id: str, decision: str, *, notify: bool = True) -> dict:
        """The authenticated owner approves or rejects. Approving sends right away and returns the true outcome:
        {"status": "sent" | "rejected" | "failed" | "cancelled", "reply": <what to tell the owner>, ...}."""
        row = self.get_approval(user_id, approval_id)
        if not row:
            return {"status": "rejected", "code": APPROVAL_INVALID, "reply": self._say(None, APPROVAL_INVALID)}
        name = row.get("contact_name")
        if row["status"] != "pending":
            code = {"expired": APPROVAL_EXPIRED, "rejected": APPROVAL_REJECTED, "used": APPROVAL_USED}.get(row["status"], APPROVAL_USED)
            return {"status": "rejected", "code": code, "reply": self._say(name, code)}
        if decision == "reject":
            row["decided_by"], row["decided_at"] = user_id, _now().isoformat()
            self.db.save_json(APPROVALS, approval_id, row)
            self._finish_approval(approval_id, "rejected")
            self._set_result(approval_id, "cancelled", None)
            self._log(status="approval_rejected", approval_id=approval_id, user_id=user_id,
                      agent_type=row["agent_type"], contact_id=row["contact_id"], approved_by=None)
            return {"status": "cancelled", "reply": f"Oke, pesan ke {name} dibatalkan. Tidak ada yang terkirim."}
        if decision != "approve":
            raise ValueError('decision must be "approve" or "reject"')
        now = _now()
        row.update(status="approved", decided_by=user_id, decided_at=now.isoformat(),
                   expires_at=(now + approved_ttl()).isoformat())
        self.db.save_json(APPROVALS, approval_id, row)
        out = self.send(tenant_user_id=user_id, agent_type=row["agent_type"], contact_id=row["contact_id"],
                        text=row.get("text"), template=row.get("template"), approval_id=approval_id)
        if out["status"] != "sent":
            # Refused or failed after the yes: the approval must not stay usable.
            if not self._is_used(approval_id):
                self._finish_approval(approval_id, "rejected")
                self._set_result(approval_id, out["status"], out.get("code"))
        reply = self._say(name, out.get("code"), out["status"])
        out = {**out, "reply": reply}
        if notify:
            self.notify_owner(row, reply)
        return out

    @staticmethod
    def _say(name: Optional[str], code: Optional[str], status: str = "rejected") -> str:
        who = name or "kontak itu"
        if status == "sent":
            return f"\u2705 Pesan ke {who} sudah terkirim."
        if status == "failed":
            return f"\u26a0\ufe0f Pesan ke {who} gagal terkirim (WhatsApp tidak menerimanya). Belum sampai ke {who}; kalau mau coba lagi, minta agent buat pesan baru."
        return f"\u274c Pesan ke {who} tidak dikirim: {REASON_ID.get(code, 'ditolak oleh pemeriksaan keamanan')}."

    def notify_owner(self, row: dict, text: str) -> bool:
        """Best effort, into the owner's own bound WhatsApp chat for this agent (inside the 24h window).
        When it cannot be delivered the dashboard still shows the state and result."""
        try:
            for b in self.wa.list_bindings(row["user_id"]):
                if b.get("agent_type") == row["agent_type"]:
                    return bool(self.wa.send_to_binding(b, text))
        except Exception as e:  # noqa: BLE001
            logger.warning("whatsapp outbound owner notice failed: %s", e)
        return False

    def try_chat_decision(self, binding: dict, text: str) -> Optional[str]:
        """Ya / Batal in the owner's bound chat decides the newest pending contact send for that agent.
        Returns the reply to send back, or None when this message is not about such an approval."""
        from app.services.telegram_service import parse_approval_text

        decision = parse_approval_text(text)
        if not decision:
            return None
        mine = [r for r in self.list_approvals(binding["user_id"])
                if r["status"] == "pending" and r["agent_type"] == binding.get("agent_type")]
        if not mine:
            return None
        row = mine[0]  # newest first
        # A gateway approval raised after this card owns the bare "Ya".
        try:
            waiting = self.wa.tg._get_waiting_pending(binding)
            if waiting and waiting.get("created_at", "") > row["created_at"]:
                return None
        except Exception:  # noqa: BLE001
            pass
        out = self.decide(binding["user_id"], row["approval_id"], "approve" if decision == "approve" else "reject", notify=False)
        return out["reply"]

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
        approval_id: Optional[str] = None,
    ) -> dict:
        ctx = {
            "user_id": tenant_user_id,
            "agent_type": agent_type,
            "contact_id": contact_id,
            "approved_by": None,  # filled from the approval row, never from the caller
            "approval_id": approval_id,
        }
        # 1. The owner approved this exact message for this contact (verified against our own row; consumed below).
        if not approval_id:
            return self._reject(APPROVAL_REQUIRED, "A person has to approve this message before it is sent.", **ctx)
        approval, code, detail = self._verify_approval(
            approval_id, tenant_user_id, agent_type, contact_id, (text or "").strip() or None, template
        )
        if code:
            return self._reject(code, detail, **ctx)
        ctx["approved_by"] = approval["decided_by"]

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

            # 10. Claim the approval (atomic, single use), then send. A failed send still spends it: we cannot
            # know whether WhatsApp accepted part of it, so a retry needs a fresh yes.
            if not self._consume(approval_id):
                return self._reject(APPROVAL_USED, "This approval was already used.", **ctx)
            self._finish_approval(approval_id, "used")
            if route == "text":
                ok = self.wa.send_text(wa_id, text)
            else:
                ok = self.wa.send_template(wa_id, tpl["name"], tpl["language"], tpl["params"])
            if not ok:
                rec = self._log(status="failed", code=SEND_FAILED, kind=route, **ctx)
                self._set_result(approval_id, "failed", SEND_FAILED)
                return {"status": "failed", "code": SEND_FAILED, "detail": "WhatsApp did not accept the message.", "log_id": rec["id"]}

            mine["messages"] += 1
            if wa_id not in mine["contacts"]:
                mine["contacts"].append(wa_id)
            if wa_id not in doc["unique"]:
                doc["unique"].append(wa_id)
            self.db.save_json(COUNTERS, doc["date"], doc)

        rec = self._log(status="sent", kind=route, template=(tpl or {}).get("name"), **ctx)
        self._set_result(approval_id, "sent", None)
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
