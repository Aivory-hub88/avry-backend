#!/usr/bin/env python3
"""
Cerveau-only agent types must resolve to engine='cerveau' everywhere: with no
row, with a stale 'legacy' row, on the rows we write, and at every engine gate.
Postgres is replaced by a tiny fake connection (no real database).
"""

import asyncio
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi import HTTPException, UploadFile  # noqa: E402

import app.routes.agent_profiles as ap  # noqa: E402
import app.routes.tenant_mcp_servers as mcp  # noqa: E402
import app.routes.tenant_scheduled_runs as runs  # noqa: E402

FORCED = ["marketing_content", "deep_researcher", "data_analyst", "operations_inventory"]
OTHER = "customer_service"
USER = {"user_id": "u1"}


class FakeConn:
    """Answers fetchone() with `row` and records every statement."""

    def __init__(self, row=None):
        self.row = row
        self.executed = []

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        return self.row

    def commit(self):
        pass

    def close(self):
        pass


def _row(engine):
    return (*[None] * len(ap._COLUMNS), engine, None)  # columns, engine, updated_at


class WithFakeDb(unittest.TestCase):
    def use_db(self, row=None) -> FakeConn:
        conn = FakeConn(row)
        for p in (patch.object(ap, "_connect", return_value=conn), patch.object(ap, "_schema_ready", True)):
            p.start()
            self.addCleanup(p.stop)
        return conn


class Resolver(unittest.TestCase):
    def test_forced_types_exist_in_roster(self):
        self.assertEqual(ap.CERVEAU_ONLY_AGENT_TYPES, set(FORCED))
        self.assertLessEqual(ap.CERVEAU_ONLY_AGENT_TYPES, ap.AGENT_TYPES)

    def test_forced_types_ignore_stored_value(self):
        for agent_type in FORCED:
            for stored in (None, "legacy", "cerveau"):
                with self.subTest(agent_type=agent_type, stored=stored):
                    self.assertEqual(ap.effective_engine(agent_type, stored), "cerveau")

    def test_other_types_keep_stored_value(self):
        self.assertEqual(ap.effective_engine(OTHER), "legacy")
        self.assertEqual(ap.effective_engine(OTHER, "legacy"), "legacy")
        self.assertEqual(ap.effective_engine(OTHER, "cerveau"), "cerveau")


class Gates(WithFakeDb):
    GATES = (mcp._require_cerveau_engine, runs._require_cerveau_engine)

    def test_forced_types_pass_without_row_or_with_legacy_row(self):
        for row in (None, _row("legacy")):
            self.use_db(row)
            for gate in self.GATES:
                for agent_type in FORCED:
                    with self.subTest(row=row, gate=gate.__module__, agent_type=agent_type):
                        gate("u1", agent_type)  # no raise

    def test_other_types_still_blocked_on_legacy(self):
        for row in (None, _row("legacy")):
            self.use_db(row)
            for gate in self.GATES:
                with self.subTest(row=row, gate=gate.__module__):
                    with self.assertRaises(HTTPException) as ctx:
                        gate("u1", OTHER)
                    self.assertEqual(ctx.exception.status_code, 403)

    def test_internal_endpoint_reports_cerveau_without_row(self):
        self.use_db(None)
        profile = ap.internal_get("u1", "deep_researcher")["profile"]
        self.assertEqual(profile, {"engine": "cerveau", "agent_name": "Nara"})


class KnowledgeUpload(WithFakeDb):
    def upload(self, agent_type):
        file = UploadFile(file=io.BytesIO(b"hello knowledge"), filename="faq.txt")
        with patch.object(ap.cerveau_memory, "ingest_document", return_value=(1, False)) as ingest:
            return asyncio.run(ap.upload_knowledge_document(agent_type, file, USER)), ingest

    def test_forced_type_without_row_goes_to_cerveau_memory(self):
        self.use_db(None)
        result, ingest = self.upload("data_analyst")
        self.assertTrue(result["ingested"])
        ingest.assert_called_once()

    def test_other_type_without_row_stays_on_knowledge_field(self):
        self.use_db(None)
        result, ingest = self.upload(OTHER)
        self.assertFalse(result["ingested"])
        ingest.assert_not_called()


class Upsert(WithFakeDb):
    def saved(self, agent_type, row=None) -> dict:
        conn = self.use_db(row)
        ap.upsert_profile(agent_type, ap.ProfileUpdate(tone="warm"), USER)
        sql, params = conn.executed[-1]
        cols = [c.strip() for c in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
        record = dict(zip(cols, params))  # updated_at is now(), not a param
        record["_sql"] = sql
        return record

    def test_new_row_for_forced_type_is_cerveau_and_named(self):
        for agent_type in FORCED:
            with self.subTest(agent_type=agent_type):
                record = self.saved(agent_type)
                self.assertEqual(record["engine"], "cerveau")
                self.assertEqual(record["agent_name"], ap.AGENT_DEFAULT_NAMES[agent_type])
                self.assertEqual(record["tone"], "warm")
                self.assertIn("engine = EXCLUDED.engine", record["_sql"])

    def test_other_types_never_write_engine(self):
        for row in (None, ("cerveau",)):
            with self.subTest(row=row):
                record = self.saved(OTHER, row)
                self.assertNotIn("engine", record)
                self.assertEqual(record["agent_name"], "Teo" if row else None)


if __name__ == "__main__":
    unittest.main()
