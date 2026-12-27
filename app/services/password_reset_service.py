"""
Self-service password resets.

Design notes worth keeping:

* Only `sha256(token)` is stored. The link we mail is a bearer credential for
  the whole account, so a database dump must not be replayable.
* `request_reset` never reveals whether an address exists — the route returns
  the same body either way. Anything else turns the endpoint into an account
  enumeration oracle.
* Consuming a token invalidates every *other* outstanding token for that user
  and drops their sessions, so a reset actually locks out whoever prompted it.
"""

import hashlib
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional, Tuple

import bcrypt

from app.config import settings
from app.database import pg_service as pg
from app.services import welcome_email

logger = logging.getLogger(__name__)

# Audiences get different links (marketing site vs admin dashboard) but share
# one token table; the audience is recorded so the reset page knows where the
# user belongs and the audit trail shows which surface issued the link.
USER_AUDIENCE = "user"
ADMIN_AUDIENCE = "admin"

ADMIN_ACCOUNT_TYPES = ("admin", "superadmin")

# Cap on live tokens per account. Without it, repeatedly hitting
# "forgot password" mints unlimited valid links to the same inbox.
MAX_ACTIVE_TOKENS = 3

# For requests from the public page, so nobody can flood an inbox.
RESEND_SECONDS = 60
MAX_MAILS_PER_DAY = 6

MIN_PASSWORD_LENGTH = 8


class ResetAborted(Exception):
    """Aborts the reset transaction with a user-facing message."""


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _reset_url(token: str, audience: str) -> str:
    base = (
        settings.admin_password_reset_url_base
        if audience == ADMIN_AUDIENCE
        else settings.password_reset_url_base
    )
    return base.rstrip("/") + "?token=" + token


def audience_for(account_type: Optional[str]) -> str:
    """Which surface a given account resets its password on."""
    return ADMIN_AUDIENCE if account_type in ADMIN_ACCOUNT_TYPES else USER_AUDIENCE


def validate_password(password: Optional[str]) -> Optional[str]:
    """Return an error message, or None when the password is acceptable."""
    if not password or len(password) < MIN_PASSWORD_LENGTH:
        return "Password must be at least %d characters long" % MIN_PASSWORD_LENGTH
    if len(password) > 200:
        return "Password must be at most 200 characters long"
    return None


async def request_reset(
    email: str,
    audience: Optional[str] = None,
    requested_ip: Optional[str] = None,
    limited: bool = False,
) -> bool:
    """
    Mint a reset token for `email` and mail the link.

    Returns True when a mail actually went out — for logging only. Callers must
    respond identically regardless, or they leak which addresses are registered.
    `limited` is for requests anyone can make: it caps the mails per account.
    """
    email = (email or "").strip()
    if not email:
        return False

    pool = await pg.get_pool()
    token = secrets.token_urlsafe(32)
    minutes = settings.password_reset_ttl_minutes
    async with pool.acquire() as conn, conn.transaction():
        # Some addresses were stored with capitals; people rarely type them back.
        # The row lock makes parallel requests queue for the limits below.
        user = await conn.fetchrow(
            "SELECT id, email, account_type, is_active FROM users WHERE lower(email) = lower($1) "
            "ORDER BY email = $1 DESC LIMIT 1 FOR UPDATE",
            email,
        )
        if not user:
            logger.info("Password reset requested for an unknown address")
            return False
        if not user["is_active"]:
            logger.info("Password reset requested for deactivated user %s", user["id"])
            return False

        if limited:
            recent = await conn.fetchrow(
                "SELECT count(*) AS day, "
                "count(*) FILTER (WHERE created_at > now() - make_interval(secs => $2)) AS minute "
                "FROM password_reset_tokens WHERE user_id = $1 AND created_at > now() - interval '1 day'",
                user["id"], RESEND_SECONDS,
            )
            if recent["minute"] or recent["day"] >= MAX_MAILS_PER_DAY:
                logger.info("Password reset for %s not mailed: asked too often", user["id"])
                return False

        account_audience = audience_for(user["account_type"])
        # An admin asking through the public site should still get the admin link:
        # the account decides the surface, not the form that was submitted.
        if audience and audience != account_audience:
            logger.info(
                "Reset requested via the %s form for a %s account; sending the %s link",
                audience, user["account_type"], account_audience,
            )
        audience = account_audience

        # Retire the oldest live tokens once the cap is reached, rather than
        # refusing the request — someone who never received the first mail must
        # still be able to ask again.
        await conn.execute(
            """
            UPDATE password_reset_tokens
               SET used_at = NOW()
             WHERE user_id = $1
               AND used_at IS NULL
               AND expires_at > NOW()
               AND id NOT IN (
                   SELECT id FROM password_reset_tokens
                    WHERE user_id = $1 AND used_at IS NULL AND expires_at > NOW()
                    ORDER BY created_at DESC
                    LIMIT $2
               )
            """,
            user["id"], MAX_ACTIVE_TOKENS - 1,
        )
        token_id = await conn.fetchval(
            """
            INSERT INTO password_reset_tokens
                (user_id, token_hash, audience, expires_at, requested_ip)
            VALUES ($1, $2, $3, now() + make_interval(mins => $4), $5) RETURNING id
            """,
            user["id"], _hash_token(token), audience, minutes, (requested_ip or "")[:45] or None,
        )

    sent = await welcome_email.send_reset(user["email"], _reset_url(token, audience), minutes)
    if not sent:
        # Nobody has this link, and it must not count towards the limits.
        await pool.execute("DELETE FROM password_reset_tokens WHERE id = $1", token_id)
        logger.warning("The password reset email for %s did not go out", user["id"])
    return sent


async def peek(token: str) -> Optional[dict]:
    """
    Look up a token without consuming it, so the reset page can say
    "this link has expired" before the user types a new password.
    """
    if not token:
        return None
    pool = await pg.get_pool()
    row = await pool.fetchrow(
        """
        SELECT t.id, t.user_id, t.audience, t.expires_at, t.used_at,
               u.email, u.is_active
          FROM password_reset_tokens t
          JOIN users u ON u.id = t.user_id
         WHERE t.token_hash = $1
        """,
        _hash_token(token),
    )
    if not row:
        return None
    if row["used_at"] is not None:
        return None
    if row["expires_at"] <= datetime.now(timezone.utc):
        return None
    if not row["is_active"]:
        return None
    return dict(row)


async def consume(token: str, new_password: str) -> Tuple[bool, str]:
    """
    Redeem `token` and set `new_password`. Returns (ok, message).

    The token row is claimed with a conditional UPDATE so two concurrent
    submissions of the same link cannot both succeed.
    """
    error = validate_password(new_password)
    if error:
        return False, error
    if not token:
        return False, "This reset link is invalid or has expired"

    pool = await pg.get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE password_reset_tokens
                       SET used_at = NOW()
                     WHERE token_hash = $1
                       AND used_at IS NULL
                       AND expires_at > NOW()
                    RETURNING id, user_id
                    """,
                    _hash_token(token),
                )
                if not row:
                    return False, "This reset link is invalid or has expired"

                user_id = row["user_id"]
                password_hash = bcrypt.hashpw(
                    new_password.encode(), bcrypt.gensalt(12)
                ).decode()
                result = await conn.execute(
                    "UPDATE users SET password_hash = $1, updated_at = NOW() "
                    "WHERE id = $2 AND is_active = true",
                    password_hash, user_id,
                )
                if result == "UPDATE 0":
                    # Deactivated between minting and redeeming: roll the whole
                    # thing back rather than burn the token on a no-op.
                    raise ResetAborted("This account is no longer active")

                # Any other live link for this account, and every existing
                # session, dies with the reset — otherwise whoever triggered it
                # keeps their access.
                await conn.execute(
                    "UPDATE password_reset_tokens SET used_at = NOW() "
                    "WHERE user_id = $1 AND used_at IS NULL",
                    user_id,
                )
                await conn.execute(
                    "DELETE FROM sessions WHERE user_id = $1", user_id
                )
                # An account that never confirmed its email starts clean.
                await conn.execute(
                    "DELETE FROM passkey_credentials WHERE user_id = $1 AND EXISTS "
                    "(SELECT 1 FROM users WHERE id = $1 AND email_verified_at IS NULL)",
                    user_id,
                )
    except ResetAborted as e:
        return False, str(e)

    logger.info("Password reset completed for %s", user_id)
    return True, "Password updated"


async def invalidate_all(user_id: str) -> None:
    """
    Kill every outstanding reset link for a user. Called when an admin sets a
    password directly, so an older emailed link cannot undo that.
    """
    pool = await pg.get_pool()
    await pool.execute(
        "UPDATE password_reset_tokens SET used_at = NOW() "
        "WHERE user_id = $1 AND used_at IS NULL",
        user_id,
    )
