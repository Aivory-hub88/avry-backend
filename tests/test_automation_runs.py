#!/usr/bin/env python3
"""
Unit tests for the ADR-028 run history in app/routes/tenant_scheduled_runs.py.
Postgres is faked; these check ownership, validation and the SQL that is sent.

Run from the avry-backend root:
    JWT_SECRET=x python3 -m unittest tests.test_automation_runs
"""

import sys
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402

import app.routes.tenant_scheduled_runs as s  # noqa: E402

SCHEDULE = uuid.uuid4()
RUN = uuid.uuid4()
NOW = datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc)


class _Cursor:
    rowcount = 1

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))

    def fetchone(self):
        return self.conn.one.pop(0) if self.conn.one else None

    def fetchall(self):
        return self.conn.many.pop(0) if self.conn.many else []


class _Conn:
    def __init__(self, one=None, many=None):
        self.executed, self.commits = [], 0
        self.one, self.many = list(one or []), list(many or [])

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass


def _report(**over):
    body = {"run_id": RUN, "status": "ok", "started_at": NOW}
    body.update(over)
    return s.RunReportRequest(**body)


def _patched(conn):
    return patch.multiple(s, _connect=lambda: conn, _ensure_schema=lambda c: None)


class RecordRunTests(unittest.TestCase):
    def test_owner_comes_from_the_schedule_row(self):
        conn = _Conn(one=[("owner-1", "customer_service", "Daily recap", [], "text")])
        with _patched(conn):
            s.internal_record_run(SCHEDULE, _report(summary="done"))
        sql, params = conn.executed[1]
        self.assertIn("INSERT INTO product.automation_runs", sql)
        self.assertIn("r.status = 'running'", sql)
        self.assertEqual(params[2:4], ("owner-1", "customer_service"))
        self.assertEqual(conn.commits, 1)

    def test_unknown_or_deleted_schedule_is_404_and_writes_nothing(self):
        conn = _Conn()
        with _patched(conn), self.assertRaises(HTTPException) as ctx:
            s.internal_record_run(SCHEDULE, _report())
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(conn.executed), 1)
        self.assertEqual(conn.commits, 0)

    def test_long_output_is_truncated_and_nul_removed(self):
        body = _report(summary="a\x00" + "b" * 10_000)
        self.assertEqual(len(body.summary), s._MAX_SUMMARY_LEN)
        self.assertNotIn("\x00", body.summary)

    def test_status_is_an_allowlist(self):
        for status in ("lapsed", "waiting_approval", "success"):
            with self.assertRaises(ValidationError):
                _report(status=status)


class ListRunsTests(unittest.TestCase):
    def test_another_users_schedule_is_404(self):
        conn = _Conn()
        with _patched(conn), self.assertRaises(HTTPException) as ctx:
            s.list_runs(SCHEDULE, limit=20, user={"user_id": "intruder"})
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(conn.executed[0][1], (str(SCHEDULE), "intruder"))
        self.assertEqual(len(conn.executed), 1)

    def test_rows_are_returned_as_json_friendly_dicts(self):
        row = (RUN, "ok", "done", None, None, NOW, NOW)
        conn = _Conn(one=[(1,)], many=[[row]])
        with _patched(conn):
            out = s.list_runs(SCHEDULE, limit=20, user={"user_id": "owner-1"})
        self.assertEqual(out["runs"][0]["id"], str(RUN))
        self.assertEqual(out["runs"][0]["started_at"], NOW.isoformat())


if __name__ == "__main__":
    unittest.main()
