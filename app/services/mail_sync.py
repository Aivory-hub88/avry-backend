"""
Bridge to Aivory Mail (avry-mail) for tenant quota and address claims.

avry-backend owns what a customer has paid for; avry-mail enforces it. This
module is the only place that talks to Mail's internal tenant API:

    PUT  {MAIL_API_URL}/v1/internal/tenants/{user_id}
         {name, max_mailboxes, plan_expires_at, assistant_expires_at}
    GET  {MAIL_API_URL}/v1/internal/tenants/{user_id}
    POST {MAIL_API_URL}/v1/internal/tenants/{user_id}/mailboxes   {local_part}

all with the `X-Internal-Token` header. Config comes from the environment and
is never defaulted to a value:

    MAIL_API_URL          base URL of avry-mail's API (no trailing path)
    MAIL_INTERNAL_TOKEN   shared secret Mail checks in X-Internal-Token

The PUT is absolute (full state, not a delta), so repeating it after a failed
or half-finished grant is harmless.
"""

import logging
import os
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

MAIL_TIMEOUT_SECONDS = 10.0


class MailUnavailable(Exception):
    """Mail is not configured or could not be reached / answered 5xx."""


class MailRejected(Exception):
    """Mail answered with a 4xx the caller should see."""

    def __init__(self, status: int, detail: Any):
        super().__init__(f"mail rejected: {status} {detail}")
        self.status = status
        self.detail = detail


def _config() -> Tuple[str, str]:
    url = (os.getenv("MAIL_API_URL") or "").strip().rstrip("/")
    token = os.getenv("MAIL_INTERNAL_TOKEN") or ""
    if not url or not token:
        raise MailUnavailable("MAIL_API_URL / MAIL_INTERNAL_TOKEN not configured")
    return url, token


def _tenant_url(base: str, user_id: str) -> str:
    return f"{base}/v1/internal/tenants/{quote(user_id, safe='')}"


def _request(method: str, path_suffix: str, user_id: str, json_body: Optional[dict]) -> Any:
    base, token = _config()
    url = _tenant_url(base, user_id) + path_suffix
    try:
        response = httpx.request(
            method,
            url,
            json=json_body,
            headers={"X-Internal-Token": token},
            timeout=MAIL_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error("Mail %s %s failed: %s", method, path_suffix or "/", e)
        raise MailUnavailable(f"could not reach mail: {e}") from e

    if 200 <= response.status_code < 300:
        try:
            return response.json() if response.content else {}
        except ValueError:
            return {}
    if 400 <= response.status_code < 500:
        try:
            detail = response.json()
        except ValueError:
            detail = response.text[:300]
        raise MailRejected(response.status_code, detail)
    logger.error("Mail %s %s answered %s", method, path_suffix or "/", response.status_code)
    raise MailUnavailable(f"mail answered {response.status_code}")


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def put_tenant(
    user_id: str,
    name: str,
    max_mailboxes: int,
    plan_expires_at,
    assistant_expires_at,
) -> Any:
    """Set the tenant's full quota state in Mail. Raises MailUnavailable/MailRejected."""
    return _request(
        "PUT",
        "",
        user_id,
        {
            "name": name,
            "max_mailboxes": max_mailboxes,
            "plan_expires_at": _iso(plan_expires_at),
            "assistant_expires_at": _iso(assistant_expires_at),
        },
    )


def get_tenant(user_id: str) -> Dict[str, Any]:
    """Mail's view of the tenant (owned addresses etc.)."""
    result = _request("GET", "", user_id, None)
    return result if isinstance(result, dict) else {}


def claim_mailbox(user_id: str, local_part: str) -> Any:
    """Ask Mail to create `local_part@<default domain>` for this tenant."""
    return _request("POST", "/mailboxes", user_id, {"local_part": local_part})
