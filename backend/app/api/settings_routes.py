"""Settings API used by the /settings page: provider keys, defaults, tests, audit log."""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.models import AuditLog
from app.router.modality_router import CRED_KIND, MODALITIES, PROVIDERS, ModalityRouter
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _router(request: Request) -> ModalityRouter:
    return request.app.state.router


class ProviderKeyIn(BaseModel):
    api_key: str = Field(default="", max_length=4096)
    base_url: str = Field(default="", max_length=1024)


class RoutingIn(BaseModel):
    defaults: dict[str, str] | None = None
    models: dict[str, str] | None = None


@router.get("/providers")
async def list_providers(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    mr = _router(request)
    cfg = await mr.config(user_id)
    async with request.app.state.db.sessionmaker() as db:
        stored = {i.name: i for i in await request.app.state.vault.info(db, user_id, CRED_KIND)}
    providers = []
    for name, info in PROVIDERS.items():
        cred = cfg.creds[name]
        meta = stored[name].meta if name in stored else {}
        providers.append({
            "name": name,
            "label": info.label,
            "modalities": list(info.modalities),
            "needs_base_url": info.needs_base_url,
            "docs_url": info.docs_url,
            "configured": cred.usable,
            "source": cred.source,
            "key_hint": meta.get("key_hint") if cred.source == "vault" else (_hint(cred.api_key) if cred.api_key else None),
            "base_url": cred.base_url or None,
            "models": {m: cfg.model_for(name, m, mr.settings) for m in info.modalities},
        })
    return {"providers": providers, "defaults": cfg.defaults, "modalities": list(MODALITIES)}


@router.put("/providers/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def save_provider(
    name: str, body: ProviderKeyIn, request: Request, user_id: str = Depends(current_user_id)
) -> None:
    info = PROVIDERS.get(name)
    if info is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider")
    api_key, base_url = body.api_key.strip(), body.base_url.strip().rstrip("/")
    if info.needs_base_url and not base_url:
        raise HTTPException(422, "A base URL is required for this provider")
    if not info.needs_base_url and not api_key:
        raise HTTPException(422, "An API key is required")
    if base_url and not base_url.startswith(("http://", "https://")):
        raise HTTPException(422, "Base URL must start with http:// or https://")
    secret = {"api_key": api_key, "base_url": base_url}
    meta = {"key_hint": _hint(api_key) if api_key else None, "base_url": base_url or None}
    async with request.app.state.db.sessionmaker() as db:
        await request.app.state.vault.put(db, user_id, CRED_KIND, name, secret, meta)


@router.delete("/providers/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_provider(name: str, request: Request, user_id: str = Depends(current_user_id)) -> None:
    if name not in PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider")
    async with request.app.state.db.sessionmaker() as db:
        await request.app.state.vault.delete(db, user_id, CRED_KIND, name)


@router.post("/providers/{name}/test")
async def test_provider(name: str, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    if name not in PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider")
    return await _router(request).test(user_id, name)


@router.put("/routing", status_code=status.HTTP_204_NO_CONTENT)
async def save_routing(body: RoutingIn, request: Request, user_id: str = Depends(current_user_id)) -> None:
    try:
        await _router(request).save_preferences(user_id, body.defaults, body.models)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/audit")
async def audit_log(request: Request, limit: int = 50, user_id: str = Depends(current_user_id)) -> list[dict[str, Any]]:
    async with request.app.state.db.sessionmaker() as db:
        rows = (
            await db.scalars(
                select(AuditLog).where(AuditLog.user_id == user_id).order_by(AuditLog.id.desc()).limit(min(limit, 500))
            )
        ).all()
    return [
        {
            "ts": r.ts.isoformat(), "action": r.action, "decision": r.decision, "status": r.status,
            "params": r.params, "detail": r.detail, "tokens": r.tokens, "cost_usd": r.cost_usd,
        }
        for r in rows
    ]


def _hint(key: str) -> str:
    return f"…{key[-4:]}" if len(key) > 8 else "set"
