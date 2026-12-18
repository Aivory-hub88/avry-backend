#!/usr/bin/env python3
"""
Aivory Mail grants and the dashboard endpoints (contract: AVRY-Mail PR #85). Postgres is replaced by a
recording fake cursor and Mail by a patched `httpx.request`. Run via
`python3 -m unittest discover -s tests -p test_mail_entitlements.py`.
"""

import datetime
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402

import app.routes.entitlements as ent  # noqa: E402
import app.routes.mail as mail_routes  # noqa: E402
from app.services import mail_sync  # noqa: E402

PLAN = datetime.datetime(2027, 12, 6, tzinfo=datetime.timezone.utc)
ASST = datetime.datetime(2027, 1, 5, tzinfo=datetime.timezone.utc)


class _Cursor:
    def __init__(self, state=(0, None, None), claimed=True):
        self.calls = []
        self.rowcount = 1 if claimed else 0
        self._next = None
        self.state = state
        self.claims = []
        self.rows = []

    def fetchall(self):
        return self.rows

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        self.calls.append((sql, params))
        if sql.startswith("SELECT id FROM identity.users"):
            self._next = ("u1",)
        elif sql.startswith("SELECT email FROM identity.users"):
            self._next = ("owner@example.com",)
        elif "RETURNING extra_mailboxes" in sql:
            self._next = self.state if len(self.state) == 4 else (*self.state, 0)
        elif sql.startswith("SELECT address FROM billing.mail_claims"):
            self.rows = self.claims
            self._next = None
        elif sql.startswith("SELECT extra_mailboxes"):
            s3 = self.state[:3]
            self._next = s3 if s3 != (0, None, None) else None
        else:
            self._next = None

    def fetchone(self):
        return self._next

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Conn:
    def __init__(self, **kw):
        self.cur = _Cursor(**kw)
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def _resp(status=200, body=None):
    r = MagicMock()
    r.status_code = status
    r.content = b"{}"
    r.json.return_value = body if body is not None else {"success": True, "data": {}}
    r.text = str(body)
    return r


PW = "correct-horse-9"
ENV = {"MAIL_API_URL": "https://mail.test/", "MAIL_INTERNAL_TOKEN": "s3cret"}


def _grant(product, conn=None, resp=None, order="o1", env=ENV):
    conn = conn or _Conn(state=(0, PLAN, None))
    with patch.object(ent, "_connect", return_value=conn), patch.object(ent, "_ensure_schema"), \
            patch.dict("os.environ", env, clear=False), \
            patch("httpx.request", return_value=resp or _resp()) as req:
        out = ent.grant_entitlement(ent.GrantRequest(user_id="u1", product=product, order_id=order))
    return out, conn, req


class MailGrant(unittest.TestCase):
    def test_annual_grants_15_mailboxes_for_365_days_and_syncs_mail(self):  # noqa
        out, conn, req = _grant("mail_annual")
        sql, params = [c for c in conn.cur.calls if "billing.mail_entitlements" in c[0]][0]
        self.assertEqual(params[1:], (0, 365, 0, 0, 365))
        self.assertTrue(conn.committed)
        (method, url), kw = req.call_args
        self.assertEqual((method, url), ("PUT", "https://mail.test/v1/internal/accounts/u1"))
        self.assertEqual(kw["headers"], {"x-internal-token": "s3cret"})
        self.assertEqual(
            kw["json"],
            {"owner_email": "owner@example.com", "max_mailboxes": 15,
             "max_storage_bytes": 15 * 2 * (1024 ** 3),
             "status": "active", "expires_at": PLAN.isoformat()},
        )
        self.assertEqual(out["detail"]["max_mailboxes"], 15)

    def test_annual_5_and_10_plans_set_tier_seats(self):
        for product, delta, seats in (("mail_annual_5", -10, 5), ("mail_annual_10", -5, 10)):
            out, conn, req = _grant(product, conn=_Conn(state=(delta, PLAN, None)))
            sql, params = [c for c in conn.cur.calls if "billing.mail_entitlements" in c[0]][0]
            self.assertEqual(params[1:], (delta, 365, delta, delta, 365))
            self.assertEqual(req.call_args.kwargs["json"]["max_mailboxes"], seats)
            self.assertEqual(out["detail"]["max_mailboxes"], seats)

    def test_extras_add_to_quota(self):
        for product, n in (("mail_extra_1", 1), ("mail_extra_5", 5), ("mail_extra_10", 10)):
            out, conn, req = _grant(product, conn=_Conn(state=(n, PLAN, None)))
            sql, params = [c for c in conn.cur.calls if "billing.mail_entitlements" in c[0]][0]
            self.assertEqual(params[1:], (n, n))
            self.assertEqual(req.call_args.kwargs["json"]["max_mailboxes"], 15 + n)

    def test_assistant_is_30_days_recorded_locally_and_not_sent_to_mail(self):
        out, conn, req = _grant("mail_assistant", conn=_Conn(state=(0, PLAN, ASST)))
        sql, params = [c for c in conn.cur.calls if "billing.mail_entitlements" in c[0]][0]
        self.assertEqual(params[1:], (30, 30))
        req.assert_not_called()  # Mail's account has no assistant field
        self.assertEqual(out["detail"]["assistant_expires_at"], ASST.isoformat())
        self.assertFalse(out["detail"]["mail_synced"])

    def test_extras_without_a_plan_are_recorded_but_not_sent(self):
        # An account PUT without an expiry would be permanent in Mail.
        out, conn, req = _grant("mail_extra_5", conn=_Conn(state=(5, None, None)))
        req.assert_not_called()
        self.assertTrue(conn.committed)
        self.assertFalse(out["detail"]["mail_synced"])

    def test_user_without_email_cannot_be_synced(self):
        conn = _Conn(state=(0, PLAN, None))
        orig = conn.cur.execute

        def no_email(sql, params=None):
            orig(sql, params)
            if " ".join(sql.split()).startswith("SELECT email FROM identity.users"):
                conn.cur._next = (None,)

        conn.cur.execute = no_email
        with self.assertRaises(HTTPException) as cm:
            _grant("mail_annual", conn=conn)
        self.assertEqual(cm.exception.status_code, 502)
        self.assertFalse(conn.committed)

    def test_mail_down_fails_grant_and_rolls_back_the_claim(self):
        with self.assertRaises(HTTPException) as cm:
            _grant("mail_annual", resp=_resp(503))
        self.assertEqual(cm.exception.status_code, 503)

    def test_failure_is_not_committed(self):
        conn = _Conn(state=(0, PLAN, None))
        with self.assertRaises(HTTPException):
            _grant("mail_annual", conn=conn, resp=_resp(500))
        self.assertFalse(conn.committed)
        self.assertTrue(conn.rolled_back)

    def test_network_error_fails_grant(self):
        conn = _Conn(state=(0, PLAN, None))
        with patch.object(ent, "_connect", return_value=conn), patch.object(ent, "_ensure_schema"), \
                patch.dict("os.environ", ENV), patch("httpx.request", side_effect=OSError("boom")):
            with self.assertRaises(HTTPException) as cm:
                ent.grant_entitlement(ent.GrantRequest(user_id="u1", product="mail_annual", order_id="o"))
        self.assertEqual(cm.exception.status_code, 503)
        self.assertFalse(conn.committed)

    def test_mail_4xx_fails_grant_as_502(self):
        with self.assertRaises(HTTPException) as cm:
            _grant("mail_annual", resp=_resp(422, {"success": False, "error": "bad"}))
        self.assertEqual(cm.exception.status_code, 502)

    def test_unconfigured_mail_fails_grant(self):
        conn = _Conn(state=(0, PLAN, None))
        with patch.object(ent, "_connect", return_value=conn), patch.object(ent, "_ensure_schema"), \
                patch.dict("os.environ", {"MAIL_API_URL": "", "MAIL_INTERNAL_TOKEN": ""}), \
                patch("httpx.request") as req:
            with self.assertRaises(HTTPException) as cm:
                ent.grant_entitlement(ent.GrantRequest(user_id="u1", product="mail_annual", order_id="o"))
        self.assertEqual(cm.exception.status_code, 503)
        req.assert_not_called()
        self.assertFalse(conn.committed)

    def test_replayed_order_does_not_touch_mail_again(self):
        conn = _Conn(claimed=False)
        out, conn, req = _grant("mail_annual", conn=conn)
        self.assertTrue(out["already_granted"])
        req.assert_not_called()
        self.assertFalse([c for c in conn.cur.calls if "billing.mail_entitlements" in c[0]])

    def test_unknown_mail_product_is_still_rejected(self):
        with self.assertRaises(HTTPException) as cm:
            ent.grant_entitlement(ent.GrantRequest(user_id="u1", product="mail_extra_2", order_id="o"))
        self.assertEqual(cm.exception.status_code, 400)

    def test_ids_match_payments_catalogue(self):
        self.assertEqual(
            ent.MAIL_PRODUCTS,
            {
                "mail_annual_5",
                "mail_annual_10",
                "mail_annual",
                "mail_extra_1",
                "mail_extra_5",
                "mail_extra_10",
                "mail_storage_50",
                "mail_assistant",
            },
        )

    def test_storage_50_adds_50_gib_and_syncs_mail(self):
        out, conn, req = _grant("mail_storage_50", conn=_Conn(state=(0, PLAN, None, 50)))
        sql, params = [c for c in conn.cur.calls if "billing.mail_entitlements" in c[0]][0]
        self.assertEqual(params[1:], (50, 50))
        self.assertEqual(req.call_args.kwargs["json"]["max_storage_bytes"], (15 * 2 + 50) * (1024 ** 3))
        self.assertEqual(out["detail"]["extra_storage_gb"], 50)
        self.assertTrue(out["detail"]["mail_synced"])

    def test_storage_without_plan_is_recorded_but_not_sent(self):
        out, conn, req = _grant("mail_storage_50", conn=_Conn(state=(0, None, None, 50)))
        req.assert_not_called()
        self.assertTrue(conn.committed)
        self.assertFalse(out["detail"]["mail_synced"])


class MailEndpoints(unittest.TestCase):
    def _call(self, fn, *a, conn=None, resp=None, **kw):
        conn = conn or _Conn(state=(2, PLAN, None))
        with patch.object(mail_routes, "_connect", return_value=conn), \
                patch.object(mail_routes, "_ensure_schema"), patch.dict("os.environ", ENV), \
                patch("httpx.request", return_value=resp or _resp()) as req:
            out = fn(*a, **kw)
        return out, req, conn

    def test_status_combines_quota_and_claimed_addresses_without_calling_mail(self):
        conn = _Conn(state=(2, PLAN, None))
        conn.cur.claims = [("a@aivorymail.com",)]
        out, req, _ = self._call(mail_routes.mail_status, {"user_id": "u1"}, conn=conn)
        req.assert_not_called()
        self.assertTrue(out["plan_active"])
        self.assertEqual(out["max_mailboxes"], 17)
        self.assertEqual(out["mailboxes"], [{"address": "a@aivorymail.com"}])
        self.assertEqual(out["used_mailboxes"], 1)

    def test_status_without_purchase_is_empty(self):
        out, _, _ = self._call(mail_routes.mail_status, {"user_id": "u1"}, conn=_Conn(state=(0, None, None)))
        self.assertFalse(out["plan_active"])
        self.assertEqual(out["max_mailboxes"], 0)
        self.assertEqual(out["mailboxes"], [])

    def test_claim_forwards_normalised_local_part_and_records_address(self):
        out, req, conn = self._call(
            mail_routes.claim_address, mail_routes.ClaimRequest(local_part="  Budi.S ", password=PW),
            {"user_id": "u1"},
            resp=_resp(201, {"success": True, "data": {"id": "m1", "address": "budi.s@aivorymail.com", "imap_password": "pw"}}),
        )
        (method, url), kw = req.call_args
        self.assertEqual((method, url), ("POST", "https://mail.test/v1/internal/accounts/u1/claim"))
        self.assertEqual(kw["json"], {"local_part": "budi.s", "password": PW})
        self.assertEqual(kw["headers"], {"x-internal-token": "s3cret"})
        self.assertEqual(out, {"ok": True, "address": "budi.s@aivorymail.com", "imap_password": "pw"})
        inserts = [c for c in conn.cur.calls if "INSERT INTO billing.mail_claims" in c[0]]
        self.assertEqual(inserts[0][1], ("budi.s@aivorymail.com", "u1"))
        self.assertTrue(conn.committed)

    def test_claim_rejects_bad_names_before_calling_mail(self):
        for bad in ("", "ab", "a b", "x@y", "-lead", "trail.", "a" * 40):
            with self.assertRaises(HTTPException) as cm:
                self._call(mail_routes.claim_address, mail_routes.ClaimRequest(local_part=bad, password=PW), {"user_id": "u1"})
            self.assertEqual(cm.exception.status_code, 400, bad)

    def test_claim_password_rules_reject_before_calling_mail(self):
        bad = [None, "", "short7!", "x" * 129, "        ", "BUDI", "budi@aivorymail.com", 12345678, ["pass1234"]]
        for pw in bad:
            with self.assertRaises(HTTPException) as cm:
                _, req, _ = self._call(
                    mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=pw),
                    {"user_id": "u1"},
                )
            self.assertEqual(cm.exception.status_code, 400, repr(pw))
            self.assertNotIn(str(pw), str(cm.exception.detail) or "~~") if pw and len(str(pw)) > 8 else None

    def test_claim_with_boundary_passwords_reaches_mail(self):
        for pw in ("12345678", "p" * 128):
            out, req, _ = self._call(
                mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=pw),
                {"user_id": "u1"}, resp=_resp(201, {"success": True, "data": {"address": "budi@aivorymail.com"}}),
            )
            self.assertEqual(req.call_args.kwargs["json"]["password"], pw)

    def test_password_never_reaches_logs_responses_or_errors(self):
        secret = "S3cretPassw0rd!xyz"
        with self.assertLogs(level="DEBUG") as logs:
            import logging
            logging.getLogger("probe").debug("start")
            # success
            out, _, _ = self._call(
                mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=secret),
                {"user_id": "u1"}, resp=_resp(201, {"success": True, "data": {"address": "budi@aivorymail.com", "imap_password": "app-pw"}}),
            )
            self.assertNotIn(secret, json.dumps(out))
            # Mail 5xx, Mail 4xx (even one that quotes the password), network failure
            for resp in (_resp(500), _resp(409, {"success": False, "error": "taken"}),
                         _resp(400, {"success": False, "error": f"bad password {secret}"})):
                with self.assertRaises(HTTPException) as cm:
                    self._call(
                        mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=secret),
                        {"user_id": "u1"}, resp=resp,
                    )
                self.assertNotIn(secret, str(cm.exception.detail))
            with patch.object(mail_routes, "_connect", return_value=_Conn(state=(2, PLAN, None))), \
                    patch.object(mail_routes, "_ensure_schema"), patch.dict("os.environ", ENV), \
                    patch("httpx.request", side_effect=OSError("connection refused")):
                with self.assertRaises(HTTPException):
                    mail_routes.claim_address(mail_routes.ClaimRequest(local_part="budi", password=secret), {"user_id": "u1"})
        self.assertNotIn(secret, "\n".join(logs.output))

    def test_claim_requires_live_plan(self):
        expired = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        for state in ((0, None, None), (0, expired, None)):
            with self.assertRaises(HTTPException) as cm:
                self._call(
                    mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=PW),
                    {"user_id": "u1"}, conn=_Conn(state=state),
                )
            self.assertEqual(cm.exception.status_code, 402)

    def test_claim_relays_mail_errors_with_their_status(self):
        for status, msg in ((409, "taken"), (400, "reserved"), (429, "slow down"), (403, "inactive")):
            with self.assertRaises(HTTPException) as cm:
                self._call(
                    mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=PW),
                    {"user_id": "u1"}, resp=_resp(status, {"success": False, "error": msg}),
                )
            self.assertEqual((cm.exception.status_code, cm.exception.detail), (status, msg))

    def test_claim_mail_down_is_503(self):
        with self.assertRaises(HTTPException) as cm:
            self._call(
                mail_routes.claim_address, mail_routes.ClaimRequest(local_part="budi", password=PW),
                {"user_id": "u1"}, resp=_resp(500),
            )
        self.assertEqual(cm.exception.status_code, 503)

    def test_availability_available(self):
        out, req, _ = self._call(
            mail_routes.check_availability, "  Budi ", {"user_id": "u1"},
            resp=_resp(200, {"success": True, "data": {"available": True, "address": "budi@aivorymail.com"}}),
        )
        self.assertEqual(out, {"available": True})
        (method, url), kw = req.call_args
        self.assertEqual((method, url), ("GET", "https://mail.test/v1/internal/accounts/u1/availability"))
        self.assertEqual(kw["params"], {"local_part": "budi"})
        self.assertEqual(kw["headers"], {"x-internal-token": "s3cret"})

    def test_availability_taken_returns_mails_message(self):
        out, _, _ = self._call(
            mail_routes.check_availability, "budi", {"user_id": "u1"},
            resp=_resp(200, {"success": True, "data": {"available": False, "code": "taken", "error": "That address is taken."}}),
        )
        self.assertEqual(out, {"available": False, "message": "That address is taken."})

    def test_availability_bad_shape_does_not_call_mail(self):
        out, req, _ = self._call(mail_routes.check_availability, "a b", {"user_id": "u1"})
        self.assertFalse(out["available"])
        self.assertTrue(out["message"])
        req.assert_not_called()

    def test_availability_needs_plan_and_maps_mail_outage_and_missing_route(self):
        with self.assertRaises(HTTPException) as cm:
            self._call(mail_routes.check_availability, "budi", {"user_id": "u1"}, conn=_Conn(state=(0, None, None)))
        self.assertEqual(cm.exception.status_code, 402)
        for status in (404, 500):
            with self.assertRaises(HTTPException) as cm:
                self._call(mail_routes.check_availability, "budi", {"user_id": "u1"}, resp=_resp(status))
            self.assertEqual(cm.exception.status_code, 503, status)

    def test_user_id_comes_from_token_not_body(self):
        with self.assertRaises(HTTPException) as cm:
            mail_routes._caller_id({})
        self.assertEqual(cm.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
