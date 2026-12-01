"""Help API used by the Help panel and the empty-screen suggestions."""

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.agent.tools import tool_env
from app.help import help_center
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/help", tags=["help"])


@router.get("")
async def get_help(
    request: Request,
    q: str = Query(default="", max_length=200),
    user_id: str = Depends(current_user_id),
) -> dict[str, Any]:
    """Every article with its status for this user (ready / needs setup), best matches first when searching."""
    center = help_center()
    ready = center.ready(await tool_env(request.app.state, user_id))
    articles = center.search(q, limit=len(center.articles)) if q.strip() else center.articles
    return {
        "articles": [center.view(a, ready) for a in articles],
        "suggestions": center.suggestions(ready),
    }
