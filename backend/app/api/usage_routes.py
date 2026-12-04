"""Usage API: model calls and their cost. Administrators see the whole organisation, others only themselves."""

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.api.org_routes import principal
from app.policy.engine import Principal

router = APIRouter(prefix="/api/usage", tags=["usage"])


@router.get("")
async def usage(request: Request, days: int = Query(default=30, ge=1, le=365), who: Principal = Depends(principal)) -> dict[str, Any]:
    user_ids = [who.user_id]
    if who.is_admin:
        members = await request.app.state.orgs.members(who.org_id)
        user_ids = list({who.user_id, *(m["user_id"] for m in members)})
    summary = await request.app.state.usage.summary(user_ids, days)
    return {"days": days, "scope": "organisation" if who.is_admin else "you", **summary}
