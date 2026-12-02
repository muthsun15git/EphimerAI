"""The Approvals inbox: see what is waiting for a decision (from any device) and answer it."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel

from app.security.approvals import EXECUTED, FAILED, PENDING, REJECTED
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/approvals", tags=["approvals"])

HISTORY = (EXECUTED, FAILED, REJECTED, "expired", "cancelled")
ERROR_STATUS = {"not_found": 404, "already_decided": 409, "expired": 410, "integrity": 409, "unavailable": 409}


class DecisionIn(BaseModel):
    approved: bool
    params: dict[str, Any] | None = None  # edits to the proposed fields (other keys are ignored)


@router.get("")
async def list_approvals(
    request: Request, scope: str = Query("pending", pattern="^(pending|history)$"), limit: int = Query(50, ge=1, le=200),
    user_id: str = Depends(current_user_id),
) -> dict[str, Any]:
    store = request.app.state.guardrails.store
    pending = await store.pending_for_user(user_id)
    rows = pending if scope == "pending" else await store.list_for_user(user_id, statuses=HISTORY, limit=limit)
    return {"approvals": [v.public() for v in rows], "pending_count": len(pending)}


@router.get("/{approval_id}")
async def get_approval(approval_id: str, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    view = await request.app.state.guardrails.store.view(approval_id, user_id)
    if view is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That approval wasn't found.")
    return view.public()


@router.post("/{approval_id}/decision")
async def decide(approval_id: str, body: DecisionIn, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    """Approve (optionally with edits) or reject. Approving runs the action now with your own credentials."""
    result = await request.app.state.guardrails.decide_parked(approval_id, user_id, body.approved, body.params)
    if not result["ok"]:
        code = result.get("error", "unavailable")
        raise HTTPException(ERROR_STATUS.get(code, 409), result.get("message") or "That approval can't be answered right now.")
    return result
