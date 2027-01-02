"""ADR-028: a finished run shows up in the agent's chat and survives a stale client save."""

import sys
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.routes.console_conversations as c  # noqa: E402
import app.routes.tenant_scheduled_runs as s  # noqa: E402

NOW = datetime(2027, 1, 4, 1, 0, tzinfo=timezone.utc)
OWNER = ("owner-1", "leads_qualifier", "Lunch ideas")


def _report(status="ok", **over):
    return s.RunReportRequest(run_id=uuid.uuid4(), status=status, started_at=NOW, finished_at=NOW, **over)


class PostToChatTests(unittest.TestCase):
    def test_result_is_posted_as_the_agent(self):
        with patch.object(s, "post_automation_message") as post:
            body = _report(summary="Five places")
            s._post_to_chat(OWNER, body)
        user_id, agent_type, message, title = post.call_args.args
        self.assertEqual((user_id, agent_type, title), OWNER)
        self.assertEqual(message["id"], f"automation-{body.run_id}")
        self.assertIn("Five places", message["content"])

    def test_a_failed_run_does_not_show_the_raw_error(self):
        with patch.object(s, "post_automation_message") as post:
            s._post_to_chat(OWNER, _report("failed", error="stack trace"))
        self.assertNotIn("stack trace", post.call_args.args[2]["content"])

    def test_a_chat_failure_is_swallowed(self):
        with patch.object(s, "post_automation_message", side_effect=RuntimeError("db down")):
            s._post_to_chat(OWNER, _report())


class KeepServerMessagesTests(unittest.TestCase):
    def test_a_stale_copy_does_not_drop_the_result(self):
        stored = [{"id": "a", "startedAt": 1}, {"id": "automation-1", "startedAt": 2}]
        incoming = [{"id": "a", "startedAt": 1}, {"id": "b", "startedAt": 3}]
        self.assertEqual([m["id"] for m in c._keep_server_messages(stored, incoming)], ["a", "automation-1", "b"])

    def test_nothing_is_duplicated_or_brought_back_for_ordinary_messages(self):
        stored = [{"id": "gone"}, {"id": "automation-1"}]
        incoming = [{"id": "automation-1"}]
        self.assertEqual(c._keep_server_messages(stored, incoming), incoming)


if __name__ == "__main__":
    unittest.main()
