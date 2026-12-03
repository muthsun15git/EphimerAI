"""See and cancel scheduled posts."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.security.auth import current_user_id

router = APIRouter(prefix="/api/scheduled", tags=["scheduled"])


@router.get("")
async def list_jobs(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    return {"jobs": [j.public() for j in await request.app.state.scheduler.list_for_user(user_id)]}


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_job(job_id: str, request: Request, user_id: str = Depends(current_user_id)) -> None:
    if not await request.app.state.scheduler.cancel(user_id, job_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No waiting post with that id. It may already have run.")
    await request.app.state.guardrails.trail.write(user_id=user_id, session_id=None, action="schedule.cancel", decision="auto",
                                                   status="ok", params={"job": job_id})
