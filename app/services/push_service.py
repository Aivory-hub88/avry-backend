"""
Push notifications to the Aivory iOS app (APNs, token-based auth).

Config (all required before anything is sent; with any missing, `configured()`
is False and every send is a no-op that says so):
    APNS_KEY_ID     Key ID of the APNs auth key (the .p8's name: AuthKey_<KEY_ID>.p8)
    APNS_TEAM_ID    Apple Team ID
    APNS_KEY_PATH   path to the .p8 file inside the container, or
    APNS_KEY_P8     the .p8 contents (for hosts that pass secrets as env)
    APNS_TOPIC      the iOS app's bundle id (default "uk.aivory.app")
    APNS_TOPIC_MACOS the Mac app's bundle id (default "uk.aivory.desktop")

Devices live in product.push_devices (see app/routes/push_devices.py). A device
registered from a development build has environment='sandbox' and is sent to
api.sandbox.push.apple.com; a TestFlight/App Store build is 'production'.

Apple answers 410 (Unregistered) or 400 BadDeviceToken when a token is dead;
those devices are marked revoked so they are not tried again.
"""

import json
import logging
import os
import time
from typing import Callable, Iterable, Optional

import httpx
import jwt

logger = logging.getLogger(__name__)

HOSTS = {
    "production": "https://api.push.apple.com",
    "sandbox": "https://api.sandbox.push.apple.com",
}
DEFAULT_TOPIC = "uk.aivory.app"
DEFAULT_TOPIC_MACOS = "uk.aivory.desktop"
LIVE_ACTIVITY_TOPIC_SUFFIX = ".push-type.liveactivity"
# Must match ApprovalAttributes in the iOS app (ios-extension/LiveActivity/ApprovalAttributes.swift).
LIVE_ACTIVITY_ATTRIBUTES_TYPE = "ApprovalAttributes"

# Apple wants a fresh provider token between every 20 and 60 minutes.
_TOKEN_TTL_SECONDS = 50 * 60
_token_cache: dict = {"token": None, "issued": 0.0}

# Reasons after which the device token will never work again.
_DEAD_REASONS = {"BadDeviceToken", "Unregistered", "DeviceTokenNotForTopic"}


def _key_pem() -> Optional[str]:
    inline = os.getenv("APNS_KEY_P8")
    if inline:
        return inline.replace("\\n", "\n")
    path = os.getenv("APNS_KEY_PATH")
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    return None


def configured() -> bool:
    return bool(os.getenv("APNS_KEY_ID") and os.getenv("APNS_TEAM_ID") and _key_pem())


def provider_token(now: Optional[float] = None) -> str:
    """ES256 JWT that identifies this server to APNs, cached for 50 minutes."""
    t = time.time() if now is None else now
    if _token_cache["token"] and t - _token_cache["issued"] < _TOKEN_TTL_SECONDS:
        return _token_cache["token"]
    token = jwt.encode(
        {"iss": os.environ["APNS_TEAM_ID"], "iat": int(t)},
        _key_pem(),
        algorithm="ES256",
        headers={"kid": os.environ["APNS_KEY_ID"]},
    )
    _token_cache.update(token=token, issued=t)
    return token


def build_payload(title: str, body: str, data: Optional[dict] = None, thread_id: Optional[str] = None, category: Optional[str] = None) -> dict:
    aps: dict = {"alert": {"title": title, "body": body}, "sound": "default"}
    if category:
        # The app registers this category with its buttons (Approve / Deny).
        aps["category"] = category
    if thread_id:
        aps["thread-id"] = thread_id
    payload: dict = {"aps": aps}
    if data:
        # Custom keys sit beside "aps"; the app reads `url` to open the right screen.
        payload.update(data)
    return payload


def build_live_activity_start(title: str, detail: str, approval_id: str, action_token: str, now: Optional[float] = None) -> dict:
    """Push-to-start payload for the approval Live Activity (Approve / Deny buttons on the Lock Screen)."""
    return {
        "aps": {
            "timestamp": int(now or time.time()),
            "event": "start",
            "content-state": {"title": title, "detail": detail, "status": "pending"},
            "attributes-type": LIVE_ACTIVITY_ATTRIBUTES_TYPE,
            "attributes": {"approvalId": approval_id, "token": action_token},
            # An activity that cannot be shown (user turned Live Activities off) still reaches the user as this alert.
            "alert": {"title": title, "body": detail},
        }
    }


def send_live_activity_start(client: httpx.Client, la_token: str, environment: str, payload: dict) -> tuple[bool, Optional[str]]:
    """Start the activity on one device with its push-to-start token. Returns (accepted_by_apns, reason)."""
    host = HOSTS.get(environment, HOSTS["production"])
    topic = os.getenv("APNS_TOPIC", DEFAULT_TOPIC) + LIVE_ACTIVITY_TOPIC_SUFFIX
    resp = client.post(
        f"{host}/3/device/{la_token}",
        content=json.dumps(payload).encode("utf-8"),
        headers={
            "authorization": f"bearer {provider_token()}",
            "apns-topic": topic,
            "apns-push-type": "liveactivity",
            "apns-priority": "10",
        },
    )
    if resp.status_code == 200:
        return True, None
    try:
        reason = resp.json().get("reason")
    except Exception:
        reason = None
    return False, reason or f"HTTP {resp.status_code}"


def topic_for(platform: Optional[str]) -> str:
    """The APNs topic is the receiving app's bundle id, and the Mac app has its own."""
    if platform == "macos":
        return os.getenv("APNS_TOPIC_MACOS", DEFAULT_TOPIC_MACOS)
    return os.getenv("APNS_TOPIC", DEFAULT_TOPIC)


def send_to_device(
    client: httpx.Client,
    token: str,
    environment: str,
    payload: dict,
    topic: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """One push. Returns (delivered_to_apns, apple_reason_or_None)."""
    host = HOSTS.get(environment, HOSTS["production"])
    resp = client.post(
        f"{host}/3/device/{token}",
        content=json.dumps(payload).encode("utf-8"),
        headers={
            "authorization": f"bearer {provider_token()}",
            "apns-topic": topic or os.getenv("APNS_TOPIC", DEFAULT_TOPIC),
            "apns-push-type": "alert",
            "apns-priority": "10",
        },
    )
    if resp.status_code == 200:
        return True, None
    try:
        reason = resp.json().get("reason")
    except Exception:
        reason = None
    return False, reason or f"HTTP {resp.status_code}"


def send_to_devices(
    devices: Iterable[dict],
    payload: dict,
    client_factory: Optional[Callable[[], httpx.Client]] = None,
) -> dict:
    """Send `payload` to each device ({token, environment}); returns counts and the dead tokens."""
    result = {"sent": 0, "failed": 0, "dead_tokens": []}
    if not configured():
        logger.warning("push: APNs is not configured (APNS_KEY_ID/APNS_TEAM_ID/key), nothing sent")
        result["skipped"] = "not_configured"
        return result
    devices = list(devices)
    if not devices:
        return result
    client = (client_factory or (lambda: httpx.Client(http2=True, timeout=10.0)))()
    try:
        for d in devices:
            try:
                ok, reason = send_to_device(
                    client, d["token"], d.get("environment", "production"), payload, topic_for(d.get("platform"))
                )
            except Exception as exc:  # network error: leave the token alone, it may be fine
                logger.warning("push: send failed for a device: %s", exc)
                result["failed"] += 1
                continue
            if ok:
                result["sent"] += 1
            else:
                result["failed"] += 1
                logger.warning("push: APNs refused a device (%s): %s", d.get("environment", "production"), reason)
                if reason in _DEAD_REASONS:
                    result["dead_tokens"].append(d["token"])
    finally:
        client.close()
    return result
