"""
Confirming that an account can read the inbox it signed up with.

A code typed into the signed-in session, not a link: someone who receives a
mail they did not ask for cannot confirm a stranger's account by clicking it.
"""

import hashlib
import hmac
import logging
import secrets

from app.database import pg_service as pg
from app.services import welcome_email
from app.services.jwt_secret import JWT_SECRET

logger = logging.getLogger(__name__)

CODE_MINUTES = 15
MAX_ATTEMPTS = 5  # per code
RESEND_SECONDS = 60
MAX_CODES_PER_DAY = 6

_EXPIRED = "This code is wrong or has expired"


class VerificationError(Exception):
    """Carries a message for the user and the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _hash(user_id: str, code: str) -> str:
    # Keyed: a million codes are quick to try against a plain hash.
    return hmac.new(JWT_SECRET.encode(), f"email-code:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


async def _pool():
    if not await pg.is_available():
        raise VerificationError("Email confirmation is unavailable right now", 503)
    return await pg.get_pool()


async def send_code(user_id: str) -> None:
    """Mail a new code. It replaces any earlier one."""
    pool = await _pool()
    code = f"{secrets.randbelow(10**6):06d}"
    async with pool.acquire() as conn, conn.transaction():
        # The row lock makes parallel requests queue for the limits below.
        user = await conn.fetchrow(
            "SELECT email, email_verified_at FROM users WHERE id = $1 AND is_active = true FOR UPDATE", user_id
        )
        if not user:
            raise VerificationError("Invalid or expired token", 401)
        if user["email_verified_at"]:
            raise VerificationError("This address is already confirmed. Sign in again", 409)
        recent = await conn.fetchrow(
            "SELECT count(*) AS day, "
            "count(*) FILTER (WHERE created_at > now() - make_interval(secs => $2)) AS minute "
            "FROM email_verification_codes WHERE user_id = $1 AND created_at > now() - interval '1 day'",
            user_id, RESEND_SECONDS,
        )
        if recent["minute"]:
            raise VerificationError("A code was just sent. Wait a minute before asking for another", 429)
        if recent["day"] >= MAX_CODES_PER_DAY:
            raise VerificationError("Too many codes today. Try again tomorrow", 429)
        await conn.execute(
            "UPDATE email_verification_codes SET used_at = now() WHERE user_id = $1 AND used_at IS NULL", user_id
        )
        code_id = await conn.fetchval(
            "INSERT INTO email_verification_codes (user_id, code_hash, expires_at) "
            "VALUES ($1, $2, now() + make_interval(mins => $3)) RETURNING id",
            user_id, _hash(user_id, code), CODE_MINUTES,
        )

    if not await welcome_email.send_code(user["email"], code, CODE_MINUTES):
        # Nothing arrived, so it must not count towards the limits.
        await pool.execute("DELETE FROM email_verification_codes WHERE id = $1", code_id)
        raise VerificationError("The code could not be sent. Try again in a moment", 503)


async def verify(user_id: str, code: str) -> dict:
    """Confirm the address and return the user, or raise VerificationError."""
    code = "".join((code or "").split())
    pool = await _pool()
    # Counted before it is compared, in one statement, so parallel guesses
    # cannot get more attempts than one after another.
    row = await pool.fetchrow(
        "UPDATE email_verification_codes SET attempts = attempts + 1 "
        "WHERE user_id = $1 AND used_at IS NULL AND expires_at > now() AND attempts < $2 "
        "RETURNING id, code_hash",
        user_id, MAX_ATTEMPTS,
    )
    if not row or not hmac.compare_digest(row["code_hash"], _hash(user_id, code)):
        raise VerificationError(_EXPIRED)

    async with pool.acquire() as conn, conn.transaction():
        used = await conn.fetchval(
            "UPDATE email_verification_codes SET used_at = now() WHERE id = $1 AND used_at IS NULL RETURNING id",
            row["id"],
        )
        if not used:
            raise VerificationError(_EXPIRED)
        await conn.execute(
            "UPDATE users SET email_verified_at = now(), updated_at = now() "
            "WHERE id = $1 AND email_verified_at IS NULL",
            user_id,
        )
    logger.info("Email confirmed for %s", user_id)
    return await pg.get_user_by_id(user_id)
