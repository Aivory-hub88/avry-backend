"""
Authentication service — PostgreSQL-backed (with JSON fallback).

Users and sessions are stored in PostgreSQL when DATABASE_URL is set.
What an account has paid for is read from Postgres (`identity.user_tiers`)
through `app/services/access.py`.
"""

import hashlib
import hmac
import logging
import os
import bcrypt
import jwt
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.models.user import (
    UserCreate, UserLogin, UserResponse,
    Session, TokenPair, AuthResponse,
)
from app.utils.id_generator import generate_id
from app.utils.attribution import sanitize_attribution

# Lazy import so the module loads even if asyncpg isn't installed yet
try:
    from app.database import pg_service as pg
    _PG_AVAILABLE = True
except ImportError:
    _PG_AVAILABLE = False

# ── JWT config ────────────────────────────────────────────────────────────────
from app.services.token_kinds import is_access_payload, is_refresh_payload

from app.services.jwt_secret import JWT_SECRET
from app.services import tiers
JWT_ALGORITHM = "HS256"
# Access tokens last 1 hour by default. They were raised to 12 hours as a
# stopgap while cookie-based sessions couldn't refresh: the user dashboard
# didn't update the aivory_access_token cookie after a client refresh, and
# the admin dashboard couldn't refresh landing-login sessions at all. Both
# refresh properly now (avry-user-dashboard#14, avry-admin-dashboard#1),
# so the short lifetime is back and a leaked token is useful for an hour,
# not half a day. Override with ACCESS_TOKEN_EXPIRE_MINUTES (5 min .. 24 h).
def _access_ttl_minutes() -> int:
    try:
        value = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
    except ValueError:
        value = 60
    return max(5, min(value, 24 * 60))


ACCESS_TOKEN_EXPIRE_MINUTES = _access_ttl_minutes()
# Refresh window: 33 days SLIDING (was 365). Every successful refresh pushes
# the server-side session expiry out another 33 days, so an active user stays signed in
# until they log out themselves; a session idle for 33 days ages out.
# The dashboards refresh silently in the background (keepSessionFresh), so the
# short-lived access token stays short on purpose (stolen-token blast radius);
# only this revocable, server-tracked session lives long. Logout revokes the
# session row. Override with REFRESH_TOKEN_EXPIRE_DAYS (1 .. 730).
def _refresh_ttl_days() -> int:
    try:
        value = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "33"))
    except ValueError:
        value = 33
    return max(1, min(value, 730))


REFRESH_TOKEN_EXPIRE_DAYS = _refresh_ttl_days()


logger = logging.getLogger(__name__)


def _refuse_suspended(user: dict) -> None:
    """A suspended account (is_active = false) gets no session and no new token."""
    if user.get("is_active") is False:
        raise ValueError("This account is suspended. Contact the Aivory team.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PaymentRequiredError(Exception):
    """
    Raised by login() when the account is inside Policy A's 32h no-purchase
    window (see app/services/account_cleanup.py). Carries the purchase
    deadline so the route layer can return it to the frontend.
    """
    def __init__(self, deadline_at: datetime):
        self.deadline_at = deadline_at
        super().__init__("payment_required")


# How Aivory Mail stores a password: sha256$<rounds>$<salt>$<hash>, in hex.
MAIL_HASH = "sha256$"


def _verify_mail_hash(password: str, stored: str) -> bool:
    try:
        _, rounds, salt, expected = stored.split("$")
        state = hashlib.sha256(bytes.fromhex(salt) + password.encode()).digest()
        for _ in range(1, int(rounds)):
            state = hashlib.sha256(state).digest()
        return hmac.compare_digest(state, bytes.fromhex(expected))
    except ValueError:
        return False


class AuthService:
    """Handles authentication, user management, and JWT tokens."""

    def __init__(self, db_service):
        self.db = db_service  # kept for diagnostics / payments / blueprints

    # ── Helpers ───────────────────────────────────────────────────────────────

    def hash_password(self, password: str) -> str:
        return bcrypt.hashpw(password.encode(), bcrypt.gensalt(12)).decode()

    def verify_password(self, password: str, password_hash: str) -> bool:
        if password_hash.startswith(MAIL_HASH):
            return _verify_mail_hash(password, password_hash)
        return bcrypt.checkpw(password.encode(), password_hash.encode())

    async def _keep_as_bcrypt(self, user: dict, password: str) -> None:
        """A password that came from Aivory Mail gets our own format at the first sign-in."""
        try:
            pool = await pg.get_pool()
            await pool.execute(
                "UPDATE users SET password_hash = $1, updated_at = NOW() "
                "WHERE id = $2 AND password_hash = $3",
                self.hash_password(password), user["user_id"], user["password_hash"],
            )
        except Exception as e:
            # The old format still works, so signing in goes on.
            logger.warning(f"Password format not changed for {user['user_id']}: {type(e).__name__}")

    def create_access_token(self, user: dict) -> str:
        payload = {
            "user_id":      user.get("user_id") or user.get("id"),
            "email":        user["email"],
            "account_type": user.get("account_type", "free"),
            "full_name":    user.get("full_name"),
            "username":     user.get("username"),
            "type":         "access",
            "exp": _now() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES),
            "iat": _now(),
        }
        return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

    def create_refresh_token(self, user_id: str, session_id: str) -> str:
        payload = {
            "user_id":    user_id,
            "session_id": session_id,
            "type":       "refresh",
            "exp": _now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
            "iat": _now(),
        }
        return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

    @staticmethod
    def _decode(token: str) -> Optional[dict]:
        try:
            return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        except (jwt.ExpiredSignatureError, jwt.InvalidTokenError):
            return None

    def verify_token(self, token: str) -> Optional[dict]:
        """Verify an ACCESS token (what every bearer-authenticated route needs).

        Refresh tokens are rejected even though they share the signing
        secret — see app/services/token_kinds.py.
        """
        payload = self._decode(token)
        return payload if payload and is_access_payload(payload) else None

    def verify_refresh_token(self, token: str) -> Optional[dict]:
        """Verify a REFRESH token (refresh, logout); access tokens are rejected."""
        payload = self._decode(token)
        return payload if payload and is_refresh_payload(payload) else None

    # ── Tier helpers ──────────────────────────────────────────────────────────

    #: Display defaults before the credit ledger overrides them (unchanged).

    def _compute_tier(self, user_id: str, account_type: str) -> dict:
        """
        Tier / credits shown on the user object (login, refresh, /auth/me).

        The rule lives in `app/services/access.py`. This used to scan the
        legacy JSON payments/diagnostics/snapshots/blueprints stores on every
        call before overlaying Postgres; those stores are empty since payments
        moved to `identity.user_tiers`, so the scan only cost time.

        This path is best-effort for DISPLAY: an unreadable entitlement table
        shows `free` (a partner: Enterprise, so a blip doesn't look like a
        downgrade). Gates must not rely on it; they call
        `GET /api/v1/entitlements/access`, which answers 503 instead.
        """
        from app.services import access, entitlement_state

        if account_type == "superadmin":
            return dict(
                tier="enterprise", is_subscribed=True,
                has_diagnostic=True, has_snapshot=True, has_blueprint=True,
                credits=2000, credits_max=2000,
            )

        live = entitlement_state.get_entitlements(user_id)
        if live is None:
            logger.warning("Entitlements unreadable for %s; /auth/me shows the fallback tier", user_id)
            state = access.decide(account_type)
            if account_type == "partner":
                state.update(tier="enterprise", subscription_tier="enterprise", is_subscribed=True)
        else:
            state = access.decide(account_type, row_tier=live.get("tier"), features=live.get("features") or [])

        tier = state["tier"]
        if account_type == "partner" and state["is_subscribed"]:
            # Partners: everything on, credits = the plan's allowance (no ledger overlay).
            allowance = tiers.TIER_ALLOWANCES[tier]
            return dict(
                tier=tier, is_subscribed=True,
                has_diagnostic=True, has_snapshot=True, has_blueprint=True,
                credits=allowance, credits_max=allowance,
            )

        features = set(state["features"])
        # Same rule as the ledger (credit_service): no live plan, no monthly
        # credits; the live snapshot below overlays the real balance.
        default = tiers.monthly_allowance(state.get("subscription_tier") or tier, account_type)
        info = dict(
            tier=tier,
            is_subscribed=state["is_subscribed"],
            has_diagnostic="snapshot" in features,
            has_snapshot="snapshot" in features,
            has_blueprint="blueprint" in features,
            credits=default,
            credits_max=default,
        )
        if account_type != "partner" and live is not None:
            credits = entitlement_state.get_credit_snapshot(user_id)
            if credits and not credits.get("unlimited"):
                if credits.get("balance") is not None:
                    info["credits"] = int(credits["balance"])
                if credits.get("allowance") is not None:
                    info["credits_max"] = int(credits["allowance"])
        return info

    @staticmethod
    def _email_verified(user: dict, issued_at: Optional[int]) -> bool:
        """Only for tokens issued after the confirmation."""
        verified = user.get("email_verified_at")
        if not verified:
            return False
        return issued_at is None or issued_at >= int(verified.timestamp())

    def _build_user_response(self, user: dict, issued_at: Optional[int] = None) -> UserResponse:
        user_id      = user.get("user_id") or user.get("id")
        account_type = user.get("account_type", "free")
        tier_info    = self._compute_tier(user_id, account_type)

        created = user.get("created_at")
        if isinstance(created, str):
            created = datetime.fromisoformat(created)

        return UserResponse(
            user_id=user_id,
            email=user["email"],
            account_type=account_type,
            company_name=user.get("company_name"),
            created_at=created or _now(),
            email_verified=self._email_verified(user, issued_at),
            allowed_modules=user.get("allowed_modules"),
            **tier_info,
        )

    # ── PostgreSQL user lookup ────────────────────────────────────────────────

    async def _pg_get_user_by_email(self, email: str) -> Optional[dict]:
        if not _PG_AVAILABLE:
            return None
        try:
            if not await pg.is_available():
                return None
            return await pg.get_user_by_email(email)
        except Exception as e:
            print(f"[PG] get_user_by_email error: {e}")
            return None

    async def _pg_get_user_by_id(self, user_id: str) -> Optional[dict]:
        if not _PG_AVAILABLE:
            return None
        try:
            if not await pg.is_available():
                return None
            return await pg.get_user_by_id(user_id)
        except Exception as e:
            print(f"[PG] get_user_by_id error: {e}")
            return None

    # ── Core auth operations ──────────────────────────────────────────────────

    async def register(self, user_data: UserCreate) -> AuthResponse:
        pg_up = _PG_AVAILABLE and await pg.is_available()

        # ── Duplicate-check ───────────────────────────────────────────────────
        if pg_up:
            if await pg.email_exists(user_data.email):
                raise ValueError("Email already registered")
        else:
            users = self.db.load_all_json("users")
            if any(u.get("email") == user_data.email for u in users):
                raise ValueError("Email already registered")

        user_id       = generate_id("user")
        password_hash = self.hash_password(user_data.password)
        attribution   = sanitize_attribution(user_data.attribution)

        # ── Persist user ──────────────────────────────────────────────────────
        if pg_up:
            row = await pg.insert_user(
                user_id=user_id,
                email=user_data.email,
                password_hash=password_hash,
                account_type="free",
                company_name=user_data.company_name,
                attribution=attribution,
            )
            user = {
                "user_id":      row["id"],
                "id":           row["id"],
                "email":        row["email"],
                "account_type": row["account_type"],
                "company_name": row.get("company_name"),
                "password_hash": password_hash,
                "created_at":   row["created_at"],
                "updated_at":   row["updated_at"],
            }
        else:
            user = {
                "user_id":      user_id,
                "email":        user_data.email,
                "password_hash": password_hash,
                "account_type": "free",
                "company_name": user_data.company_name,
                "attribution":  attribution,
                "created_at":   _now().isoformat(),
                "updated_at":   _now().isoformat(),
            }
            self.db.save_json("users", user_id, user)

        # ── Session & tokens ──────────────────────────────────────────────────
        session_id    = generate_id("session")
        refresh_token = self.create_refresh_token(user_id, session_id)
        access_token  = self.create_access_token(user)
        expires_at    = _now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

        if pg_up:
            await pg.insert_session(session_id, user_id, refresh_token, expires_at)
        else:
            self.db.save_json("sessions", session_id, {
                "session_id":    session_id,
                "user_id":       user_id,
                "refresh_token": refresh_token,
                "expires_at":    expires_at.isoformat(),
                "created_at":    _now().isoformat(),
            })

        return AuthResponse(
            user=self._build_user_response(user),
            tokens=TokenPair(access_token=access_token, refresh_token=refresh_token),
        )

    async def login(self, credentials: UserLogin) -> AuthResponse:
        pg_up = _PG_AVAILABLE and await pg.is_available()

        # ── Find user ─────────────────────────────────────────────────────────
        if pg_up:
            user = await pg.get_user_by_email(credentials.email)
            if user:
                # Map 'id' → 'user_id' for consistency
                user = dict(user)
                user.setdefault("user_id", user.get("id"))
        else:
            users = self.db.load_all_json("users")
            user  = next((u for u in users if u.get("email") == credentials.email), None)

        if not user:
            raise ValueError("Invalid email or password")

        if not self.verify_password(credentials.password, user["password_hash"]):
            raise ValueError("Invalid email or password")

        if pg_up and user["password_hash"].startswith(MAIL_HASH):
            await self._keep_as_bcrypt(user, credentials.password)

        return await self.complete_login(user, pg_up)

    async def complete_login(self, user: dict, pg_up: bool) -> AuthResponse:
        """Everything after the credential check: payment gate, session, tokens.

        Shared by password login and passkey login, so a passkey can never
        skip the Policy A gate.
        """
        _refuse_suspended(user)

        # ── Policy A gate: block login while the account is inside its 32h
        # no-purchase window (see app/services/account_cleanup.py). Only
        # meaningful when Postgres is up — the JSON fallback store has no
        # payment_orders to check against, so no gate applies there.
        user_id_for_gate = user.get("user_id") or user.get("id")
        if pg_up:
            try:
                from app.services import account_cleanup
                deadline = await account_cleanup.check_payment_required(user_id_for_gate)
            except Exception:
                deadline = None
            if deadline is not None:
                raise PaymentRequiredError(deadline)

        # ── Session & tokens ──────────────────────────────────────────────────
        user_id       = user.get("user_id") or user.get("id")
        session_id    = generate_id("session")
        refresh_token = self.create_refresh_token(user_id, session_id)
        access_token  = self.create_access_token(user)
        expires_at    = _now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)

        if pg_up:
            await pg.insert_session(session_id, user_id, refresh_token, expires_at)
        else:
            self.db.save_json("sessions", session_id, {
                "session_id":    session_id,
                "user_id":       user_id,
                "refresh_token": refresh_token,
                "expires_at":    expires_at.isoformat(),
                "created_at":    _now().isoformat(),
            })

        return AuthResponse(
            user=self._build_user_response(user),
            tokens=TokenPair(access_token=access_token, refresh_token=refresh_token),
        )

    async def refresh_access_token(self, refresh_token: str) -> TokenPair:
        payload = self.verify_refresh_token(refresh_token)
        if not payload:
            raise ValueError("Invalid or expired refresh token")

        session_id = payload.get("session_id")
        user_id    = payload.get("user_id")
        pg_up      = _PG_AVAILABLE and await pg.is_available()

        if pg_up:
            session = await pg.get_session_by_id(session_id)
        else:
            session = self.db.load_json("sessions", session_id)

        if not session:
            raise ValueError("Session not found")

        expires = session.get("expires_at")
        if isinstance(expires, str):
            expires = datetime.fromisoformat(expires)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if _now() > expires:
            raise ValueError("Session expired")

        # Sliding window: activity extends the session another full window.
        # No rotation (same refresh token back) — rotation without a grace
        # window logs out sibling tabs/pollers racing the same refresh.
        new_expires_at = _now() + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
        try:
            if pg_up:
                await pg.update_session_expiry(session_id, new_expires_at)
            else:
                session["expires_at"] = new_expires_at.isoformat()
                self.db.save_json("sessions", session_id, session)
        except Exception:
            # Persistence of the slide must never fail the refresh itself —
            # worst case the session keeps its previous (still valid) expiry.
            pass

        if pg_up:
            user = await pg.get_user_by_id(user_id)
            if user:
                user = dict(user)
                user.setdefault("user_id", user.get("id"))
        else:
            user = self.db.load_json("users", user_id)

        if not user:
            raise ValueError("User not found")
        _refuse_suspended(user)

        # The refresh JWT carries its own `exp`, fixed at issue time, so a
        # sliding session row alone would still die at login + window. Re-issue
        # the JWT for the SAME session_id so its lifetime slides too. The old
        # token stays valid until its own exp (the session row, not the token
        # string, is what is checked), so racing tabs/pollers are not logged out.
        return TokenPair(
            access_token=self.create_access_token(user),
            refresh_token=self.create_refresh_token(user_id, session_id),
        )

    async def logout(self, refresh_token: str) -> bool:
        payload = self.verify_refresh_token(refresh_token)
        if not payload:
            return False

        session_id = payload.get("session_id")
        pg_up = _PG_AVAILABLE and await pg.is_available()

        if pg_up:
            return await pg.delete_session(session_id)
        else:
            return self.db.delete_json("sessions", session_id)

    async def get_current_user(self, access_token: str) -> Optional[UserResponse]:
        payload = self.verify_token(access_token)
        if not payload:
            return None

        user_id = payload.get("user_id")
        pg_up   = _PG_AVAILABLE and await pg.is_available()

        if pg_up:
            user = await pg.get_user_by_id(user_id)
            if user:
                user = dict(user)
                user.setdefault("user_id", user.get("id"))
        else:
            user = self.db.load_json("users", user_id)

        if not user or user.get("is_active") is False:
            return None

        # A token without `iat` cannot be placed before or after the confirmation.
        return self._build_user_response(user, issued_at=int(payload.get("iat") or 0))

    async def get_user_from_refresh_token(self, refresh_token: str) -> Optional[dict]:
        payload = self.verify_refresh_token(refresh_token)
        if not payload:
            return None
        pg_up = _PG_AVAILABLE and await pg.is_available()
        if pg_up:
            return await pg.get_user_from_refresh_token(refresh_token)
        session_id = payload.get("session_id")
        session    = self.db.load_json("sessions", session_id)
        if not session:
            return None
        return self.db.load_json("users", session.get("user_id"))

    async def migrate_ids_to_user(
        self, user_id: str,
        diagnostic_id: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        blueprint_id: Optional[str] = None,
    ) -> dict:
        migrated = {"diagnostic": False, "snapshot": False, "blueprint": False}
        for kind, item_id in [
            ("diagnostic", diagnostic_id),
            ("snapshot",   snapshot_id),
            ("blueprint",  blueprint_id),
        ]:
            if not item_id:
                continue
            try:
                rec = self.db.load_json(f"{kind}s", item_id)
                if rec and not rec.get("user_id"):
                    rec["user_id"] = user_id
                    self.db.save_json(f"{kind}s", item_id, rec)
                    migrated[kind] = True
            except Exception:
                pass
        return migrated
