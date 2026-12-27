"""
PostgreSQL database service for user auth.

Handles users, sessions and auth-tokens using asyncpg.
The rest of the data (diagnostics, snapshots, blueprints, payments) still
lives in the JSON file store — db_service.py is unchanged.
"""

import asyncpg
import json
import os
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# Module-level pool — initialised once in lifespan
_pool: Optional[asyncpg.Pool] = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        raise RuntimeError("DB pool not initialised — call init_pool() first")
    return _pool


async def init_pool() -> None:
    """Create the asyncpg connection pool and run migrations."""
    global _pool
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        logger.warning("DATABASE_URL not set — auth will fall back to file storage")
        return

    try:
        _pool = await asyncpg.create_pool(
            dsn=database_url,
            min_size=2,
            max_size=10,
            command_timeout=30,
        )
        await _run_migrations()
        logger.info("[✓] PostgreSQL pool ready (auth)")
    except Exception as e:
        logger.error(f"[!] Could not connect to PostgreSQL: {e}")
        _pool = None


async def close_pool() -> None:
    global _pool
    if _pool:
        await _pool.close()
        _pool = None


async def is_available() -> bool:
    """True if the PG pool is up and working."""
    if _pool is None:
        return False
    try:
        async with _pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Schema migration
# ---------------------------------------------------------------------------

_SCHEMA_SQL = """
-- Users table (TEXT id to match existing string IDs like "user_xxx")
CREATE TABLE IF NOT EXISTS users (
    id           TEXT PRIMARY KEY,
    email        VARCHAR(255) UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    account_type VARCHAR(50) NOT NULL DEFAULT 'free',
    company_name TEXT,
    is_active    BOOLEAN NOT NULL DEFAULT true,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users (email);

-- Sessions table — uses 'refresh_token' column; add it if the table was
-- created by the old schema which used 'session_token'.
CREATE TABLE IF NOT EXISTS sessions (
    id            TEXT PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    refresh_token TEXT UNIQUE,
    expires_at    TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Migrate old 'session_token' column to 'refresh_token' if needed
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='sessions' AND column_name='session_token'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='sessions' AND column_name='refresh_token'
    ) THEN
        ALTER TABLE sessions ADD COLUMN refresh_token TEXT;
        UPDATE sessions SET refresh_token = session_token;
    END IF;

    -- Ensure refresh_token column exists (add if totally missing)
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='sessions' AND column_name='refresh_token'
    ) THEN
        ALTER TABLE sessions ADD COLUMN refresh_token TEXT;
    END IF;

    -- Ensure expires_at column exists
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='sessions' AND column_name='expires_at'
    ) THEN
        ALTER TABLE sessions ADD COLUMN expires_at TIMESTAMPTZ;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions (user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_refresh ON sessions (refresh_token) WHERE refresh_token IS NOT NULL;

-- Audit logs table (for impersonation and general audit events)
CREATE TABLE IF NOT EXISTS audit_logs (
    id TEXT PRIMARY KEY,
    user_id TEXT REFERENCES users(id),
    action TEXT NOT NULL,
    entity_type TEXT,
    entity_id TEXT,
    changes JSONB,
    ip_address VARCHAR(45),
    user_agent TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_user_id ON audit_logs(user_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at);

-- Impersonation sessions table
CREATE TABLE IF NOT EXISTS impersonation_sessions (
    id TEXT PRIMARY KEY,
    admin_user_id TEXT NOT NULL REFERENCES users(id),
    target_user_id TEXT NOT NULL REFERENCES users(id),
    access_mode VARCHAR(20) NOT NULL DEFAULT 'read_only',
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    termination_reason VARCHAR(50),
    total_requests INTEGER NOT NULL DEFAULT 0,
    mutations_attempted INTEGER NOT NULL DEFAULT 0,
    mutations_blocked INTEGER NOT NULL DEFAULT 0,
    pages_visited JSONB DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_imp_sessions_admin ON impersonation_sessions(admin_user_id);
CREATE INDEX IF NOT EXISTS idx_imp_sessions_status ON impersonation_sessions(status);
CREATE INDEX IF NOT EXISTS idx_imp_sessions_started ON impersonation_sessions(started_at);

-- Add impersonation_permission to users table
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='users' AND column_name='impersonation_permission'
    ) THEN
        ALTER TABLE users ADD COLUMN impersonation_permission BOOLEAN DEFAULT false;
    END IF;
END $$;

-- Per-account module allowlist for restricted (demo) accounts. NULL means
-- "not a restricted account" / "use the default set" — see
-- app/routes/admin_users.py VALID_MODULE_KEYS / DEFAULT_DEMO_MODULES.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='users' AND column_name='allowed_modules'
    ) THEN
        ALTER TABLE users ADD COLUMN allowed_modules TEXT[];
    END IF;
END $$;

-- Agent catalog — admin-curated agents published to the user dashboard's
-- Agents page. See app/routes/agent_catalog.py.
CREATE TABLE IF NOT EXISTS agent_catalog (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT,
    category    TEXT DEFAULT 'general',
    icon        TEXT,
    tags        TEXT[] DEFAULT '{}',
    status      TEXT DEFAULT 'draft',
    config      JSONB DEFAULT '{}'::jsonb,
    created_by  TEXT,
    created_at  TIMESTAMPTZ DEFAULT now(),
    updated_at  TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_agent_catalog_status ON agent_catalog(status);

-- Seed the 5 prebuilt deployable agents (id = agent_type, matches
-- product.agent_profiles.agent_type and AGENT_TYPES in
-- app/routes/agent_profiles.py) so they're real, admin-visible catalog rows
-- instead of only existing as hardcoded cards in the user dashboard.
-- ON CONFLICT DO NOTHING — never overwrites an admin's later edits to these.
INSERT INTO agent_catalog (id, name, description, category, tags, status, config, created_by) VALUES
  ('autonomous', 'Autonomous Agent', 'Deploy autonomous agents inside your communication hubs. They triage, respond, and update your CRM 24/7.', 'built-in', ARRAY['Web search','Leads & tickets','Invoices','Workflows','Integrations'], 'published', '{}'::jsonb, 'system'),
  ('customer_service', 'Customer Service Agent', 'Handle inbound support 24/7. Automatically triage, resolve, and escalate to a human if necessary.', 'built-in', ARRAY['Support tickets','Human handoff','Web search','SLA workflows'], 'published', '{}'::jsonb, 'system'),
  ('leads_qualifier', 'Leads Qualifier Agent', 'Filter inbound leads using the BANT framework. Qualified leads are automatically routed to sales.', 'built-in', ARRAY['BANT scoring','Lead capture','Sales routing','Web search'], 'published', '{}'::jsonb, 'system'),
  ('finance_invoice_ops', 'Finance & Invoice Ops Agent', 'Automate invoice processing, anomaly detection, and multi-tier approval routing - end to end.', 'built-in', ARRAY['Invoice ledger','Anomaly flags','Approval routing','Calculator'], 'published', '{}'::jsonb, 'system'),
  ('office_assistant', 'Office Assistant', 'Save 4 hours per week by automatically extracting action items and syncing decisions to your workspace.', 'built-in', ARRAY['Meeting summaries','Action items','Notion sync','Slack alerts','Sheets log'], 'published', '{"enterprise": true}'::jsonb, 'system'),
  ('data_analyst', 'Data & Reporting Analyst', 'Weekly business reports, KPI answers with their sources, sales forecasts and early warnings. Read-only: it never changes your data.', 'built-in', ARRAY['Weekly report','KPIs with sources','Forecast','Anomaly flags'], 'published', '{}'::jsonb, 'system'),
  ('operations_inventory', 'Operations & Inventory Agent', 'Daily stock checks, reorder suggestions with the maths shown, and draft purchase orders. Nothing is confirmed or sent without your approval.', 'built-in', ARRAY['Low-stock list','Reorder suggestions','Draft purchase orders','Late deliveries'], 'published', '{}'::jsonb, 'system'),
  ('marketing_content', 'Marketing & Content Agent', 'Content calendars and channel drafts from a short brief, with tracked campaign links. It only drafts: nothing is posted, broadcast or emailed without your approval.', 'built-in', ARRAY['Content calendar','Channel drafts','Campaign links','Competitor research'], 'published', '{}'::jsonb, 'system'),
  ('deep_researcher', 'Research & Evidence Agent', 'Source-cited research on companies, markets, regulations and topics, with contradictions flagged and confidence stated. Read-only: it never sends messages or changes your data.', 'built-in', ARRAY['Cited research','Competitor and market briefs','Regulation checks','Contradiction flags'], 'published', '{}'::jsonb, 'system')
ON CONFLICT (id) DO NOTHING;

-- Free assessment leads — one row per completed public assessment on
-- aivory.uk/free-diagnostic, captured at the email gate. See
-- app/routes/assessment_leads.py. Deliberately NOT unique on email: the same
-- person may assess several companies, and each run is its own sales signal.
CREATE TABLE IF NOT EXISTS assessment_leads (
    id           TEXT PRIMARY KEY,
    email        VARCHAR(255) NOT NULL,
    company_name TEXT,
    industry     TEXT,
    company_size TEXT,
    score        INTEGER,
    maturity     TEXT,
    answers      JSONB DEFAULT '{}'::jsonb,
    strengths    TEXT[] DEFAULT '{}',
    blockers     TEXT[] DEFAULT '{}',
    source       TEXT DEFAULT 'free-assessment',
    ip           VARCHAR(45),
    user_agent   TEXT,
    question_set_version INTEGER NOT NULL DEFAULT 1,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Additive: the CREATE above only runs on a fresh database, so existing
-- installs need the column added explicitly. Pre-rework rows keep version 1,
-- which is correct — they were answered against the AI-readiness question set.
ALTER TABLE assessment_leads ADD COLUMN IF NOT EXISTS question_set_version INTEGER NOT NULL DEFAULT 1;

CREATE INDEX IF NOT EXISTS idx_assessment_leads_email ON assessment_leads(email);
CREATE INDEX IF NOT EXISTS idx_assessment_leads_created ON assessment_leads(created_at DESC);

-- Free assessment funnel events. assessment_leads only records the people who
-- handed over an email, so on its own it cannot answer "how many started" or
-- "which question do people quit on" — the questions the admin dashboard asks.
--
-- Deliberately carries no IP, user agent or email: a funnel needs counts, not
-- identities. session_id is a random per-visit string generated in the browser
-- with no link to any account, so these rows stay non-personal and need no
-- retention policy of their own.
CREATE TABLE IF NOT EXISTS assessment_events (
    id           BIGSERIAL PRIMARY KEY,
    session_id   VARCHAR(64) NOT NULL,
    event        VARCHAR(40) NOT NULL,
    step         INTEGER,
    locale       VARCHAR(10),
    industry     TEXT,
    company_size TEXT,
    question_set_version INTEGER NOT NULL DEFAULT 1,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_assessment_events_created ON assessment_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_assessment_events_session ON assessment_events(session_id);
CREATE INDEX IF NOT EXISTS idx_assessment_events_event ON assessment_events(event, created_at DESC);

-- Account cleanup (app/services/account_cleanup.py): tracks the one-time
-- warning email sent before a never-purchased signup is hard-deleted at 32h.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='users' AND column_name='cleanup_warned_at'
    ) THEN
        ALTER TABLE users ADD COLUMN cleanup_warned_at TIMESTAMPTZ;
    END IF;
END $$;

-- user_tiers is written by app/services/entitlements.py (grant_entitlement())
-- and read by app/services/entitlement_state.py, but neither file is a
-- migration — declaring its shape here too so a fresh install has it, and so
-- the lapse_warned_at ALTER below is always safe to run. A no-op wherever the
-- table already exists (matches the live column types).
CREATE TABLE IF NOT EXISTS user_tiers (
    user_id    TEXT PRIMARY KEY,
    tier       TEXT,
    features   JSONB DEFAULT '[]'::jsonb,
    expires_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name='user_tiers' AND column_name='lapse_warned_at'
    ) THEN
        ALTER TABLE user_tiers ADD COLUMN lapse_warned_at TIMESTAMPTZ;
    END IF;
END $$;

-- Enterprise seat contracts: overrides tiers.SEAT_LIMITS for this account.
-- NULL = the plan default. Read by the user dashboard's workspace invites.
ALTER TABLE user_tiers ADD COLUMN IF NOT EXISTS seat_limit INTEGER
    CHECK (seat_limit IS NULL OR seat_limit > 0);

-- Self-service + admin-issued password reset links
-- (app/services/password_reset_service.py). Not created anywhere else — same
-- situation as user_tiers above, declared here so a fresh install has it.
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash    CHAR(64) NOT NULL UNIQUE,
    audience      VARCHAR(20) NOT NULL,
    expires_at    TIMESTAMPTZ NOT NULL,
    used_at       TIMESTAMPTZ,
    requested_ip  VARCHAR(45),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user ON password_reset_tokens (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_expires ON password_reset_tokens (expires_at);

-- Email confirmation (app/services/email_verification_service.py).
-- NULL = the account has not shown that it can read this inbox.
ALTER TABLE users ADD COLUMN IF NOT EXISTS email_verified_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS email_verification_codes (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash     CHAR(64) NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    expires_at    TIMESTAMPTZ NOT NULL,
    used_at       TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_email_verification_codes_user ON email_verification_codes (user_id, created_at DESC);

-- Passkeys (WebAuthn). One user can hold several; credential_id is the
-- authenticator's own id (base64url), public_key the COSE key (base64url).
CREATE TABLE IF NOT EXISTS passkey_credentials (
    id            BIGSERIAL PRIMARY KEY,
    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id TEXT NOT NULL UNIQUE,
    public_key    TEXT NOT NULL,
    sign_count    BIGINT NOT NULL DEFAULT 0,
    transports    TEXT[],
    name          TEXT NOT NULL DEFAULT 'Passkey',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_passkey_credentials_user ON passkey_credentials (user_id);

-- Passkey challenges already redeemed (jti), so each one works once even with
-- several backend instances. Rows are pruned as they expire.
CREATE TABLE IF NOT EXISTS passkey_used_challenges (
    jti        TEXT PRIMARY KEY,
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_passkey_used_challenges_expires ON passkey_used_challenges (expires_at);

-- Forensic record of hard-deleted accounts. The live `users` row, its
-- sessions and password hash are gone after a hard delete; this is the only
-- remaining answer to "did we really delete this person, and when" if it's
-- ever disputed.
CREATE TABLE IF NOT EXISTS deleted_users_archive (
    id           TEXT PRIMARY KEY,
    email        VARCHAR(255) NOT NULL,
    account_type VARCHAR(50),
    created_at   TIMESTAMPTZ,
    deleted_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    reason       TEXT NOT NULL
);

-- Agent action log (app/routes/agent_actions.py) -- structured records
-- produced by deployable-agent tools (lead/ticket/invoice/task/...), one
-- row per action. Was flat JSON files under data/agent_actions/ (one file
-- per action_id, GET loading every file into memory); moved here once a
-- real Postgres install existed, same as agent_catalog/assessment_leads
-- above. action_id keeps the same sortable
-- "<timestamp>_<random-hex>" shape the JSON store already generated, so no
-- id scheme change on the write side.
CREATE TABLE IF NOT EXISTS agent_actions (
    action_id   TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    agent_type  TEXT NOT NULL,
    action_type TEXT NOT NULL,
    payload     JSONB DEFAULT '{}'::jsonb,
    session_id  TEXT,
    channel     TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_agent_actions_user ON agent_actions(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_actions_type ON agent_actions(action_type);
"""


async def _run_migrations() -> None:
    async with _pool.acquire() as conn:
        await conn.execute(_SCHEMA_SQL)
    logger.info("[✓] Auth schema ready")


# ---------------------------------------------------------------------------
# User CRUD
# ---------------------------------------------------------------------------

async def get_user_by_email(email: str) -> Optional[dict]:
    pool = await get_pool()
    row = await pool.fetchrow(
        "SELECT id, email, password_hash, account_type, company_name, full_name, username, "
        "is_active, impersonation_permission, allowed_modules, email_verified_at, created_at, updated_at "
        "FROM users WHERE email = $1",
        email,
    )
    return dict(row) if row else None


async def get_confirmed_user(email: str) -> Optional[dict]:
    """The active account that has shown it can read this inbox, if there is exactly one."""
    pool = await get_pool()
    rows = await pool.fetch(
        "SELECT id FROM users WHERE lower(email) = lower($1) AND is_active = true "
        "AND email_verified_at IS NOT NULL LIMIT 2",
        email,
    )
    return await get_user_by_id(rows[0]["id"]) if len(rows) == 1 else None


async def get_user_by_id(user_id: str) -> Optional[dict]:
    pool = await get_pool()
    row = await pool.fetchrow(
        "SELECT id, email, password_hash, account_type, company_name, full_name, username, "
        "is_active, impersonation_permission, allowed_modules, email_verified_at, created_at, updated_at "
        "FROM users WHERE id = $1",
        user_id,
    )
    return dict(row) if row else None


async def email_exists(email: str) -> bool:
    pool = await get_pool()
    val = await pool.fetchval("SELECT 1 FROM users WHERE email = $1", email)
    return val is not None


async def insert_user(
    user_id: str,
    email: str,
    password_hash: str,
    account_type: str = "free",
    company_name: Optional[str] = None,
    attribution: Optional[dict] = None,
) -> dict:
    pool = await get_pool()
    if attribution is not None:
        try:
            row = await pool.fetchrow(
                """
                INSERT INTO users (id, email, password_hash, account_type, company_name, attribution)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                RETURNING id, email, account_type, company_name, created_at, updated_at
                """,
                user_id, email, password_hash, account_type, company_name, json.dumps(attribution),
            )
            return dict(row)
        except asyncpg.UndefinedColumnError:
            logger.warning(
                "users.attribution column missing — falling back to insert without attribution"
            )
    row = await pool.fetchrow(
        """
        INSERT INTO users (id, email, password_hash, account_type, company_name)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id, email, account_type, company_name, created_at, updated_at
        """,
        user_id, email, password_hash, account_type, company_name,
    )
    return dict(row)


async def update_user_account_type(user_id: str, account_type: str) -> bool:
    pool = await get_pool()
    result = await pool.execute(
        "UPDATE users SET account_type=$1, updated_at=NOW() WHERE id=$2",
        account_type, user_id,
    )
    return result == "UPDATE 1"


# ---------------------------------------------------------------------------
# Passkey credentials
# ---------------------------------------------------------------------------

async def insert_passkey(user_id: str, credential_id: str, public_key: str,
                         sign_count: int, transports: Optional[list], name: str) -> None:
    pool = await get_pool()
    await pool.execute(
        "INSERT INTO passkey_credentials (user_id, credential_id, public_key, sign_count, transports, name) "
        "VALUES ($1, $2, $3, $4, $5, $6)",
        user_id, credential_id, public_key, sign_count, transports or [], name,
    )


async def list_passkeys(user_id: str) -> list:
    pool = await get_pool()
    rows = await pool.fetch(
        "SELECT id, credential_id, transports, name, created_at, last_used_at "
        "FROM passkey_credentials WHERE user_id = $1 ORDER BY created_at",
        user_id,
    )
    return [dict(r) for r in rows]


async def get_passkey(credential_id: str) -> Optional[dict]:
    pool = await get_pool()
    row = await pool.fetchrow(
        "SELECT id, user_id, credential_id, public_key, sign_count "
        "FROM passkey_credentials WHERE credential_id = $1",
        credential_id,
    )
    return dict(row) if row else None


async def touch_passkey(credential_id: str, sign_count: int) -> None:
    pool = await get_pool()
    await pool.execute(
        "UPDATE passkey_credentials SET sign_count = $2, last_used_at = now() WHERE credential_id = $1",
        credential_id, sign_count,
    )


async def redeem_passkey_challenge(jti: str, expires_at) -> bool:
    """Record a challenge as used. True the first time, False on any replay."""
    pool = await get_pool()
    await pool.execute("DELETE FROM passkey_used_challenges WHERE expires_at < now()")
    result = await pool.execute(
        "INSERT INTO passkey_used_challenges (jti, expires_at) VALUES ($1, $2) ON CONFLICT (jti) DO NOTHING",
        jti, expires_at,
    )
    return result == "INSERT 0 1"


async def delete_passkey(user_id: str, passkey_id: int) -> bool:
    pool = await get_pool()
    result = await pool.execute(
        "DELETE FROM passkey_credentials WHERE id = $1 AND user_id = $2", passkey_id, user_id,
    )
    return result == "DELETE 1"


# ---------------------------------------------------------------------------
# Session CRUD
# ---------------------------------------------------------------------------

async def insert_session(
    session_id: str,
    user_id: str,
    refresh_token: str,
    expires_at,
) -> None:
    pool = await get_pool()
    # Ensure expires_at is timezone-aware
    if hasattr(expires_at, 'tzinfo') and expires_at.tzinfo is None:
        from datetime import timezone
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    await pool.execute(
        """
        INSERT INTO sessions (id, user_id, refresh_token, expires_at)
        VALUES ($1, $2, $3, $4)
        """,
        session_id, user_id, refresh_token, expires_at,
    )


async def get_session_by_id(session_id: str) -> Optional[dict]:
    pool = await get_pool()
    row = await pool.fetchrow(
        "SELECT id, user_id, refresh_token, expires_at, created_at "
        "FROM sessions WHERE id = $1",
        session_id,
    )
    return dict(row) if row else None


async def delete_session(session_id: str) -> bool:
    pool = await get_pool()
    result = await pool.execute("DELETE FROM sessions WHERE id=$1", session_id)
    return result == "DELETE 1"


async def update_session_expiry(session_id: str, expires_at) -> None:
    """Slide a session's expiry out (refresh-window renewal)."""
    pool = await get_pool()
    if hasattr(expires_at, 'tzinfo') and expires_at.tzinfo is None:
        from datetime import timezone
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    await pool.execute(
        "UPDATE sessions SET expires_at = $2 WHERE id = $1",
        session_id, expires_at,
    )


async def get_user_from_refresh_token(refresh_token: str) -> Optional[dict]:
    """Return user row for a given refresh token."""
    pool = await get_pool()
    row = await pool.fetchrow(
        """
        SELECT u.id, u.email, u.account_type, u.company_name,
               u.created_at, u.updated_at, s.id AS session_id
        FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.refresh_token = $1
        """,
        refresh_token,
    )
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Agent catalog CRUD (see app/routes/agent_catalog.py)
# ---------------------------------------------------------------------------

_AGENT_CATALOG_COLUMNS = (
    "id, name, description, category, icon, tags, status, config, "
    "created_by, created_at, updated_at"
)


def _row_to_agent_catalog(row) -> dict:
    d = dict(row)
    if isinstance(d.get("config"), str):
        try:
            d["config"] = json.loads(d["config"])
        except (TypeError, ValueError):
            d["config"] = {}
    return d


async def list_agent_catalog(status: Optional[str] = None) -> list:
    pool = await get_pool()
    if status:
        rows = await pool.fetch(
            f"SELECT {_AGENT_CATALOG_COLUMNS} FROM agent_catalog "
            "WHERE status = $1 ORDER BY created_at DESC",
            status,
        )
    else:
        rows = await pool.fetch(
            f"SELECT {_AGENT_CATALOG_COLUMNS} FROM agent_catalog ORDER BY created_at DESC"
        )
    return [_row_to_agent_catalog(r) for r in rows]


async def get_agent_catalog(aid: str) -> Optional[dict]:
    pool = await get_pool()
    row = await pool.fetchrow(
        f"SELECT {_AGENT_CATALOG_COLUMNS} FROM agent_catalog WHERE id = $1",
        aid,
    )
    return _row_to_agent_catalog(row) if row else None


async def insert_agent_catalog(data: dict) -> dict:
    pool = await get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO agent_catalog (id, name, description, category, icon, tags, status, config, created_by)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9)
        RETURNING {_AGENT_CATALOG_COLUMNS}
        """,
        data["id"],
        data["name"],
        data.get("description"),
        data.get("category") or "general",
        data.get("icon"),
        data.get("tags") or [],
        data.get("status") or "draft",
        json.dumps(data.get("config") or {}),
        data.get("created_by"),
    )
    return _row_to_agent_catalog(row)


async def update_agent_catalog(aid: str, data: dict) -> Optional[dict]:
    pool = await get_pool()
    existing = await pool.fetchrow("SELECT id FROM agent_catalog WHERE id = $1", aid)
    if not existing:
        return None

    fields = []
    values = []
    for key in ("name", "description", "category", "icon", "status"):
        if key in data:
            fields.append(f"{key} = ${len(values) + 1}")
            values.append(data[key])
    if "tags" in data:
        fields.append(f"tags = ${len(values) + 1}")
        values.append(data["tags"] or [])
    if "config" in data:
        fields.append(f"config = ${len(values) + 1}::jsonb")
        values.append(json.dumps(data["config"] or {}))

    if not fields:
        return await get_agent_catalog(aid)

    fields.append("updated_at = NOW()")
    values.append(aid)
    row = await pool.fetchrow(
        f"UPDATE agent_catalog SET {', '.join(fields)} WHERE id = ${len(values)} "
        f"RETURNING {_AGENT_CATALOG_COLUMNS}",
        *values,
    )
    return _row_to_agent_catalog(row) if row else None


async def delete_agent_catalog(aid: str) -> bool:
    pool = await get_pool()
    result = await pool.execute("DELETE FROM agent_catalog WHERE id = $1", aid)
    return result == "DELETE 1"


# ---------------------------------------------------------------------------
# Free assessment leads
# ---------------------------------------------------------------------------

_ASSESSMENT_LEAD_COLUMNS = (
    "id, email, company_name, industry, company_size, score, maturity, "
    "answers, strengths, blockers, source, question_set_version, ip, "
    "user_agent, created_at"
)


def _row_to_assessment_lead(row) -> dict:
    d = dict(row)
    if isinstance(d.get("answers"), str):
        try:
            d["answers"] = json.loads(d["answers"])
        except (TypeError, ValueError):
            d["answers"] = {}
    if d.get("created_at") is not None:
        d["created_at"] = d["created_at"].isoformat()
    return d


async def insert_assessment_lead(data: dict) -> dict:
    pool = await get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO assessment_leads
            (id, email, company_name, industry, company_size, score, maturity,
             answers, strengths, blockers, source, question_set_version, ip,
             user_agent)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11, $12, $13, $14)
        RETURNING {_ASSESSMENT_LEAD_COLUMNS}
        """,
        data["id"],
        data["email"],
        data.get("company_name"),
        data.get("industry"),
        data.get("company_size"),
        data.get("score"),
        data.get("maturity"),
        json.dumps(data.get("answers") or {}),
        data.get("strengths") or [],
        data.get("blockers") or [],
        data.get("source") or "free-assessment",
        data.get("question_set_version") or 1,
        data.get("ip"),
        data.get("user_agent"),
    )
    return _row_to_assessment_lead(row)


async def list_assessment_leads(limit: int = 100, offset: int = 0) -> list:
    pool = await get_pool()
    rows = await pool.fetch(
        f"SELECT {_ASSESSMENT_LEAD_COLUMNS} FROM assessment_leads "
        "ORDER BY created_at DESC LIMIT $1 OFFSET $2",
        limit,
        offset,
    )
    return [_row_to_assessment_lead(r) for r in rows]


async def count_assessment_leads() -> int:
    pool = await get_pool()
    return await pool.fetchval("SELECT COUNT(*) FROM assessment_leads") or 0


# --- Free assessment funnel -------------------------------------------------
#
# Every count below is over DISTINCT session_id, not raw rows. A visitor who
# walks back and forth through the questions emits the same step event several
# times, and counting rows would inflate exactly the steps people struggle with
# most — the opposite of what the drop-off view is for.


async def insert_assessment_event(data: dict) -> None:
    pool = await get_pool()
    await pool.execute(
        """
        INSERT INTO assessment_events
            (session_id, event, step, locale, industry, company_size,
             question_set_version)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
        data["session_id"],
        data["event"],
        data.get("step"),
        data.get("locale"),
        data.get("industry"),
        data.get("company_size"),
        data.get("question_set_version") or 1,
    )


async def assessment_funnel_summary(days: int = 30) -> dict:
    """Headline counts for the window: starts, completions and leads."""
    pool = await get_pool()
    row = await pool.fetchrow(
        """
        SELECT
            COUNT(DISTINCT session_id) FILTER (WHERE event = 'start')    AS starts,
            COUNT(DISTINCT session_id) FILTER (WHERE event = 'complete') AS completions,
            COUNT(DISTINCT session_id) FILTER (WHERE event = 'lead')     AS lead_events
        FROM assessment_events
        WHERE created_at >= NOW() - ($1 || ' days')::interval
        """,
        str(days),
    )
    # Leads come from the leads table, not the event stream: the event is only a
    # breadcrumb, while the row in assessment_leads is the thing sales acts on.
    # They can disagree if the event beacon is blocked but the POST succeeded.
    leads = await pool.fetchval(
        "SELECT COUNT(*) FROM assessment_leads "
        "WHERE created_at >= NOW() - ($1 || ' days')::interval",
        str(days),
    )
    starts = row["starts"] or 0
    completions = row["completions"] or 0
    return {
        "starts": starts,
        "completions": completions,
        "leads": leads or 0,
        "lead_events": row["lead_events"] or 0,
        "completion_rate": round(completions / starts * 100, 1) if starts else 0.0,
        "lead_rate": round((leads or 0) / starts * 100, 1) if starts else 0.0,
    }


async def assessment_funnel_steps(days: int = 30) -> list:
    """Reach per question, newest question set first — where people quit."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        SELECT step, COUNT(DISTINCT session_id) AS reached
        FROM assessment_events
        WHERE event = 'step'
          AND step IS NOT NULL
          AND created_at >= NOW() - ($1 || ' days')::interval
        GROUP BY step
        ORDER BY step
        """,
        str(days),
    )
    return [{"step": r["step"], "reached": r["reached"]} for r in rows]


async def assessment_funnel_daily(days: int = 30) -> list:
    """Per-day starts/completions/leads for the trend chart."""
    pool = await get_pool()
    rows = await pool.fetch(
        """
        WITH days AS (
            SELECT generate_series(
                date_trunc('day', NOW() - ($1 || ' days')::interval),
                date_trunc('day', NOW()),
                '1 day'
            )::date AS day
        ),
        ev AS (
            SELECT date_trunc('day', created_at)::date AS day,
                   COUNT(DISTINCT session_id) FILTER (WHERE event = 'start')    AS starts,
                   COUNT(DISTINCT session_id) FILTER (WHERE event = 'complete') AS completions
            FROM assessment_events
            WHERE created_at >= NOW() - ($1 || ' days')::interval
            GROUP BY 1
        ),
        ld AS (
            SELECT date_trunc('day', created_at)::date AS day, COUNT(*) AS leads
            FROM assessment_leads
            WHERE created_at >= NOW() - ($1 || ' days')::interval
            GROUP BY 1
        )
        SELECT days.day,
               COALESCE(ev.starts, 0)      AS starts,
               COALESCE(ev.completions, 0) AS completions,
               COALESCE(ld.leads, 0)       AS leads
        FROM days
        LEFT JOIN ev ON ev.day = days.day
        LEFT JOIN ld ON ld.day = days.day
        ORDER BY days.day
        """,
        str(days),
    )
    return [
        {
            "day": r["day"].isoformat(),
            "starts": r["starts"],
            "completions": r["completions"],
            "leads": r["leads"],
        }
        for r in rows
    ]


# --- Agent action log --------------------------------------------------------

_AGENT_ACTION_COLUMNS = (
    "action_id, user_id, agent_type, action_type, payload, session_id, channel, created_at"
)


def _row_to_agent_action(row) -> dict:
    d = dict(row)
    if isinstance(d.get("payload"), str):
        try:
            d["payload"] = json.loads(d["payload"])
        except (TypeError, ValueError):
            d["payload"] = {}
    if d.get("created_at") is not None:
        d["created_at"] = d["created_at"].isoformat()
    return d


async def insert_agent_action(data: dict) -> dict:
    pool = await get_pool()
    row = await pool.fetchrow(
        f"""
        INSERT INTO agent_actions
            (action_id, user_id, agent_type, action_type, payload, session_id, channel)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7)
        RETURNING {_AGENT_ACTION_COLUMNS}
        """,
        data["action_id"],
        data["user_id"],
        data["agent_type"],
        data["action_type"],
        json.dumps(data.get("payload") or {}),
        data.get("session_id"),
        data.get("channel"),
    )
    return _row_to_agent_action(row)


async def list_agent_actions(
    user_id: str,
    action_type: Optional[str] = None,
    agent_type: Optional[str] = None,
    limit: int = 50,
) -> list:
    pool = await get_pool()
    conditions = ["user_id = $1"]
    params: list = [user_id]
    if action_type:
        params.append(action_type)
        conditions.append(f"action_type = ${len(params)}")
    if agent_type:
        params.append(agent_type)
        conditions.append(f"agent_type = ${len(params)}")
    params.append(limit)
    where = " AND ".join(conditions)
    rows = await pool.fetch(
        f"""
        SELECT {_AGENT_ACTION_COLUMNS} FROM agent_actions
        WHERE {where}
        ORDER BY created_at DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_row_to_agent_action(r) for r in rows]


async def count_agent_actions(
    user_id: str,
    action_type: Optional[str] = None,
    agent_type: Optional[str] = None,
) -> int:
    pool = await get_pool()
    conditions = ["user_id = $1"]
    params: list = [user_id]
    if action_type:
        params.append(action_type)
        conditions.append(f"action_type = ${len(params)}")
    if agent_type:
        params.append(agent_type)
        conditions.append(f"agent_type = ${len(params)}")
    where = " AND ".join(conditions)
    return await pool.fetchval(
        f"SELECT COUNT(*) FROM agent_actions WHERE {where}", *params
    ) or 0
