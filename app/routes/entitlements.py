"""
Entitlement API — turns a *verified* payment into real access.

avry-payments owns the Midtrans conversation; this service owns identity, so
after payments has confirmed settlement with Midtrans it calls in here to apply
the effect:

    POST /api/v1/entitlements/internal/grant   (X-Internal-Token)

Idempotency is enforced in Postgres, not by the caller: `billing.entitlement_grants`
has the order_id as its primary key, so a Midtrans notification retry (or a
webhook racing the browser's confirm call) applies the grant exactly once. The
insert happens in the same transaction as the effect, so a crash rolls back both.

Product -> effect, following the pricing page and credit_service.TIER_ALLOWANCES:

    operational   -> tier 'operational' (1,500 credits/mo), 31 days
    business      -> tier 'business'    (7,500 credits/mo), 31 days
    operational_annual / business_annual -> the same tier for 365 days
    enterprise    -> tier 'enterprise'  (90,000 credits/mo)
    ai_snapshot   -> feature 'snapshot'
    ai_blueprint  -> feature 'blueprint'
    ai_fullstack  -> features 'snapshot' + 'blueprint', plus 1 month of tier 'business'
    ai_starter    -> features 'snapshot' + 'blueprint', plus 1 month of tier 'operational'
    credits_<n>   -> +n credits on top of the current balance
    mail_annual   -> Aivory Mail plan: 15 mailboxes for 365 days
    mail_extra_1 / _5 / _10 -> +1 / +5 / +10 mailboxes on top
    mail_assistant -> Mail Assistant for 30 days (one subscription per team)
    suite_5 / suite_10 / suite_15 -> Aivory Suite for a team of 5 / 10 / 15
    people, 31 days (recorded here and synced to the Suite server, like Mail)
    (Mail products are recorded here, then synced to avry-mail's account API
    before the grant commits; if Mail can't be reached the grant fails so
    payments retries.)
"""

import json
import logging
import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.routes.deps import current_payload
from app.services import access, credit_service, feature_uses, mail_sync, suite_sync

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/entitlements", tags=["entitlements"])

# Subscription products -> the tier stored in identity.user_tiers.
#
# Product id and stored tier are now the SAME canonical string (the 2026
# rebrand names), so a grant no longer translates between two vocabularies.
# The pre-rebrand product ids are kept as read-only entries because orders
# placed before the rebrand still carry them and may be re-notified by
# Midtrans at any time.
TIER_PRODUCTS = {
    "operational": "operational",
    "business": "business",
    "enterprise": "enterprise",
    # Annual billing: the same tier, paid for a year up front (see
    # ANNUAL_PRODUCTS for the length). Priced in avry-payments' pricing.py.
    "operational_annual": "operational",
    "business_annual": "business",
    # Legacy product ids -> their canonical tier.
    "foundation": "operational",
    "pro": "business",
    "acceleration": "business",
    "intelligence": "enterprise",
}

# One-off products -> the flag(s) appended to identity.user_tiers.features.
# A product may unlock more than one feature (the bundle unlocks both), so the
# value is always a tuple even when it holds a single flag.
FEATURE_PRODUCTS = {
    "ai_starter": ("snapshot", "blueprint"),
    "ai_snapshot": ("snapshot",),
    "ai_blueprint": ("blueprint",),
    "ai_fullstack": ("snapshot", "blueprint"),
    # Legacy ids for the same two products, used by the dashboard's feature cards.
    "ai_diagnostic": ("snapshot",),
    "ai_bundle": ("snapshot", "blueprint"),
    "full_stack": ("snapshot", "blueprint"),
}

# The bundle also carries one month of the Business plan (the pricing page
# lists it: "Includes 1 month Business plan"). Applied on top of the features
# above, never as a downgrade: an enterprise customer, or a live Business
# subscriber buying the Operational month, keeps their tier and expiry untouched.
BUNDLE_BONUS_TIER = {
    "ai_starter": "operational",
    "ai_fullstack": "business",
    "ai_bundle": "business",
    "full_stack": "business",
}

# Aivory Mail. Ids and prices live in avry-payments' pricing.py; keep in step.
MAIL_BASE_MAILBOXES = 15
MAIL_PLAN_DAYS = 365
MAIL_ASSISTANT_DAYS = 30
MAIL_PLAN_DELTA = {
    "mail_annual_5": -10,   # 5 base seats (15 - 10)
    "mail_annual_10": -5,   # 10 base seats (15 - 5)
    "mail_annual": 0,       # 15 base seats
}
MAIL_PRODUCTS = frozenset(
    {"mail_annual_5", "mail_annual_10", "mail_annual", "mail_extra_1", "mail_extra_5", "mail_extra_10", "mail_storage_50", "mail_assistant"}
)
MAIL_EXTRA_MAILBOXES = {"mail_extra_1": 1, "mail_extra_5": 5, "mail_extra_10": 10}
MAIL_STORAGE_PACKS = {"mail_storage_50": 50}
GIB = 1024 ** 3

# Aivory Suite, a monthly plan per team: product -> (people, price in USD). Ids
# and prices live in avry-payments' pricing.py; keep in step. The price is only
# used to convert the days that are left when a team changes size.
SUITE_PRODUCTS = {"suite_5": (5, 10), "suite_10": (10, 19), "suite_15": (15, 29)}
COMPASS_PRODUCTS = {"compass_starter": (1, 19), "compass_growth": (3, 39), "compass_team": (10, 69)}
DRIVE_STORAGE_PRODUCTS = {"drive_storage_200": (200, 3), "drive_storage_500": (500, 6), "drive_storage_1000": (1000, 10), "drive_storage_2000": (2000, 18)}

SUBSCRIPTION_DAYS = 31
ANNUAL_SUBSCRIPTION_DAYS = 365
ANNUAL_PRODUCTS = frozenset({"operational_annual", "business_annual"})


def _subscription_days(product: str) -> int:
    """How long one purchase of a subscription product lasts."""
    return ANNUAL_SUBSCRIPTION_DAYS if product in ANNUAL_PRODUCTS else SUBSCRIPTION_DAYS

_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS billing;
CREATE TABLE IF NOT EXISTS billing.entitlement_grants (
    order_id   TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    product    TEXT NOT NULL,
    amount_usd NUMERIC(12,2),
    detail     JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS entitlement_grants_user_idx
    ON billing.entitlement_grants (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS billing.mail_claims (
    address    TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS mail_claims_user_idx ON billing.mail_claims (user_id);
CREATE TABLE IF NOT EXISTS billing.mail_entitlements (
    user_id               TEXT PRIMARY KEY,
    extra_mailboxes       INTEGER NOT NULL DEFAULT 0,
    extra_storage_gb      INTEGER NOT NULL DEFAULT 0,
    plan_expires_at       TIMESTAMPTZ,
    assistant_expires_at  TIMESTAMPTZ,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE billing.mail_entitlements ADD COLUMN IF NOT EXISTS extra_storage_gb INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS billing.suite_entitlements (
    user_id     TEXT PRIMARY KEY,
    seats       INTEGER NOT NULL,
    price_usd   NUMERIC(12,2) NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Renewing adds a month to what is left. Changing size keeps the value of what is
# left: 20 days of the $10 plan are worth 20 * 10 / 29 days of the $29 one.
_SUITE_UPSERT = """
    INSERT INTO billing.suite_entitlements (user_id, seats, price_usd, expires_at, updated_at)
    VALUES (%s, %s, %s, now() + make_interval(days => %s), now())
    ON CONFLICT (user_id) DO UPDATE
       SET expires_at = now()
               + GREATEST(billing.suite_entitlements.expires_at - now(), interval '0')
                 * (billing.suite_entitlements.price_usd / EXCLUDED.price_usd)::float8
               + make_interval(days => %s),
           seats = EXCLUDED.seats,
           price_usd = EXCLUDED.price_usd,
           updated_at = now()
    RETURNING seats, expires_at
"""

# One statement per Mail product. Each returns the user's resulting state so the
# value synced to Mail is exactly what was stored. The upsert row-locks the
# user's entitlement until commit, so two concurrent grants for one user queue.
_MAIL_UPSERT_PLAN = """
    INSERT INTO billing.mail_entitlements (user_id, extra_mailboxes, plan_expires_at, updated_at)
    VALUES (%s, %s, now() + make_interval(days => %s), now())
    ON CONFLICT (user_id) DO UPDATE
       SET extra_mailboxes = CASE
               WHEN billing.mail_entitlements.plan_expires_at IS NULL
                   THEN billing.mail_entitlements.extra_mailboxes + %s
               ELSE GREATEST(billing.mail_entitlements.extra_mailboxes, %s)
           END,
           plan_expires_at = GREATEST(
               COALESCE(billing.mail_entitlements.plan_expires_at, now()), now()
           ) + make_interval(days => %s),
           updated_at = now()
    RETURNING extra_mailboxes, plan_expires_at, assistant_expires_at, extra_storage_gb
"""
_MAIL_UPSERT_EXTRA = """
    INSERT INTO billing.mail_entitlements (user_id, extra_mailboxes, updated_at)
    VALUES (%s, %s, now())
    ON CONFLICT (user_id) DO UPDATE
       SET extra_mailboxes = billing.mail_entitlements.extra_mailboxes + %s,
           updated_at = now()
    RETURNING extra_mailboxes, plan_expires_at, assistant_expires_at, extra_storage_gb
"""
_MAIL_UPSERT_STORAGE = """
    INSERT INTO billing.mail_entitlements (user_id, extra_storage_gb, updated_at)
    VALUES (%s, %s, now())
    ON CONFLICT (user_id) DO UPDATE
       SET extra_storage_gb = billing.mail_entitlements.extra_storage_gb + %s,
           updated_at = now()
    RETURNING extra_mailboxes, plan_expires_at, assistant_expires_at, extra_storage_gb
"""
_MAIL_UPSERT_ASSISTANT = """
    INSERT INTO billing.mail_entitlements (user_id, assistant_expires_at, updated_at)
    VALUES (%s, now() + make_interval(days => %s), now())
    ON CONFLICT (user_id) DO UPDATE
       SET assistant_expires_at = GREATEST(
               COALESCE(billing.mail_entitlements.assistant_expires_at, now()), now()
           ) + make_interval(days => %s),
           updated_at = now()
    RETURNING extra_mailboxes, plan_expires_at, assistant_expires_at, extra_storage_gb
"""


def require_internal_token(x_internal_token: Optional[str] = Header(None)) -> None:
    """
    Shared-secret auth for trusted server-to-server callers (avry-payments).

    Prefers a dedicated INTERNAL_SERVICE_TOKEN; falls back to the existing
    bridge secret so this endpoint works on hosts that only have that set.
    """
    expected = os.getenv("INTERNAL_SERVICE_TOKEN") or os.getenv("TELEGRAM_GATEWAY_TOKEN")
    if not expected:
        raise HTTPException(status_code=503, detail="Internal token not configured")
    if not x_internal_token or not secrets.compare_digest(x_internal_token, expected):
        raise HTTPException(status_code=403, detail="Forbidden")


class GrantRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    product: str = Field(min_length=1, max_length=64)
    order_id: str = Field(min_length=1, max_length=128)
    amount_usd: float = Field(default=0, ge=0)


def _connect():
    import psycopg2

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL not set — entitlements require Postgres")
    return psycopg2.connect(dsn, connect_timeout=5)


def _ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(_SCHEMA_SQL)
    conn.commit()


def _credits_for(product: str) -> Optional[int]:
    if not product.startswith("credits_"):
        return None
    try:
        return int(product.split("_", 1)[1])
    except (IndexError, ValueError):
        return None


def _grant_mail(cur, user_id: str, product: str) -> dict:
    """
    Record a Mail purchase and push the resulting quota to avry-mail.

    Runs inside the grant's open transaction: the Mail PUT happens before the
    commit, so a Mail failure rolls back the order's idempotency claim and the
    retry starts clean. The PUT carries absolute values, so a commit that fails
    after Mail accepted it is repaired by the same retry.

    Mail's account has one expiry and one quota, so:
      * the Mail PUT is only sent once a plan exists (`plan_expires_at` set);
        extras bought first are stored here and go out with the plan. Sending
        an account without an expiry would make it permanent.
      * `mail_assistant` has no field in Mail (it is an assistant-service
        entitlement), so it is recorded here only and makes no Mail call.
    """
    if product in MAIL_PLAN_DELTA:
        delta = MAIL_PLAN_DELTA[product]
        cur.execute(_MAIL_UPSERT_PLAN, (user_id, delta, MAIL_PLAN_DAYS, delta, delta, MAIL_PLAN_DAYS))
    elif product in MAIL_EXTRA_MAILBOXES:
        n = MAIL_EXTRA_MAILBOXES[product]
        cur.execute(_MAIL_UPSERT_EXTRA, (user_id, n, n))
    elif product in MAIL_STORAGE_PACKS:
        gb = MAIL_STORAGE_PACKS[product]
        cur.execute(_MAIL_UPSERT_STORAGE, (user_id, gb, gb))
    else:  # mail_assistant
        cur.execute(_MAIL_UPSERT_ASSISTANT, (user_id, MAIL_ASSISTANT_DAYS, MAIL_ASSISTANT_DAYS))
    extra, plan_expires_at, assistant_expires_at, extra_storage_gb = cur.fetchone()
    max_mailboxes = MAIL_BASE_MAILBOXES + int(extra)
    max_storage_bytes = (max_mailboxes * 2 + int(extra_storage_gb or 0)) * GIB

    synced = False
    if product != "mail_assistant" and plan_expires_at is not None:
        cur.execute("SELECT email FROM identity.users WHERE id = %s", (user_id,))
        row = cur.fetchone()
        owner_email = row[0] if row and row[0] else None
        if not owner_email:
            # Mail requires owner_email and retrying cannot invent one.
            raise mail_sync.MailRejected(400, "user has no email address")
        mail_sync.put_account(user_id, owner_email, max_mailboxes, plan_expires_at, max_storage_bytes=max_storage_bytes)
        synced = True
    return {
        "max_mailboxes": max_mailboxes,
        "extra_storage_gb": int(extra_storage_gb or 0),
        "max_storage_bytes": max_storage_bytes,
        "plan_expires_at": plan_expires_at.isoformat() if plan_expires_at else None,
        "assistant_expires_at": assistant_expires_at.isoformat() if assistant_expires_at else None,
        "mail_synced": synced,
    }


def _grant_suite(cur, user_id: str, product: str) -> dict:
    """
    Record a Suite purchase and push the plan to the Suite server.

    Like Mail: the PUT happens before the commit and carries absolute values, so
    a failure rolls back the order's claim and payments' retry starts clean.
    """
    seats, price = SUITE_PRODUCTS[product]
    cur.execute(_SUITE_UPSERT, (user_id, seats, price, SUBSCRIPTION_DAYS, SUBSCRIPTION_DAYS))
    seats, expires_at = cur.fetchone()
    cur.execute("SELECT email FROM identity.users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if not row or not row[0]:
        raise suite_sync.SuiteRejected("user has no email address")
    suite_sync.put_plan(user_id, row[0], seats, expires_at)
    return {"seats": seats, "expires_at": expires_at.isoformat()}


@router.post("/internal/grant", dependencies=[Depends(require_internal_token)])
def grant_entitlement(body: GrantRequest):
    """
    Apply the entitlement for a settled order, exactly once.

    Returns `{"ok": true, "already_granted": true}` when the order has already
    been applied — that is a success, not an error, because Midtrans retries.
    """
    product = body.product
    credits = _credits_for(product)

    if (
        product not in TIER_PRODUCTS
        and product not in FEATURE_PRODUCTS
        and product not in MAIL_PRODUCTS
        and product not in SUITE_PRODUCTS
        and product not in COMPASS_PRODUCTS
        and product not in DRIVE_STORAGE_PRODUCTS
        and credits is None
    ):
        # Wallet top-ups stay inside avry-payments; anything else is unknown and
        # must not silently succeed.
        raise HTTPException(status_code=400, detail=f"No entitlement mapping for '{product}'")

    conn = _connect()
    try:
        _ensure_schema(conn)

        with conn.cursor() as cur:
            # Claim the order first. If another caller already has it, the
            # insert affects no rows and we stop here without re-applying.
            cur.execute(
                """
                INSERT INTO billing.entitlement_grants (order_id, user_id, product, amount_usd)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (order_id) DO NOTHING
                """,
                (body.order_id, body.user_id, product, body.amount_usd),
            )
            if cur.rowcount == 0:
                conn.rollback()
                logger.info("Entitlement for order %s already granted", body.order_id)
                return {"ok": True, "already_granted": True, "order_id": body.order_id}

            cur.execute("SELECT id FROM identity.users WHERE id = %s", (body.user_id,))
            if cur.fetchone() is None:
                conn.rollback()
                raise HTTPException(status_code=404, detail=f"Unknown user {body.user_id}")

            detail: dict = {"product": product}

            if product in TIER_PRODUCTS:
                tier = TIER_PRODUCTS[product]
                days = _subscription_days(product)
                cur.execute(
                    """
                    INSERT INTO identity.user_tiers (user_id, tier, expires_at, updated_at)
                    VALUES (%s, %s, now() + make_interval(days => %s), now())
                    ON CONFLICT (user_id) DO UPDATE
                       SET tier = EXCLUDED.tier,
                           -- extend from whichever is later, so renewing early
                           -- never shortens a subscription
                           expires_at = GREATEST(
                               COALESCE(identity.user_tiers.expires_at, now()), now()
                           ) + make_interval(days => %s),
                           updated_at = now()
                    RETURNING tier, expires_at
                    """,
                    (body.user_id, tier, days, days),
                )
                row = cur.fetchone()
                cur.execute(
                    "UPDATE identity.users SET account_type='paid', updated_at=now() "
                    "WHERE id=%s AND account_type NOT IN ('admin','superadmin','demo','partner')",
                    (body.user_id,),
                )
                detail.update({"tier": row[0], "expires_at": row[1].isoformat()})

            elif product in MAIL_PRODUCTS:
                detail.update(_grant_mail(cur, body.user_id, product))

            elif product in SUITE_PRODUCTS:
                detail.update(_grant_suite(cur, body.user_id, product))

            elif product in COMPASS_PRODUCTS:
                companies, _price = COMPASS_PRODUCTS[product]
                cur.execute(
                    """
                    INSERT INTO identity.user_tiers (user_id, tier, features, updated_at)
                    VALUES (%s, 'free', %s::jsonb, now())
                    ON CONFLICT (user_id) DO UPDATE
                       SET features = (
                               SELECT COALESCE(jsonb_agg(DISTINCT f), '[]'::jsonb)
                               FROM jsonb_array_elements(
                                   COALESCE(identity.user_tiers.features, '[]'::jsonb)
                                   || EXCLUDED.features
                               ) AS f
                           ),
                           updated_at = now()
                    RETURNING features
                    """,
                    (body.user_id, json.dumps([product])),
                )
                cur.execute(
                    "UPDATE identity.users SET account_type='paid', updated_at=now() "
                    "WHERE id=%s AND account_type NOT IN ('admin','superadmin','demo','partner')",
                    (body.user_id,),
                )
                detail.update({"compass_plan": product, "companies": companies})

            elif product in DRIVE_STORAGE_PRODUCTS:
                storage_gb, _price = DRIVE_STORAGE_PRODUCTS[product]
                cur.execute(
                    """
                    INSERT INTO identity.user_tiers (user_id, tier, features, updated_at)
                    VALUES (%s, 'free', %s::jsonb, now())
                    ON CONFLICT (user_id) DO UPDATE
                       SET features = (
                               SELECT COALESCE(jsonb_agg(DISTINCT f), '[]'::jsonb)
                               FROM jsonb_array_elements(
                                   COALESCE(identity.user_tiers.features, '[]'::jsonb)
                                   || EXCLUDED.features
                               ) AS f
                           ),
                           updated_at = now()
                    RETURNING features
                    """,
                    (body.user_id, json.dumps([product])),
                )
                cur.execute(
                    "UPDATE identity.users SET account_type='paid', updated_at=now() "
                    "WHERE id=%s AND account_type NOT IN ('admin','superadmin','demo','partner')",
                    (body.user_id,),
                )
                detail.update({"drive_storage": product, "storage_gb": storage_gb})

            elif product in FEATURE_PRODUCTS:
                features = list(FEATURE_PRODUCTS[product])
                cur.execute(
                    """
                    INSERT INTO identity.user_tiers (user_id, tier, features, updated_at)
                    VALUES (%s, 'free', %s::jsonb, now())
                    ON CONFLICT (user_id) DO UPDATE
                       SET features = (
                               SELECT COALESCE(jsonb_agg(DISTINCT f), '[]'::jsonb)
                               FROM jsonb_array_elements(
                                   COALESCE(identity.user_tiers.features, '[]'::jsonb)
                                   || EXCLUDED.features
                               ) AS f
                           ),
                           updated_at = now()
                    RETURNING features
                    """,
                    (body.user_id, json.dumps(features)),
                )
                row = cur.fetchone()
                cur.execute(
                    "UPDATE identity.users SET account_type='paid', updated_at=now() "
                    "WHERE id=%s AND account_type NOT IN ('admin','superadmin','demo','partner')",
                    (body.user_id,),
                )
                detail.update({"granted_features": features, "features": row[0]})
                # Each one-time product includes feature_uses.USES_PER_PURCHASE
                # runs (the Complete package: that many full cycles).
                feature_uses.grant_purchase(cur, body.user_id, features, body.order_id)
                detail["uses_granted"] = feature_uses.USES_PER_PURCHASE

                bonus_tier = BUNDLE_BONUS_TIER.get(product)
                if bonus_tier:
                    cur.execute(
                        """
                        WITH cur_tier AS (
                            SELECT user_id,
                                   (tier IN ('enterprise', 'intelligence')
                                    OR (%s = 'operational'
                                        AND tier IN ('business', 'pro', 'acceleration')
                                        AND (expires_at IS NULL OR expires_at > now()))) AS keep
                              FROM identity.user_tiers
                             WHERE user_id = %s
                        )
                        UPDATE identity.user_tiers t
                           SET tier = CASE WHEN c.keep THEN t.tier ELSE %s END,
                               expires_at = CASE WHEN c.keep THEN t.expires_at
                                                 ELSE GREATEST(COALESCE(t.expires_at, now()), now())
                                                      + make_interval(days => %s) END,
                               updated_at = now()
                          FROM cur_tier c
                         WHERE t.user_id = c.user_id
                        RETURNING t.tier, t.expires_at
                        """,
                        (bonus_tier, body.user_id, bonus_tier, SUBSCRIPTION_DAYS),
                    )
                    trow = cur.fetchone()
                    detail.update(
                        {
                            "bonus_tier": bonus_tier,
                            "tier": trow[0],
                            "expires_at": trow[1].isoformat() if trow[1] else None,
                        }
                    )

            cur.execute(
                "UPDATE billing.entitlement_grants SET detail=%s WHERE order_id=%s",
                (json.dumps(detail, ensure_ascii=False)[:4000], body.order_id),
            )

        # Commit the tier/feature change together with the idempotency claim.
        conn.commit()
    except HTTPException:
        conn.rollback()
        raise
    except mail_sync.MailUnavailable as e:
        # Nothing was committed (claim included), so payments' retry re-applies
        # the whole grant and re-syncs Mail.
        conn.rollback()
        logger.error("Mail sync failed for order %s: %s", body.order_id, e)
        raise HTTPException(status_code=503, detail="Mail service unavailable")
    except mail_sync.MailRejected as e:
        # A 4xx from Mail will not fix itself; fail loudly (payments marks the
        # order paid_grant_failed) rather than pretending the quota is applied.
        conn.rollback()
        logger.error("Mail rejected tenant sync for order %s: %s", body.order_id, e)
        raise HTTPException(status_code=502, detail="Mail service rejected the grant")
    except suite_sync.SuiteUnavailable as e:
        conn.rollback()
        logger.error("Suite sync failed for order %s: %s", body.order_id, e)
        raise HTTPException(status_code=503, detail="Suite service unavailable")
    except suite_sync.SuiteRejected as e:
        conn.rollback()
        logger.error("Suite rejected the plan for order %s: %s", body.order_id, e)
        raise HTTPException(status_code=502, detail="Suite service rejected the grant")
    except Exception as e:
        conn.rollback()
        logger.error("Entitlement grant failed for order %s: %s", body.order_id, e)
        raise HTTPException(status_code=503, detail="Entitlement service unavailable")
    finally:
        conn.close()

    # Credits use credit_service so the row-locking and monthly-reset logic
    # stays in one place. It runs after the claim commits, so a failure here
    # surfaces as a retryable error rather than a double grant.
    if credits is not None:
        try:
            result = credit_service.grant(
                body.user_id,
                credits,
                reason="purchase",
                meta={"order_id": body.order_id, "product": product},
            )
        except Exception as e:
            logger.error("Credit grant failed for order %s: %s", body.order_id, e)
            raise HTTPException(status_code=503, detail="Credit grant failed")
        return {
            "ok": True,
            "already_granted": False,
            "order_id": body.order_id,
            "detail": {"product": product, "credits_granted": credits, **result},
        }

    return {"ok": True, "already_granted": False, "order_id": body.order_id, "detail": detail}


@router.get("/internal/{user_id}", dependencies=[Depends(require_internal_token)])
def list_grants(user_id: str):
    """Every entitlement applied to `user_id`, newest first (support/audit)."""
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT order_id, product, amount_usd, detail, created_at
                FROM billing.entitlement_grants
                WHERE user_id = %s
                ORDER BY created_at DESC
                LIMIT 200
                """,
                (user_id,),
            )
            rows = cur.fetchall()
    except Exception as e:
        logger.error("Listing grants failed for %s: %s", user_id, e)
        raise HTTPException(status_code=503, detail="Entitlement service unavailable")
    finally:
        conn.close()

    return {
        "user_id": user_id,
        "grants": [
            {
                "order_id": r[0],
                "product": r[1],
                "amount_usd": float(r[2]) if r[2] is not None else None,
                "detail": r[3],
                "created_at": r[4].isoformat(),
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# Runs left on what the customer bought (see app/services/feature_uses.py)
# ---------------------------------------------------------------------------


class ConsumeRequest(BaseModel):
    feature: str = Field(pattern="^(snapshot|blueprint|copilot)$")
    # The generator's job id: charging the same finished job again is a no-op.
    ref: str = Field(min_length=1, max_length=200)


def _caller_id(payload: dict) -> str:
    user_id = payload.get("user_id") or payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token payload")
    return user_id


@router.get("/access")
def get_access(payload: dict = Depends(current_payload)):
    """
    What the caller may use right now, for server-side paid-feature gates
    (the user dashboard's plan gate). Read fresh from Postgres on every call.

    503 when the entitlement tables can't be read: a gate must fail closed
    instead of treating that as "no plan" (which `/auth/me`, a best-effort
    display endpoint, does). 401 when the token's account no longer exists.
    """
    user_id = _caller_id(payload)
    try:
        state = access.read(user_id)
    except access.AccessUnavailable as e:
        logger.error("Access lookup failed for %s: %s", user_id, e)
        raise HTTPException(status_code=503, detail="Entitlement service unavailable")
    if state is None:
        raise HTTPException(status_code=401, detail="Account not found")
    return {"ok": True, **state}


@router.get("/uses")
def get_uses(payload: dict = Depends(current_payload)):
    """How many runs of each feature the caller has left."""
    try:
        return {"ok": True, "uses": feature_uses.status(_caller_id(payload))}
    except Exception as e:
        logger.error("Feature-use lookup failed: %s", e)
        raise HTTPException(status_code=503, detail="Usage service unavailable")


@router.post("/uses/consume")
def consume_use(body: ConsumeRequest, payload: dict = Depends(current_payload)):
    """
    Charge one run for a finished job. Called by the dashboard's result routes
    just before they hand the result over; 402 means the result must not be
    delivered. A customer calling this themselves can only spend their own runs.
    """
    try:
        result = feature_uses.consume(_caller_id(payload), body.feature, body.ref)
    except feature_uses.NoUsesLeft:
        raise HTTPException(
            status_code=402,
            detail="You have used all the runs on your account.",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Feature-use charge failed: %s", e)
        raise HTTPException(status_code=503, detail="Usage service unavailable")
    return {"ok": True, **result}


class TrialRequest(BaseModel):
    feature: str = Field(pattern="^copilot$")
    # The trial session id (the dashboard copilot's sessionId).
    ref: str = Field(min_length=1, max_length=200)


def _trial_call(fn, body: TrialRequest, payload: dict):
    try:
        return {"ok": True, **fn(_caller_id(payload), body.feature, body.ref)}
    except feature_uses.TrialTurnsUsed:
        raise HTTPException(status_code=402, detail="This free session has ended.")
    except feature_uses.NoUsesLeft:
        raise HTTPException(status_code=402, detail="You have used all the runs on your account.")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error("Trial %s failed: %s", fn.__name__, e)
        raise HTTPException(status_code=503, detail="Usage service unavailable")


@router.post("/uses/trial/check")
def trial_check(body: TrialRequest, payload: dict = Depends(current_payload)):
    """Before a free-trial turn: 200 when it may run, 402 when it may not.
    Charges nothing, so a turn that then fails costs nothing."""
    return _trial_call(feature_uses.trial_check, body, payload)


@router.post("/uses/trial/record")
def trial_record(body: TrialRequest, payload: dict = Depends(current_payload)):
    """After a free-trial turn worked, just before it is delivered: charges the
    session's use on its first turn and counts the turn. 402 = don't deliver."""
    return _trial_call(feature_uses.trial_record, body, payload)
