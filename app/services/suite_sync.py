"""
Bridge to Aivory Suite (Aivory-hub88/aivory-suite) for team plans.

avry-backend owns what a customer has paid for; the Suite server enforces it.
This module is the only place that talks to Suite's internal plan API:

    PUT {SUITE_API_URL}/api/v1/suite/internal/plans/{external_ref}
        {owner_email, seats, expires_at}      header x-internal-token

`external_ref` is our user id. The PUT carries the plan's full state, so
repeating it after a failed or half-finished grant is harmless.

Config comes from the environment and is never defaulted:

    SUITE_API_URL         base URL of the Suite server
    SUITE_INTERNAL_TOKEN  the same value as in Suite's own environment
"""

import logging
import os
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

SUITE_TIMEOUT_SECONDS = 10.0


class SuiteUnavailable(Exception):
    """Suite is not configured, could not be reached, or answered 5xx."""


class SuiteRejected(Exception):
    """Suite answered with a 4xx, which a retry will not fix."""


def put_plan(user_id: str, owner_email: str, seats: int, expires_at) -> None:
    """Set the full state of the user's team plan in Suite."""
    base = (os.getenv("SUITE_API_URL") or "").strip().rstrip("/")
    token = os.getenv("SUITE_INTERNAL_TOKEN") or ""
    if not base or not token:
        raise SuiteUnavailable("SUITE_API_URL / SUITE_INTERNAL_TOKEN not configured")
    try:
        response = httpx.request(
            "PUT",
            f"{base}/api/v1/suite/internal/plans/{quote(user_id, safe='')}",
            json={
                "owner_email": owner_email,
                "seats": seats,
                "expires_at": int(expires_at.timestamp()),
            },
            headers={"x-internal-token": token},
            timeout=SUITE_TIMEOUT_SECONDS,
        )
    except Exception as e:
        raise SuiteUnavailable(f"could not reach suite: {e}") from e
    if 200 <= response.status_code < 300:
        return
    if 400 <= response.status_code < 500:
        raise SuiteRejected(f"suite answered {response.status_code}: {(response.text or '')[:300]}")
    raise SuiteUnavailable(f"suite answered {response.status_code}")
