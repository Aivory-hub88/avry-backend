"""
The agents a person can ask from Aivory Suite.

Internal only, for Suite's server (or the bridge). Same rule as deploying an
agent: any live paid plan, and `AGENT_MIN_TIER` for the agents that need more.
The names are the ones the person gave their agents in the dashboard.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException

from app.routes import agent_profiles
from app.routes.agent_roster import AGENT_ROSTER
from app.routes.credits import require_credit_caller
from app.services import access, tiers
from app.services.telegram_service import AGENT_MIN_TIER

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/suite-agents", tags=["suite-agents"])


def _given_names(user_id: str) -> dict:
    """{agent_type: name}. Only a label, so a failure means the usual names."""
    try:
        conn = agent_profiles._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT agent_type, agent_name FROM product.agent_profiles"
                    " WHERE user_id = %s AND agent_name <> ''",
                    (user_id,),
                )
                return dict(cur.fetchall())
        finally:
            conn.close()
    except Exception as e:
        logger.warning("agent names could not be read: %s", type(e).__name__)
        return {}


@router.get("/internal/{user_id}", dependencies=[Depends(require_credit_caller)])
def agents_for(user_id: str):
    try:
        plan = access.read(user_id)
    except access.AccessUnavailable:
        raise HTTPException(status_code=503, detail="Plans cannot be read right now")
    if not plan or not (plan["is_subscribed"] or plan["staff"]):
        return {"agents": []}
    allowed = [
        a for a in AGENT_ROSTER
        if a["agent_type"] not in AGENT_MIN_TIER
        or tiers.meets(plan["tier"], AGENT_MIN_TIER[a["agent_type"]])
    ]
    names = _given_names(user_id)
    return {"agents": [{**a, "name": names.get(a["agent_type"]) or a["name"]} for a in allowed]}
