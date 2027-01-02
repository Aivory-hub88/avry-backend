"""
Tenant scheduled runs — lets a paying operator say "every Monday at 08:00,
summarise last week's tickets" and have their Cerveau agent do it unattended.
See docs/ADR-009-CERVEAU-SCHEDULED-RUNS.md, Phase 2.

Table: product.tenant_scheduled_runs (avry-postgres). Mirrors
tenant_mcp_servers.py's shape and conventions throughout — same connection
helper, same idempotent `_ensure_schema`, same tier gate, same
internal-token seam for Cerveau.

Dashboard-facing (JWT auth):
    POST   /api/v1/tenant-scheduled-runs                  -> create
    GET    /api/v1/tenant-scheduled-runs?agent_type=...    -> list
    PATCH  /api/v1/tenant-scheduled-runs/{id}              -> pause / resume / edit
    POST   /api/v1/tenant-scheduled-runs/{id}/dismiss-lapsed -> clear a lapsed-approval flag
    DELETE /api/v1/tenant-scheduled-runs/{id}              -> soft-delete
    GET    /api/v1/tenant-scheduled-runs/{id}/runs         -> run history (ADR-028)

Internal (Cerveau-facing, X-Internal-Token):
    GET  /api/v1/tenant-scheduled-runs/internal/{user_id}/{agent_type}
         -> that tenant's live schedules
    GET  /api/v1/tenant-scheduled-runs/internal/all
         -> every live schedule, for the scheduler's own reconcile pass
    POST /api/v1/tenant-scheduled-runs/internal/{id}/ack
         -> the reconcile's ownership handshake
    POST /api/v1/tenant-scheduled-runs/internal/{id}/lapsed-approval
         -> ADR-009 §14: flag that a run raised a question nobody answered
    POST /api/v1/tenant-scheduled-runs/internal/{id}/runs
         -> ADR-028: one firing's start and outcome

*** These schedules do not run yet. ***
ADR-009 Phase 1 built the runtime half (a cron job can carry a tenant and
Cerveau resolves it at fire time, verified live); this is the store and the
API. What does not exist yet is the sync that copies rows from here into
Cerveau's own cron store. Until it does, a row created here stays
`pending_activation` forever and nothing fires. That is why `status` is a
real column rather than a derived "enabled" boolean: the record must never
claim to be live before Cerveau owns it. Do not surface this in the
dashboard (Phase 3) before that sync exists — "appears to work in the UI and
silently never runs" is the exact failure ADR-009 §6 was written about.

Two deliberate hard requirements, both learned the expensive way:

1. `timezone` is REQUIRED and must be a real IANA zone. Cerveau resolves a
   cron expression with no timezone against the *runtime host's* OS zone —
   Asia/Shanghai on the current VPS — which is meaningless to a tenant and
   silently produces a schedule hours away from the one they asked for
   (ADR-009 §6a). A tenant-facing schedule may never inherit that.

2. Recurring unattended agent runs are the single easiest way to generate
   surprise LLM spend in this product (ADR-009 §8), so the quota is per-tier
   and small, and `_reject_runaway_frequency` refuses the most common
   runaway shapes outright.
"""

import logging
import os
import re
from datetime import datetime
from typing import Optional
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from app.database.db_service import DatabaseService
from app.routes.agent_actions import get_current_user_payload, require_internal_token
from app.routes.agent_profiles import AGENT_TYPES, load_profile_internal
from app.services import tiers
from app.services.automation_delivery import CHANNELS, MEDIUMS, deliver
from app.services.telegram_service import is_superadmin, load_user_record

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/tenant-scheduled-runs", tags=["tenant-scheduled-runs"])

_db_service = DatabaseService()

_MIN_TIER = "operational"

_NAME_RE = re.compile(r"^[a-zA-Z0-9 _-]{1,60}$")
_MAX_PROMPT_LEN = 2000

# Per-(user_id, agent_type) quota, by plan. Deliberately smaller than the
# custom-MCP ladder: an MCP server costs nothing until a turn calls it,
# whereas every schedule here is a recurring, unattended LLM turn that bills
# whether or not anyone reads the result.
_MAX_SCHEDULES_BY_TIER = {
    "operational": 1,
    "business": 5,
    "enterprise": 20,
}

#: Smallest step allowed in the minute field. See `_reject_runaway_frequency`.
_MIN_MINUTE_STEP = 15

#: Added to the prompt the scheduler receives, never to the one the user edits.
_DELIVERY_NOTE = {
    "document": "\n\nWrite the full result in your answer. It is turned into a file for the user, so do not create one.",
    "sheet": "\n\nGive the data as one markdown table in your answer. It is turned into a spreadsheet, so do not create one.",
}
_NO_SELF_SEND = "\n\nThe answer is delivered to the user for you. Do not send it yourself."

#: ADR-028: how much of a run's output is kept, and for how long.
_MAX_SUMMARY_LEN = 4000
_RUN_RETENTION_DAYS = 90
_MAX_RUNS_PAGE = 100

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS product.tenant_scheduled_runs (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id          TEXT NOT NULL,
    agent_type       TEXT NOT NULL,
    name             TEXT NOT NULL,
    prompt           TEXT NOT NULL,
    cron_expression  TEXT NOT NULL,
    timezone         TEXT NOT NULL,
    enabled          BOOLEAN NOT NULL DEFAULT true,
    status           TEXT NOT NULL DEFAULT 'pending_activation',
    status_detail    TEXT,
    cerveau_job_id   TEXT,
    last_synced_at   TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at       TIMESTAMPTZ,
    CONSTRAINT tenant_scheduled_runs_status_check
        CHECK (status IN ('pending_activation','active','paused','failed'))
);
CREATE UNIQUE INDEX IF NOT EXISTS tenant_scheduled_runs_user_agent_name_idx
    ON product.tenant_scheduled_runs (user_id, agent_type, name)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS tenant_scheduled_runs_live_idx
    ON product.tenant_scheduled_runs (user_id, agent_type)
    WHERE deleted_at IS NULL;
ALTER TABLE product.tenant_scheduled_runs
    ADD COLUMN IF NOT EXISTS last_lapsed_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_lapsed_tool TEXT;
-- ADR-028: where a run's result goes besides the chat, and in what form.
ALTER TABLE product.tenant_scheduled_runs
    ADD COLUMN IF NOT EXISTS channels TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS medium TEXT NOT NULL DEFAULT 'text';
-- ADR-028 phase 1: one row per firing, reported by Cerveau.
CREATE TABLE IF NOT EXISTS product.automation_runs (
    id            UUID PRIMARY KEY,
    schedule_id   UUID NOT NULL
        REFERENCES product.tenant_scheduled_runs(id) ON DELETE CASCADE,
    user_id       TEXT NOT NULL,
    agent_type    TEXT NOT NULL,
    status        TEXT NOT NULL,
    summary       TEXT,
    error         TEXT,
    credits_used  NUMERIC,
    started_at    TIMESTAMPTZ NOT NULL,
    finished_at   TIMESTAMPTZ,
    CONSTRAINT automation_runs_status_check
        CHECK (status IN ('running','ok','failed','waiting_approval','lapsed'))
);
CREATE INDEX IF NOT EXISTS automation_runs_schedule_idx
    ON product.automation_runs (schedule_id, started_at DESC);
"""

_schema_ready = False

#: Columns every dashboard-facing response is built from. `prompt` is
#: included: unlike an MCP auth header there is nothing secret in it, and a
#: tenant editing a schedule needs to see what it actually asks.
_LIST_COLUMNS = (
    "id, agent_type, name, prompt, cron_expression, timezone, enabled, status, "
    "status_detail, last_synced_at, created_at, updated_at, "
    "last_lapsed_at, last_lapsed_tool, channels, medium"
)


def _connect():
    import psycopg2

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL not set — tenant scheduled runs require Postgres")
    return psycopg2.connect(dsn, connect_timeout=5)


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with conn.cursor() as cur:
        cur.execute(_SCHEMA_SQL)
    conn.commit()
    _schema_ready = True


def _check_agent_type(agent_type: str) -> None:
    if agent_type not in AGENT_TYPES:
        raise HTTPException(status_code=404, detail=f"Unknown agent type '{agent_type}'")


def _effective_tier(user_id: str) -> str:
    """The tier that decides this user's allowance, without judging it.

    Split out from `_require_paid_tier` so the list route can report the
    quota to a caller it must not reject — a tenant on a plan without
    scheduled runs still needs the list endpoint to work (it returns their
    zero rows), and telling them what their allowance *is* is the whole
    point of showing a quota.
    """
    # Same reasoning as tenant_mcp_servers._require_paid_tier: the JWT never
    # carries `tier`, so the live record has to be re-read.
    record = load_user_record(_db_service, user_id) or {"user_id": user_id}
    if is_superadmin(record):
        return "enterprise"
    return tiers.account_tier(record.get("tier"))


def _quota_for_tier(tier: str) -> int:
    """Schedules allowed per agent on this tier. `0` below the minimum —
    not an error, just nothing allowed, which is what the UI renders."""
    if not tiers.meets(tier, _MIN_TIER):
        return 0
    return _MAX_SCHEDULES_BY_TIER.get(tier, 1)


def _require_paid_tier(user_id: str) -> str:
    tier = _effective_tier(user_id)
    if not tiers.meets(tier, _MIN_TIER):
        raise HTTPException(
            status_code=403,
            detail=(
                "Scheduled runs are available on paid plans (Operational, Business, "
                "or Enterprise). Upgrade to schedule one."
            ),
        )
    return tier


def _require_cerveau_engine(user_id: str, agent_type: str) -> None:
    profile = load_profile_internal(user_id, agent_type)
    engine = (profile or {}).get("engine") or "legacy"
    if engine != "cerveau":
        raise HTTPException(
            status_code=403,
            detail="Scheduled runs require this agent to be running on Aivory Cerveau.",
        )


# ── Validation ───────────────────────────────────────────────────────────

_FIELD_RANGES = {
    0: (0, 59),   # minute
    1: (0, 23),   # hour
    2: (1, 31),   # day of month
    3: (1, 12),   # month
    # 0 *and* 7 are Sunday in standard crontab, and Cerveau's
    # `normalize_weekday_field` accepts both (its own error reads
    # "expected 0-7"). Capping this at 6 would reject a spelling the
    # runtime handles fine — this boundary is meant to accept exactly what
    # the runtime accepts, not less.
    4: (0, 7),    # day of week, 0 and 7 = Sunday
}
_FIELD_NAMES = ("minute", "hour", "day-of-month", "month", "day-of-week")
_TERM_RE = re.compile(r"^(\*|\d+|\d+-\d+)(/\d+)?$")

#: Fields where cron also accepts three-letter names, which Cerveau passes
#: straight through to the `cron` crate (its weekday normaliser bails out
#: early on any alphabetic field for exactly this reason). Validated by name
#: set rather than waved through, so a typo still fails here instead of at
#: fire time.
_NAME_TERMS = {
    3: {"JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"},
    4: {"SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"},
}
_NAME_TERM_RE = re.compile(r"^([A-Za-z]{3})(-([A-Za-z]{3}))?$")


def _validate_cron_expression(expr: str) -> str:
    """Accept exactly the 5-field Unix form Cerveau accepts, nothing looser.

    Cerveau normalises this into the `cron` crate's 6-field form (prepending
    a seconds field and shifting day-of-week), so anything accepted here has
    to be expressible there. Validating by hand rather than reaching for a
    general cron library is deliberate: the goal is to accept exactly what
    the runtime accepts, not everything some parser tolerates.
    """
    fields = expr.split()
    if len(fields) != 5:
        raise HTTPException(
            status_code=400,
            detail=(
                f"cron_expression must have exactly 5 fields "
                f"(minute hour day-of-month month day-of-week), got {len(fields)}"
            ),
        )
    for i, field in enumerate(fields):
        lo, hi = _FIELD_RANGES[i]
        for term in field.split(","):
            if i in _NAME_TERMS and any(c.isalpha() for c in term):
                nm = _NAME_TERM_RE.match(term)
                names = [nm.group(1).upper(), nm.group(3).upper()] if nm and nm.group(3) else (
                    [nm.group(1).upper()] if nm else []
                )
                if not names or any(n not in _NAME_TERMS[i] for n in names):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"cron_expression {_FIELD_NAMES[i]} field: '{term}' is not a valid "
                            f"name (expected one of {', '.join(sorted(_NAME_TERMS[i]))}, "
                            f"optionally as a RANGE-RANGE)"
                        ),
                    )
                continue
            m = _TERM_RE.match(term)
            if not m:
                raise HTTPException(
                    status_code=400,
                    detail=f"cron_expression {_FIELD_NAMES[i]} field: '{term}' is not a valid term",
                )
            base, step = m.group(1), m.group(2)
            if step is not None and int(step[1:]) < 1:
                raise HTTPException(
                    status_code=400,
                    detail=f"cron_expression {_FIELD_NAMES[i]} field: step must be >= 1",
                )
            if base == "*":
                continue
            bounds = [int(x) for x in base.split("-")]
            for value in bounds:
                if not lo <= value <= hi:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"cron_expression {_FIELD_NAMES[i]} field: {value} is outside {lo}-{hi}"
                        ),
                    )
            if len(bounds) == 2 and bounds[0] > bounds[1]:
                raise HTTPException(
                    status_code=400,
                    detail=f"cron_expression {_FIELD_NAMES[i]} field: range '{base}' is inverted",
                )
    return expr


def _reject_runaway_frequency(expr: str) -> None:
    """Refuse the schedules most likely to produce a surprise bill.

    This is a floor on the minute field, not a general minimum-interval
    calculation — computing the true spacing of an arbitrary cron expression
    means expanding it, and claiming a guarantee this does not provide would
    be worse than the narrow check it actually is. It catches the two shapes
    that cause runaway spend in practice: `*` (every minute) and a fine
    step like `*/5`. Everything coarser is allowed through.
    """
    minute = expr.split()[0]
    for term in minute.split(","):
        if term == "*":
            raise HTTPException(
                status_code=400,
                detail=(
                    "cron_expression runs every minute. A scheduled run is a full "
                    "agent turn and bills like one — pick a specific minute, or a "
                    f"step of at least */{_MIN_MINUTE_STEP}."
                ),
            )
        if "/" in term:
            # Both call sites run `_validate_cron_expression` first, which
            # guarantees a numeric step — but depending on call order for
            # something that would otherwise 500 is not worth the two lines
            # it costs to not depend on it.
            raw = term.split("/", 1)[1]
            if not raw.isdigit():
                raise HTTPException(
                    status_code=400,
                    detail=f"cron_expression minute field: step '{raw}' is not a number",
                )
            step = int(raw)
            if step < _MIN_MINUTE_STEP:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"cron_expression runs every {step} minutes. A scheduled run "
                        f"is a full agent turn and bills like one — the minimum step "
                        f"is */{_MIN_MINUTE_STEP}."
                    ),
                )


def _validate_timezone(tz: str) -> str:
    """Require a real IANA zone — see this module's docstring, point 1."""
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise HTTPException(
            status_code=400,
            detail=(
                f"timezone '{tz}' is not a known IANA zone (e.g. 'Asia/Jakarta', "
                f"'Europe/London'). It is required: without it the schedule would "
                f"resolve against the server's own timezone, not yours."
            ),
        )
    return tz


# ── Request models ───────────────────────────────────────────────────────


def _check_channels(values: list[str]) -> list[str]:
    unknown = [v for v in values if v not in CHANNELS]
    if unknown:
        raise ValueError(f"channels may only be: {', '.join(CHANNELS)}")
    return [c for c in CHANNELS if c in values]


def _check_medium(value: str) -> str:
    if value not in MEDIUMS:
        raise ValueError(f"medium must be one of: {', '.join(MEDIUMS)}")
    return value


class CreateScheduledRunRequest(BaseModel):
    agent_type: str
    name: str = Field(..., min_length=1, max_length=60)
    prompt: str = Field(..., min_length=1, max_length=_MAX_PROMPT_LEN)
    cron_expression: str = Field(..., min_length=1, max_length=200)
    timezone: str = Field(..., min_length=1, max_length=64)
    channels: list[str] = Field(default_factory=list)
    medium: str = "text"

    @field_validator("channels")
    @classmethod
    def _channels(cls, v: list[str]) -> list[str]:
        return _check_channels(v)

    @field_validator("medium")
    @classmethod
    def _medium(cls, v: str) -> str:
        return _check_medium(v)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not _NAME_RE.match(v):
            raise ValueError("name may contain letters, numbers, spaces, hyphens and underscores only")
        return v


class UpdateScheduledRunRequest(BaseModel):
    """Every field optional — this is both the pause/resume and the edit route."""

    enabled: Optional[bool] = None
    name: Optional[str] = Field(None, min_length=1, max_length=60)
    prompt: Optional[str] = Field(None, min_length=1, max_length=_MAX_PROMPT_LEN)
    cron_expression: Optional[str] = Field(None, min_length=1, max_length=200)
    timezone: Optional[str] = Field(None, min_length=1, max_length=64)
    channels: Optional[list[str]] = None
    medium: Optional[str] = None

    @field_validator("channels")
    @classmethod
    def _channels(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        return _check_channels(v) if v is not None else None

    @field_validator("medium")
    @classmethod
    def _medium(cls, v: Optional[str]) -> Optional[str]:
        return _check_medium(v) if v is not None else None

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not _NAME_RE.match(v):
            raise ValueError("name may contain letters, numbers, spaces, hyphens and underscores only")
        return v


def _row_to_dict(row) -> dict:
    (
        row_id, agent_type, name, prompt, cron_expression, tz,
        enabled, status, status_detail, last_synced_at, created_at, updated_at,
        last_lapsed_at, last_lapsed_tool, channels, medium,
    ) = row
    return {
        "id": str(row_id),
        "agent_type": agent_type,
        "name": name,
        "prompt": prompt,
        "cron_expression": cron_expression,
        "timezone": tz,
        "enabled": enabled,
        "status": status,
        "status_detail": status_detail,
        "last_synced_at": last_synced_at.isoformat() if last_synced_at else None,
        "created_at": created_at.isoformat() if created_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
        # ADR-009 §14 follow-up: the signal that a scheduled run raised a
        # question nobody was there to answer — set by Cerveau's expiry
        # sweep, cleared only by the tenant dismissing it (POST
        # .../dismiss-lapsed). Deliberately independent of `status`: a
        # schedule stays `active` and keeps firing while this sits flagged,
        # because the schedule itself is not broken, one run's approval just
        # went unanswered.
        "last_lapsed_at": last_lapsed_at.isoformat() if last_lapsed_at else None,
        "last_lapsed_tool": last_lapsed_tool,
        "channels": list(channels or []),
        "medium": medium,
    }


# ── Dashboard-facing routes ──────────────────────────────────────────────


@router.post("")
def create_scheduled_run(
    body: CreateScheduledRunRequest,
    user: dict = Depends(get_current_user_payload),
):
    _check_agent_type(body.agent_type)
    tier = _require_paid_tier(user["user_id"])
    _require_cerveau_engine(user["user_id"], body.agent_type)
    _validate_cron_expression(body.cron_expression)
    _reject_runaway_frequency(body.cron_expression)
    _validate_timezone(body.timezone)

    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM product.tenant_scheduled_runs"
                " WHERE user_id = %s AND agent_type = %s AND deleted_at IS NULL",
                (user["user_id"], body.agent_type),
            )
            (active_count,) = cur.fetchone()
            quota = _quota_for_tier(tier)
            if active_count >= quota:
                plural = "run" if quota == 1 else "runs"
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Your {tiers.display_name(tier)} plan allows {quota} scheduled "
                        f"{plural} per agent. Remove one before scheduling another."
                    ),
                )
            cur.execute(
                "SELECT 1 FROM product.tenant_scheduled_runs"
                " WHERE user_id = %s AND agent_type = %s AND name = %s AND deleted_at IS NULL",
                (user["user_id"], body.agent_type, body.name),
            )
            if cur.fetchone():
                raise HTTPException(
                    status_code=409,
                    detail=f"A scheduled run named '{body.name}' already exists for this agent.",
                )
            cur.execute(
                f"""
                INSERT INTO product.tenant_scheduled_runs
                    (user_id, agent_type, name, prompt, cron_expression, timezone, channels, medium)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING {_LIST_COLUMNS}
                """,
                (
                    user["user_id"], body.agent_type, body.name,
                    body.prompt, body.cron_expression, body.timezone,
                    body.channels, body.medium,
                ),
            )
            row = cur.fetchone()
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"scheduled-run create failed for {user['user_id']}/{body.agent_type}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()

    return {"scheduled_run": _row_to_dict(row)}


@router.get("")
def list_scheduled_runs(
    agent_type: Optional[str] = None,
    user: dict = Depends(get_current_user_payload),
):
    if agent_type is not None:
        _check_agent_type(agent_type)
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            if agent_type:
                cur.execute(
                    f"SELECT {_LIST_COLUMNS} FROM product.tenant_scheduled_runs"
                    " WHERE user_id = %s AND agent_type = %s AND deleted_at IS NULL"
                    " ORDER BY created_at",
                    (user["user_id"], agent_type),
                )
            else:
                cur.execute(
                    f"SELECT {_LIST_COLUMNS} FROM product.tenant_scheduled_runs"
                    " WHERE user_id = %s AND deleted_at IS NULL ORDER BY agent_type, created_at",
                    (user["user_id"],),
                )
            rows = cur.fetchall()
    except Exception as e:
        logger.error(f"scheduled-run list failed for {user['user_id']}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    # The quota travels with the list so the dashboard never has to keep its
    # own copy of the ladder. A second copy would drift the first time a
    # plan's allowance changed, and it would drift silently — the UI would
    # keep promising an allowance the API no longer grants.
    #
    # `per_agent_limit`, not `limit`: the cap is per (user, agent_type), so a
    # caller listing every agent at once must not read it as a total.
    tier = _effective_tier(user["user_id"])
    return {
        "scheduled_runs": [_row_to_dict(r) for r in rows],
        "quota": {
            "per_agent_limit": _quota_for_tier(tier),
            "tier": tier,
            "tier_label": tiers.display_name(tier),
        },
    }


@router.patch("/{run_id}")
def update_scheduled_run(
    run_id: str,
    body: UpdateScheduledRunRequest,
    user: dict = Depends(get_current_user_payload),
):
    updates: list[tuple[str, object]] = []
    if body.enabled is not None:
        updates.append(("enabled", body.enabled))
    if body.name is not None:
        updates.append(("name", body.name))
    if body.prompt is not None:
        updates.append(("prompt", body.prompt))
    if body.cron_expression is not None:
        _validate_cron_expression(body.cron_expression)
        _reject_runaway_frequency(body.cron_expression)
        updates.append(("cron_expression", body.cron_expression))
    if body.timezone is not None:
        _validate_timezone(body.timezone)
        updates.append(("timezone", body.timezone))
    if body.channels is not None:
        updates.append(("channels", body.channels))
    if body.medium is not None:
        updates.append(("medium", body.medium))
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Any content change invalidates whatever Cerveau currently holds, so the
    # row drops back to pending_activation for the sync to pick up again.
    # Toggling `enabled` alone does the same: a paused row must not keep
    # claiming `active` while Cerveau still has the old job.
    set_sql = ", ".join(f"{col} = %s" for col, _ in updates)
    params = [v for _, v in updates]

    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE product.tenant_scheduled_runs
                   SET {set_sql},
                       status = 'pending_activation',
                       status_detail = NULL,
                       updated_at = now()
                 WHERE id = %s AND user_id = %s AND deleted_at IS NULL
                RETURNING {_LIST_COLUMNS}
                """,
                (*params, run_id, user["user_id"]),
            )
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"scheduled-run update failed for {user['user_id']}/{run_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"scheduled_run": _row_to_dict(row)}


@router.get("/{run_id}/runs")
def list_runs(
    run_id: UUID,
    limit: int = Query(20, ge=1, le=_MAX_RUNS_PAGE),
    user: dict = Depends(get_current_user_payload),
):
    """This schedule's run history, newest first (ADR-028)."""
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM product.tenant_scheduled_runs"
                " WHERE id = %s AND user_id = %s AND deleted_at IS NULL",
                (str(run_id), user["user_id"]),
            )
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
            cur.execute(
                "SELECT id, status, summary, error, credits_used, started_at, finished_at"
                "  FROM product.automation_runs"
                " WHERE schedule_id = %s AND user_id = %s"
                " ORDER BY started_at DESC LIMIT %s",
                (str(run_id), user["user_id"], limit),
            )
            rows = cur.fetchall()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"run history failed for {user['user_id']}/{run_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"runs": [_run_to_dict(r) for r in rows]}


def _run_to_dict(row) -> dict:
    row_id, status, summary, error, credits_used, started_at, finished_at = row
    return {
        "id": str(row_id),
        "status": status,
        "summary": summary,
        "error": error,
        "credits_used": float(credits_used) if credits_used is not None else None,
        "started_at": started_at.isoformat() if started_at else None,
        "finished_at": finished_at.isoformat() if finished_at else None,
    }


@router.post("/{run_id}/dismiss-lapsed")
def dismiss_lapsed_approval(run_id: str, user: dict = Depends(get_current_user_payload)):
    """Acknowledge a `last_lapsed_at` flag and clear it.

    Deliberately not routed through the generic PATCH above: that route
    forces `status` back to `pending_activation` on *any* update, on the
    reasoning that a content or enabled change invalidates whatever Cerveau
    currently holds. Dismissing a lapsed-approval notice changes neither —
    forcing a resync for it would flip an `active` schedule to
    `pending_activation` for no reason and needlessly alarm the tenant
    watching it.
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE product.tenant_scheduled_runs
                   SET last_lapsed_at = NULL, last_lapsed_tool = NULL
                 WHERE id = %s AND user_id = %s AND deleted_at IS NULL
                RETURNING {_LIST_COLUMNS}
                """,
                (run_id, user["user_id"]),
            )
            row = cur.fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"dismiss-lapsed failed for {user['user_id']}/{run_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"scheduled_run": _row_to_dict(row)}


@router.delete("/{run_id}")
def delete_scheduled_run(run_id: str, user: dict = Depends(get_current_user_payload)):
    """Soft-delete. The row stays so the sync can tell "remove this from
    Cerveau" apart from "a row it has never seen"; the unique-name index is
    partial on `deleted_at IS NULL`, so the name frees up immediately."""
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE product.tenant_scheduled_runs"
                "   SET deleted_at = now(), enabled = false, updated_at = now()"
                " WHERE id = %s AND user_id = %s AND deleted_at IS NULL"
                " RETURNING id",
                (run_id, user["user_id"]),
            )
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"scheduled-run delete failed for {user['user_id']}/{run_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"status": "deleted", "id": run_id}


# ── Internal (Cerveau-facing) ────────────────────────────────────────────


_INTERNAL_COLUMNS = (
    "id, user_id, agent_type, name, prompt, cron_expression, timezone, enabled, status, channels, medium"
)


def _internal_row_to_dict(row) -> dict:
    row_id, user_id, agent_type, name, prompt, cron_expression, tz, enabled, status, channels, medium = row
    return {
        "id": str(row_id),
        "user_id": user_id,
        "agent_type": agent_type,
        "name": name,
        "prompt": prompt + _DELIVERY_NOTE.get(medium, "") + (_NO_SELF_SEND if channels else ""),
        "cron_expression": cron_expression,
        "timezone": tz,
        "enabled": enabled,
        "status": status,
    }


@router.get("/internal/all", dependencies=[Depends(require_internal_token)])
def internal_list_all_schedules():
    """Every live schedule across every tenant.

    A scheduler cannot work per-request: it has to know the whole set ahead
    of any turn. This is the read the (not yet built) Cerveau-side reconcile
    pass needs — deliberately the full set including `enabled = false`, so
    the sync can tell "pause this" apart from "this no longer exists".
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_INTERNAL_COLUMNS} FROM product.tenant_scheduled_runs"
                " WHERE deleted_at IS NULL ORDER BY user_id, agent_type, created_at"
            )
            rows = cur.fetchall()
    except Exception as e:
        logger.error(f"internal scheduled-run list failed: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"scheduled_runs": [_internal_row_to_dict(r) for r in rows]}


@router.get("/internal/{user_id}/{agent_type}", dependencies=[Depends(require_internal_token)])
def internal_list_tenant_schedules(user_id: str, agent_type: str):
    _check_agent_type(agent_type)
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_INTERNAL_COLUMNS} FROM product.tenant_scheduled_runs"
                " WHERE user_id = %s AND agent_type = %s AND deleted_at IS NULL"
                " ORDER BY created_at",
                (user_id, agent_type),
            )
            rows = cur.fetchall()
    except Exception as e:
        logger.error(f"internal scheduled-run lookup failed for {user_id}/{agent_type}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"scheduled_runs": [_internal_row_to_dict(r) for r in rows]}


class SyncAckRequest(BaseModel):
    """What Cerveau reports back after taking ownership of a row."""

    status: str
    cerveau_job_id: Optional[str] = None
    status_detail: Optional[str] = None

    @field_validator("status")
    @classmethod
    def _check_status(cls, v: str) -> str:
        if v not in ("active", "paused", "failed"):
            raise ValueError("status must be one of: active, paused, failed")
        return v


@router.post("/internal/{run_id}/ack", dependencies=[Depends(require_internal_token)])
def internal_ack_sync(run_id: str, body: SyncAckRequest):
    """Cerveau's side of the handshake: "I now own this row, here is its id".

    Without this the store could only ever say `pending_activation`, and a
    tenant would have no way to tell a schedule that is really running from
    one the scheduler never picked up.
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE product.tenant_scheduled_runs"
                "   SET status = %s, cerveau_job_id = %s, status_detail = %s,"
                "       last_synced_at = now(), updated_at = now()"
                " WHERE id = %s AND deleted_at IS NULL"
                " RETURNING id",
                (body.status, body.cerveau_job_id, body.status_detail, run_id),
            )
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"scheduled-run sync ack failed for {run_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"status": "ok", "id": run_id}


class LapsedApprovalRequest(BaseModel):
    """What Cerveau's `approval_expiry` sweep reports: a run this schedule
    fired raised an Irreversible-tool approval that nobody answered within
    the window, so it lapsed unattended."""

    tool_name: str = Field(..., min_length=1, max_length=200)


@router.post(
    "/internal/{run_id}/lapsed-approval",
    dependencies=[Depends(require_internal_token)],
)
def internal_flag_lapsed_approval(run_id: str, body: LapsedApprovalRequest):
    """ADR-009 §14 follow-up.

    Retiring the approval on Cerveau's side closes it out of the
    Notification Centre — but that was the *only* place it was ever
    visible, so a tenant whose schedule raised a question nobody answered
    would see it simply vanish with no trace anywhere. This is the record
    that survives: it lands on the schedule itself, independent of
    `status`, because the schedule is not broken — one run's approval
    just went unanswered.

    Deliberately its own endpoint rather than a field on `SyncAckRequest`:
    the ack above is the reconcile's ownership handshake and always carries
    a `status`; a lapsed approval can happen to a schedule that is already
    `active` and stays `active`, so folding it into `ack` would force a
    caller to invent a status value it does not actually have an opinion
    about. A 404 here (schedule deleted between firing and the sweep
    catching the lapse) is expected and Cerveau treats it as such — not
    worth retrying.
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE product.tenant_scheduled_runs"
                "   SET last_lapsed_at = now(), last_lapsed_tool = %s, updated_at = now()"
                " WHERE id = %s AND deleted_at IS NULL"
                " RETURNING id",
                (body.tool_name, run_id),
            )
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"lapsed-approval flag failed for {run_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    return {"status": "ok", "id": run_id}


class RunReportRequest(BaseModel):
    """One firing of a schedule, as Cerveau saw it. Sent twice per firing with
    the same `run_id`: once as `running`, once with the outcome."""

    run_id: UUID
    status: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    summary: Optional[str] = None
    error: Optional[str] = None

    @field_validator("status")
    @classmethod
    def _check_status(cls, v: str) -> str:
        if v not in ("running", "ok", "failed"):
            raise ValueError("status must be one of: running, ok, failed")
        return v

    @field_validator("summary", "error")
    @classmethod
    def _truncate(cls, v: Optional[str]) -> Optional[str]:
        # Truncated, not refused: a long report is still a run that happened.
        # Postgres TEXT cannot hold NUL.
        return v.replace("\x00", "")[:_MAX_SUMMARY_LEN] if v is not None else None


@router.post("/internal/{schedule_id}/runs", dependencies=[Depends(require_internal_token)])
def internal_record_run(
    schedule_id: UUID, body: RunReportRequest, background: BackgroundTasks = None,
):
    """Record a firing (ADR-028 phase 1).

    The owner is copied from the schedule row, never taken from the caller. A
    finished run is never moved back to `running` by a late or repeated
    report, and a `run_id` cannot be reused across schedules. A soft-deleted
    schedule answers 404: its history is no longer reachable by anyone.
    """
    conn = _connect()
    try:
        _ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, agent_type, name, channels, medium FROM product.tenant_scheduled_runs"
                " WHERE id = %s AND deleted_at IS NULL",
                (str(schedule_id),),
            )
            owner = cur.fetchone()
            if owner is None:
                raise HTTPException(status_code=404, detail="Scheduled run not found")
            cur.execute(
                """
                INSERT INTO product.automation_runs AS r
                    (id, schedule_id, user_id, agent_type, status, summary, error,
                     started_at, finished_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE
                   SET status = EXCLUDED.status,
                       summary = EXCLUDED.summary,
                       error = EXCLUDED.error,
                       finished_at = EXCLUDED.finished_at
                 WHERE r.schedule_id = EXCLUDED.schedule_id AND r.status = 'running'
                """,
                (
                    str(body.run_id), str(schedule_id), owner[0], owner[1], body.status,
                    body.summary, body.error, body.started_at, body.finished_at,
                ),
            )
            # 0 for a repeated or late report, so a result is posted to the chat once.
            recorded = cur.rowcount == 1
            cur.execute(
                "DELETE FROM product.automation_runs"
                " WHERE schedule_id = %s AND started_at < now() - make_interval(days => %s)",
                (str(schedule_id), _RUN_RETENTION_DAYS),
            )
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"run report failed for schedule {schedule_id}: {e}")
        raise HTTPException(status_code=503, detail="Scheduled-run store unavailable")
    finally:
        conn.close()
    if recorded and body.status != "running" and background is not None:
        # After the answer: a slow channel must not hold up Cerveau's report.
        background.add_task(deliver, **_delivery(owner, body))
    return {"status": "ok", "id": str(body.run_id)}


def _delivery(owner, body: RunReportRequest) -> dict:
    user_id, agent_type, name, channels, medium = owner
    ok = body.status == "ok"
    if ok:
        text = body.summary or "The run finished without a written result."
    else:
        text = "This run did not finish. It will try again at its next scheduled time."
    return {
        "user_id": user_id,
        "agent_type": agent_type,
        "name": name,
        "run_id": str(body.run_id),
        "text": text,
        "at": int((body.finished_at or body.started_at).timestamp() * 1000),
        "channels": list(channels or []),
        "medium": medium,
        "ok": ok,
    }