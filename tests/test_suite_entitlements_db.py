#!/usr/bin/env python3
"""
Aivory Suite plans against a real Postgres (the SQL converts the days that are
left). Skipped unless MAIL_ENTITLEMENTS_TEST_DATABASE_URL points at a scratch
database; it DROPS the identity and billing schemas there. Suite is patched.
"""

import datetime
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DB = os.getenv("MAIL_ENTITLEMENTS_TEST_DATABASE_URL")
ENV = {"SUITE_API_URL": "https://suite.test/", "SUITE_INTERNAL_TOKEN": "t"}


@unittest.skipUnless(DB, "MAIL_ENTITLEMENTS_TEST_DATABASE_URL not set")
class SuiteGrantDb(unittest.TestCase):
    def setUp(self):
        os.environ["DATABASE_URL"] = DB
        self._sql("DROP SCHEMA IF EXISTS identity CASCADE; DROP SCHEMA IF EXISTS billing CASCADE;"
                  "CREATE SCHEMA identity;"
                  "CREATE TABLE identity.users (id TEXT PRIMARY KEY, email TEXT, account_type TEXT, updated_at TIMESTAMPTZ);"
                  "INSERT INTO identity.users VALUES ('u1','a@b.c','free'), ('u2',NULL,'free')")

    def _sql(self, sql):
        import psycopg2

        conn = psycopg2.connect(DB)
        try:
            with conn, conn.cursor() as cur:
                cur.execute(sql)
                return cur.fetchall() if cur.description else None
        finally:
            conn.close()

    def _grant(self, product, order, status=204, user="u1", env=ENV):
        from fastapi import HTTPException

        from app.routes import entitlements as ent

        with patch.dict("os.environ", env), patch("httpx.request", return_value=MagicMock(status_code=status, text="")) as req:
            try:
                return ent.grant_entitlement(ent.GrantRequest(user_id=user, product=product, order_id=order)), req
            except HTTPException as e:
                return e.status_code, req

    def _days_left(self):
        return round(float(self._sql("SELECT extract(epoch FROM expires_at - now()) / 86400 FROM billing.suite_entitlements")[0][0]), 2)

    def test_purchase_reaches_suite_once(self):
        out, req = self._grant("suite_10", "o1")
        self.assertEqual(out["detail"]["seats"], 10)
        self.assertEqual(req.call_args.args, ("PUT", "https://suite.test/api/v1/suite/internal/plans/u1"))
        self.assertEqual(req.call_args.kwargs["headers"], {"x-internal-token": "t"})
        sent = req.call_args.kwargs["json"]
        self.assertEqual((sent["owner_email"], sent["seats"]), ("a@b.c", 10))
        ends = datetime.datetime.fromisoformat(out["detail"]["expires_at"])
        self.assertEqual(sent["expires_at"], int(ends.timestamp()))
        self.assertEqual(self._days_left(), 31)

        out, req = self._grant("suite_10", "o1")
        self.assertTrue(out["already_granted"])
        req.assert_not_called()
        self.assertEqual(self._days_left(), 31)
        # It is a plan of its own: the account's tier is untouched.
        self.assertEqual(self._sql("SELECT account_type FROM identity.users WHERE id='u1'"), [("free",)])

    def test_renewing_adds_a_month(self):
        self._grant("suite_5", "o1")
        self._grant("suite_5", "o2")
        self.assertEqual(self._days_left(), 62)

    def test_changing_size_keeps_the_value_of_the_days_left(self):
        self._grant("suite_5", "o1")
        out, _ = self._grant("suite_15", "o2")
        self.assertEqual(out["detail"]["seats"], 15)
        self.assertAlmostEqual(self._days_left(), 31 + 31 * 10 / 29, places=1)
        out, _ = self._grant("suite_5", "o3")
        self.assertEqual(out["detail"]["seats"], 5)
        self.assertAlmostEqual(self._days_left(), 31 + (31 + 31 * 10 / 29) * 2.9, places=1)

    def test_a_lapsed_plan_starts_from_today(self):
        self._grant("suite_5", "o1")
        self._sql("UPDATE billing.suite_entitlements SET expires_at = now() - interval '40 days'")
        self._grant("suite_10", "o2")
        self.assertEqual(self._days_left(), 31)

    def test_failures_commit_nothing(self):
        for status, env, answer in ((503, ENV, 503), (400, ENV, 502), (204, {"SUITE_API_URL": ""}, 503)):
            self.assertEqual(self._grant("suite_5", "o1", status=status, env=env)[0], answer)
        self.assertEqual(self._grant("suite_5", "o1", user="u2")[0], 502)
        self.assertEqual(self._sql("SELECT count(*) FROM billing.entitlement_grants"), [(0,)])
        self.assertEqual(self._sql("SELECT count(*) FROM billing.suite_entitlements"), [(0,)])
        self.assertFalse(self._grant("suite_5", "o1")[0]["already_granted"])


if __name__ == "__main__":
    unittest.main()
