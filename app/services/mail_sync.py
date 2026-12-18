"""
Bridge to Aivory Mail (avry-mail, AVRY-Mail PR #85) for account quota and
address claims.

avry-backend owns what a customer has paid for; avry-mail enforces it. This
module is the only place that talks to Mail's internal account API, all with
the header `x-internal-token` (Mail's INTERNAL_TOKEN):

    GET  {MAIL_API_URL}/v1/internal/accounts/{external_ref}/availability?local_part=
         (AVRY-Mail PR #86)                                    (-> {available, address?, code?, error?})
    PUT  {MAIL_API_URL}/v1/internal/accounts/{external_ref}
         {owner_email, max_mailboxes, status, expires_at}      (create or update)
    POST {MAIL_API_URL}/v1/internal/accounts/{external_ref}/claim
         {local_part, password}                                (-> 201 {id, address, imap_password})

`external_ref` is our user id. Mail answers `{"success": true, "data": ...}` or
`{"success": false, "error": "..."}` with a meaningful status (claim: 400
invalid/reserved, 409 taken/over quota, 429 throttled, 403 inactive account,
503 default domain off, 404 unknown account).

Config comes from the environment and is never defaulted:

    MAIL_API_URL          base URL of avry-mail's API
    MAIL_INTERNAL_TOKEN   the value of avry-mail's INTERNAL_TOKEN

The PUT is absolute (full state), so repeating it after a failed or
half-finished grant is harmless.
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


def _account_url(base: str, external_ref: str) -> str:
    return f"{base}/v1/internal/accounts/{quote(external_ref, safe='')}"


def _error_text(response) -> str:
    try:
        body = response.json()
        if isinstance(body, dict) and body.get("error"):
            return str(body["error"])
    except ValueError:
        pass
    return (response.text or "")[:300]


def _request(
    method: str,
    path_suffix: str,
    external_ref: str,
    json_body: Optional[dict],
    params: Optional[dict] = None,
) -> Any:
    base, token = _config()
    url = _account_url(base, external_ref) + path_suffix
    try:
        response = httpx.request(
            method,
            url,
            json=json_body,
            params=params,
            headers={"x-internal-token": token},
            timeout=MAIL_TIMEOUT_SECONDS,
        )
    except Exception as e:
        logger.error("Mail %s %s failed: %s", method, path_suffix or "/", e)
        raise MailUnavailable(f"could not reach mail: {e}") from e

    if 200 <= response.status_code < 300:
        try:
            body = response.json() if response.content else {}
        except ValueError:
            return {}
        if isinstance(body, dict) and "data" in body:
            return body["data"]
        return body
    if 400 <= response.status_code < 500:
        raise MailRejected(response.status_code, _error_text(response))
    logger.error("Mail %s %s answered %s", method, path_suffix or "/", response.status_code)
    raise MailUnavailable(f"mail answered {response.status_code}")


def put_account(user_id: str, owner_email: str, max_mailboxes: int, expires_at, max_storage_bytes: Optional[int] = None) -> Any:
    """Set the account's full quota state in Mail. Raises MailUnavailable/MailRejected."""
    return _request(
        "PUT",
        "",
        user_id,
        {
            "owner_email": owner_email,
            "max_mailboxes": max_mailboxes,
            "status": "active",
            "expires_at": expires_at.isoformat() if expires_at is not None else None,
            **({"max_storage_bytes": max_storage_bytes} if max_storage_bytes is not None else {}),
        },
    )


def claim_mailbox(user_id: str, local_part: str, password: str) -> Any:
    """
    Ask Mail to create `local_part@<default domain>` for this account, with the
    password the customer chose. The password goes only in the request body; it
    is never logged, stored or put in an error here.
    """
    return _request("POST", "/claim", user_id, {"local_part": local_part, "password": password})


def check_availability(user_id: str, local_part: str) -> Any:
    """
    Whether `local_part` can be claimed (Mail PR #86), without claiming it.
    Returns Mail's data: `{available, address?, code?, error?}`.
    """
    return _request("GET", "/availability", user_id, None, params={"local_part": local_part})
