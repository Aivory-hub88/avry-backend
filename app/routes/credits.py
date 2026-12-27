"""
Credit API — LLM-usage metering for deployable agents.

Internal (X-Internal-Token == TELEGRAM_GATEWAY_TOKEN for the bridge, or
SUITE_INTERNAL_TOKEN for Aivory Suite, which charges for Ask Cervo):
    POST /api/v1/credits/internal/consume       -> deduct credits (402 when short,
                                                   unless allow_partial)
    GET  /api/v1/credits/internal/status/{uid}  -> balance snapshot

Dashboard-facing (JWT auth):
    GET  /api/v1/credits                        -> caller's balance/allowance
"""

import logging
import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.routes.agent_actions import get_current_user_payload, require_internal_token
from app.services import credit_service
from app.services.credit_service import InsufficientCredits

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/credits", tags=["credits"])


def require_credit_caller(x_internal_token: Optional[str] = Header(None)) -> None:
    """The bridge, or Aivory Suite with the token it already shares with us."""
    suite = os.getenv("SUITE_INTERNAL_TOKEN")
    if suite and x_internal_token and secrets.compare_digest(
        x_internal_token.encode(), suite.encode()
    ):
        return
    require_internal_token(x_internal_token)


VALID_REASONS = {"agent_message", "diagnostic", "blueprint", "roadmap", "console", "approval_resume"}


class ConsumeRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    # Credits are metered by LLM spend, so one heavy turn can cost thousands.
    amount: int = Field(default=1, ge=1, le=20000)
    reason: str = Field(default="agent_message", max_length=64)
    meta: Optional[dict] = None
    # Settling a turn that already ran: charge what is left instead of 402.
    allow_partial: bool = False


@router.post("/internal/consume", dependencies=[Depends(require_credit_caller)])
def consume_credits(body: ConsumeRequest):
    if body.reason not in VALID_REASONS:
        raise HTTPException(status_code=400, detail=f"Unknown reason '{body.reason}'")
    try:
        result = credit_service.consume(
            body.user_id, body.amount, body.reason, body.meta, allow_partial=body.allow_partial
        )
    except InsufficientCredits as e:
        raise HTTPException(
            status_code=402,
            detail={"error": "insufficient_credits", "balance": e.balance},
        )
    except Exception as e:
        logger.error(f"credit consume failed for {body.user_id}: {e}")
        raise HTTPException(status_code=503, detail="Credit service unavailable")
    return {"ok": True, **result}


@router.get("/internal/status/{user_id}", dependencies=[Depends(require_credit_caller)])
def internal_status(user_id: str):
    try:
        return credit_service.get_status(user_id)
    except Exception as e:
        logger.error(f"credit status failed for {user_id}: {e}")
        raise HTTPException(status_code=503, detail="Credit service unavailable")


@router.get("")
def my_credits(user: dict = Depends(get_current_user_payload)):
    try:
        return credit_service.get_status(user["user_id"])
    except Exception as e:
        logger.error(f"credit status failed for {user['user_id']}: {e}")
        raise HTTPException(status_code=503, detail="Credit service unavailable")
