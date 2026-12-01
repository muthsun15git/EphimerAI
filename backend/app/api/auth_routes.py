"""Sign-in for the web UI, OAuth2 connect flows (Google, LinkedIn, X) and
credential setup for IMAP mailboxes and ERP systems.

Every connected account belongs to the signed-in user and is stored encrypted
in the vault; nothing here is shared between users.
"""

import hmac
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.connectors.manager import ConnectorError
from app.connectors.oauth import PROVIDERS as OAUTH_PROVIDERS
from app.connectors.oauth import OAuthError
from app.models import User
from app.security.auth import COOKIE_NAME, current_user_id

router = APIRouter(prefix="/api/auth", tags=["auth"])
connectors_router = APIRouter(prefix="/api/connectors", tags=["connectors"])

OWNER_NAME = "Owner"
SETTINGS_PATH = "/settings/"


class LoginIn(BaseModel):
    code: str


class MeOut(BaseModel):
    user_id: str
    display_name: str


@router.post("/login", response_model=MeOut)
async def login(body: LoginIn, request: Request, response: Response) -> MeOut:
    settings = request.app.state.settings
    if not hmac.compare_digest(body.code.strip().encode(), settings.access_code.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect access code")

    async with request.app.state.db.sessionmaker() as db:
        user = await db.scalar(select(User).order_by(User.created_at).limit(1))
        if user is None:
            user = User(display_name=OWNER_NAME)
            db.add(user)
            await db.commit()

    signer = request.app.state.signer
    response.set_cookie(
        COOKIE_NAME,
        signer.issue(user.id),
        max_age=signer.max_age,
        httponly=True,
        samesite="lax",
        secure=signer.cookie_secure(request),
        path="/",
    )
    return MeOut(user_id=user.id, display_name=user.display_name)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


@router.get("/me", response_model=MeOut)
async def me(request: Request, user_id: str = Depends(current_user_id)) -> MeOut:
    async with request.app.state.db.sessionmaker() as db:
        user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown user")
    return MeOut(user_id=user.id, display_name=user.display_name)


# ---------------------------------------------------------------- OAuth connect


def _back_to_settings(**params: str) -> RedirectResponse:
    return RedirectResponse(f"{SETTINGS_PATH}?{urlencode(params)}", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{provider}/start")
async def oauth_start(provider: str, request: Request, user_id: str = Depends(current_user_id)) -> RedirectResponse:
    """Top-level navigation target for the "Connect" buttons: redirects to the provider."""
    if provider not in OAUTH_PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider")
    try:
        url = await request.app.state.oauth.start(user_id, provider)
    except OAuthError as exc:
        return _back_to_settings(error=str(exc), provider=provider)
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{provider}/callback")
async def oauth_callback(
    provider: str, request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""
) -> RedirectResponse:
    if provider not in OAUTH_PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider")
    if error:
        message = "You cancelled the connection." if error == "access_denied" else (error_description or error)
        return _back_to_settings(error=message, provider=provider)
    if not code or not state:
        return _back_to_settings(error="The provider returned an incomplete response.", provider=provider)
    try:
        _user_id, account = await request.app.state.oauth.complete(provider, state, code)
    except OAuthError as exc:
        return _back_to_settings(error=str(exc), provider=provider)
    return _back_to_settings(connected=provider, account=account)


# ---------------------------------------------------------------- connector setup


class OAuthAppIn(BaseModel):
    client_id: str = Field(min_length=1, max_length=512)
    client_secret: str = Field(default="", max_length=1024)


class ImapIn(BaseModel):
    imap_host: str = Field(min_length=1, max_length=255)
    imap_port: int = 993
    smtp_host: str = Field(default="", max_length=255)
    smtp_port: int = 465
    username: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    from_address: str = Field(default="", max_length=320)


class ErpIn(BaseModel):
    kind: Literal["sap", "odoo", "erpnext"]
    base_url: str = Field(min_length=8, max_length=1024)
    auth: Literal["basic", "bearer"] = "basic"
    username: str = ""
    password: str = ""
    token: str = ""
    api_key: str = ""
    api_secret: str = ""
    database: str = ""
    sap_client: str = ""
    inventory_entity: str = ""
    inventory_key: str = ""
    order_entity: str = ""
    order_key: str = ""


@connectors_router.get("")
async def connector_status(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    state = request.app.state
    async with state.db.sessionmaker() as db:
        oauth = {i.name: i for i in await state.vault.info(db, user_id, "oauth")}
        apps = {i.name for i in await state.vault.info(db, user_id, "oauth_app")}
        direct = {i.name: i for i in await state.vault.info(db, user_id, "connector")}
    accounts = []
    for name, spec in OAUTH_PROVIDERS.items():
        client_id, _ = await state.oauth.app_credentials(user_id, name)
        info = oauth.get(name)
        accounts.append({
            "name": name, "label": spec.label, "connector": spec.connector, "type": "oauth",
            "connected": info is not None, "account": info.meta.get("account") if info else None,
            "app_configured": bool(client_id), "app_source": "vault" if name in apps else ("env" if client_id else None),
            "redirect_uri": state.oauth.redirect_uri(name), "console_url": spec.console_url,
            "scopes": list(spec.scopes),
        })
    for name, label, connector in (("imap", "IMAP / SMTP mailbox", "email"), ("erp", "Company ERP", "erp")):
        info = direct.get(name)
        accounts.append({
            "name": name, "label": label, "connector": connector, "type": "credentials",
            "connected": info is not None, "account": info.meta.get("account") if info else None,
            "details": {k: v for k, v in (info.meta if info else {}).items() if k != "account"},
        })
    return {"accounts": accounts, "connected": sorted(await state.connectors.connected(user_id))}


@connectors_router.put("/apps/{provider}", status_code=status.HTTP_204_NO_CONTENT)
async def save_oauth_app(provider: str, body: OAuthAppIn, request: Request, user_id: str = Depends(current_user_id)) -> None:
    if provider not in OAUTH_PROVIDERS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown provider")
    secret = {"client_id": body.client_id.strip(), "client_secret": body.client_secret.strip()}
    async with request.app.state.db.sessionmaker() as db:
        await request.app.state.vault.put(db, user_id, "oauth_app", provider, secret, {"client_id": secret["client_id"]})


@connectors_router.put("/imap")
async def save_imap(body: ImapIn, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    creds = body.model_dump()
    creds["smtp_host"] = creds["smtp_host"] or creds["imap_host"].replace("imap", "smtp", 1)
    result = await _test(request, "email", {"mode": "imap", **creds})
    meta = {"account": result.get("account"), "imap_host": creds["imap_host"], "smtp_host": creds["smtp_host"]}
    async with request.app.state.db.sessionmaker() as db:
        await request.app.state.vault.put(db, user_id, "connector", "imap", creds, meta)
    return result


@connectors_router.put("/erp")
async def save_erp(body: ErpIn, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    creds = {k: v for k, v in body.model_dump().items() if v not in ("", None)}
    creds["base_url"] = creds["base_url"].rstrip("/")
    required = {"odoo": ("database", "username", "api_key"), "erpnext": ("api_key", "api_secret"),
                "sap": ("token",) if body.auth == "bearer" else ("username", "password")}[body.kind]
    if missing := [f for f in required if not creds.get(f)]:
        raise HTTPException(422, f"Missing fields for {body.kind}: {', '.join(missing)}")
    if not creds["base_url"].startswith(("https://", "http://")):
        raise HTTPException(422, "Base URL must start with https://")
    result = await _test(request, "erp", creds)
    meta = {"account": result.get("account"), "kind": body.kind, "base_url": creds["base_url"]}
    if result.get("warning"):
        meta["warning"] = result["warning"]
    async with request.app.state.db.sessionmaker() as db:
        await request.app.state.vault.put(db, user_id, "connector", "erp", creds, meta)
    return result


@connectors_router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect(name: str, request: Request, user_id: str = Depends(current_user_id)) -> None:
    state = request.app.state
    if name in OAUTH_PROVIDERS:
        await state.oauth.disconnect(user_id, name)
    elif name in ("imap", "erp"):
        async with state.db.sessionmaker() as db:
            await state.vault.delete(db, user_id, "connector", name)
    else:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown connection")


async def _test(request: Request, connector: str, creds: dict[str, Any]) -> dict[str, Any]:
    try:
        return await request.app.state.connectors.test(connector, creds)
    except ConnectorError as exc:
        raise HTTPException(422, exc.message) from exc
