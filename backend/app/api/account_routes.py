"""Account setup and profile: register from a guest session, profile photo, profile edits, key rotation."""

import logging
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from pydantic import BaseModel, Field

from app.api.auth_routes import client_ip
from app.mailer import MailError
from app.security.accounts import MAX_PHOTO_BYTES, AccountError, generate_key, mask_email
from app.security.auth import COOKIE_NAME, Identity, current_identity, current_user_id
from app.security.orgs import OrgError
from app.security.emails import already_registered_email, key_email

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/account", tags=["account"])


class RegisterIn(BaseModel):
    name: str = Field(max_length=200)
    email: str = Field(max_length=254)
    phone: str | None = Field(default=None, max_length=64)


class ProfileIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=64)  # "" clears it


def _bad(exc: AccountError) -> HTTPException:
    code = status.HTTP_409_CONFLICT if exc.code in ("already_registered", "exists") else 422
    return HTTPException(code, exc.message)


@router.post("/register")
async def register(body: RegisterIn, request: Request, response: Response, ident: Identity = Depends(current_identity)) -> dict[str, Any]:
    """Create the account for this guest session and email the personal key. The session then ends, so signing
    in with the emailed key is what proves the email address is the person's own."""
    state = request.app.state
    if ident.kind != "guest":
        raise HTTPException(status.HTTP_409_CONFLICT, "You already have an account. Sign in with your key.")
    if not state.mail_limiter.allow(f"register:{client_ip(request)}"):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts. Please try again later.")
    try:
        result = await state.accounts.register(ident.user_id, body.name, body.email, body.phone)
    except AccountError as exc:
        raise _bad(exc) from exc

    if result.status == "created":
        try:  # applies the invite's role (or makes the first person the owner); a used-up invite stops the sign-up here
            await state.orgs.activate(ident.user_id)
        except OrgError as exc:
            await state.accounts.undo_register(ident.user_id)
            raise HTTPException(exc.http, exc.message) from exc

    mail = state.mailer
    shown: str | None = None
    if result.status == "exists":
        if not mail.configured:
            raise HTTPException(status.HTTP_409_CONFLICT, "That email already has an account. Sign in with its key.")
        try:  # tell the owner; never change their key because someone else typed their address
            await mail.send(result.email, *already_registered_email(result.name, state.settings.public_url))
        except MailError as exc:
            log.warning("Notice to existing account failed: %s", exc)
    elif mail.configured:
        try:
            await mail.send(result.email, *key_email(result.name, result.key, state.settings.public_url, reason="register"))
            await state.accounts.mark_key_emailed(ident.user_id)
        except MailError as exc:
            await state.accounts.undo_register(ident.user_id)  # nothing was delivered: let them try again
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    else:
        shown = result.key  # no mail server: show the key once, to the person who just registered

    response.delete_cookie(COOKIE_NAME, path="/")
    return {"status": "shown" if shown else "emailed", "email_hint": mask_email(result.email), "key": shown}


@router.post("/photo", status_code=status.HTTP_204_NO_CONTENT)
async def upload_photo(request: Request, file: UploadFile = File(...), ident: Identity = Depends(current_identity)) -> None:
    state = request.app.state
    registered = ident.kind == "user"
    if registered and await state.accounts.get(ident.user_id) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Accounts aren't enabled on this server.")
    if not state.photo_limiter.allow(f"photo:{ident.user_id}"):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many photos; please wait a bit.")
    data = await file.read(MAX_PHOTO_BYTES + 1)
    try:
        await state.accounts.save_photo(ident.user_id, data, registered=registered)
    except AccountError as exc:
        raise _bad(exc) from exc


@router.get("/photo")
async def get_photo(request: Request, ident: Identity = Depends(current_identity)) -> Response:
    data = request.app.state.accounts.photo_bytes(ident.user_id, registered=ident.kind == "user")
    if data is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No photo")
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.patch("", status_code=status.HTTP_204_NO_CONTENT)
async def update_profile(body: ProfileIn, request: Request, user_id: str = Depends(current_user_id)) -> None:
    try:
        await request.app.state.accounts.update_profile(user_id, body.name, body.phone, phone_given="phone" in body.model_fields_set)
    except AccountError as exc:
        raise _bad(exc) from exc


@router.post("/rotate-key")
async def rotate_key(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    """Replace the signed-in person's key. The new key is emailed first; the old key stops working only after that."""
    state = request.app.state
    acct = await state.accounts.get(user_id)
    if acct is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Accounts aren't enabled on this server.")
    if not state.mail_limiter.allow(f"rotate:{user_id}"):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Please try again later.")
    key = generate_key()
    profile = await state.accounts.profile(user_id)
    if state.mailer.configured:
        try:
            await state.mailer.send(acct.email, *key_email(profile["name"], key, state.settings.public_url, reason="rotate"))
        except MailError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
        await state.accounts.set_key(user_id, key, emailed=True)
        return {"status": "emailed", "email_hint": profile["email_hint"], "key": None}
    await state.accounts.set_key(user_id, key)
    return {"status": "shown", "email_hint": profile["email_hint"], "key": key}
