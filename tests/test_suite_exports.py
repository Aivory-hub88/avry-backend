from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes.agent_actions import get_current_user_payload
from app.routes.suite_exports import router


def _client():
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user_payload] = lambda: {"email": "alice@example.test"}
    return TestClient(app)


def test_create_sheet_export_defaults_to_xlsx():
    client = _client()
    fake = {
        "id": "doc_123",
        "title": "Budget",
        "download": {
            "download_path": "/api/v1/suite/agent-downloads/avd_tok",
            "filename": "Budget.xlsx",
            "format": "xlsx",
            "expires_in_secs": 604800,
        },
    }
    with patch("app.routes.suite_exports.suite_mcp_client.create_doc", return_value=fake) as mock:
        resp = client.post(
            "/api/v1/suite-exports/create",
            json={"kind": "sheet", "title": "Budget", "payload": {"tabs": [{"name": "Main", "cells": {"A1": "Item"}}]}},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["format"] == "xlsx"
    assert data["filename"] == "Budget.xlsx"
    assert data["download_url"].endswith("/api/v1/suite/agent-downloads/avd_tok")
    assert mock.call_args.kwargs["format"] == "xlsx"
    assert mock.call_args.kwargs["user_email"] == "alice@example.test"


def test_create_paper_export_defaults_to_docx_and_supports_pdf():
    client = _client()
    fake = {
        "id": "doc_456",
        "title": "Report",
        "download": {
            "download_path": "/api/v1/suite/agent-downloads/avd_pdf",
            "filename": "Report.pdf",
            "format": "pdf",
            "expires_in_secs": 604800,
        },
    }
    with patch("app.routes.suite_exports.suite_mcp_client.create_doc", return_value=fake) as mock:
        resp = client.post(
            "/api/v1/suite-exports/create",
            json={"kind": "paper", "title": "Report", "format": "pdf"},
        )
    assert resp.status_code == 200
    assert resp.json()["format"] == "pdf"
    assert mock.call_args.kwargs["format"] == "pdf"


def test_rejects_invalid_format_for_kind():
    client = _client()
    resp = client.post(
        "/api/v1/suite-exports/create",
        json={"kind": "paper", "title": "Report", "format": "xlsx"},
    )
    assert resp.status_code == 400
    assert "Unsupported format" in resp.json()["detail"]


def _internal(monkeypatch, user):
    monkeypatch.setenv("TELEGRAM_GATEWAY_TOKEN", "t")

    async def get_user(_id):
        return user

    monkeypatch.setattr("app.routes.suite_exports.pg_service.get_user_by_id", get_user)
    return {"X-Internal-Token": "t"}


def test_internal_create_uses_the_tenants_own_email(monkeypatch):
    headers = _internal(monkeypatch, {"email": "Bob@Example.test", "is_active": True})
    body = {"user_id": "u1", "kind": "paper", "title": "Offer"}
    with patch("app.routes.suite_exports.suite_mcp_client.create_doc", return_value={"id": "d"}) as mock:
        resp = _client().post("/api/v1/suite-exports/internal/create", json=body, headers=headers)
    assert resp.status_code == 200
    assert mock.call_args.kwargs["user_email"] == "bob@example.test"


def test_internal_create_refuses_without_token_or_active_user(monkeypatch):
    headers = _internal(monkeypatch, {"email": "bob@example.test", "is_active": False})
    body = {"user_id": "u1", "kind": "paper", "title": "Offer"}
    with patch("app.routes.suite_exports.suite_mcp_client.create_doc") as mock:
        assert _client().post("/api/v1/suite-exports/internal/create", json=body).status_code == 403
        assert _client().post("/api/v1/suite-exports/internal/create", json=body, headers=headers).status_code == 404
    mock.assert_not_called()
