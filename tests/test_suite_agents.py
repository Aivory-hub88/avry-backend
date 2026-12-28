"""Which agents a person can ask from Aivory Suite."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import suite_agents
from app.services import access

URL = "/api/v1/suite-agents/internal/u1"
TOKEN = {"x-internal-token": "suite-token"}


@pytest.fixture
def ask(monkeypatch):
    monkeypatch.setenv("TELEGRAM_GATEWAY_TOKEN", "bridge-token")
    monkeypatch.setenv("SUITE_INTERNAL_TOKEN", "suite-token")
    monkeypatch.setattr(suite_agents, "_given_names", lambda uid: {"data_analyst": "Rani"})
    app = FastAPI()
    app.include_router(suite_agents.router)
    client = TestClient(app)

    def run(plan, headers=TOKEN):
        def read(uid):
            if isinstance(plan, Exception):
                raise plan
            return plan

        monkeypatch.setattr(access, "read", read)
        return client.get(URL, headers=headers)

    return run


def types(res):
    return {a["agent_type"] for a in res.json()["agents"]}


def test_a_plan_opens_the_agents_it_covers(ask):
    small = types(ask(access.decide("paid", row_tier="operational")))
    assert "data_analyst" in small
    assert not small & {"deep_researcher", "office_assistant"}
    middle = types(ask(access.decide("paid", row_tier="business")))
    assert middle - small == {"deep_researcher"}
    assert "office_assistant" in types(ask(access.decide("paid", row_tier="enterprise")))
    assert "office_assistant" in types(ask(access.decide("superadmin")))


@pytest.mark.parametrize("plan", [
    None,
    access.decide("free"),
    access.decide("paid", row_tier="business", expired=True),
    access.decide("free", features=["blueprint"]),
])
def test_without_a_running_plan_there_are_none(ask, plan):
    assert ask(plan).json() == {"agents": []}


def test_an_unreadable_plan_is_not_an_answer(ask):
    assert ask(access.AccessUnavailable("down")).status_code == 503


def test_the_name_a_person_gave_is_used(ask):
    agents = {a["agent_type"]: a for a in ask(access.decide("superadmin")).json()["agents"]}
    assert agents["data_analyst"]["name"] == "Rani"
    assert agents["finance_invoice_ops"]["name"] == "Finn"


@pytest.mark.parametrize("headers", [{}, {"x-internal-token": "wrong"}])
def test_only_our_servers_can_ask(ask, headers):
    assert ask(access.decide("superadmin"), headers).status_code == 403


def test_the_program_that_runs_has_the_route():
    # The container starts main.py, not app/main.py.
    import main

    assert "/api/v1/suite-agents/internal/{user_id}" in [getattr(r, "path", "") for r in main.app.routes]
