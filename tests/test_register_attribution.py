"""Tests for first-party attribution handling on POST /api/v1/auth/register."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.user import UserCreate
from app.services.auth_service import AuthService
from app.utils.attribution import MAX_VALUE_LEN, sanitize_attribution


# ── Sanitizer unit tests ──────────────────────────────────────────────────────


def test_sanitize_attribution_valid_payload():
    raw = {
        "v": 1,
        "first": {
            "source": "google",
            "medium": "cpc",
            "campaign": "launch",
            "term": "ai",
            "content": "ad1",
            "referrer_host": "www.google.com",
            "landing_path": "/pricing?utm_source=google#top",
            "ts": 1700000000,
            "extra_evil_key": "drop-me",
        },
        "last": {
            "source": "linkedin",
            "medium": "social",
            "landing_path": "/free-diagnostic",
            "ts": 1700000500,
        },
        "unknown_top_level": "drop-me",
    }

    cleaned = sanitize_attribution(raw)
    assert cleaned == {
        "v": 1,
        "first": {
            "source": "google",
            "medium": "cpc",
            "campaign": "launch",
            "term": "ai",
            "content": "ad1",
            "referrer_host": "www.google.com",
            "landing_path": "/pricing",
            "ts": 1700000000,
        },
        "last": {
            "source": "linkedin",
            "medium": "social",
            "landing_path": "/free-diagnostic",
            "ts": 1700000500,
        },
    }


def test_sanitize_attribution_truncates_and_drops_emails():
    raw = {
        "v": 1,
        "first": {
            "source": "alice@example.com",
            "campaign": "x" * 150,
            "landing_path": "/pricing",
            "ts": 1700000000,
        },
        "last": {
            "source": "ok",
            "medium": "contact bob+1@corp.co.uk now",
            "ts": 1700000001,
        },
    }

    cleaned = sanitize_attribution(raw)
    assert cleaned is not None
    assert "source" not in cleaned["first"]
    assert len(cleaned["first"]["campaign"]) == MAX_VALUE_LEN
    assert "medium" not in cleaned["last"]
    assert cleaned["last"]["source"] == "ok"


@pytest.mark.parametrize(
    "bad_input",
    [
        None,
        "",
        "not-a-dict",
        123,
        [],
        {},
        {"v": 2, "first": {"ts": 1}, "last": {"ts": 1}},
        {"v": True, "first": {"ts": 1}, "last": {"ts": 1}},
        {"v": 1, "first": {"ts": 0}, "last": {"ts": 1}},
        {"v": 1, "first": {"ts": True}, "last": {"ts": 1}},
        {"v": 1, "first": "bad", "last": {"ts": 1}},
    ],
)
def test_sanitize_attribution_rejects_malformed(bad_input):
    assert sanitize_attribution(bad_input) is None


# ── AuthService.register integration tests (with mocked pg_service) ──────────


def _fake_pg_row(user_id: str, email: str, company_name=None):
    now = datetime.now(timezone.utc)
    return {
        "id": user_id,
        "email": email,
        "account_type": "free",
        "company_name": company_name,
        "created_at": now,
        "updated_at": now,
    }


@pytest.mark.asyncio
async def test_register_with_valid_attribution():
    service = AuthService(MagicMock())
    insert_user_mock = AsyncMock(
        side_effect=lambda **kw: _fake_pg_row(kw["user_id"], kw["email"], kw.get("company_name"))
    )
    payload = UserCreate(
        email="valid_attr@example.com",
        password="Password123!",
        attribution={
            "v": 1,
            "first": {"source": "test", "medium": "cpc", "landing_path": "/", "ts": 1700000000},
            "last": {"source": "test", "medium": "cpc", "landing_path": "/", "ts": 1700000000},
            "injected": "nope",
        },
    )

    with (
        patch("app.services.auth_service._PG_AVAILABLE", True),
        patch("app.services.auth_service.pg.is_available", new=AsyncMock(return_value=True)),
        patch("app.services.auth_service.pg.email_exists", new=AsyncMock(return_value=False)),
        patch("app.services.auth_service.pg.insert_user", new=insert_user_mock),
        patch("app.services.auth_service.pg.insert_session", new=AsyncMock()),
    ):
        resp = await service.register(payload)

    assert resp.user.email == "valid_attr@example.com"
    assert insert_user_mock.await_count == 1
    passed_attr = insert_user_mock.await_args.kwargs["attribution"]
    assert passed_attr == {
        "v": 1,
        "first": {"source": "test", "medium": "cpc", "landing_path": "/", "ts": 1700000000},
        "last": {"source": "test", "medium": "cpc", "landing_path": "/", "ts": 1700000000},
    }


@pytest.mark.asyncio
async def test_register_without_attribution_old_client_compatible():
    service = AuthService(MagicMock())
    insert_user_mock = AsyncMock(
        side_effect=lambda **kw: _fake_pg_row(kw["user_id"], kw["email"], kw.get("company_name"))
    )
    payload = UserCreate(email="no_attr@example.com", password="Password123!")

    with (
        patch("app.services.auth_service._PG_AVAILABLE", True),
        patch("app.services.auth_service.pg.is_available", new=AsyncMock(return_value=True)),
        patch("app.services.auth_service.pg.email_exists", new=AsyncMock(return_value=False)),
        patch("app.services.auth_service.pg.insert_user", new=insert_user_mock),
        patch("app.services.auth_service.pg.insert_session", new=AsyncMock()),
    ):
        resp = await service.register(payload)

    assert resp.user.email == "no_attr@example.com"
    assert insert_user_mock.await_args.kwargs["attribution"] is None


@pytest.mark.asyncio
async def test_register_with_invalid_attribution_still_succeeds():
    service = AuthService(MagicMock())
    insert_user_mock = AsyncMock(
        side_effect=lambda **kw: _fake_pg_row(kw["user_id"], kw["email"], kw.get("company_name"))
    )
    payload = UserCreate(
        email="bad_attr@example.com",
        password="Password123!",
        attribution={"v": 999, "first": "corrupt", "last": None},
    )

    with (
        patch("app.services.auth_service._PG_AVAILABLE", True),
        patch("app.services.auth_service.pg.is_available", new=AsyncMock(return_value=True)),
        patch("app.services.auth_service.pg.email_exists", new=AsyncMock(return_value=False)),
        patch("app.services.auth_service.pg.insert_user", new=insert_user_mock),
        patch("app.services.auth_service.pg.insert_session", new=AsyncMock()),
    ):
        resp = await service.register(payload)

    assert resp.user.email == "bad_attr@example.com"
    assert insert_user_mock.await_args.kwargs["attribution"] is None
