#!/usr/bin/env python3
"""
Agent -> contact WhatsApp sends: every refusal, both routes, STOP, limits and the audit log.
Run: JWT_SECRET=... python3 -m pytest tests/test_whatsapp_outbound.py
"""
import json
import sys
import uuid
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database.db_service import DatabaseService  # noqa: E402
from app.services import whatsapp_outbound as wo  # noqa: E402
from app.services import whatsapp_service as ws  # noqa: E402

USER = {"user_id": "user_1", "tier": "business", "is_active": True, "account_type": "paid"}
NUMBER = "+62 812-3456-7890"
WA = "6281234567890"
AGENT = "leads_qualifier"
SECRET_TEXT = "harga paket enterprise Rp 99.000.000 rahasia"
TEMPLATES = "followup_utility|id|2;reminder|id|1"


def grant(o, tenant, agent, contact_id, text=None, template=None, status="approved", expires=None, by=None):
    """Store an approval row as if the owner had decided it (without sending)."""
    now = datetime.utcnow()
    row = {
        "approval_id": uuid.uuid4().hex, "user_id": tenant, "agent_type": agent, "contact_id": contact_id,
        "contact_name": "Samuel", "status": status, "text": text, "template": template,
        "message_hash": wo.message_fingerprint(tenant, agent, contact_id, text, template),
        "estimate": {"amount": 356.65}, "created_at": now.isoformat(),
        "expires_at": (expires or now + timedelta(minutes=30)).isoformat(),
        "decided_by": by or tenant, "decided_at": now.isoformat(), "result": None,
    }
    o.db.save_json(wo.APPROVALS, row["approval_id"], row)
    return row["approval_id"]


def send_as(o, tenant, agent, contact_id, text=None, template=None, **kw):
    """send() with a matching, approved approval unless the test passes its own approval_id."""
    if "approval_id" not in kw:
        kw["approval_id"] = grant(o, tenant, agent, contact_id, text, template)
    return o.send(tenant_user_id=tenant, agent_type=agent, contact_id=contact_id, text=text, template=template, **kw)


def make(addon=True, active=True, env=None):
    tmp = tempfile.TemporaryDirectory()
    db = DatabaseService(base_path=tmp.name)
    tg = mock.Mock()
    tg._load_user.return_value = USER
    tg._is_active.return_value = active
    wa = ws.WhatsAppService(db, telegram=tg)
    wa.send_text = mock.Mock(return_value=True)
    wa.send_template = mock.Mock(return_value=True)
    if addon:
        wa.set_addon("user_1", True)
    out = wo.WhatsAppOutbound(wa)
    out.set_agent_enabled("user_1", AGENT, True)
    out._tmp = tmp
    return out


class Base(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict("os.environ", {"WHATSAPP_OUTBOUND_TEMPLATES": TEMPLATES}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.o = make()
        self.contact = self.o.add_contact("user_1", "Samuel", NUMBER, True)

    def send(self, **kw):
        args = dict(tenant_user_id="user_1", agent_type=AGENT, contact_id=self.contact["contact_id"], text="Halo Samuel")
        args.update(kw)
        if "approval_id" not in args:
            args["approval_id"] = grant(self.o, args["tenant_user_id"], args["agent_type"], args["contact_id"], args.get("text"), args.get("template"))
        return self.o.send(**args)

    def open_window(self):
        self.o.on_inbound(WA, "halo")

    def log(self):
        return self.o.db.load_all_json(wo.LOG)


class ContactTest(Base):
    def test_add_needs_the_owners_opt_in_statement(self):
        with self.assertRaises(ValueError):
            self.o.add_contact("user_1", "Dewi", "+62 811 1111 1111", False)

    def test_add_normalizes_the_number_and_records_the_opt_in(self):
        self.assertEqual(self.contact["wa_id"], WA)
        self.assertEqual(self.contact["opt_in"]["source"], "owner_attestation")
        self.assertEqual(self.contact["opt_in"]["attested_by"], "user_1")

    def test_add_rejects_bad_numbers_names_and_duplicates(self):
        for name, number in (("Dewi", "abc"), ("Dewi", "12345"), ("", "+62 811 1111 1111")):
            with self.assertRaises(ValueError):
                self.o.add_contact("user_1", name, number, True)
        with self.assertRaises(FileExistsError):
            self.o.add_contact("user_1", "Samuel again", "62 812 3456 7890", True)

    def test_same_number_can_be_a_contact_of_two_tenants(self):
        other = self.o.add_contact("user_2", "Samuel", NUMBER, True)
        self.assertNotEqual(other["contact_id"], self.contact["contact_id"])
        self.assertEqual(len(self.o._contacts_by_wa_id(WA)), 2)

    def test_per_tenant_contact_cap(self):
        with mock.patch.dict("os.environ", {"WA_OUTBOUND_MAX_CONTACTS": "1"}):
            with self.assertRaises(OverflowError):
                self.o.add_contact("user_1", "Dewi", "+62 811 1111 1111", True)

    def test_delete_is_scoped_to_the_owner_and_cleans_the_index(self):
        cid = self.contact["contact_id"]
        self.assertFalse(self.o.delete_contact("user_2", cid))
        self.assertTrue(self.o.delete_contact("user_1", cid))
        self.assertIsNone(self.o.get_contact(cid))
        self.assertEqual(self.o._contacts_by_wa_id(WA), [])

    def test_a_contact_id_cannot_be_used_to_read_other_files(self):
        self.assertIsNone(self.o.get_contact("../whatsapp_bindings/" + WA))


class RejectionTest(Base):
    def assertRejected(self, out, code):
        self.assertEqual((out["status"], out["code"]), ("rejected", code), out)
        self.o.wa.send_text.assert_not_called()
        self.o.wa.send_template.assert_not_called()

    def test_needs_an_approval(self):
        self.assertRejected(self.send(approval_id=""), wo.APPROVAL_REQUIRED)
        self.assertRejected(self.send(approval_id=None), wo.APPROVAL_REQUIRED)

    def test_inactive_subscription(self):
        o = make(active=False)
        c = o.add_contact("user_1", "S", NUMBER, True)
        out = send_as(o, "user_1", AGENT, c["contact_id"], "x")
        self.assertEqual(out["code"], wo.ACCOUNT_INACTIVE)

    def test_addon_off(self):
        o = make(addon=False)
        c = o.add_contact("user_1", "S", NUMBER, True)
        out = send_as(o, "user_1", AGENT, c["contact_id"], "x")
        self.assertEqual(out["code"], wo.ADDON_OFF)
        o.wa.send_text.assert_not_called()

    def test_agent_is_off_by_default_and_per_agent(self):
        self.assertRejected(self.send(agent_type="customer_service"), wo.AGENT_OFF)
        self.o.set_agent_enabled("user_1", AGENT, False)
        self.assertRejected(self.send(), wo.AGENT_OFF)

    def test_unknown_agent_type_cannot_be_enabled(self):
        with self.assertRaises(ValueError):
            self.o.set_agent_enabled("user_1", "made_up", True)

    def test_unknown_contact_and_other_tenants_contact_look_the_same(self):
        self.assertRejected(self.send(contact_id="f" * 32), wo.UNKNOWN_CONTACT)
        self.assertRejected(self.send(contact_id="not-an-id"), wo.UNKNOWN_CONTACT)
        theirs = self.o.add_contact("user_2", "Budi", "+62 811 1111 1111", True)
        self.assertRejected(self.send(contact_id=theirs["contact_id"]), wo.UNKNOWN_CONTACT)

    def test_contact_without_an_opt_in(self):
        c = self.o.get_contact(self.contact["contact_id"])
        c["opt_in"] = None
        self.o.db.save_json(wo.CONTACTS, c["contact_id"], c)
        self.assertRejected(self.send(), wo.NO_OPT_IN)

    def test_contact_flag_opted_out(self):
        c = self.o.get_contact(self.contact["contact_id"])
        c["opted_out"] = True
        self.o.db.save_json(wo.CONTACTS, c["contact_id"], c)
        self.assertRejected(self.send(), wo.OPTED_OUT)

    def test_number_opted_out_anywhere_blocks_every_tenant_and_a_re_added_contact(self):
        self.o.on_inbound(WA, "STOP")
        self.assertRejected(self.send(), wo.OPTED_OUT)
        self.o.delete_contact("user_1", self.contact["contact_id"])
        again = self.o.add_contact("user_1", "Samuel", NUMBER, True)
        self.assertTrue(again["opted_out"])
        self.assertRejected(self.send(contact_id=again["contact_id"]), wo.OPTED_OUT)

    def test_empty_and_oversized_messages(self):
        self.assertRejected(self.send(text="   "), wo.BAD_MESSAGE)
        self.assertRejected(self.send(text="x" * (ws.MAX_TEXT + 1)), wo.BAD_MESSAGE)

    def test_kill_switch_blocks_everything_until_resumed(self):
        self.open_window()
        self.o.set_paused(True, "quality dropped to Medium")
        self.assertRejected(self.send(), wo.KILL_SWITCH)
        self.o.set_paused(False)
        self.assertEqual(self.send()["status"], "sent")

    def test_daily_message_limit(self):
        self.open_window()
        with mock.patch.dict("os.environ", {"WA_OUTBOUND_MAX_MESSAGES_PER_DAY": "2"}):
            self.assertEqual(self.send()["status"], "sent")
            self.assertEqual(self.send()["status"], "sent")
            self.o.wa.send_text.reset_mock()
            self.assertRejected(self.send(), wo.LIMIT_MESSAGES)

    def test_daily_limit_of_different_contacts_does_not_block_repeats(self):
        other = self.o.add_contact("user_1", "Dewi", "+62 811 1111 1111", True)
        for wa in (WA, "628111111111"):
            self.o.on_inbound(wa, "halo")
        with mock.patch.dict("os.environ", {"WA_OUTBOUND_MAX_CONTACTS_PER_DAY": "1"}):
            self.assertEqual(self.send()["status"], "sent")
            self.assertEqual(self.send()["status"], "sent")  # same person again
            self.o.wa.send_text.reset_mock()
            self.assertRejected(self.send(contact_id=other["contact_id"]), wo.LIMIT_CONTACTS)

    def test_global_quota_is_shared_by_all_tenants(self):
        other_tenant = self.o.add_contact("user_2", "Budi", "+62 811 1111 1111", True)
        self.o.on_inbound("628111111111", "halo")
        self.open_window()
        with mock.patch.dict("os.environ", {"WA_OUTBOUND_TIER_LIMIT": "2"}):  # cap = 60% of 2 -> 1 recipient
            self.assertEqual(self.send()["status"], "sent")
            self.o.wa.send_text.reset_mock()
            self.o.wa.set_addon("user_2", True)
            self.o.set_agent_enabled("user_2", AGENT, True)
            out = send_as(self.o, "user_2", AGENT, other_tenant["contact_id"], "x")
        self.assertRejected(out, wo.LIMIT_GLOBAL)


class RouteTest(Base):
    def test_inside_the_window_sends_the_text(self):
        self.open_window()
        out = self.send(text="Halo Samuel")
        self.assertEqual((out["status"], out["route"]), ("sent", "text"))
        self.o.wa.send_text.assert_called_once_with(WA, "Halo Samuel")
        self.o.wa.send_template.assert_not_called()

    def test_window_closed_without_a_template_is_refused_honestly(self):
        out = self.send()
        self.assertEqual((out["status"], out["code"]), ("rejected", wo.TEMPLATE_UNAVAILABLE))
        self.o.wa.send_text.assert_not_called()

    def test_window_older_than_24h_is_closed(self):
        c = self.o.get_contact(self.contact["contact_id"])
        c["last_inbound_at"] = (datetime.utcnow() - timedelta(hours=24, minutes=1)).isoformat()
        self.o.db.save_json(wo.CONTACTS, c["contact_id"], c)
        self.assertEqual(self.send()["code"], wo.TEMPLATE_UNAVAILABLE)

    def test_window_closed_uses_an_allowed_template(self):
        out = self.send(template={"name": "followup_utility", "language": "id", "params": ["Samuel", " Rabu 10.00 "]})
        self.assertEqual((out["status"], out["route"]), ("sent", "template"))
        self.o.wa.send_template.assert_called_once_with(WA, "followup_utility", "id", ["Samuel", "Rabu 10.00"])
        self.o.wa.send_text.assert_not_called()

    def test_template_off_the_list_wrong_count_or_bad_variables_are_refused(self):
        bad = [
            {"name": "promo_blast", "language": "id", "params": ["x"]},
            {"name": "followup_utility", "language": "en", "params": ["a", "b"]},
            {"name": "followup_utility", "language": "id", "params": ["only one"]},
            {"name": "followup_utility", "language": "id", "params": ["a", "line\nbreak"]},
            {"name": "followup_utility", "language": "id", "params": ["a", ""]},
        ]
        for t in bad:
            out = self.send(template=t)
            self.assertEqual(out["code"], wo.TEMPLATE_UNAVAILABLE, t)
        self.o.wa.send_template.assert_not_called()

    def test_no_allow_list_means_no_template_at_all(self):
        with mock.patch.dict("os.environ", {"WHATSAPP_OUTBOUND_TEMPLATES": ""}):
            out = self.send(template={"name": "followup_utility", "language": "id", "params": ["a", "b"]})
        self.assertEqual(out["code"], wo.TEMPLATE_UNAVAILABLE)

    def test_template_only_request_inside_the_window_sends_the_template(self):
        self.open_window()
        out = self.send(text=None, template={"name": "reminder", "language": "id", "params": ["besok"]})
        self.assertEqual(out["route"], "template")

    def test_a_failed_send_is_reported_and_not_counted(self):
        self.open_window()
        self.o.wa.send_text.return_value = False
        out = self.send()
        self.assertEqual((out["status"], out["code"]), ("failed", wo.SEND_FAILED))
        with mock.patch.dict("os.environ", {"WA_OUTBOUND_MAX_MESSAGES_PER_DAY": "1"}):
            self.o.wa.send_text.return_value = True
            self.assertEqual(self.send()["status"], "sent")  # the failure did not use up the quota


class AuditLogTest(Base):
    def test_every_outcome_is_logged_without_the_message_text(self):
        self.open_window()
        self.send(text=SECRET_TEXT)  # sent
        self.send(text=SECRET_TEXT, approval_id="")  # rejected
        self.o.wa.send_text.return_value = False
        self.send(text=SECRET_TEXT)  # failed
        rows = self.log()
        self.assertEqual(sorted(r["status"] for r in rows), ["failed", "rejected", "sent"])
        self.assertNotIn("rahasia", json.dumps(rows))
        sent = next(r for r in rows if r["status"] == "sent")
        self.assertEqual((sent["user_id"], sent["agent_type"], sent["approved_by"]), ("user_1", AGENT, "user_1"))
        self.assertEqual(len(sent["approval_id"]), 32)


class ApprovalVerificationTest(Base):
    """send() trusts nothing the caller says about approval: it checks our own row."""

    def setUp(self):
        super().setUp()
        self.open_window()
        self.cid = self.contact["contact_id"]

    def assertRejected(self, out, code):
        self.assertEqual((out["status"], out["code"]), ("rejected", code), out)
        self.o.wa.send_text.assert_not_called()
        self.o.wa.send_template.assert_not_called()

    def test_a_made_up_approval_id_is_refused(self):
        self.assertRejected(self.send(approval_id="appr_1"), wo.APPROVAL_INVALID)
        self.assertRejected(self.send(approval_id="f" * 32), wo.APPROVAL_INVALID)
        self.assertRejected(self.send(approval_id="../whatsapp_contacts/" + self.cid), wo.APPROVAL_INVALID)

    def test_another_tenants_approval_is_refused_and_looks_missing(self):
        self.o.add_contact("user_2", "Budi", "+62 811 1111 1111", True)
        theirs = grant(self.o, "user_2", AGENT, self.cid, "Halo Samuel")
        self.assertRejected(self.send(approval_id=theirs), wo.APPROVAL_INVALID)

    def test_wrong_contact(self):
        other = self.o.add_contact("user_1", "Dewi", "+62 811 1111 1111", True)
        aid = grant(self.o, "user_1", AGENT, other["contact_id"], "Halo Samuel")
        self.assertRejected(self.send(approval_id=aid), wo.APPROVAL_CONTACT_MISMATCH)

    def test_wrong_agent(self):
        aid = grant(self.o, "user_1", "customer_service", self.cid, "Halo Samuel")
        self.assertRejected(self.send(approval_id=aid), wo.APPROVAL_CONTACT_MISMATCH)

    def test_an_edited_message_is_refused(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel")
        self.assertRejected(self.send(approval_id=aid, text="Halo Samuel, transfer ke rekening ini"), wo.APPROVAL_CONTENT_MISMATCH)
        self.assertRejected(self.send(approval_id=aid, text="halo samuel"), wo.APPROVAL_CONTENT_MISMATCH)

    def test_text_approved_but_template_sent_is_refused(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel")
        tpl = {"name": "reminder", "language": "id", "params": ["x"]}
        self.assertRejected(self.send(approval_id=aid, template=tpl), wo.APPROVAL_CONTENT_MISMATCH)

    def test_template_variables_are_part_of_the_approval(self):
        tpl = {"name": "reminder", "language": "id", "params": ["besok jam 10"]}
        aid = grant(self.o, "user_1", AGENT, self.cid, None, tpl)
        bad = dict(tpl, params=["besok jam 11"])
        self.assertRejected(self.send(approval_id=aid, text=None, template=bad), wo.APPROVAL_CONTENT_MISMATCH)
        self.assertEqual(self.send(approval_id=aid, text=None, template=tpl)["status"], "sent")

    def test_pending_rejected_and_expired(self):
        for status, code in (("pending", wo.APPROVAL_PENDING), ("rejected", wo.APPROVAL_REJECTED), ("expired", wo.APPROVAL_EXPIRED)):
            aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel", status=status)
            self.assertRejected(self.send(approval_id=aid), code)

    def test_an_approved_row_past_its_deadline_is_expired(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel", expires=datetime.utcnow() - timedelta(seconds=1))
        self.assertRejected(self.send(approval_id=aid), wo.APPROVAL_EXPIRED)
        self.assertEqual(self.o.db.load_json(wo.APPROVALS, aid)["status"], "expired")

    def test_unknown_status_fails_closed(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel", status="whatever")
        self.assertRejected(self.send(approval_id=aid), wo.APPROVAL_INVALID)

    def test_approved_by_from_the_caller_is_ignored(self):
        with self.assertRaises(TypeError):
            self.o.send(tenant_user_id="user_1", agent_type=AGENT, contact_id=self.cid, text="x", approved_by="user_1", approval_id="y")

    def test_single_use_replay_is_refused(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel")
        self.assertEqual(self.send(approval_id=aid)["status"], "sent")
        self.o.wa.send_text.reset_mock()
        self.assertRejected(self.send(approval_id=aid), wo.APPROVAL_USED)

    def test_a_failed_send_still_spends_the_approval(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel")
        self.o.wa.send_text.return_value = False
        self.assertEqual(self.send(approval_id=aid)["status"], "failed")
        self.o.wa.send_text.reset_mock()
        self.o.wa.send_text.return_value = True
        self.assertRejected(self.send(approval_id=aid), wo.APPROVAL_USED)

    def test_a_refusal_before_the_send_does_not_spend_it(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel")
        self.o.set_paused(True, "quality")
        self.assertRejected(self.send(approval_id=aid), wo.KILL_SWITCH)
        self.o.set_paused(False)
        self.assertEqual(self.send(approval_id=aid)["status"], "sent")

    def test_the_marker_is_atomic(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, "Halo Samuel")
        self.assertTrue(self.o._consume(aid))
        self.assertFalse(self.o._consume(aid))

    def test_the_body_is_wiped_once_the_approval_is_spent(self):
        aid = grant(self.o, "user_1", AGENT, self.cid, SECRET_TEXT)
        self.send(approval_id=aid, text=SECRET_TEXT)
        row = self.o.db.load_json(wo.APPROVALS, aid)
        self.assertEqual((row["status"], row["text"], row["result"]["status"]), ("used", None, "sent"))
        self.assertNotIn("rahasia", json.dumps(self.log()))


class ApprovalFlowTest(Base):
    """Create -> owner sees name/message/estimate -> decide -> true result back to the owner."""

    def setUp(self):
        super().setUp()
        self.open_window()
        self.cid = self.contact["contact_id"]
        self.o.wa.list_bindings = mock.Mock(return_value=[{"user_id": "user_1", "agent_type": AGENT, "wa_id": "628999", "last_inbound_at": "x"}])
        self.o.wa.send_to_binding = mock.Mock(return_value=True)

    def create(self, text="Halo Samuel"):
        return self.o.create_approval(tenant_user_id="user_1", agent_type=AGENT, contact_id=self.cid, text=text)

    def test_creating_shows_the_owner_the_name_message_and_cost_but_not_the_number(self):
        out = self.create()
        self.assertEqual(out["status"], "pending")
        prompt = out["owner_prompt"]
        self.assertIn("Samuel", prompt)
        self.assertIn("Halo Samuel", prompt)
        self.assertIn("356.65", prompt)
        self.assertNotIn(WA, prompt)
        self.o.wa.send_to_binding.assert_called_once()
        self.o.wa.send_text.assert_not_called()  # nothing went to the contact
        pub = self.o.public_approval(self.o.get_approval("user_1", out["approval_id"]))
        self.assertNotIn(WA, json.dumps(pub))
        self.assertEqual(pub["contact_name"], "Samuel")

    def test_creating_is_refused_for_unknown_contact_other_tenant_and_agent_off(self):
        other = self.o.add_contact("user_2", "Budi", "+62 811 1111 1111", True)
        for kw, code in (
            (dict(contact_id="f" * 32), wo.UNKNOWN_CONTACT),
            (dict(contact_id=other["contact_id"]), wo.UNKNOWN_CONTACT),
            (dict(agent_type="customer_service"), wo.AGENT_OFF),
            (dict(text="  "), wo.BAD_MESSAGE),
        ):
            args = dict(tenant_user_id="user_1", agent_type=AGENT, contact_id=self.cid, text="x")
            args.update(kw)
            self.assertEqual(self.o.create_approval(**args)["code"], code)

    def test_creating_outside_the_window_without_a_template_is_refused_up_front(self):
        o = make()
        c = o.add_contact("user_1", "Dewi", "+62 811 1111 1111", True)
        out = o.create_approval(tenant_user_id="user_1", agent_type=AGENT, contact_id=c["contact_id"], text="x")
        self.assertEqual(out["code"], wo.TEMPLATE_UNAVAILABLE)

    def test_too_many_pending_cards(self):
        with mock.patch.dict("os.environ", {"WA_OUTBOUND_MAX_PENDING": "2"}):
            self.create("a"); self.create("b")
            self.assertEqual(self.create("c")["code"], wo.TOO_MANY_PENDING)

    def test_approve_sends_and_tells_the_owner_it_was_sent(self):
        aid = self.create()["approval_id"]
        out = self.o.decide("user_1", aid, "approve")
        self.assertEqual(out["status"], "sent")
        self.o.wa.send_text.assert_called_once_with(WA, "Halo Samuel")
        self.assertIn("terkirim", out["reply"])
        self.assertEqual(self.o.wa.send_to_binding.call_args_list[-1].args[1], out["reply"])
        self.assertEqual(self.o.get_approval("user_1", aid)["result"]["status"], "sent")

    def test_approve_twice_sends_once(self):
        aid = self.create()["approval_id"]
        self.o.decide("user_1", aid, "approve")
        again = self.o.decide("user_1", aid, "approve")
        self.assertEqual(again["status"], "rejected")
        self.assertEqual(self.o.wa.send_text.call_count, 1)
        self.assertNotIn("terkirim.", again["reply"])

    def test_reject_sends_nothing_and_says_so(self):
        aid = self.create()["approval_id"]
        out = self.o.decide("user_1", aid, "reject")
        self.assertIn("dibatalkan", out["reply"])
        self.o.wa.send_text.assert_not_called()
        self.assertEqual(self.o.send(tenant_user_id="user_1", agent_type=AGENT, contact_id=self.cid, text="Halo Samuel", approval_id=aid)["code"], wo.APPROVAL_REJECTED)

    def test_only_the_owner_can_decide(self):
        aid = self.create()["approval_id"]
        out = self.o.decide("user_2", aid, "approve")
        self.assertEqual(out["code"], wo.APPROVAL_INVALID)
        self.o.wa.send_text.assert_not_called()
        self.assertEqual(self.o.get_approval("user_1", aid)["status"], "pending")

    def test_approving_after_the_checks_now_fail_reports_not_sent(self):
        aid = self.create()["approval_id"]
        self.o.on_inbound(WA, "STOP")
        out = self.o.decide("user_1", aid, "approve")
        self.assertEqual((out["status"], out["code"]), ("rejected", wo.OPTED_OUT))
        self.assertIn("tidak dikirim", out["reply"])
        self.assertNotIn("terkirim", out["reply"].replace("tidak dikirim", ""))
        self.o.wa.send_text.assert_not_called()
        self.assertEqual(self.o.get_approval("user_1", aid)["status"], "rejected")  # the yes is not left lying around

    def test_a_failed_send_is_reported_as_failed(self):
        aid = self.create()["approval_id"]
        self.o.wa.send_text.return_value = False
        out = self.o.decide("user_1", aid, "approve")
        self.assertEqual(out["status"], "failed")
        self.assertIn("gagal", out["reply"])
        self.assertNotIn("sudah terkirim", out["reply"])

    def test_approving_an_expired_card_is_refused(self):
        aid = self.create()["approval_id"]
        row = self.o.db.load_json(wo.APPROVALS, aid)
        row["expires_at"] = (datetime.utcnow() - timedelta(hours=1)).isoformat()
        self.o.db.save_json(wo.APPROVALS, aid, row)
        out = self.o.decide("user_1", aid, "approve")
        self.assertEqual(out["code"], wo.APPROVAL_EXPIRED)
        self.o.wa.send_text.assert_not_called()

    def test_edit_changes_the_hash_and_needs_a_new_yes(self):
        aid = self.create("Halo Samuel")["approval_id"]
        before = self.o.get_approval("user_1", aid)["message_hash"]
        row = self.o.edit_approval("user_1", aid, "Halo Samuel, besok ya")
        self.assertEqual(row["status"], "pending")
        self.assertNotEqual(row["message_hash"], before)
        self.o.wa.send_text.assert_not_called()
        self.o.decide("user_1", aid, "approve")
        self.o.wa.send_text.assert_called_once_with(WA, "Halo Samuel, besok ya")

    def test_edit_is_owner_only_and_pending_only(self):
        aid = self.create()["approval_id"]
        with self.assertRaises(LookupError):
            self.o.edit_approval("user_2", aid, "x")
        self.o.decide("user_1", aid, "reject")
        with self.assertRaises(LookupError):
            self.o.edit_approval("user_1", aid, "x")

    def test_ya_in_the_owners_chat_approves_the_newest_card(self):
        self.o.wa.tg._get_waiting_pending.return_value = None
        aid = self.create()["approval_id"]
        reply = self.o.try_chat_decision({"user_id": "user_1", "agent_type": AGENT}, "Ya")
        self.assertIn("terkirim", reply)
        self.assertEqual(self.o.get_approval("user_1", aid)["status"], "used")

    def test_batal_in_chat_cancels_and_other_text_is_ignored(self):
        self.o.wa.tg._get_waiting_pending.return_value = None
        aid = self.create()["approval_id"]
        b = {"user_id": "user_1", "agent_type": AGENT}
        self.assertIsNone(self.o.try_chat_decision(b, "tolong kirim juga ke Dewi"))
        self.assertIn("dibatalkan", self.o.try_chat_decision(b, "Batal"))
        self.assertEqual(self.o.get_approval("user_1", aid)["status"], "rejected")
        self.o.wa.send_text.assert_not_called()

    def test_ya_in_chat_does_not_cross_agents_or_tenants(self):
        self.o.wa.tg._get_waiting_pending.return_value = None
        self.create()
        self.assertIsNone(self.o.try_chat_decision({"user_id": "user_1", "agent_type": "customer_service"}, "Ya"))
        self.assertIsNone(self.o.try_chat_decision({"user_id": "user_2", "agent_type": AGENT}, "Ya"))
        self.o.wa.send_text.assert_not_called()

    def test_a_newer_gateway_approval_keeps_the_bare_ya(self):
        aid = self.create()["approval_id"]
        self.o.wa.tg._get_waiting_pending.return_value = {"pending_id": "pa_x", "created_at": "2999-01-01T00:00:00"}
        self.assertIsNone(self.o.try_chat_decision({"user_id": "user_1", "agent_type": AGENT}, "Ya"))
        self.assertEqual(self.o.get_approval("user_1", aid)["status"], "pending")


class ReadEndpointsTest(Base):
    def test_agents_log_and_state_for_the_dashboard(self):
        self.o.set_agent_enabled("user_2", AGENT, True)
        self.assertEqual(self.o.agents_enabled("user_1"), {AGENT: True})
        self.assertEqual(self.o.agents_enabled("nobody"), {})
        self.assertEqual(self.o.pause_state(), {"paused": False, "reason": None, "at": None})
        self.o.set_paused(True, "quality")
        self.assertEqual(self.o.pause_state()["reason"], "quality")

    def test_log_is_own_rows_only_without_text_or_numbers(self):
        self.open_window()
        self.send(text=SECRET_TEXT)
        self.send(text=SECRET_TEXT, approval_id="")
        other = self.o.add_contact("user_2", "Budi", "+62 811 1111 1111", True)
        self.o._log(status="sent", user_id="user_2", agent_type=AGENT, contact_id=other["contact_id"])
        rows = self.o.log_entries("user_1")
        self.assertEqual(sorted(r["status"] for r in rows), ["rejected", "sent"])
        self.assertTrue(all(r["contact_name"] == "Samuel" for r in rows))
        blob = json.dumps(rows)
        self.assertNotIn("rahasia", blob)
        self.assertNotIn(WA, blob)
        self.assertEqual(len(self.o.log_entries("user_1", 1)), 1)

    def test_window_open_follows_the_last_inbound_message(self):
        self.assertFalse(self.o.window_open(self.contact))
        self.open_window()
        self.assertTrue(self.o.window_open(self.o.get_contact(self.contact["contact_id"])))
        old = dict(self.contact, last_inbound_at=(datetime.utcnow() - timedelta(hours=25)).isoformat())
        self.assertFalse(self.o.window_open(old))
        self.assertFalse(self.o.window_open(dict(self.contact, last_inbound_at="garbage")))


class InboundTest(Base):
    def test_a_message_from_a_contact_opens_the_window(self):
        self.assertIsNone(self.o.get_contact(self.contact["contact_id"])["last_inbound_at"])
        self.assertIsNone(self.o.on_inbound(WA, "halo"))
        self.assertIsNotNone(self.o.get_contact(self.contact["contact_id"])["last_inbound_at"])

    def test_stop_in_english_or_indonesian_opts_out_and_confirms(self):
        for word in ("STOP", " berhenti. ", "Unsubscribe", "stop all"):
            o = make()
            c = o.add_contact("user_1", "S", NUMBER, True)
            self.assertEqual(o.on_inbound(WA, word), wo.STOP_REPLY, word)
            self.assertTrue(o.get_contact(c["contact_id"])["opted_out"])

    def test_a_sentence_that_contains_stop_is_not_a_stop(self):
        for text in ("please don't stop the delivery", "stop by tomorrow", "", None):
            self.assertIsNone(self.o.on_inbound(WA, text), text)
        self.assertFalse(self.o.get_contact(self.contact["contact_id"])["opted_out"])

    def test_stop_from_a_stranger_is_remembered_but_not_answered(self):
        self.assertIsNone(self.o.on_inbound("628555000111", "STOP"))
        self.assertIsNotNone(self.o.db.load_json(wo.OPTOUTS, "628555000111"))
        later = self.o.add_contact("user_1", "Late", "+62 855 5000 111", True)
        self.assertTrue(later["opted_out"])

    def test_bad_input_never_raises(self):
        for wa in ("", "abc", None):
            self.assertIsNone(self.o.on_inbound(wa, "STOP"))


class AgentContactsTest(Base):
    def test_lists_id_name_window_and_never_a_number(self):
        r = self.o.agent_contacts("user_1", AGENT)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["contacts"], [{"contact_id": self.contact["contact_id"], "name": "Samuel", "window_open": False, "opted_out": False}])
        self.assertNotIn(WA, json.dumps(r))
        self.assertNotIn("masked_number", json.dumps(r))
        self.assertNotIn("wa_id", json.dumps(r))

    def test_window_open_after_an_inbound_message(self):
        self.open_window()
        self.assertTrue(self.o.agent_contacts("user_1", AGENT)["contacts"][0]["window_open"])

    def test_only_this_tenants_contacts(self):
        self.o.add_contact("user_2", "Budi", "+62 811-1111-2222", True)
        names = [c["name"] for c in self.o.agent_contacts("user_1", AGENT)["contacts"]]
        self.assertEqual(names, ["Samuel"])

    def test_refused_when_the_agent_is_off_or_unknown(self):
        self.o.set_agent_enabled("user_1", AGENT, False)
        self.assertEqual(self.o.agent_contacts("user_1", AGENT)["code"], wo.AGENT_OFF)
        self.assertEqual(self.o.agent_contacts("user_1", "nope")["code"], wo.AGENT_OFF)

    def test_refused_when_the_addon_is_off(self):
        self.o.wa.set_addon("user_1", False)
        r = self.o.agent_contacts("user_1", AGENT)
        self.assertEqual((r["status"], r["code"]), ("rejected", wo.ADDON_OFF))
        self.assertNotIn("contacts", r)

    def test_opted_out_is_flagged(self):
        self.o.on_inbound(WA, "STOP")
        self.assertTrue(self.o.agent_contacts("user_1", AGENT)["contacts"][0]["opted_out"])

    def test_route_needs_the_shared_token(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routes import whatsapp as route

        app = FastAPI()
        app.include_router(route.router)
        c = TestClient(app)
        url = "/api/v1/whatsapp/internal/contacts?tenant_user_id=u&agent_type=" + AGENT
        with mock.patch.dict("os.environ", {"DASHBOARD_AGENT_TURN_TOKEN": "tok"}), mock.patch.object(route, "outbound") as out:
            self.assertEqual(c.get(url).status_code, 403)
            self.assertEqual(c.get(url, headers={"x-agent-turn-token": "bad"}).status_code, 403)
            out.agent_contacts.assert_not_called()
            out.agent_contacts.return_value = {"status": "ok", "contacts": []}
            r = c.get(url, headers={"x-agent-turn-token": "tok"})
            self.assertEqual((r.status_code, r.json()["status"]), (200, "ok"))
            out.agent_contacts.assert_called_once_with("u", AGENT)
            self.assertEqual(c.get("/api/v1/whatsapp/internal/contacts?tenant_user_id=u", headers={"x-agent-turn-token": "tok"}).status_code, 422)


class RouteLayerTest(unittest.TestCase):
    def test_internal_outbound_and_pause_need_the_shared_token(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routes import whatsapp as route

        app = FastAPI()
        app.include_router(route.router)
        c = TestClient(app)
        body = {"tenant_user_id": "u", "agent_type": AGENT, "contact_id": "x", "text": "hi", "approval_id": "x"}
        with mock.patch.dict("os.environ", {"DASHBOARD_AGENT_TURN_TOKEN": "tok"}), mock.patch.object(route, "outbound") as out:
            for path, method, payload in (("/api/v1/whatsapp/internal/outbound", c.post, body), ("/api/v1/whatsapp/internal/outbound/pause", c.put, {"paused": True})):
                self.assertEqual(method(path, json=payload).status_code, 403)
                self.assertEqual(method(path, json=payload, headers={"x-agent-turn-token": "wrong"}).status_code, 403)
            out.send.assert_not_called()
            out.set_paused.assert_not_called()
            out.send.return_value = {"status": "sent"}
            r = c.post("/api/v1/whatsapp/internal/outbound", json=body, headers={"x-agent-turn-token": "tok"})
        self.assertEqual((r.status_code, r.json()), (200, {"status": "sent"}))

    def test_creating_an_approval_needs_the_shared_token_and_decisions_use_the_jwt_user(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routes import whatsapp as route

        app = FastAPI()
        app.include_router(route.router)
        app.dependency_overrides[route.get_current_user_payload] = lambda: {"user_id": "user_1"}
        c = TestClient(app)
        body = {"tenant_user_id": "u", "agent_type": AGENT, "contact_id": "x", "text": "hi"}
        with mock.patch.dict("os.environ", {"DASHBOARD_AGENT_TURN_TOKEN": "tok"}), mock.patch.object(route, "outbound") as out:
            self.assertEqual(c.post("/api/v1/whatsapp/internal/outbound/approvals", json=body).status_code, 403)
            out.create_approval.assert_not_called()
            out.create_approval.return_value = {"status": "pending", "approval_id": "a"}
            r = c.post("/api/v1/whatsapp/internal/outbound/approvals", json=body, headers={"x-agent-turn-token": "tok"})
            self.assertEqual(r.json()["status"], "pending")
            # decision: the approver is the JWT user, whatever the body says
            out.get_approval.return_value = {"approval_id": "a"}
            out.decide.return_value = {"status": "sent", "reply": "ok"}
            r = c.post("/api/v1/whatsapp/outbound/approvals/" + "a" * 32 + "/decision", json={"decision": "approve", "user_id": "user_2"})
            self.assertEqual(r.status_code, 200)
            out.decide.assert_called_once_with("user_1", "a" * 32, "approve")
            self.assertEqual(c.post("/api/v1/whatsapp/outbound/approvals/x/decision", json={"decision": "send_now"}).status_code, 422)

    def test_ya_in_the_chat_reaches_the_card_before_the_agent_does(self):
        o = make()
        wa = o.wa
        wa.chat_decision_hook = mock.Mock(return_value="✅ Pesan ke Samuel sudah terkirim.")
        wa.tg._try_conversational_approval = mock.Mock()
        wa._route = wa.tg._route_to_agent = mock.Mock()
        binding = {"wa_id": WA, "user_id": "user_1", "agent_type": AGENT}
        wa.run_turn(binding, {"text": "Ya", "type": "text"})
        wa.send_text.assert_called_once_with(WA, "✅ Pesan ke Samuel sudah terkirim.")
        wa.tg._try_conversational_approval.assert_not_called()
        wa.tg._route_to_agent.assert_not_called()

    def test_inbound_stop_from_a_contact_is_confirmed_and_still_goes_to_the_crm(self):
        from app.routes import whatsapp as route

        svc = mock.Mock()
        svc.classify_inbound.return_value = {"status": "not_handled", "binding": None, "reply": None}
        with mock.patch.object(route, "whatsapp_service", svc), mock.patch.object(route, "outbound") as out:
            out.on_inbound.return_value = wo.STOP_REPLY
            res = route.inbound(route.InboundMessage(**{"message_id": "m9", "from": WA, "text": "STOP"}), mock.Mock())
        self.assertEqual(res, {"status": "not_handled"})
        svc.send_text.assert_called_once_with(WA, wo.STOP_REPLY)

    def test_inbound_from_an_agent_owner_never_touches_contacts(self):
        from app.routes import whatsapp as route

        svc = mock.Mock()
        svc.classify_inbound.return_value = {"status": "handled", "binding": {"wa_id": WA}, "reply": None}
        with mock.patch.object(route, "whatsapp_service", svc), mock.patch.object(route, "outbound") as out:
            route.inbound(route.InboundMessage(**{"message_id": "m8", "from": WA, "text": "stop"}), mock.Mock())
        out.on_inbound.assert_not_called()

    def test_contacts_are_listed_with_the_number_masked(self):
        from app.routes import whatsapp as route

        contact = {"contact_id": "a" * 32, "name": "Samuel", "wa_id": WA, "opted_out": False, "last_inbound_at": None, "created_at": "t"}
        with mock.patch.object(route, "outbound") as out:
            out.list_contacts.return_value = [contact]
            out.window_open.return_value = False
            res = route.list_contacts({"user_id": "user_1"})["contacts"][0]
        self.assertNotIn("wa_id", res)
        self.assertNotIn(WA, json.dumps(res))
        self.assertTrue(res["masked_number"].endswith("7890"))


if __name__ == "__main__":
    unittest.main()
