"""Signed tokens that let a notification's Approve / Deny buttons decide one approval.

The buttons run in the iOS app without a login session, so each push carries a token that
proves "this backend sent this push for this approval to this user". It is an HMAC over
(approval id, user id, agent type, expiry), single purpose, and the approval itself is the
single-use part: once it is resolved the gateway answers 404 to any further decision.

The notification content (and so the token) is on Apple's servers and the lock screen, which is
why the actions are declared `authenticationRequired` in the app (the phone must be unlocked) and
why the token expires. Key: PUSH_ACTION_SECRET, else JWT_SECRET (domain-separated).
"""

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Optional

TTL_SECONDS = 24 * 3600


def _key() -> Optional[bytes]:
    secret = os.getenv("PUSH_ACTION_SECRET") or os.getenv("JWT_SECRET")
    if not secret:
        return None
    return hmac.new(secret.encode(), b"push-approval-action-v1", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def make_token(approval_id: str, user_id: str, agent_type: str, now: Optional[float] = None) -> Optional[str]:
    key = _key()
    if key is None:
        return None
    body = _b64(json.dumps({"a": approval_id, "u": user_id, "t": agent_type, "e": int((now or time.time()) + TTL_SECONDS)}, separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(key, body.encode(), hashlib.sha256).digest())}"


def verify_token(token: str, approval_id: str, now: Optional[float] = None) -> Optional[dict]:
    """The claims ({'u': user id, 't': agent type}) when the token is genuine, for this approval, and unexpired."""
    key = _key()
    if key is None or not isinstance(token, str) or token.count(".") != 1:
        return None
    body, sig = token.split(".")
    try:
        if not hmac.compare_digest(_unb64(sig), hmac.new(key, body.encode(), hashlib.sha256).digest()):
            return None
        claims = json.loads(_unb64(body))
    except Exception:
        return None
    if claims.get("a") != approval_id or int(claims.get("e", 0)) < (now or time.time()):
        return None
    return {"u": str(claims["u"]), "t": str(claims["t"])}
