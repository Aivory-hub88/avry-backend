"""Push: provider token, payload, per-device sends, dead-token handling, device routes."""
import json
import os
from unittest.mock import MagicMock, patch

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import push_devices as routes
from app.services import push_service as svc


@pytest.fixture()
def key(monkeypatch):
    k = ec.generate_private_key(ec.SECP256R1())
    pem = k.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    monkeypatch.setenv("APNS_KEY_ID", "KEY1234567")
    monkeypatch.setenv("APNS_TEAM_ID", "TEAM123456")
    monkeypatch.setenv("APNS_KEY_P8", pem)
    monkeypatch.delenv("APNS_KEY_PATH", raising=False)
    svc._token_cache.update(token=None, issued=0.0)
    return k


def test_not_configured_sends_nothing(monkeypatch):
    for v in ("APNS_KEY_ID", "APNS_TEAM_ID", "APNS_KEY_P8", "APNS_KEY_PATH"):
        monkeypatch.delenv(v, raising=False)
    assert svc.configured() is False
    out = svc.send_to_devices([{"token": "ab" * 32, "environment": "sandbox"}], {"aps": {}})
    assert out["sent"] == 0 and out["skipped"] == "not_configured"


def test_provider_token_is_es256_cached_and_refreshed(key):
    t1 = svc.provider_token(now=1000)
    claims = jwt.decode(t1, key.public_key(), algorithms=["ES256"], options={"verify_iat": False})
    assert claims["iss"] == "TEAM123456"
    assert jwt.get_unverified_header(t1)["kid"] == "KEY1234567"
    assert svc.provider_token(now=1000 + 49 * 60) == t1  # still cached
    assert svc.provider_token(now=1000 + 51 * 60) != t1  # past 50 minutes: new token


def test_payload_shape():
    p = svc.build_payload("Approval needed", "Lex wants to send an email", {"url": "/inbox"}, thread_id="approvals")
    assert p["aps"]["alert"] == {"title": "Approval needed", "body": "Lex wants to send an email"}
    assert p["aps"]["thread-id"] == "approvals" and p["url"] == "/inbox"


def _client(handler):
    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def test_sends_to_sandbox_and_production_hosts_with_headers(key):
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200)

    devs = [{"token": "aa" * 32, "environment": "sandbox"}, {"token": "bb" * 32, "environment": "production"}]
    out = svc.send_to_devices(devs, svc.build_payload("t", "b"), _client(handler))
    assert out["sent"] == 2 and out["failed"] == 0
    assert seen[0].url.host == "api.sandbox.push.apple.com" and seen[1].url.host == "api.push.apple.com"
    assert seen[0].url.path == "/3/device/" + "aa" * 32
    assert seen[0].headers["apns-topic"] == "uk.aivory.app"
    assert seen[0].headers["apns-push-type"] == "alert"
    assert seen[0].headers["authorization"].startswith("bearer ")
    assert json.loads(seen[0].content)["aps"]["alert"]["title"] == "t"


def test_dead_tokens_are_reported_but_other_failures_are_not(key):
    def handler(req: httpx.Request):
        if "cc" * 32 in str(req.url):
            return httpx.Response(410, json={"reason": "Unregistered"})
        if "dd" * 32 in str(req.url):
            return httpx.Response(429, json={"reason": "TooManyRequests"})
        return httpx.Response(200)

    devs = [{"token": x * 32, "environment": "production"} for x in ("aa", "cc", "dd")]
    out = svc.send_to_devices(devs, {"aps": {}}, _client(handler))
    assert out["sent"] == 1 and out["failed"] == 2
    assert out["dead_tokens"] == ["cc" * 32]


def test_network_error_does_not_kill_token_or_raise(key):
    def handler(req):
        raise httpx.ConnectError("down")

    out = svc.send_to_devices([{"token": "aa" * 32, "environment": "production"}], {"aps": {}}, _client(handler))
    assert out["failed"] == 1 and out["dead_tokens"] == []


# ---- routes -------------------------------------------------------------

@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user_payload] = lambda: {"user_id": "u1"}
    return TestClient(app)


def _fake_conn():
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    return conn, cur


def test_register_rejects_a_non_hex_token(client):
    r = client.put("/api/v1/push/devices", json={"token": "not a token!", "environment": "sandbox"})
    assert r.status_code == 422


def test_register_rejects_unknown_environment(client):
    r = client.put("/api/v1/push/devices", json={"token": "ab" * 32, "environment": "moon"})
    assert r.status_code == 422


def test_register_upserts_for_the_caller_and_drops_unknown_kinds(client):
    conn, cur = _fake_conn()
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"):
        r = client.put(
            "/api/v1/push/devices",
            json={"token": ("AB" * 32), "environment": "sandbox", "kinds": ["approvals", "bogus"]},
        )
    assert r.status_code == 200 and r.json() == {"ok": True, "kinds": ["approvals"]}
    args = cur.execute.call_args[0][1]
    assert args == ("u1", "ab" * 32, "sandbox", ["approvals"])  # token lower-cased, user from the JWT
    conn.commit.assert_called_once()


def test_revoke_is_scoped_to_the_caller(client):
    conn, cur = _fake_conn()
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"):
        r = client.post("/api/v1/push/devices/revoke", json={"token": "ab" * 32})
    assert r.status_code == 200
    sql, args = cur.execute.call_args[0]
    assert "user_id = %s" in sql and args == ("ab" * 32, "u1")


def test_notify_user_without_apns_config_is_a_quiet_noop(monkeypatch):
    for v in ("APNS_KEY_ID", "APNS_TEAM_ID", "APNS_KEY_P8", "APNS_KEY_PATH"):
        monkeypatch.delenv(v, raising=False)
    with patch.object(routes, "_connect") as connect:
        out = routes.notify_user("u1", "approvals", "t", "b")
    assert out["skipped"] == "not_configured"
    connect.assert_not_called()


def test_notify_user_revokes_dead_tokens(key):
    conn, cur = _fake_conn()
    cur.fetchall.return_value = [("cc" * 32, "production")]
    dead = {"sent": 0, "failed": 1, "dead_tokens": ["cc" * 32]}
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"), \
         patch.object(routes.push_service, "send_to_devices", return_value=dead):
        out = routes.notify_user("u1", "approvals", "t", "b", url="/inbox")
    assert out == dead
    assert any("status = 'revoked'" in c[0][0] for c in cur.execute.call_args_list)


def test_notify_user_rejects_unknown_kind():
    with pytest.raises(ValueError):
        routes.notify_user("u1", "spam", "t", "b")
