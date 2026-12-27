"""
Resetting a password over HTTP, and signing in with a password that came from
Aivory Mail. Uses the scratch database of test_email_verification_db.
"""

import asyncio
import re

import bcrypt
import httpx
from fastapi import FastAPI

from app.models.user import UserLogin
from app.routes import auth as auth_routes
from app.services import auth_service as auth_mod
from app.services import password_reset_service as resets
from app.services import welcome_email
from tests.test_email_verification_db import USER, PASSWORD, auth, pytestmark, run  # noqa: F401

# Made by Aivory Mail's own code for the password "test-only-1".
MAIL_HASH = "sha256$100000$dff4a3c47faee7da0bf13be82ceff345$2646b074ba09ff2a954f1f165324cf82886f65dda9ca874ac48302a7bdabc8e5"


class Outbox:
    works = True

    def __init__(self):
        self.links = []

    async def send(self, to, sender, logo, message):
        if not self.works:
            return False
        subject, html, text = message
        assert to == "Owner@example.com" and subject == "Reset your Aivory password"
        link = re.search(r"https://\S+", text).group()
        assert f'href="{link}"' in html
        self.links.append(link)
        return True


def web(scenario):
    async def go(pool, _):
        app = FastAPI()
        app.include_router(auth_routes.router)
        box, transport = Outbox(), httpx.ASGITransport(app=app)
        welcome_email._send = box.send  # run() puts the original back
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            await scenario(pool, box, lambda path, **body: c.post(f"/api/v1/auth/{path}", json=body), c)

    run(go)


async def login(password):
    return await auth.login(UserLogin(email="Owner@example.com", password=password))


async def cannot_sign_in(password):
    try:
        await login(password)
    except ValueError:
        return True


async def an_hour_later(pool):
    await pool.execute("UPDATE password_reset_tokens SET created_at = created_at - interval '1 hour'")


def test_the_whole_way():
    async def scenario(pool, box, post, c):
        await login(PASSWORD)
        r = await post("forgot-password", email="owner@example.com ", audience="user")
        unknown = await post("forgot-password", email="nobody@example.com", audience="user")
        assert r.status_code == unknown.status_code == 200 and r.json() == unknown.json()
        assert len(box.links) == 1 and box.links[0].startswith("https://aivory.uk/reset-password?token=")
        token = box.links[0].split("token=")[1]
        check = lambda t: c.get("/api/v1/auth/reset-password/check", params={"token": t})
        assert (await check(token)).json() == {"valid": True, "email": "Owner@example.com"}
        assert (await check("x")).json() == {"valid": False}
        assert (await post("reset-password", token=token, new_password="short")).status_code == 400
        tries = await asyncio.gather(*[post("reset-password", token=token, new_password="New-pass-22") for _ in range(4)])
        assert sorted(t.status_code for t in tries) == [200, 400, 400, 400]
        assert await pool.fetchval("SELECT count(*) FROM sessions") == 0
        assert (await check(token)).json() == {"valid": False}
        assert await cannot_sign_in(PASSWORD) and (await login("New-pass-22")).user.user_id == USER

    web(scenario)


def test_mails_are_limited_but_not_for_an_admin():
    async def scenario(pool, box, post, c):
        await asyncio.gather(*[post("forgot-password", email="Owner@example.com") for _ in range(5)])
        assert len(box.links) == 1
        for _ in range(resets.MAX_MAILS_PER_DAY + 2):
            await an_hour_later(pool)
            await post("forgot-password", email="Owner@example.com")
        assert len(box.links) == resets.MAX_MAILS_PER_DAY
        assert await resets.request_reset("Owner@example.com")

    web(scenario)


def test_a_mail_that_did_not_go_out_can_be_asked_again_at_once():
    async def scenario(pool, box, post, c):
        box.works = False
        assert (await post("forgot-password", email="Owner@example.com")).status_code == 200
        assert await pool.fetchval("SELECT count(*) FROM password_reset_tokens") == 0
        box.works = True
        await post("forgot-password", email="Owner@example.com")
        assert len(box.links) == 1

    web(scenario)


def test_expired_suspended_and_admin():
    async def scenario(pool, box, post, c):
        await post("forgot-password", email="Owner@example.com")
        token = box.links[0].split("token=")[1]
        await pool.execute("UPDATE users SET is_active = false")
        assert (await post("reset-password", token=token, new_password="New-pass-22")).status_code == 400
        await an_hour_later(pool)
        await post("forgot-password", email="Owner@example.com")
        assert len(box.links) == 1
        await pool.execute("UPDATE users SET is_active = true, account_type = 'superadmin'")
        await pool.execute("UPDATE password_reset_tokens SET expires_at = now()")
        assert (await post("reset-password", token=token, new_password="New-pass-22")).status_code == 400
        await post("forgot-password", email="Owner@example.com", audience="user")
        assert box.links[1].startswith("https://aivory.uk/admin/reset-password?token=")
        assert (await login(PASSWORD)).user.user_id == USER

    web(scenario)


def test_a_mail_password_signs_in_and_becomes_bcrypt():
    async def scenario(pool, _):
        await pool.execute("UPDATE users SET password_hash = $1", MAIL_HASH)
        stored = lambda: pool.fetchval("SELECT password_hash FROM users")
        assert await cannot_sign_in("test-only-2") and await stored() == MAIL_HASH
        assert (await login("test-only-1")).user.user_id == USER
        assert bcrypt.checkpw(b"test-only-1", (await stored()).encode())
        assert (await login("test-only-1")).user.user_id == USER and await cannot_sign_in("test-only-2")

    run(scenario)


def test_a_damaged_mail_password_never_signs_in():
    for h in ["sha256$", "sha256$1$zz$00", "sha256$x$00$00", "sha256$1$00$"]:
        assert not auth.verify_password("", h) and not auth.verify_password("x", h)
    assert auth_mod.MAIL_HASH == "sha256$"
