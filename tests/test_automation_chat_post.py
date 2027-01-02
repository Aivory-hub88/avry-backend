"""ADR-028: a finished run shows up in the agent's chat and survives a stale client save."""

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError  # noqa: E402

import app.routes.console_conversations as c  # noqa: E402
import app.routes.tenant_scheduled_runs as s  # noqa: E402
import app.services.automation_delivery as d  # noqa: E402

TABLE = "Here:\n| Place | Note |\n|---|---|\n| A | =HYPERLINK(1) |\n\nDone"


def _deliver(**over):
    args = dict(user_id="u1", agent_type="leads_qualifier", name="Lunch", run_id="r1", text="Five places",
                at=1, channels=[], medium="text", ok=True)
    args.update(over)
    with patch.object(d.pg_service, "get_user_by_id", AsyncMock(return_value={"email": "a@example.test"})), \
            patch.object(c, "post_automation_message") as post:
        asyncio.run(d.deliver(**args))
    return post.call_args.args[2]


class DeliverTests(unittest.TestCase):
    def test_result_is_posted_as_the_agent(self):
        message = _deliver()
        self.assertEqual(message["id"], "automation-r1")
        self.assertIn("Five places", message["content"])

    def test_each_named_channel_is_tried_and_a_failure_is_said(self):
        with patch.object(d, "_send_telegram", return_value=None) as tg, \
                patch.object(d, "_send_whatsapp", side_effect=RuntimeError("boom")), \
                patch.object(d, "_send_email", AsyncMock(return_value=None)) as mail:
            message = _deliver(channels=["telegram", "whatsapp", "email"])
        tg.assert_called_once()
        mail.assert_awaited_once()
        self.assertIn("Not sent to WhatsApp", message["content"])
        self.assertNotIn("boom", message["content"])

    def test_a_file_link_is_added_and_a_failed_file_still_delivers_the_text(self):
        with patch.object(d, "_make_file", return_value={"format": "pdf", "download_url": "https://x/y"}):
            self.assertIn("https://x/y", _deliver(medium="document")["content"])
        with patch.object(d, "_make_file", side_effect=RuntimeError("no plan")):
            content = _deliver(medium="document")["content"]
        self.assertIn("Five places", content)
        self.assertIn("file was not created", content)

    def test_a_failed_run_makes_no_file(self):
        with patch.object(d, "_make_file") as make:
            _deliver(ok=False, medium="sheet")
        make.assert_not_called()


class FilePayloadTests(unittest.TestCase):
    def test_a_table_becomes_cells_and_never_a_formula(self):
        cells = d.sheet_payload(TABLE)["tabs"][0]["cells"]
        self.assertEqual((cells["A1"], cells["A2"], cells["B2"]), ("Place", "A", " =HYPERLINK(1)"))
        self.assertNotIn("A3", cells)

    def test_paper_keeps_the_table_between_the_text(self):
        kinds = [b["kind"] for b in d.paper_payload("T", TABLE)["blocks"]]
        self.assertEqual(kinds, ["heading", "paragraph", "table", "paragraph"])


class ScheduleFieldTests(unittest.TestCase):
    def test_unknown_channel_or_medium_is_refused(self):
        base = dict(agent_type="leads_qualifier", name="n", prompt="p", cron_expression="0 9 * * *", timezone="UTC")
        for bad in ({"channels": ["sms"]}, {"medium": "video"}):
            with self.assertRaises(ValidationError):
                s.CreateScheduledRunRequest(**base, **bad)

    def test_only_the_scheduler_copy_of_the_prompt_gets_the_note(self):
        row = ("id", "u1", "leads_qualifier", "n", "p", "0 9 * * *", "UTC", True, "active", ["email"], "sheet")
        prompt = s._internal_row_to_dict(row)["prompt"]
        self.assertIn("markdown table", prompt)
        self.assertIn("Do not send it yourself", prompt)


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
