"""A suspended account cannot sign in, refresh, or read its profile."""
import asyncio
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app.routes import admin_users
from app.services import auth_service as auth_mod
from app.services.auth_service import AuthService

USER = "user_s1"


class _DB:
    def __init__(self):
        self.store = {}

    def load_json(self, collection, key):
        return self.store.get((collection, key))

    def load_all_json(self, collection):
        return [v for (c, _), v in self.store.items() if c == collection]

    def save_json(self, collection, key, value):
        self.store[(collection, key)] = value


@pytest.fixture()
def svc(monkeypatch):
    monkeypatch.setattr(auth_mod, "_PG_AVAILABLE", False)
    s = AuthService(_DB())
    monkeypatch.setattr(s, "_build_user_response", lambda user, **_: {
        "user_id": user["user_id"], "email": user["email"], "account_type": "free",
        "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
    })
    return s


def _set(svc, **fields):
    svc.db.save_json("users", USER, {
        "user_id": USER, "email": "s@example.com",
        "password_hash": svc.hash_password("Right-pass1"), **fields,
    })


def _login(svc, password="Right-pass1"):
    return asyncio.run(svc.login(auth_mod.UserLogin(email="s@example.com", password=password)))


def test_login_and_refresh_follow_the_flag(svc):
    _set(svc, is_active=True)
    tokens = _login(svc).tokens

    _set(svc, is_active=False)
    with pytest.raises(ValueError, match="suspended"):
        _login(svc)
    # Only someone who knows the password learns that the account is suspended.
    with pytest.raises(ValueError, match="Invalid email or password"):
        _login(svc, "wrong")
    with pytest.raises(ValueError, match="suspended"):
        asyncio.run(svc.refresh_access_token(tokens.refresh_token))
    assert asyncio.run(svc.get_current_user(tokens.access_token)) is None

    _set(svc, is_active=True)
    assert _login(svc).tokens.access_token
    assert asyncio.run(svc.refresh_access_token(tokens.refresh_token)).access_token
    assert asyncio.run(svc.get_current_user(tokens.access_token))


def test_accounts_without_the_flag_still_sign_in(svc):
    _set(svc)
    assert _login(svc).tokens.access_token


def test_suspending_ends_open_sessions(monkeypatch):
    done = []

    class _Pool:
        async def execute(self, sql, *args):
            done.append((sql.split()[0], args))
            return "UPDATE 1"

    async def pool():
        return _Pool()

    async def ended(user_id):
        done.append(("sessions", user_id))
        return 1

    monkeypatch.setattr(admin_users.pg, "get_pool", pool)
    monkeypatch.setattr(admin_users.demo_data_cleanup, "invalidate_sessions", ended)
    token = jwt.encode({
        "user_id": "boss", "account_type": "superadmin", "type": "access",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
    }, admin_users.JWT_SECRET, algorithm="HS256")
    asyncio.run(admin_users.suspend_admin(USER, f"Bearer {token}"))
    assert done == [("UPDATE", (USER,)), ("sessions", USER)]
