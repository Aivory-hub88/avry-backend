"""Console history sync: every query is limited to the signed-in user."""

import json
import unittest
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import console_conversations as cc
from app.routes.agent_actions import get_current_user_payload

URL = "/api/v1/console/conversations"


class ConsoleConversationsTest(unittest.TestCase):
    def setUp(self):
        self.cur = MagicMock()
        self.cur.fetchall.return_value = []
        conn = MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = self.cur
        for patcher in (patch.object(cc, "_connect", return_value=conn), patch.object(cc, "_schema_ready", True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def client(self, user_id="user-a"):
        app = FastAPI()
        app.include_router(cc.router)
        if user_id:
            app.dependency_overrides[get_current_user_payload] = lambda: {"user_id": user_id}
        return TestClient(app)

    def last_query(self):
        return self.cur.execute.call_args.args

    def test_signed_out_is_refused(self):
        client = self.client(None)
        self.assertEqual(client.get(URL).status_code, 401)
        self.assertEqual(client.put(f"{URL}/s1", json={"createdAt": 1, "updatedAt": 1}).status_code, 401)
        self.assertEqual(client.delete(f"{URL}/s1").status_code, 401)
        self.cur.execute.assert_not_called()

    def test_list_is_limited_to_the_caller(self):
        self.cur.fetchall.side_effect = [[("s1", "Hi", "leads_qualifier", [{"role": "user"}], 1, 2)], [("s0",)]]
        body = self.client().get(URL).json()
        for call in self.cur.execute.call_args_list:
            self.assertIn("WHERE user_id = %s", call.args[0])
            self.assertEqual(call.args[1], ("user-a",))
        self.assertEqual(body["deletedIds"], ["s0"])
        self.assertEqual(body["conversations"], [{
            "id": "s1", "title": "Hi", "agentType": "leads_qualifier",
            "messages": [{"role": "user"}], "createdAt": 1, "updatedAt": 2,
        }])

    def test_delete_is_limited_to_the_caller(self):
        self.assertEqual(self.client().delete(f"{URL}/s1").status_code, 200)
        _, params = self.last_query()
        self.assertEqual(params[:2], ("user-a", "s1"))

    def test_saving_keeps_100_messages_without_large_attachments(self):
        messages = [{"role": "user", "n": n} for n in range(120)]
        messages[-1].update(isStreaming=True, attachments=[
            {"name": "big", "content": "x" * 5000}, {"name": "small", "content": "x"},
        ])
        self.cur.fetchone.return_value = (2,)
        resp = self.client().put(f"{URL}/s1", json={"messages": messages, "createdAt": 1, "updatedAt": 2})
        self.assertEqual(resp.status_code, 200)
        _, params = self.last_query()
        self.assertEqual(params[:2], ("user-a", "s1"))
        saved = json.loads(params[4])
        self.assertEqual((len(saved), saved[0]["n"]), (100, 20))
        self.assertEqual(saved[-1]["attachments"], [{"name": "big"}, {"name": "small", "content": "x"}])
        self.assertNotIn("isStreaming", saved[-1])

    def test_a_bad_session_id_is_refused(self):
        self.assertEqual(self.client().delete(f"{URL}/a%20b").status_code, 400)
        self.cur.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
