#!/usr/bin/env python3
"""
Mail grants against a real Postgres (the SQL is the risky part). Skipped unless
MAIL_ENTITLEMENTS_TEST_DATABASE_URL points at a scratch database; it DROPS the
identity and billing schemas there. Mail itself is patched.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DB = os.getenv("MAIL_ENTITLEMENTS_TEST_DATABASE_URL")
ENV = {"MAIL_API_URL": "https://mail.test", "MAIL_INTERNAL_TOKEN": "t"}


def _ok(status=200):
    r = MagicMock()
    r.status_code = status
    r.content = b"{}"
    r.json.return_value = {}
    return r


@unittest.skipUnless(DB, "MAIL_ENTITLEMENTS_TEST_DATABASE_URL not set")
class MailGrantDb(unittest.TestCase):
    def setUp(self):
        import psycopg2

        os.environ["DATABASE_URL"] = DB
        conn = psycopg2.connect(DB)
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS identity CASCADE; DROP SCHEMA IF EXISTS billing CASCADE")
            cur.execute("CREATE SCHEMA identity")
            cur.execute(
                "CREATE TABLE identity.users (id TEXT PRIMARY KEY, email TEXT, account_type TEXT, "
                "is_superadmin BOOLEAN DEFAULT false, updated_at TIMESTAMPTZ)"
            )
            cur.execute("INSERT INTO identity.users (id, email, account_type) VALUES ('u1','a@b.c','free')")
        conn.commit()
        conn.close()
        self.psycopg2 = psycopg2

    def _grant(self, product, order, status=200):
        from app.routes import entitlements as ent
        from fastapi import HTTPException

        with patch.dict("os.environ", ENV), patch("httpx.request", return_value=_ok(status)) as req:
            try:
                out = ent.grant_entitlement(ent.GrantRequest(user_id="u1", product=product, order_id=order))
            except HTTPException as e:
                return e, req
        return out, req

    def _row(self):
        conn = self.psycopg2.connect(DB)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT extra_mailboxes, plan_expires_at > now() + interval '364 days', "
                "assistant_expires_at IS NOT NULL FROM billing.mail_entitlements WHERE user_id='u1'"
            )
            r = cur.fetchone()
        conn.close()
        return r

    def _grants(self):
        conn = self.psycopg2.connect(DB)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM billing.entitlement_grants")
            n = cur.fetchone()[0]
        conn.close()
        return n

    def test_full_purchase_flow_and_idempotency(self):
        out, req = self._grant("mail_annual", "o1")
        self.assertEqual(out["detail"]["max_mailboxes"], 15)
        self.assertEqual(self._row(), (0, True, False))

        out, _ = self._grant("mail_extra_5", "o2")
        self.assertEqual(out["detail"]["max_mailboxes"], 20)
        self.assertTrue(out["detail"]["mail_synced"])
        out, _ = self._grant("mail_extra_1", "o3")
        self.assertEqual(out["detail"]["max_mailboxes"], 21)

        # Replayed notifications neither stack extras nor re-call Mail.
        out, req = self._grant("mail_extra_5", "o2")
        self.assertTrue(out["already_granted"])
        req.assert_not_called()
        self.assertEqual(self._row()[0], 6)

        out, _ = self._grant("mail_assistant", "o4")
        self.assertEqual(self._row(), (6, True, True))
        self.assertEqual(self._grants(), 4)

    def test_extras_before_plan_do_not_call_mail_then_go_out_with_the_plan(self):
        out, req = self._grant("mail_extra_5", "o1")
        req.assert_not_called()
        self.assertEqual(self._row(), (5, None, False))
        out, req = self._grant("mail_annual", "o2")
        self.assertEqual(req.call_args.kwargs["json"]["max_mailboxes"], 20)

    def test_renewal_extends_from_expiry_not_from_now(self):
        self._grant("mail_annual", "o1")
        self._grant("mail_annual", "o2")
        conn = self.psycopg2.connect(DB)
        with conn.cursor() as cur:
            cur.execute("SELECT plan_expires_at > now() + interval '729 days' FROM billing.mail_entitlements")
            self.assertTrue(cur.fetchone()[0])
        conn.close()

    def test_mail_failure_commits_nothing_and_retry_succeeds(self):
        err, _ = self._grant("mail_annual", "o1", status=503)
        self.assertEqual(err.status_code, 503)
        self.assertEqual(self._grants(), 0)
        self.assertIsNone(self._row())

        out, _ = self._grant("mail_annual", "o1")  # payments' retry
        self.assertFalse(out["already_granted"])
        self.assertEqual(self._row(), (0, True, False))
        self.assertEqual(self._grants(), 1)


if __name__ == "__main__":
    unittest.main()
