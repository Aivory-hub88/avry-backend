"""
Validation and sanitization for untrusted first-party acquisition attribution
payloads sent on POST /api/v1/auth/register (`av_attr` cookie).

Rules:
- Treat all client input as untrusted.
- Whitelist keys only (`v`, `first`, `last`; touch keys: `source`, `medium`,
  `campaign`, `term`, `content`, `referrer_host`, `landing_path`, `ts`).
- Truncate string values to MAX_VALUE_LEN (100 chars) and strip email-like values.
- Invalid or malformed payloads return None so registration always succeeds.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

MAX_VALUE_LEN = 100
TOUCH_STRING_KEYS = (
    "source",
    "medium",
    "campaign",
    "term",
    "content",
    "referrer_host",
    "landing_path",
)
EMAIL_RE = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _sanitize_str(raw: Any, *, is_path: bool = False) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if is_path:
        val = val.split("?", 1)[0].split("#", 1)[0].strip()
        if not val:
            return None
    if EMAIL_RE.search(val):
        return None
    return val[:MAX_VALUE_LEN]


def _sanitize_touch(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None

    ts_raw = raw.get("ts")
    if isinstance(ts_raw, bool) or not isinstance(ts_raw, (int, float)):
        return None
    ts = int(ts_raw)
    if ts <= 0:
        return None

    touch: Dict[str, Any] = {"ts": ts}
    for key in TOUCH_STRING_KEYS:
        cleaned = _sanitize_str(raw.get(key), is_path=(key == "landing_path"))
        if cleaned is not None:
            touch[key] = cleaned
    return touch


def sanitize_attribution(raw: Any) -> Optional[Dict[str, Any]]:
    """
    Validate and sanitize an untrusted attribution payload.
    Returns a clean dict `{v: 1, first: {...}, last: {...}}` or None if invalid.
    Never raises.
    """
    try:
        if not isinstance(raw, dict):
            return None
        v = raw.get("v")
        if isinstance(v, bool) or v != 1:
            return None

        first = _sanitize_touch(raw.get("first"))
        last = _sanitize_touch(raw.get("last"))
        if first is None or last is None:
            return None

        return {"v": 1, "first": first, "last": last}
    except Exception:
        return None
