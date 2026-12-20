#!/usr/bin/env python3
"""
Agent -> contact WhatsApp sends: every refusal, both routes, STOP, limits and the audit log.
Run: JWT_SECRET=... python3 -m pytest tests/test_whatsapp_outbound.py
"""
import json
import sys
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
APPROVED = {"approved_by": "user_1", "approval_id": "appr_1"}
SECRET_TEXT = "harga paket enterprise Rp 99.000.000 rahasia"
TEMPLATES = "followup_utility|id|2;reminder|id|1"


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
        args = dict(tenant_user_id="user_1", agent_type=AGENT, contact_id=self.contact["contact_id"], text="Halo Samuel", **APPROVED)
        args.update(kw)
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
        self.assertRejected(self.send(approved_by=None), wo.APPROVAL_REQUIRED)
        self.assertRejected(self.send(approval_id=""), wo.APPROVAL_REQUIRED)

    def test_inactive_subscription(self):
        o = make(active=False)
        c = o.add_contact("user_1", "S", NUMBER, True)
        out = o.send(tenant_user_id="user_1", agent_type=AGENT, contact_id=c["contact_id"], text="x", **APPROVED)
        self.assertEqual(out["code"], wo.ACCOUNT_INACTIVE)

    def test_addon_off(self):
        o = make(addon=False)
        c = o.add_contact("user_1", "S", NUMBER, True)
        out = o.send(tenant_user_id="user_1", agent_type=AGENT, contact_id=c["contact_id"], text="x", **APPROVED)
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
            out = self.o.send(tenant_user_id="user_2", agent_type=AGENT, contact_id=other_tenant["contact_id"], text="x", **APPROVED)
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
        self.send(text=SECRET_TEXT, approved_by=None)  # rejected
        self.o.wa.send_text.return_value = False
        self.send(text=SECRET_TEXT)  # failed
        rows = self.log()
        self.assertEqual(sorted(r["status"] for r in rows), ["failed", "rejected", "sent"])
        self.assertNotIn("rahasia", json.dumps(rows))
        sent = next(r for r in rows if r["status"] == "sent")
        self.assertEqual((sent["user_id"], sent["agent_type"], sent["approved_by"], sent["approval_id"]), ("user_1", AGENT, "user_1", "appr_1"))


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


class RouteLayerTest(unittest.TestCase):
    def test_internal_outbound_and_pause_need_the_shared_token(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routes import whatsapp as route

        app = FastAPI()
        app.include_router(route.router)
        c = TestClient(app)
        body = {"tenant_user_id": "u", "agent_type": AGENT, "contact_id": "x", "text": "hi", **APPROVED}
        with mock.patch.dict("os.environ", {"DASHBOARD_AGENT_TURN_TOKEN": "tok"}), mock.patch.object(route, "outbound") as out:
            for path, method, payload in (("/api/v1/whatsapp/internal/outbound", c.post, body), ("/api/v1/whatsapp/internal/outbound/pause", c.put, {"paused": True})):
                self.assertEqual(method(path, json=payload).status_code, 403)
                self.assertEqual(method(path, json=payload, headers={"x-agent-turn-token": "wrong"}).status_code, 403)
            out.send.assert_not_called()
            out.set_paused.assert_not_called()
            out.send.return_value = {"status": "sent"}
            r = c.post("/api/v1/whatsapp/internal/outbound", json=body, headers={"x-agent-turn-token": "tok"})
        self.assertEqual((r.status_code, r.json()), (200, {"status": "sent"}))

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
            res = route.list_contacts({"user_id": "user_1"})["contacts"][0]
        self.assertNotIn("wa_id", res)
        self.assertNotIn(WA, json.dumps(res))
        self.assertTrue(res["masked_number"].endswith("7890"))


if __name__ == "__main__":
    unittest.main()
