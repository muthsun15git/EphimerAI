"""Sign-in for the web UI, OAuth2 connect flows (Google, LinkedIn, X) and
credential setup for IMAP mailboxes and ERP systems.

Every connected account belongs to the signed-in user and is stored encrypted
in the vault; nothing here is shared between users.
"""

import hmac
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from app.connectors.manager import ConnectorError
from app.connectors.oauth import PROVIDERS as OAUTH_PROVIDERS
from app.connectors.oauth import OAuthError
from app.mailer import MailError
from app.models import Account, User
from app.security.accounts import generate_key
from app.security.auth import COOKIE_NAME, SUSPENDED, Identity, current_identity, current_user_id
from app.security.emails import key_email

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth", tags=["auth"])
connectors_router = APIRouter(prefix="/api/connectors", tags=["connectors"])

OWNER_NAME = "Owner"
GUEST_NAME = "Guest"
GUEST_KEEP = timedelta(days=1)
SETTINGS_PATH = "/settings/"


class LoginIn(BaseModel):
    code: str = Field(max_length=200)


class RecoverIn(BaseModel):
    email: str = Field(max_length=254)


class MeOut(BaseModel):
    user_id: str
    display_name: str
    registered: bool = True  # False: a guest who still has to set up an account
    email_hint: str | None = None
    phone: str | None = None
    photo: bool = False
    mail_enabled: bool = False
    role: str | None = None
    department: str = ""


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def _oldest_or_new_owner(db: Any) -> User:
    user = await db.scalar(select(User).order_by(User.created_at).limit(1))
    if user is None:
        user = User(display_name=OWNER_NAME)
        db.add(user)
        await db.commit()
    return user


async def _setup_code_session(request: Request) -> tuple[str, str]:
    """The user id and session kind for someone who entered the setup code."""
    state = request.app.state
    async with state.db.sessionmaker() as db:
        if not state.settings.require_registration:  # single-owner mode: the code signs straight in
            return (await _oldest_or_new_owner(db)).id, "user"
        if not await state.accounts.exists_any():
            # Nobody has registered yet: this first guest inherits whatever the pre-accounts owner already set up.
            return (await _oldest_or_new_owner(db)).id, "guest"
        # Tidy up abandoned guests so they can't pile up.
        registered = select(Account.user_id)
        await db.execute(delete(User).where(User.display_name == GUEST_NAME, User.id.not_in(registered),
                                            User.created_at < datetime.now(UTC) - GUEST_KEEP))
        guest = User(display_name=GUEST_NAME)
        db.add(guest)
        await db.commit()
        return guest.id, "guest"


async def _invite_session(request: Request, invite: Any) -> tuple[str, str]:
    """A guest session for someone holding a valid invite; registering completes the join."""
    state = request.app.state
    async with state.db.sessionmaker() as db:
        guest = User(display_name=GUEST_NAME)
        db.add(guest)
        await db.commit()
    await state.orgs.begin_join(guest.id, invite)
    return guest.id, "guest"


async def _me(state: Any, user_id: str, kind: str) -> MeOut:
    registered = kind == "user"
    async with state.db.sessionmaker() as db:
        user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Unknown user")
    profile = await state.accounts.profile(user_id) if registered else None
    who = await state.orgs.principal(user_id) if registered else None
    return MeOut(
        user_id=user.id, display_name=profile["name"] if profile else (user.display_name if registered else GUEST_NAME),
        registered=registered,
        email_hint=profile["email_hint"] if profile else None, phone=profile["phone"] if profile else None,
        photo=bool(profile and profile["photo"]), mail_enabled=state.mailer.configured,
        role=who.role if who else None, department=who.department if who else "",
    )


@router.post("/login", response_model=MeOut)
async def login(body: LoginIn, request: Request, response: Response) -> MeOut:
    """Sign in with a personal access key, or with the setup code (which only opens a guest session to register)."""
    state = request.app.state
    ip = client_ip(request)
    wait = state.login_limiter.retry_after(ip)
    if wait:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Too many attempts. Try again in {wait // 60 + 1} minute(s).",
                            headers={"Retry-After": str(wait)})
    code = body.code.strip()
    user_id: str | None = await state.accounts.login_with_key(code)
    kind = "user"
    if user_id is not None and await state.orgs.is_suspended(user_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, SUSPENDED)
    if user_id is None and hmac.compare_digest(code.encode(), state.settings.access_code.encode()):
        if not state.settings.access_code_joins and await state.orgs.has_owner():
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This server only accepts invitations. Ask your administrator for an invite code.")
        user_id, kind = await _setup_code_session(request)
    if user_id is None and (invite := await state.orgs.find_invite(code)) is not None:
        user_id, kind = await _invite_session(request, invite)
    if user_id is None:
        state.login_limiter.fail(ip)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "That key isn't right. Check it and try again.")
    state.login_limiter.reset(ip)

    signer = state.signer
    response.set_cookie(
        COOKIE_NAME, signer.issue(user_id, kind), max_age=signer.max_age_for(kind), httponly=True,
        samesite="lax", secure=signer.cookie_secure(request), path="/",
    )
    return await _me(state, user_id, kind)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


@router.get("/me", response_model=MeOut)
async def me(request: Request, ident: Identity = Depends(current_identity)) -> MeOut:
    if ident.kind == "legacy" and request.app.state.settings.require_registration:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Please sign in again")  # pre-accounts cookie
    return await _me(request.app.state, ident.user_id, ident.kind)


@router.post("/recover")
async def recover(body: RecoverIn, request: Request) -> dict[str, bool]:
    """Email a new access key to the address on an account. The answer is the same whether or not it exists."""
    state = request.app.state
    if not state.mailer.configured:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "This server can't send email, so keys can't be recovered by email. Ask the administrator.")
    if not state.mail_limiter.allow(f"recover:{client_ip(request)}"):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Please try again later.")
    found = await state.accounts.find_by_email(body.email)
    if found is not None:
        user_id, name, email = found
        key = generate_key()
        try:  # email first, then switch: a mail failure must not strand the person without a working key
            await state.mailer.send(email, *key_email(name, key, state.settings.public_url, reason="recover"))
            await state.accounts.set_key(user_id, key, emailed=True)
        except MailError as exc:
            log.warning("Recovery email failed: %s", exc)
    return {"ok": True}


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
