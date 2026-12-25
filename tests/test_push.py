"""Push: provider token, payload, per-device sends, dead-token handling, device routes."""
import asyncio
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
    assert args == ("u1", "ab" * 32, "sandbox", "ios", ["approvals"])  # token lower-cased, user from the JWT; platform defaults to ios
    conn.commit.assert_called_once()


def test_register_stores_the_platform_and_rejects_unknown_ones(client):
    conn, cur = _fake_conn()
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"):
        ok = client.put("/api/v1/push/devices", json={"token": "cd" * 32, "platform": "macos", "kinds": ["approvals"]})
        bad = client.put("/api/v1/push/devices", json={"token": "cd" * 32, "platform": "android"})
    assert ok.status_code == 200
    assert cur.execute.call_args[0][1] == ("u1", "cd" * 32, "production", "macos", ["approvals"])
    assert bad.status_code == 422


def test_each_platform_is_pushed_to_its_own_app_topic(key, monkeypatch):
    monkeypatch.delenv("APNS_TOPIC_MACOS", raising=False)
    seen = []

    def handler(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200)

    devs = [
        {"token": "aa" * 32, "environment": "production", "platform": "ios"},
        {"token": "bb" * 32, "environment": "production", "platform": "macos"},
        {"token": "cc" * 32, "environment": "production"},  # rows from before the column was used
    ]
    out = svc.send_to_devices(devs, svc.build_payload("t", "b"), _client(handler))
    assert out["sent"] == 3
    assert [r.headers["apns-topic"] for r in seen] == ["uk.aivory.app", "uk.aivory.desktop", "uk.aivory.app"]
    monkeypatch.setenv("APNS_TOPIC_MACOS", "uk.example.mac")
    assert svc.topic_for("macos") == "uk.example.mac"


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
    cur.fetchall.return_value = [("cc" * 32, "production", None, "ios")]
    dead = {"sent": 0, "failed": 1, "dead_tokens": ["cc" * 32]}
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"), \
         patch.object(routes.push_service, "send_to_devices", return_value=dead):
        out = routes.notify_user("u1", "approvals", "t", "b", url="/inbox")
    assert out == dead
    assert any("status = 'revoked'" in c[0][0] for c in cur.execute.call_args_list)


def test_notify_user_rejects_unknown_kind():
    with pytest.raises(ValueError):
        routes.notify_user("u1", "spam", "t", "b")


# ---- approval sweeper ---------------------------------------------------

from app.services import push_approvals as sweeper  # noqa: E402


class _Cur:
    def __init__(self, db):
        self.db, self.rows = db, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        db = self.db
        if "pg_try_advisory_lock" in sql:
            self.rows = [(db.lock_free,)]
        elif "SELECT DISTINCT user_id" in sql:
            self.rows = [(u,) for u in db.users]
        elif "SELECT 1 FROM product.push_notified" in sql:
            self.rows = [(1,)] if any(k[0] == params[0] for k in db.notified) else []
        elif "INSERT INTO product.push_notified" in sql:
            key = (params[0], params[1], params[2])
            if key in db.notified:
                self.rows = []
            else:
                db.notified.add(key)
                self.rows = [(params[2],)]
        else:
            self.rows = []
        db.statements.append(sql)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _Db:
    def __init__(self, users=("u1",), lock_free=True):
        self.users, self.lock_free = list(users), lock_free
        self.notified, self.statements = set(), []

    def cursor(self):
        return _Cur(self)

    def commit(self):
        pass


def _row(i, tool="tenant_composio-gmail__GMAIL_SEND_EMAIL"):
    return {"id": i, "tool_name": tool, "arguments": {"body": "secret contents"}}


def test_describe_tool_matches_the_dashboard():
    assert sweeper.describe_tool("tenant_composio-gmail__GMAIL_SEND_EMAIL") == "Gmail — Send email"
    assert sweeper.describe_tool("tenant_aivory-mail__send") == "Mail — Send"
    assert sweeper.describe_tool("web_search") == "Web search"


def test_message_for_one_and_many_never_includes_arguments():
    t, b = sweeper.message_for([_row("a")])
    assert t == "Approval needed" and b == "Gmail — Send email" and "secret" not in b
    t, b = sweeper.message_for([_row("a"), _row("b"), _row("c")])
    assert t == "3 approvals waiting" and b == "Gmail — Send email and 2 more"


def test_first_sight_is_a_baseline_and_sends_nothing():
    asyncio.run(_first_sight_is_a_baseline_and_sends_nothing())


async def _first_sight_is_a_baseline_and_sends_nothing():
    db, calls = _Db(), []

    async def pending(uid):
        return [_row("a"), _row("b")]

    out = await sweeper.sweep_once(db, pending, lambda *a, **k: calls.append(a) or {})
    assert out == {"users": 1, "pushed": 0} and calls == []
    assert {k[2] for k in db.notified} == {"a", "b"}


def test_only_approvals_not_seen_before_are_pushed_once():
    asyncio.run(_only_approvals_not_seen_before_are_pushed_once())


async def _only_approvals_not_seen_before_are_pushed_once():
    db, calls = _Db(), []
    state = {"rows": [_row("a")]}

    async def pending(uid):
        return state["rows"]

    notify = lambda *a, **k: calls.append((a, k)) or {}  # noqa: E731
    await sweeper.sweep_once(db, pending, notify)  # baseline
    state["rows"] = [_row("a"), _row("b")]
    out = await sweeper.sweep_once(db, pending, notify)
    assert out["pushed"] == 1
    (args, kw), = calls
    assert args[:3] == ("u1", "approvals", "Approval needed") and kw["url"] == "/inbox"
    assert kw["thread_id"] == "approval-b" and kw["category"] is None  # no agent type on this row: no buttons
    await sweeper.sweep_once(db, pending, notify)  # nothing new now
    assert len(calls) == 1


def test_one_users_gateway_failure_does_not_stop_the_others():
    asyncio.run(_one_users_gateway_failure_does_not_stop_the_others())


async def _one_users_gateway_failure_does_not_stop_the_others():
    db, calls = _Db(users=("bad", "good")), []
    seen = {}

    async def pending(uid):
        if uid == "bad":
            raise RuntimeError("gateway down")
        return [_row("x")]

    await sweeper.sweep_once(db, pending, lambda *a, **k: calls.append(a) or {})
    assert any(k[0] == "good" for k in db.notified) and not any(k[0] == "bad" for k in db.notified)


def test_another_worker_holding_the_lock_means_no_sweep():
    asyncio.run(_another_worker_holding_the_lock_means_no_sweep())


async def _another_worker_holding_the_lock_means_no_sweep():
    db = _Db(lock_free=False)

    async def pending(uid):
        raise AssertionError("must not be called")

    assert await sweeper.sweep_once(db, pending, lambda *a, **k: {}) == {"users": 0, "pushed": 0}


def test_sweeper_is_off_by_default(monkeypatch):
    monkeypatch.delenv("PUSH_APPROVAL_SWEEPER_ENABLED", raising=False)
    assert sweeper.enabled() is False


# ---- WhatsApp push (dashboard -> backend) --------------------------------

@pytest.fixture()
def internal_client(monkeypatch):
    monkeypatch.setenv("DASHBOARD_AGENT_TURN_TOKEN", "s3cret-token")
    app = FastAPI()
    app.include_router(routes.router)
    return TestClient(app)


_NOTE = {"user_id": "u1", "title": "Samuel", "body": "New WhatsApp message", "url": "/crm"}


def test_whatsapp_is_a_registrable_kind(client):
    conn, cur = _fake_conn()
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"):
        r = client.put("/api/v1/push/devices", json={"token": "ab" * 32, "kinds": ["whatsapp", "bogus"]})
    assert r.json() == {"ok": True, "kinds": ["whatsapp"]}
    sql = cur.execute.call_args[0][0]
    assert "kinds_v" in sql  # registering stamps the current kinds version, so the backfill never reruns


def test_internal_whatsapp_push_needs_the_shared_token(internal_client):
    with patch.object(routes, "notify_user") as notify:
        assert internal_client.post("/api/v1/push/internal/whatsapp", json=_NOTE).status_code == 403
        bad = internal_client.post("/api/v1/push/internal/whatsapp", json=_NOTE, headers={"x-agent-turn-token": "nope"})
        assert bad.status_code == 403
    notify.assert_not_called()


def test_internal_whatsapp_push_fails_closed_without_a_configured_secret(monkeypatch):
    monkeypatch.delenv("DASHBOARD_AGENT_TURN_TOKEN", raising=False)
    app = FastAPI()
    app.include_router(routes.router)
    r = TestClient(app).post("/api/v1/push/internal/whatsapp", json=_NOTE, headers={"x-agent-turn-token": ""})
    assert r.status_code == 503


def test_internal_whatsapp_push_sends_only_the_whatsapp_kind_and_hides_tokens(internal_client):
    result = {"sent": 1, "failed": 0, "dead_tokens": ["cc" * 32]}
    with patch.object(routes, "notify_user", return_value=result) as notify:
        r = internal_client.post("/api/v1/push/internal/whatsapp", json=_NOTE, headers={"x-agent-turn-token": "s3cret-token"})
    assert r.status_code == 200
    assert r.json() == {"sent": 1, "failed": 0, "skipped": None}  # no device tokens leave the backend
    notify.assert_called_once_with("u1", "whatsapp", "Samuel", "New WhatsApp message", "/crm")


@pytest.mark.parametrize("url", ["https://evil.example/x", "//evil.example/x", "javascript:alert(1)", "/a b"])
def test_internal_whatsapp_push_only_accepts_in_app_paths(internal_client, url):
    r = internal_client.post(
        "/api/v1/push/internal/whatsapp",
        json={**_NOTE, "url": url},
        headers={"x-agent-turn-token": "s3cret-token"},
    )
    assert r.status_code == 422


def test_internal_whatsapp_push_rejects_oversized_text(internal_client):
    r = internal_client.post(
        "/api/v1/push/internal/whatsapp",
        json={**_NOTE, "body": "x" * 500},
        headers={"x-agent-turn-token": "s3cret-token"},
    )
    assert r.status_code == 422


def test_empty_first_sweep_does_not_swallow_first_approval():
    asyncio.run(_empty_first_sweep_does_not_swallow_first_approval())


async def _empty_first_sweep_does_not_swallow_first_approval():
    db, calls = _Db(), []
    state = {"rows": []}

    async def pending(uid):
        return state["rows"]

    notify = lambda *a, **k: calls.append((a, k)) or {}  # noqa: E731
    out0 = await sweeper.sweep_once(db, pending, notify)
    assert out0 == {"users": 1, "pushed": 0} and calls == []
    state["rows"] = [_row("first")]
    out1 = await sweeper.sweep_once(db, pending, notify)
    assert out1 == {"users": 1, "pushed": 1}
    assert len(calls) == 1


# ---- approve / deny from the notification --------------------------------

from app.services import push_actions  # noqa: E402


@pytest.fixture()
def action_secret(monkeypatch):
    monkeypatch.setenv("PUSH_ACTION_SECRET", "s3cret")


def test_action_token_is_bound_to_its_approval_and_expires(action_secret):
    t = push_actions.make_token("a1", "u1", "office_assistant", now=1000)
    assert push_actions.verify_token(t, "a1", now=1001) == {"u": "u1", "t": "office_assistant"}
    assert push_actions.verify_token(t, "a2", now=1001) is None  # another approval
    assert push_actions.verify_token(t, "a1", now=1000 + push_actions.TTL_SECONDS + 1) is None  # expired
    body, sig = t.split(".")
    assert push_actions.verify_token(body + "." + sig[:-2] + "AA", "a1", now=1001) is None  # tampered
    assert push_actions.verify_token("junk", "a1") is None


def test_no_secret_means_no_token(monkeypatch):
    monkeypatch.delenv("PUSH_ACTION_SECRET", raising=False)
    monkeypatch.delenv("JWT_SECRET", raising=False)
    assert push_actions.make_token("a", "u", "t") is None


def test_each_new_approval_gets_its_own_push_with_buttons(action_secret):
    asyncio.run(_each_new_approval_gets_its_own_push_with_buttons())


async def _each_new_approval_gets_its_own_push_with_buttons():
    db, calls = _Db(), []
    state = {"rows": []}

    async def pending(uid):
        return state["rows"]

    notify = lambda *a, **k: calls.append((a, k)) or {}  # noqa: E731
    await sweeper.sweep_once(db, pending, notify)  # baseline
    state["rows"] = [{**_row("a"), "_agent_type": "office_assistant"}, {**_row("b"), "_agent_type": "office_assistant"}]
    out = await sweeper.sweep_once(db, pending, notify)
    assert out["pushed"] == 2 and len(calls) == 2
    for (args, kw), ref in zip(calls, ("a", "b")):
        assert kw["category"] == "APPROVAL" and kw["data"]["approval_id"] == ref
        assert push_actions.verify_token(kw["data"]["action_token"], ref)["t"] == "office_assistant"
        assert "secret contents" not in str(args) + str(kw)


def test_a_burst_is_one_summary_without_buttons(action_secret):
    asyncio.run(_a_burst_is_one_summary_without_buttons())


async def _a_burst_is_one_summary_without_buttons():
    db, calls = _Db(), []
    state = {"rows": []}

    async def pending(uid):
        return state["rows"]

    notify = lambda *a, **k: calls.append((a, k)) or {}  # noqa: E731
    await sweeper.sweep_once(db, pending, notify)
    state["rows"] = [{**_row(c), "_agent_type": "x"} for c in "abcd"]
    await sweeper.sweep_once(db, pending, notify)
    (args, kw), = calls
    assert args[2] == "4 approvals waiting" and "category" not in kw


def test_decide_rejects_a_bad_token_and_resolves_with_a_good_one(client, action_secret):
    from app.routes import agent_approvals

    assert client.post("/api/v1/push/approvals/a1/decide", json={"decision": "approve", "token": "nope"}).status_code == 403
    token = push_actions.make_token("a1", "u9", "office_assistant")
    assert client.post("/api/v1/push/approvals/a1/decide", json={"decision": "maybe", "token": token}).status_code == 400
    assert client.post("/api/v1/push/approvals/a2/decide", json={"decision": "deny", "token": token}).status_code == 403
    seen = {}

    async def fake_resolve(approval_id, body, user):
        seen.update(id=approval_id, decision=body.decision, agent=body.agent_type, user=user)
        return {"success": True, "outcome": "approved"}

    with patch.object(agent_approvals, "resolve_approval", fake_resolve):
        r = client.post("/api/v1/push/approvals/a1/decide", json={"decision": "approve", "token": token})
    assert r.status_code == 200 and r.json()["success"] is True
    assert seen == {"id": "a1", "decision": "approve", "agent": "office_assistant", "user": {"user_id": "u9"}}


def test_live_activity_start_payload_matches_the_app():
    p = routes.push_service.build_live_activity_start("Approval needed", "Gmail", "pa_1", "tok", now=1700000000)
    aps = p["aps"]
    assert aps["event"] == "start" and aps["timestamp"] == 1700000000
    assert aps["attributes-type"] == "ApprovalAttributes"  # the Swift type name
    assert aps["attributes"] == {"approvalId": "pa_1", "token": "tok"}
    assert aps["content-state"] == {"title": "Approval needed", "detail": "Gmail", "status": "pending"}


def test_live_activity_is_sent_only_to_devices_with_a_start_token(key):
    conn, cur = _fake_conn()
    cur.fetchall.return_value = [("aa" * 32, "production", "11" * 32, "ios"), ("bb" * 32, "production", None, "macos")]
    ok = {"sent": 2, "failed": 0, "dead_tokens": []}
    la = {"title": "t", "detail": "d", "approval_id": "pa_1", "action_token": "tok"}
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"), \
         patch.object(routes.push_service, "send_to_devices", return_value=dict(ok)), \
         patch.object(routes.push_service, "send_live_activity_start", return_value=(True, None)) as start:
        out = routes.notify_user("u1", "approvals", "t", "b", live_activity=la)
    assert out["live_activities"] == {"started": 1, "failed": 0}
    assert start.call_count == 1 and start.call_args[0][1] == "11" * 32


def test_live_activity_failure_never_breaks_the_alert(key):
    conn, cur = _fake_conn()
    cur.fetchall.return_value = [("aa" * 32, "production", "11" * 32, "ios")]
    la = {"title": "t", "detail": "d", "approval_id": "pa_1", "action_token": "tok"}
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"), \
         patch.object(routes.push_service, "send_to_devices", return_value={"sent": 1, "failed": 0, "dead_tokens": []}), \
         patch.object(routes.push_service, "send_live_activity_start", side_effect=RuntimeError("boom")):
        out = routes.notify_user("u1", "approvals", "t", "b", live_activity=la)
    assert out["sent"] == 1 and out["live_activities"] == {"started": 0, "failed": 1}


def test_register_live_activity_token_is_scoped_to_the_caller(client):
    conn, cur = _fake_conn()
    cur.rowcount = 1
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"):
        r = client.put("/api/v1/push/devices/live-activity", json={"token": "AB" * 32, "live_activity_token": "cd" * 32})
    assert r.status_code == 200
    sql, args = cur.execute.call_args[0]
    assert "user_id = %s" in sql and args == ("cd" * 32, "ab" * 32, "u1")


def test_register_live_activity_token_404_for_an_unknown_device(client):
    conn, cur = _fake_conn()
    cur.rowcount = 0
    with patch.object(routes, "_connect", return_value=conn), patch.object(routes, "_ensure_schema"):
        r = client.put("/api/v1/push/devices/live-activity", json={"token": "ab" * 32, "live_activity_token": "cd" * 32})
    assert r.status_code == 404
