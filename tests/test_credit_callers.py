"""Who may read and charge credits: the bridge and Aivory Suite, each with its own token."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import active_agents, credits

STATUS = "/api/v1/credits/internal/status/u1"
CONSUME = "/api/v1/credits/internal/consume"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("TELEGRAM_GATEWAY_TOKEN", "bridge-token")
    monkeypatch.setenv("SUITE_INTERNAL_TOKEN", "suite-token")
    monkeypatch.setattr(credits.credit_service, "get_status", lambda uid: {"balance": 10})
    monkeypatch.setattr(
        credits.credit_service, "consume",
        lambda uid, amount, reason, meta, allow_partial: {"charged": amount},
    )
    app = FastAPI()
    app.include_router(credits.router)
    app.include_router(active_agents.router)
    return TestClient(app)


def call(client, token):
    headers = {} if token is None else {"x-internal-token": token}
    body = {"user_id": "u1", "amount": 6, "allow_partial": True}
    return (
        client.get(STATUS, headers=headers).status_code,
        client.post(CONSUME, headers=headers, json=body).status_code,
    )


@pytest.mark.parametrize("token", ["bridge-token", "suite-token"])
def test_both_callers_are_accepted(client, token):
    assert call(client, token) == (200, 200)


@pytest.mark.parametrize("token", [None, "", "wrong", "suite-toke"])
def test_others_are_refused(client, token):
    assert call(client, token) == (403, 403)


def test_an_unset_suite_token_opens_nothing(client, monkeypatch):
    monkeypatch.setenv("SUITE_INTERNAL_TOKEN", "")
    assert call(client, "") == (403, 403)
    assert call(client, "suite-token") == (403, 403)
    assert call(client, "bridge-token") == (200, 200)


def test_the_suite_token_works_for_credits_only(client):
    path = next(r.path for r in active_agents.router.routes if "/internal/" in r.path)
    url = path.replace("{user_id}", "u1")
    assert client.get(url, headers={"x-internal-token": "suite-token"}).status_code == 403
