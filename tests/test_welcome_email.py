"""Welcome emails: what they carry, and that they never block sign-up."""
import asyncio
import unittest
from email import message_from_bytes
from unittest import mock

from app.services import email_service, welcome_email


class WelcomeEmailTest(unittest.TestCase):
    def _sent(self, coro):
        out = {}

        async def fake_send(message, **_):
            out["message"] = message_from_bytes(bytes(message))

        with mock.patch.object(email_service.settings, "smtp_host", "smtp.test"), \
                mock.patch("aiosmtplib.send", fake_send):
            asyncio.run(coro)
        return out["message"]

    def _parts(self, message):
        return {p.get_content_type(): p for p in message.walk()}

    def test_account_welcome_carries_logo_and_reply_to(self):
        msg = self._sent(welcome_email.send_account_welcome("budi@example.com"))
        self.assertEqual(msg["To"], "budi@example.com")
        self.assertEqual(msg["Reply-To"], "hello@aivory.uk")
        parts = self._parts(msg)
        self.assertEqual(parts["image/png"]["Content-ID"], "<logo>")
        self.assertEqual(parts["image/png"].get_filename(), "logo.png")
        html = parts["text/html"].get_payload(decode=True).decode()
        self.assertIn("cid:logo", html)
        self.assertIn("https://aivory.uk/free-diagnostic", html)

    def test_mailbox_welcome_shows_address_and_expiry(self):
        msg = self._sent(welcome_email.send_mailbox_welcome(
            "budi@example.com", "budi@aivorymail.com", "2027-12-07T10:00:00+00:00"))
        self.assertIn("budi@aivorymail.com", msg["Subject"])
        html = self._parts(msg)["text/html"].get_payload(decode=True).decode()
        self.assertIn("07.12.2027", html)
        self.assertIn("https://mail.aivory.uk/inbox", html)

    def test_narrow_screens_do_not_split_words(self):
        _, html, _ = welcome_email.mail("hello@aivorymail.com", "07.12.2026", "07.12.2027")
        self.assertIn("hello@<wbr>aivorymail.com", html)
        self.assertIn("white-space:nowrap", html)
        self.assertNotIn("break-all", html)

    def test_user_values_are_escaped(self):
        _, html, _ = welcome_email.aivory('"><script>@x.co', "07.12.2026")
        self.assertNotIn("<script>", html)

    def test_a_failure_is_swallowed(self):
        with mock.patch.object(welcome_email, "aivory", side_effect=RuntimeError("boom")):
            asyncio.run(welcome_email.send_account_welcome("budi@example.com"))


if __name__ == "__main__":
    unittest.main()
