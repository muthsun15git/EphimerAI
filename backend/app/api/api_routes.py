"""The API connector's Studio: preview what an API description offers and try a read-only call."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.apis.service import ApiError
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/apis", tags=["apis"])


class TryIn(BaseModel):
    operation: str = Field(max_length=96)
    path: dict[str, Any] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)


@router.get("/{conn_id}/operations")
async def operations(conn_id: str, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    try:
        ops = await request.app.state.apis.operations(user_id, conn_id)
    except ApiError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"operations": ops}


@router.post("/{conn_id}/try")
async def try_call(conn_id: str, body: TryIn, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, str]:
    """A read-only test call with the connection's own credentials, exactly as the assistant would make it."""
    try:
        text = await request.app.state.apis.call(user_id, conn_id, body.operation, body.model_dump(), write=False)
    except ApiError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"result": text}
