"""
Confirming an address, against a real Postgres (the SQL is the risky part).
Skipped unless EMAIL_VERIFICATION_TEST_DATABASE_URL points at a scratch
database; it DROPS the users table there. The mail itself is patched.
"""

import asyncio
import os
import re
from unittest import mock

import pytest

from app.database import pg_service as pg
from app.models.user import UserLogin
from app.routes import auth as auth_routes
from app.services import auth_service as auth_mod
from app.services import email_verification_service as svc
from app.services import password_reset_service as resets
from app.services import welcome_email

DB = os.getenv("EMAIL_VERIFICATION_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="EMAIL_VERIFICATION_TEST_DATABASE_URL not set")

USER, PASSWORD = "user_v1", "Right-pass1"
auth = auth_routes.auth_service


class Inbox:
    works = True

    def __init__(self):
        self.codes = []

    async def send(self, to, sender, logo, message):
        subject, html, text = message
        if not self.works:
            return False
        code = re.match(r"\d{6}", subject).group()
        assert to == "Owner@example.com" and code in text and f"{code[:3]} {code[3:]}" in html
        self.codes.append(code)
        return True


def run(scenario):
    """Each scenario gets a fresh schema with one account."""

    async def go():
        import asyncpg

        conn = await asyncpg.connect(DB)
        await conn.execute(
            "DROP TABLE IF EXISTS users, sessions, password_reset_tokens, passkey_credentials, "
            "email_verification_codes CASCADE"
        )
        await conn.close()
        with mock.patch.dict(os.environ, {"DATABASE_URL": DB}):
            await pg.init_pool()
        try:
            pool = await pg.get_pool()
            await pool.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS full_name TEXT, ADD COLUMN IF NOT EXISTS username TEXT")
            await pg.insert_user(USER, "Owner@example.com", auth.hash_password(PASSWORD))
            await pg._run_migrations()  # it runs at every start
            # The live table allows several sessions per user; the declared index does not.
            await pool.execute("DROP INDEX idx_sessions_user_id")
            inbox = Inbox()
            # Other test modules leave a stand-in database behind in auth_service.
            with mock.patch.object(auth_mod, "pg", pg), mock.patch.object(auth_mod, "_PG_AVAILABLE", True), \
                    mock.patch.object(welcome_email, "_send", inbox.send), \
                    mock.patch("app.services.account_cleanup.check_payment_required", mock.AsyncMock(return_value=None)):
                await scenario(pool, inbox)
        finally:
            await pg.close_pool()

    asyncio.run(go())


async def login():
    return await auth.login(UserLogin(email="Owner@example.com", password=PASSWORD))


async def wait_out_resend(pool):
    await pool.execute("UPDATE email_verification_codes SET created_at = created_at - interval '2 minutes'")


async def refused(coro, status):
    with pytest.raises(svc.VerificationError) as e:
        await coro
    assert e.value.status == status


def test_code_confirms_and_older_tokens_do_not_count():
    async def scenario(pool, inbox):
        old = await login()
        assert old.user.email_verified is False
        bearer = f"Bearer {old.tokens.access_token}"
        await auth_routes.send_email_code(bearer)
        await asyncio.sleep(1.1)  # `iat` has whole seconds
        code = inbox.codes[0]
        res = await auth_routes.verify_email(auth_routes.EmailCode(code=f" {code[:3]} {code[3:]} "), bearer)
        assert (await auth.get_current_user(res["access_token"])).email_verified is True
        assert (await auth.get_current_user(old.tokens.access_token)).email_verified is False
        assert (await login()).user.email_verified is True
        refreshed = await auth.refresh_access_token(old.tokens.refresh_token)
        assert (await auth.get_current_user(refreshed.access_token)).email_verified is True
        await refused(svc.verify(USER, code), 400)
        await refused(svc.send_code(USER), 409)

    run(scenario)


def test_guessing_is_limited_even_in_parallel():
    async def scenario(pool, inbox):
        await svc.send_code(USER)
        wrong = "000000" if inbox.codes[0] != "000000" else "111111"
        await asyncio.gather(*[refused(svc.verify(USER, wrong), 400) for _ in range(20)])
        assert await pool.fetchval("SELECT attempts FROM email_verification_codes") == svc.MAX_ATTEMPTS
        await refused(svc.verify(USER, inbox.codes[0]), 400)
        assert (await pg.get_user_by_id(USER))["email_verified_at"] is None

    run(scenario)


def test_code_expires_and_is_replaced_by_the_next():
    async def scenario(pool, inbox):
        await svc.send_code(USER)
        await wait_out_resend(pool)
        await svc.send_code(USER)
        if inbox.codes[0] != inbox.codes[1]:
            await refused(svc.verify(USER, inbox.codes[0]), 400)
        await pool.execute("UPDATE email_verification_codes SET expires_at = now()")
        await refused(svc.verify(USER, inbox.codes[1]), 400)

    run(scenario)


def test_sending_is_limited():
    async def scenario(pool, inbox):
        results = await asyncio.gather(*[svc.send_code(USER) for _ in range(5)], return_exceptions=True)
        assert results.count(None) == 1 and len(inbox.codes) == 1
        for _ in range(svc.MAX_CODES_PER_DAY - 1):
            await wait_out_resend(pool)
            await svc.send_code(USER)
        await wait_out_resend(pool)
        await refused(svc.send_code(USER), 429)

    run(scenario)


def test_a_mail_that_did_not_go_out_can_be_asked_again_at_once():
    async def scenario(pool, inbox):
        inbox.works = False
        await refused(svc.send_code(USER), 503)
        inbox.works = True
        await svc.send_code(USER)
        await svc.verify(USER, inbox.codes[0])

    run(scenario)


@pytest.mark.parametrize("confirmed", [False, True])
def test_reset_drops_passkeys_only_before_confirmation(confirmed):
    async def scenario(pool, inbox):
        await pg.insert_passkey(USER, "cred", "key", 0, None, "phone")
        if confirmed:
            await pool.execute("UPDATE users SET email_verified_at = now()")
        await pool.execute(
            "INSERT INTO password_reset_tokens (user_id, token_hash, audience, expires_at) "
            "VALUES ($1, $2, 'user', now() + interval '1 hour')", USER, resets._hash_token("t"))
        assert (await resets.consume("t", "New-pass-22"))[0]
        assert len(await pg.list_passkeys(USER)) == (1 if confirmed else 0)

    run(scenario)
