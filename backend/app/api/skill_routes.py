"""Role packs: what a person can switch to, and the administrator's Studio (validate, publish, remove)."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.org_routes import _audit, admin, principal
from app.policy.engine import Principal, skill_allowed
from app.skills import SkillError
from app.skills.manifest import MAX_POLICY_YAML, MAX_SKILL_MD

router = APIRouter(prefix="/api", tags=["skills"])


class PackIn(BaseModel):
    skill_md: str = Field(max_length=MAX_SKILL_MD + 1000)
    policy_yaml: str = Field(default="", max_length=MAX_POLICY_YAML + 1000)


def _effective_tools(state: Any, skill: Any) -> list[dict[str, Any]]:
    out = []
    for p in sorted(state.tools.policies(), key=lambda p: p.name):
        v = skill.check(p.name, p.scope)
        if v.allowed:
            out.append({"tool": p.name, "scope": p.scope, "approval": v.effect.value == "require_approval" or p.mutating})
    return out


@router.get("/skills")
async def my_skills(request: Request, who: Principal = Depends(principal)) -> list[dict[str, Any]]:
    """The role packs this person may use."""
    state = request.app.state
    policy = await state.orgs.policy(who.org_id)
    return [s.public() for s in state.skills.all(who.org_id).values() if skill_allowed(who, s.id, s.allowed_roles, policy)]


@router.get("/org/skills")
async def studio_list(request: Request, who: Principal = Depends(admin)) -> dict[str, Any]:
    state = request.app.state
    packs = [{**s.public(), "department": s.department, "allowed_roles": list(s.allowed_roles), "digest": s.digest,
              "history": state.skills.history(who.org_id, s.id) if s.source == "org" else []}
             for s in state.skills.all(who.org_id).values()]
    return {"packs": packs, "problems": state.skills.problems(who.org_id)}


@router.get("/org/skills/{skill_id}/source")
async def studio_source(skill_id: str, request: Request, who: Principal = Depends(admin)) -> dict[str, str]:
    reg = request.app.state.skills
    skill = reg.get(who.org_id, skill_id)
    if skill is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such role")
    root = (reg.builtin_dir if skill.source == "builtin" else reg.org_root / who.org_id) / skill_id
    return {"skill_md": (root / "SKILL.md").read_text(encoding="utf-8"),
            "policy_yaml": (root / "policy.yaml").read_text(encoding="utf-8") if (root / "policy.yaml").exists() else ""}


@router.post("/org/skills/validate")
async def studio_validate(body: PackIn, request: Request, who: Principal = Depends(admin)) -> dict[str, Any]:
    """Dry run: check the pack and show what it would let people do. Nothing is saved."""
    state = request.app.state
    try:
        skill = state.skills.validate(body.skill_md, body.policy_yaml, who.org_id)
    except SkillError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"ok": True, "skill": skill.public(), "tools": _effective_tools(state, skill), "approvals": list(skill.approvals),
            "budget": skill.budget, "allowed_roles": list(skill.allowed_roles), "carry_history": skill.carry_history,
            "prompt_preview": skill.prompt_section()[:1500]}


@router.put("/org/skills")
async def studio_publish(body: PackIn, request: Request, who: Principal = Depends(admin)) -> dict[str, Any]:
    try:
        skill = request.app.state.skills.publish(who.org_id, body.skill_md, body.policy_yaml)
    except SkillError as exc:
        raise HTTPException(422, str(exc)) from exc
    await _audit(request, who, "org.skill.publish", skill=skill.id, version=skill.version, digest=skill.digest)
    return {"ok": True, "skill": skill.public()}


@router.delete("/org/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
async def studio_remove(skill_id: str, request: Request, who: Principal = Depends(admin)) -> None:
    if not request.app.state.skills.remove(who.org_id, skill_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such custom role")
    await _audit(request, who, "org.skill.remove", skill=skill_id)
