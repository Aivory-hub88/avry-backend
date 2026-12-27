"""The session Suite asks for after a Mail passkey. Uses the scratch database of test_email_verification_db."""

import os
from unittest import mock

import httpx
from fastapi import FastAPI

from app.database import pg_service as pg
from app.routes import passkey as routes
from app.services import passkey_service
from tests.test_email_verification_db import USER, auth, pytestmark, run  # noqa: F401


def test_only_suite_gets_a_session_and_only_for_a_confirmed_account():
    async def scenario(pool, _):
        app = FastAPI()
        app.include_router(routes.router)

        async def known(credential_id):
            user = await pg.get_confirmed_user("OWNER@example.com") if credential_id == "known" else None
            return {"user_id": user["id"]} if user else None

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            async def ask(credential_id="known", token="suite-token"):
                headers = {"x-internal-token": token} if token is not None else {}
                return await c.post("/api/v1/auth/passkey/internal/mail-session", json={"credential_id": credential_id}, headers=headers)

            with mock.patch.object(passkey_service, "mail_passkey", known):
                with mock.patch.dict(os.environ, {"SUITE_INTERNAL_TOKEN": "", "INTERNAL_SERVICE_TOKEN": "other"}):
                    assert [(await ask(token=t)).status_code for t in ("", None, "other")] == [403] * 3
                with mock.patch.dict(os.environ, {"SUITE_INTERNAL_TOKEN": "suite-token", "INTERNAL_SERVICE_TOKEN": "other"}):
                    assert [(await ask(token=t)).status_code for t in ("", None, "other")] == [403] * 3
                    assert (await ask()).status_code == 404  # not confirmed yet
                    await pool.execute("UPDATE users SET email_verified_at = now()")
                    assert (await ask("unknown")).status_code == 404
                    res = await ask()
                    assert res.status_code == 200
                    me = await auth.get_current_user(res.json()["tokens"]["access_token"])
                    assert me.user_id == USER and me.email_verified
                    await pool.execute("UPDATE users SET is_active = false")
                    assert (await ask()).status_code == 404

    run(scenario)
