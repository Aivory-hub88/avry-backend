#!/usr/bin/env python3
"""
Console history sync rules against a real Postgres. Skipped unless
CONSOLE_SYNC_TEST_DATABASE_URL points at a throwaway database (the
product.console_conversations table there is dropped and recreated).

    CONSOLE_SYNC_TEST_DATABASE_URL=postgresql://… python -m unittest discover -s tests -p test_console_conversations_db.py
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

DB = os.getenv("CONSOLE_SYNC_TEST_DATABASE_URL")
A = {"user_id": "user-a"}
B = {"user_id": "user-b"}


@unittest.skipUnless(DB, "CONSOLE_SYNC_TEST_DATABASE_URL not set")
class ConsoleSync(unittest.TestCase):
    def setUp(self):
        import psycopg2

        from app.routes import console_conversations as cc

        self.cc = cc
        for patcher in (patch.dict(os.environ, {"DATABASE_URL": DB}), patch.object(cc, "_schema_ready", False)):
            patcher.start()
            self.addCleanup(patcher.stop)
        with psycopg2.connect(DB) as conn, conn.cursor() as cur:
            # The table as it was before deleted_at, with one thread in it.
            cur.execute("CREATE SCHEMA IF NOT EXISTS product; DROP TABLE IF EXISTS product.console_conversations")
            cur.execute(cc._SCHEMA_SQL)
            cur.execute("ALTER TABLE product.console_conversations DROP COLUMN deleted_at")
            cur.execute(
                "INSERT INTO product.console_conversations VALUES "
                "('user-a', 'old', 'Old', NULL, '[{\"id\": \"1\"}]', 5, 10)"
            )

    def save(self, sid, texts, updated, base=None, user=A):
        body = self.cc.UpsertConversationRequest(
            title="T", messages=[{"id": t} for t in texts], createdAt=1, updatedAt=updated, baseUpdatedAt=base
        )
        return self.cc.upsert_conversation(sid, body, user)

    def listed(self, user=A):
        data = self.cc.list_conversations(user)
        return {c["id"]: [m["id"] for m in c["messages"]] for c in data["conversations"]}, data["deletedIds"]

    def test_existing_threads_survive_the_new_column(self):
        self.assertEqual(self.listed(), ({"old": ["1"]}, []))

    def test_a_save_based_on_the_current_version_wins(self):
        v1 = self.save("s", ["a"], 100, base=0)["updatedAt"]
        self.assertEqual(v1, 100)
        # A device whose clock is behind still moves the version forward.
        v2 = self.save("s", ["a", "b"], 50, base=v1)
        self.assertEqual((v2["ok"], v2["updatedAt"]), (True, 101))

    def test_a_save_based_on_an_old_version_changes_nothing(self):
        v1 = self.save("s", ["a"], 100, base=0)["updatedAt"]
        self.save("s", ["a", "phone"], 200, base=v1)
        late = self.save("s", ["a", "laptop"], 300, base=v1)
        self.assertEqual((late["ok"], late["reason"]), (False, "conflict"))
        self.assertEqual([m["id"] for m in late["conversation"]["messages"]], ["a", "phone"])
        self.assertEqual(self.listed()[0]["s"], ["a", "phone"])

    def test_clients_without_a_version_cannot_write_older_data(self):
        self.save("s", ["a", "b"], 200)
        self.assertFalse(self.save("s", ["a"], 100)["ok"])
        self.assertTrue(self.save("s", ["a", "b", "c"], 300)["ok"])
        self.assertEqual(self.listed()[0]["s"], ["a", "b", "c"])

    def test_a_deleted_thread_stays_deleted_and_keeps_no_content(self):
        version = self.save("s", ["a"], 100, base=0)["updatedAt"]
        self.cc.delete_conversation("s", A)
        self.cc.delete_conversation("s", A)
        for base in (None, 0, version):
            self.assertEqual(self.save("s", ["a"], 10**15, base=base)["reason"], "deleted")
        self.assertEqual(self.listed(), ({"old": ["1"]}, ["s"]))
        with self.cc._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT title, messages FROM product.console_conversations WHERE session_id = 's'")
            self.assertEqual(cur.fetchone(), ("", []))

    def test_users_do_not_affect_each_other(self):
        self.save("s", ["a"], 100, base=0)
        self.cc.delete_conversation("s", B)
        self.assertEqual(self.listed()[0]["s"], ["a"])
        self.assertEqual(self.listed(B), ({}, ["s"]))

    def test_only_one_of_two_simultaneous_saves_wins(self):
        version = self.save("s", ["a"], 100, base=0)["updatedAt"]
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda n: self.save("s", ["a", str(n)], 200 + n, base=version)["ok"], range(8)))
        self.assertEqual(results.count(True), 1)


if __name__ == "__main__":
    unittest.main()
