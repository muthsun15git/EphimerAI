"""Organisation administration: members, invites and policy. Everything is scoped to the caller's own organisation."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.policy.engine import ADMIN_ROLES, Principal
from app.security.auth import current_user_id
from app.security.orgs import OrgError

router = APIRouter(prefix="/api/org", tags=["organisation"])


async def principal(request: Request, user_id: str = Depends(current_user_id)) -> Principal:
    return await request.app.state.orgs.principal(user_id)


async def admin(who: Principal = Depends(principal)) -> Principal:
    if who.role not in ADMIN_ROLES:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only administrators can do that.")
    return who


def _http(exc: OrgError) -> HTTPException:
    return HTTPException(exc.http, exc.message)


async def _audit(request: Request, who: Principal, action: str, **params: Any) -> None:
    await request.app.state.guardrails.trail.write(
        user_id=who.user_id, session_id=None, action=action, decision="auto", status="ok", params=params)


class InviteIn(BaseModel):
    role: str = Field(default="member", max_length=16)
    department: str = Field(default="", max_length=64)
    days: float = 7
    max_uses: int = 1
    note: str = Field(default="", max_length=120)


class MemberPatch(BaseModel):
    role: str | None = Field(default=None, max_length=16)
    department: str | None = Field(default=None, max_length=64)
    status: str | None = Field(default=None, max_length=12)


@router.get("")
async def overview(request: Request, who: Principal = Depends(principal)) -> dict[str, Any]:
    orgs = request.app.state.orgs
    lim = await orgs.limits(who)
    async with request.app.state.db.sessionmaker() as db:
        from app.models import Organization

        org = await db.get(Organization, who.org_id)
    return {"id": who.org_id, "name": org.name if org else "", "role": who.role, "department": who.department, "is_admin": who.is_admin,
            "limits": {"session_tokens": lim.session_tokens, "session_cost_usd": lim.session_cost_usd, "actions_per_hour": lim.actions_per_hour}}


@router.get("/members")
async def members(request: Request, who: Principal = Depends(admin)) -> list[dict[str, Any]]:
    return await request.app.state.orgs.members(who.org_id)


@router.patch("/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_member(user_id: str, body: MemberPatch, request: Request, who: Principal = Depends(admin)) -> None:
    try:
        await request.app.state.orgs.update_member(who, user_id, role=body.role, department=body.department, status=body.status)
    except OrgError as exc:
        raise _http(exc) from exc
    await _audit(request, who, "org.member.update", target=user_id, **body.model_dump(exclude_none=True))


@router.get("/invites")
async def invites(request: Request, who: Principal = Depends(admin)) -> list[dict[str, Any]]:
    return await request.app.state.orgs.list_invites(who.org_id)


@router.post("/invites", status_code=status.HTTP_201_CREATED)
async def create_invite(body: InviteIn, request: Request, who: Principal = Depends(admin)) -> dict[str, Any]:
    try:
        issued = await request.app.state.orgs.create_invite(
            who, role=body.role, department=body.department, days=body.days, max_uses=body.max_uses, note=body.note)
    except OrgError as exc:
        raise _http(exc) from exc
    await _audit(request, who, "org.invite.create", invite=issued.id, role=body.role, department=body.department, max_uses=body.max_uses)
    return {"id": issued.id, "code": issued.code}  # the only time the code is visible


@router.delete("/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_invite(invite_id: str, request: Request, who: Principal = Depends(admin)) -> None:
    if not await request.app.state.orgs.revoke_invite(who.org_id, invite_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such active invite.")
    await _audit(request, who, "org.invite.revoke", invite=invite_id)


@router.get("/policy")
async def get_policy(request: Request, who: Principal = Depends(admin)) -> dict[str, Any]:
    return await request.app.state.orgs.get_policy_json(who.org_id)


@router.put("/policy")
async def put_policy(body: dict[str, Any], request: Request, who: Principal = Depends(admin)) -> dict[str, Any]:
    try:
        stored = await request.app.state.orgs.set_policy(who.org_id, body)
    except OrgError as exc:
        raise _http(exc) from exc
    await _audit(request, who, "org.policy.update", rules=len(stored["tools"]))
    return stored
