"""Sign in with Google / Microsoft, and linking a provider to an existing account."""

import logging
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse

from app.api.auth_routes import client_ip
from app.security.auth import COOKIE_NAME, current_user_id
from app.sso.oidc import STATE_TTL_S, OidcError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth/oidc", tags=["sso"])
STATE_COOKIE = "mca_oidc"
STATE_PATH = "/api/auth/oidc"


def _go(path: str, **params: str) -> RedirectResponse:
    resp = RedirectResponse(f"{path}?{urlencode(params)}" if params else path, status_code=status.HTTP_303_SEE_OTHER)
    resp.delete_cookie(STATE_COOKIE, path=STATE_PATH)
    return resp


async def _audit(request: Request, user_id: str, action: str, ok: bool, **params: Any) -> None:
    await request.app.state.guardrails.trail.write(user_id=user_id, session_id=None, action=action,
                                                   decision="auto" if ok else "denied", status="ok" if ok else "skipped", params=params)


@router.get("")
async def list_providers(request: Request) -> dict[str, Any]:
    """Public: which sign-in buttons to show."""
    return {"providers": [{"id": p.id, "label": p.label} for p in request.app.state.oidc.providers().values()]}


@router.get("/mine")
async def mine(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    linked = await request.app.state.sso.identities(user_id)
    return {"providers": [{"id": p.id, "label": p.label,
                           "email": next((i.email for i in linked if i.provider == p.id), None)}
                          for p in request.app.state.oidc.providers().values()]}


@router.get("/{provider}/start")
async def start(provider: str, request: Request, link: bool = False) -> RedirectResponse:
    state = request.app.state
    if state.login_limiter.retry_after(client_ip(request)) or not state.sso_limiter.allow(client_ip(request)):
        return _go("/", signin_error="too_many")  # also keeps one client from crowding out other people's pending sign-ins
    link_user_id = None
    if link:
        link_user_id = await current_user_id(request)  # only a signed-in person can link, and only to themselves
    try:
        url, oidc_state = await state.oidc.start(provider, link_user_id=link_user_id)
    except OidcError as exc:
        log.warning("Sign-in start failed: %s", exc)
        return _go("/settings/" if link else "/", signin_error=exc.code)
    resp = RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
    # Lax, so it comes back with the provider's top-level redirect; it ties the callback to this browser.
    resp.set_cookie(STATE_COOKIE, state.signer.sign_value(oidc_state), max_age=STATE_TTL_S, path=STATE_PATH,
                    httponly=True, samesite="lax", secure=state.signer.cookie_secure(request))
    return resp


@router.get("/{provider}/callback")
async def callback(provider: str, request: Request, code: str = "", state: str = "", error: str = "") -> RedirectResponse:
    app = request.app.state
    if app.login_limiter.retry_after(client_ip(request)):
        return _go("/", signin_error="too_many")
    if error:
        return _go("/", signin_error="cancelled" if error == "access_denied" else "exchange_failed")
    browser_state = app.signer.unsign_value(request.cookies.get(STATE_COOKIE), STATE_TTL_S)
    link_user_id = None
    try:
        p, claims, link_user_id = await app.oidc.finish(provider, state, code, browser_state)
        if link_user_id is not None:
            # The session that asked to link must still be the one signed in.
            if await current_user_id(request) != link_user_id:
                raise OidcError("expired")
            await app.sso.link(link_user_id, p, claims)
            await _audit(request, link_user_id, "auth.sso.link", True, provider=p.id, email=claims.email)
            return _go("/settings/", linked_signin=p.id)
        result = await app.sso.sign_in(p, claims)
        if await app.orgs.is_suspended(result.user_id):
            raise OidcError("suspended")
    except OidcError as exc:
        log.warning("Sign-in with %s refused: %s", provider, exc)
        app.login_limiter.fail(client_ip(request))
        await _audit(request, link_user_id or "anonymous", "auth.sso.refused", False, provider=provider, reason=exc.code)
        return _go("/settings/" if link_user_id else "/", signin_error=exc.code)
    except HTTPException:
        return _go("/", signin_error="expired")

    await _audit(request, result.user_id, "auth.sso.signin", True, provider=p.id, how=result.how)
    resp = _go("/")
    resp.set_cookie(COOKIE_NAME, app.signer.issue(result.user_id, "user"), max_age=app.signer.max_age_for("user"),
                    httponly=True, samesite="lax", secure=app.signer.cookie_secure(request), path="/")
    return resp


@router.delete("/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def unlink(provider: str, request: Request, user_id: str = Depends(current_user_id)) -> None:
    app = request.app.state
    if not app.mailer.configured:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "This server can't email a new key, so removing the sign-in could lock you out. Ask the administrator.")
    if not await app.sso.unlink(user_id, provider):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "That sign-in isn't linked.")
    await _audit(request, user_id, "auth.sso.unlink", True, provider=provider)
