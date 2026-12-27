"""Passkey service tests with a software authenticator (ES256, 'none' attestation)."""
import asyncio
import hashlib
import json
import os
import struct
import unittest
from unittest import mock

os.environ.setdefault("JWT_SECRET", "test-secret-for-passkey-tests-0123456789abcdef")

import cbor2
import httpx
import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from webauthn.helpers import (
    bytes_to_base64url,
    decode_credential_public_key,
    decoded_public_key_to_cryptography,
)

from app.services import passkey_service as ps
from app.services.token_kinds import is_access_payload, is_refresh_payload

ORIGIN = "https://aivory.uk"
RP = "aivory.uk"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeAuthenticator:
    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(32)
        self.count = 0

    def _client_data(self, typ, challenge_b64, origin):
        return json.dumps({"type": typ, "challenge": challenge_b64, "origin": origin}).encode()

    def register(self, options, origin=ORIGIN):
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        auth = (hashlib.sha256(RP.encode()).digest() + bytes([0x45]) + struct.pack(">I", 0)
                + bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose)
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        cid = bytes_to_base64url(self.cred_id)
        return {
            "id": cid, "rawId": cid, "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(self._client_data("webauthn.create", options["challenge"], origin)),
                "attestationObject": bytes_to_base64url(att),
                "transports": ["internal"],
            },
        }

    def assert_(self, options, origin=ORIGIN):
        self.count += 1
        auth = hashlib.sha256(RP.encode()).digest() + bytes([0x05]) + struct.pack(">I", self.count)
        cd = self._client_data("webauthn.get", options["challenge"], origin)
        sig = self.key.sign(auth + hashlib.sha256(cd).digest(), ec.ECDSA(hashes.SHA256()))
        cid = bytes_to_base64url(self.cred_id)
        return {
            "id": cid, "rawId": cid, "type": "public-key",
            "response": {
                "clientDataJSON": bytes_to_base64url(cd),
                "authenticatorData": bytes_to_base64url(auth),
                "signature": bytes_to_base64url(sig),
            },
        }


class FakePg:
    def __init__(self, user):
        self.user = user
        self.rows = {}
        self.used = set()

    async def list_passkeys(self, user_id):
        return [r for r in self.rows.values() if r["user_id"] == user_id]

    async def insert_passkey(self, user_id, credential_id, public_key, sign_count, transports, name):
        self.rows[credential_id] = dict(user_id=user_id, credential_id=credential_id, public_key=public_key,
                                        sign_count=sign_count, transports=transports, name=name)

    async def get_passkey(self, credential_id):
        return self.rows.get(credential_id)

    async def redeem_passkey_challenge(self, jti, expires_at):
        if jti in self.used:
            return False
        self.used.add(jti)
        return True

    async def touch_passkey(self, credential_id, sign_count):
        if credential_id in self.rows:  # an UPDATE, so nothing happens for a passkey that lives in Mail
            self.rows[credential_id]["sign_count"] = sign_count

    async def get_confirmed_user(self, email):
        u = self.user
        return u if u and u["email"] == email and u.get("email_verified_at") and u["is_active"] else None

    async def get_user_by_id(self, user_id):
        return self.user if self.user and self.user["id"] == user_id else None


USER = {"id": "user_1", "email": "a@example.com", "full_name": "A", "is_active": True}


class PasskeyServiceTest(unittest.TestCase):
    def setUp(self):
        self.pg = FakePg(dict(USER))
        p = mock.patch.object(ps, "pg", self.pg)
        p.start()
        self.addCleanup(p.stop)
        self.auth = FakeAuthenticator()

    def _register(self):
        opts = _run(ps.registration_options(USER))
        cred = self.auth.register(opts["options"])
        _run(ps.verify_registration(USER, opts["challenge_token"], cred, "Laptop"))

    def test_register_then_login_returns_the_owner(self):
        self._register()
        self.assertEqual(len(self.pg.rows), 1)
        opts = ps.login_options()
        user = _run(ps.verify_login(opts["challenge_token"], self.auth.assert_(opts["options"])))
        self.assertEqual(user["user_id"], "user_1")
        self.assertEqual(self.pg.rows[bytes_to_base64url(self.auth.cred_id)]["sign_count"], 1)

    def test_wrong_origin_is_rejected(self):
        opts = _run(ps.registration_options(USER))
        cred = self.auth.register(opts["options"], origin="https://evil.example")
        with self.assertRaises(ps.PasskeyError):
            _run(ps.verify_registration(USER, opts["challenge_token"], cred, "x"))
        self.assertEqual(self.pg.rows, {})

    def test_a_passkey_from_the_main_site_works_on_the_partner_site_only(self):
        self._register()
        opts = ps.login_options()
        partner = self.auth.assert_(opts["options"], origin="https://partner.aivory.uk")
        self.assertEqual(_run(ps.verify_login(opts["challenge_token"], partner))["user_id"], "user_1")
        # Being a subdomain is not enough: each origin is listed by name.
        opts = ps.login_options()
        other = self.auth.assert_(opts["options"], origin="https://other.aivory.uk")
        with self.assertRaises(ps.PasskeyError):
            _run(ps.verify_login(opts["challenge_token"], other))

    def test_replayed_assertion_is_rejected(self):
        self._register()
        opts = ps.login_options()
        assertion = self.auth.assert_(opts["options"])
        _run(ps.verify_login(opts["challenge_token"], assertion))
        opts2 = ps.login_options()
        with self.assertRaises(ps.PasskeyError):
            # same counter value as last time: cloned authenticator signal
            self.auth.count -= 1
            _run(ps.verify_login(opts2["challenge_token"], self.auth.assert_(opts2["options"])))

    def test_challenge_cannot_cross_purposes_or_users(self):
        opts = ps.login_options()
        with self.assertRaises(ps.PasskeyError):
            _run(ps._open_challenge(opts["challenge_token"], "register", "user_1"))
        reg = _run(ps.registration_options(USER))
        with self.assertRaises(ps.PasskeyError):
            _run(ps._open_challenge(reg["challenge_token"], "register", "someone_else"))

    def test_a_challenge_works_once(self):
        self._register()
        opts = ps.login_options()
        assertion = self.auth.assert_(opts["options"])
        _run(ps.verify_login(opts["challenge_token"], assertion))
        # Same token and same signed assertion, sent again (a captured request).
        with self.assertRaisesRegex(ps.PasskeyError, "already used"):
            _run(ps.verify_login(opts["challenge_token"], assertion))

    def test_a_registration_challenge_works_once(self):
        opts = _run(ps.registration_options(USER))
        cred = self.auth.register(opts["options"])
        _run(ps.verify_registration(USER, opts["challenge_token"], cred, "Laptop"))
        with self.assertRaisesRegex(ps.PasskeyError, "already used"):
            _run(ps.verify_registration(USER, opts["challenge_token"], cred, "Laptop"))
        self.assertEqual(len(self.pg.rows), 1)

    def test_unknown_credential_is_rejected(self):
        opts = ps.login_options()
        with self.assertRaises(ps.PasskeyError):
            _run(ps.verify_login(opts["challenge_token"], self.auth.assert_(opts["options"])))

    def test_challenge_token_is_never_a_session_token(self):
        token = ps.login_options()["challenge_token"]
        payload = jwt.decode(token, ps.JWT_SECRET, algorithms=["HS256"])
        self.assertFalse(is_access_payload(payload))
        self.assertFalse(is_refresh_payload(payload))

    def test_inactive_user_cannot_log_in(self):
        self._register()
        self.pg.user["is_active"] = False
        opts = ps.login_options()
        with self.assertRaises(ps.PasskeyError):
            _run(ps.verify_login(opts["challenge_token"], self.auth.assert_(opts["options"])))


class MailPasskeyTest(PasskeyServiceTest):
    """A passkey made in Aivory Mail, used on aivory.uk. Also runs every test above with Mail switched on."""

    def setUp(self):
        super().setUp()
        self.pg.user["email_verified_at"] = "2026-12-01"
        self.mail = {}  # credential id -> what Mail knows
        self.status = None
        self.asked = []

        def answer(request):
            self.asked.append(request)
            if request.headers.get("x-internal-token") != "mail-token":
                return httpx.Response(401)
            found = self.mail.get(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(self.status or (200 if found else 404), json={"success": bool(found), "data": found})

        client = httpx.AsyncClient
        for p in (
            mock.patch.object(ps.httpx, "AsyncClient", lambda **k: client(transport=httpx.MockTransport(answer), **k)),
            mock.patch.dict(os.environ, {"MAIL_API_URL": "http://mail", "MAIL_INTERNAL_TOKEN": "mail-token"}),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _in_mail(self, email="a@example.com", key=None):
        nums = (key or self.auth.key).public_key().public_numbers()
        b = lambda n: bytes_to_base64url(n.to_bytes(32, "big"))
        self.mail[bytes_to_base64url(self.auth.cred_id)] = {"email": email, "passkey": {"cred": {
            "cred_id": bytes_to_base64url(self.auth.cred_id), "counter": 0,
            "cred": {"type_": "ES256", "key": {"EC_EC2": {"curve": "SECP256R1", "x": b(nums.x), "y": b(nums.y)}}}}}}

    def _login(self, origin=ORIGIN):
        opts = ps.login_options()
        return _run(ps.verify_login(opts["challenge_token"], self.auth.assert_(opts["options"], origin=origin)))

    def _refused(self, words="not recognised", **kw):
        with self.assertRaisesRegex(ps.PasskeyError, words):
            self._login(**kw)

    def test_it_signs_in_and_is_not_copied(self):
        self._in_mail()
        self.assertEqual(self._login()["user_id"], "user_1")
        self.assertEqual(self.pg.rows, {})
        self.mail.clear()  # removed in Mail
        self._refused()

    def test_the_signature_must_fit_the_key_mail_has(self):
        self._in_mail(key=ec.generate_private_key(ec.SECP256R1()))
        self._refused("could not be verified")

    def test_wrong_site_is_refused(self):
        self._in_mail()
        self._refused("could not be verified", origin="https://mail.aivory.uk")

    def test_only_a_confirmed_active_account_with_the_same_address(self):
        self._in_mail(email="b@example.com")
        self._refused()
        self._in_mail()
        self.pg.user["email_verified_at"] = None
        self._refused()
        self.pg.user.update(email_verified_at="2026-12-01", is_active=False)
        self._refused()

    def test_mail_down_is_said_and_odd_ids_never_reach_it(self):
        self._in_mail()
        self.status = 500
        self._refused("unavailable right now")
        self.asked.clear()
        for bad in ("", "../accounts/x", "a" * 15, "a" * 1401, "a/b" * 10):
            self.assertIsNone(_run(ps.mail_passkey(bad)))
        self.assertEqual(self.asked, [])

    def test_an_rsa_key_is_read(self):
        nums = rsa.generate_private_key(65537, 2048).public_key().public_numbers()
        raw = ps._cose({"type_": "RS256", "key": {"RSA": {"n": bytes_to_base64url(nums.n.to_bytes(256, "big")), "e": [1, 0, 1]}}})
        read = decoded_public_key_to_cryptography(decode_credential_public_key(raw)).public_numbers()
        self.assertEqual((read.n, read.e), (nums.n, 65537))


if __name__ == "__main__":
    unittest.main()
