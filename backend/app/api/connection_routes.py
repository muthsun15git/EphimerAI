"""Connections dashboard API: list the catalog, save, test and remove connections.

Secrets (fields marked `secret` in the catalog) are stored only in the encrypted
vault and are never returned. Everything else is saved as metadata so the form
can be shown back to the user for editing.
"""

import asyncio
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.cloud.base import CloudError
from app.cloud.service import AUTH_FIELDS, CLOUD_TYPES
from app.connections.catalog import CATEGORIES, TYPES, TYPES_BY_ID, ConnectionType, clean_values
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/connections", tags=["connections"])

KIND = "connection"
REACH_TIMEOUT_S = 6


class ConnectionIn(BaseModel):
    id: str | None = Field(default=None, max_length=40)  # present when editing
    values: dict[str, Any]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:32] or "connection"


def _ctype(type_id: str) -> ConnectionType:
    ctype = TYPES_BY_ID.get(type_id)
    if ctype is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown connection type")
    return ctype


def _vault_name(type_id: str, conn_id: str) -> str:
    return f"{type_id}:{conn_id}"


def _view(ctype: ConnectionType, conn_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": conn_id,
        "type": ctype.id,
        "category": ctype.category,
        "label": meta.get("label", conn_id),
        "values": meta.get("values", {}),
        "secrets_set": meta.get("secrets_set", []),
        "test": meta.get("test"),
        "updated_at": meta.get("updated_at"),
        "oauth": meta.get("oauth"),  # {account, authorized, write} once signed in
        "sync": meta.get("sync"),
    }


@router.get("")
async def list_connections(request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    async with request.app.state.db.sessionmaker() as db:
        stored = await request.app.state.vault.info(db, user_id, KIND)
    connections = []
    for info in stored:
        type_id, _, conn_id = info.name.partition(":")
        ctype = TYPES_BY_ID.get(type_id)
        if ctype:
            connections.append(_view(ctype, conn_id, info.meta))
    return {
        "categories": [{"id": c.id, "label": c.label, "description": c.description} for c in CATEGORIES],
        "types": [t.public() for t in TYPES],
        "connections": connections,
        "redirect_uri": request.app.state.cloud.redirect_uri,
    }


@router.put("/{type_id}")
async def save_connection(
    type_id: str, body: ConnectionIn, request: Request, user_id: str = Depends(current_user_id)
) -> dict[str, Any]:
    ctype = _ctype(type_id)
    vault = request.app.state.vault
    existing_secret: dict[str, Any] = {}
    existing_meta: dict[str, Any] = {}
    async with request.app.state.db.sessionmaker() as db:
        if body.id:
            name = _vault_name(type_id, body.id)
            stored = await vault.get(db, user_id, KIND, name)
            if stored is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found")
            existing_secret = stored
            existing_meta = next(
                (i.meta for i in await vault.info(db, user_id, KIND) if i.name == name), {}
            )

        # A blank secret on edit means "keep the saved one".
        submitted = dict(body.values)
        for f in ctype.fields:
            if f.secret and not str(submitted.get(f.key) or "").strip() and f.key in existing_secret:
                submitted[f.key] = existing_secret[f.key]
        cleaned, errors = clean_values(ctype, submitted)
        if errors:
            raise HTTPException(422, " ".join(errors.values()))

        conn_id = body.id
        if conn_id is None:
            base, n = _slug(cleaned["label"]), 1
            taken = {i.name for i in await vault.info(db, user_id, KIND)}
            conn_id = base
            while _vault_name(type_id, conn_id) in taken:
                n += 1
                conn_id = f"{base}-{n}"

        secret_keys = {f.key for f in ctype.fields if f.secret}
        secret = {k: v for k, v in cleaned.items() if k in secret_keys}
        values = {k: v for k, v in cleaned.items() if k not in secret_keys}
        old_values = existing_meta.get("values", {})
        old_plain = {k: v for k, v in existing_secret.items() if k != "oauth"}
        unchanged = old_values == values and old_plain == secret
        # Signing in again is only needed if the app, tenant, permissions or source changed.
        auth_changed = any(old_values.get(k) != values.get(k) for k in AUTH_FIELDS) or (
            old_plain.get("client_secret") != secret.get("client_secret"))
        meta = {
            "label": cleaned["label"],
            "values": values,
            "secrets_set": sorted(secret),
            # Editing connection settings invalidates the previous test result.
            "test": existing_meta.get("test") if unchanged else None,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if existing_secret.get("oauth") and not auth_changed:
            secret["oauth"] = existing_secret["oauth"]
            meta["oauth"] = existing_meta.get("oauth")
        if existing_meta.get("sync"):
            meta["sync"] = existing_meta["sync"]
        await vault.put(db, user_id, KIND, _vault_name(type_id, conn_id), secret, meta)
    return _view(ctype, conn_id, meta)


@router.post("/{type_id}/{conn_id}/test")
async def test_connection(
    type_id: str, conn_id: str, request: Request, user_id: str = Depends(current_user_id)
) -> dict[str, Any]:
    ctype = _ctype(type_id)
    vault = request.app.state.vault
    name = _vault_name(type_id, conn_id)
    async with request.app.state.db.sessionmaker() as db:
        meta = next((i.meta for i in await vault.info(db, user_id, KIND) if i.name == name), None)
        if meta is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found")
        if ctype.oauth:
            result = await _run_oauth_test(request, user_id, ctype, conn_id, meta)
        elif ctype.category == "erp":
            result = await _run_erp_test(request, user_id, ctype, conn_id)
        elif ctype.category == "apis":
            request.app.state.apis.forget(user_id, conn_id)
            result = await request.app.state.apis.test(user_id, conn_id)
        elif ctype.category == "databases":
            await request.app.state.dbs.forget(user_id, type_id, conn_id)  # always test with fresh settings
            result = await request.app.state.dbs.test(user_id, type_id, conn_id)
        else:
            result = await _run_test(ctype, meta.get("values", {}))
        result["at"] = datetime.now(UTC).isoformat()
        await vault.update_meta(db, user_id, KIND, name, test=result)
    return result


@router.delete("/{type_id}/{conn_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_connection(
    type_id: str, conn_id: str, request: Request, user_id: str = Depends(current_user_id)
) -> None:
    _ctype(type_id)
    async with request.app.state.db.sessionmaker() as db:
        if not await request.app.state.vault.delete(db, user_id, KIND, _vault_name(type_id, conn_id)):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Connection not found")
    await request.app.state.dbs.forget(user_id, type_id, conn_id)
    request.app.state.apis.forget(user_id, conn_id)
    # Files synced from this connection leave the assistant's knowledge with it.
    docs = request.app.state.docs
    for d in await docs.list_source(user_id, _vault_name(type_id, conn_id)):
        await docs.delete(user_id, d["id"])


# ---------------------------------------------------------------- sign-in and sync (Drive / OneDrive)


def _back(**params: str) -> RedirectResponse:
    return RedirectResponse(f"/connections/?{urlencode(params)}", status_code=status.HTTP_303_SEE_OTHER)


def _cloud_type(type_id: str) -> None:
    if type_id not in CLOUD_TYPES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This connection type doesn't use sign-in")


@router.get("/oauth/callback")
async def oauth_callback(
    request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""
) -> RedirectResponse:
    """The single redirect URL registered with Google / Microsoft for every Drive and OneDrive connection."""
    if error:
        return _back(error="You cancelled the sign-in." if error == "access_denied" else (error_description or error))
    if not code or not state:
        return _back(error="The provider returned an incomplete response.")
    try:
        _user, type_id, conn_id, account = await request.app.state.cloud.complete_auth(state, code)
    except CloudError as exc:
        return _back(error=str(exc))
    request.app.state.cloud.start_sync(_user, type_id, conn_id)  # index right away
    return _back(connected=f"{type_id}:{conn_id}", account=account)


@router.get("/{type_id}/{conn_id}/connect")
async def connect(type_id: str, conn_id: str, request: Request, user_id: str = Depends(current_user_id)) -> RedirectResponse:
    """Top-level navigation target of the Connect button: sends the browser to the provider's sign-in."""
    _cloud_type(type_id)
    try:
        url = await request.app.state.cloud.start_auth(user_id, type_id, conn_id)
    except CloudError as exc:
        return _back(error=str(exc))
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@router.post("/{type_id}/{conn_id}/sync", status_code=status.HTTP_202_ACCEPTED)
async def sync_now(type_id: str, conn_id: str, request: Request, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    _cloud_type(type_id)
    cloud = request.app.state.cloud
    try:
        await cloud.verify(user_id, type_id, conn_id)  # fail fast with a clear message if not signed in
    except CloudError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return {"started": cloud.start_sync(user_id, type_id, conn_id)}


# ---------------------------------------------------------------- testing


async def _run_erp_test(request: Request, user_id: str, ctype: ConnectionType, conn_id: str) -> dict[str, Any]:
    """Sign in to the ERP through its connector and report who we are; failures say what to fix."""
    from app.connectors.manager import ConnectorError

    try:
        res = await request.app.state.connectors.test_erp_connection(user_id, _vault_name(ctype.id, conn_id))
    except ConnectorError as exc:
        text = exc.message
        level = "unauthorized" if ("credentials" in text.lower() or "rejected" in text.lower()) else "unreachable"
        return {"ok": False, "level": level, "text": text}
    except Exception:
        return {"ok": False, "level": "unreachable", "text": "Couldn't run the connection test. Check the server log."}
    note = f" {res['warning']}" if res.get("warning") else ""
    return {"ok": True, "level": "verified", "text": f"Signed in as {res.get('account', 'the ERP user')}.{note}"}


async def _run_oauth_test(request: Request, user_id: str, ctype: ConnectionType, conn_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    """A real check: ask the provider who we are with the stored sign-in."""
    if not (meta.get("oauth") or {}).get("authorized"):
        return {"ok": False, "level": "unauthorized", "text": "Saved, but not signed in yet. Press Connect to sign in."}
    try:
        account = await request.app.state.cloud.verify(user_id, ctype.id, conn_id)
    except CloudError as exc:
        return {"ok": False, "level": "unauthorized", "text": str(exc)}
    return {"ok": True, "level": "verified", "text": f"Signed in as {account}."}


async def _run_test(ctype: ConnectionType, values: dict[str, Any]) -> dict[str, Any]:
    """Network reachability only. Signing in to the system is verified by its connector.

    The result says so plainly, so a green check is never mistaken for working credentials.
    """
    target = _target(ctype, values)
    if target is None:
        return {"ok": True, "level": "saved", "text": "Saved. This type has no network target to check yet."}
    host, port = target
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), REACH_TIMEOUT_S)
    except (TimeoutError, OSError) as exc:
        reason = "timed out" if isinstance(exc, TimeoutError) else (exc.strerror or str(exc))
        return {"ok": False, "level": "unreachable", "text": f"Can't reach {host}:{port} from the server ({reason})."}
    writer.close()
    return {
        "ok": True,
        "level": "reachable",
        "text": f"{host}:{port} is reachable. Sign-in isn't checked until the connector for this type is enabled.",
    }


def _target(ctype: ConnectionType, values: dict[str, Any]) -> tuple[str, int] | None:
    if ctype.host_field is None:
        return None
    raw = str(values.get(ctype.host_field) or "")
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if not parsed.hostname:
            return None
        return parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    if not raw:
        return None
    port = values.get(ctype.port_field) if ctype.port_field else None
    return raw, int(port) if port else (ctype.default_port or 0)
