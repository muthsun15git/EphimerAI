"""Cloud storage connections: OAuth per connection, folder sync into the document index, write-back.

Each Drive / OneDrive connection is one vault credential ("connection", "<type>:<id>"):
its secret holds the app's client secret and, after the user signs in, the OAuth tokens;
its meta holds the form values, the signed-in account and the last sync summary.
"""

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.cloud.base import MAX_SYNC_FILE_BYTES, CloudError, CloudFile, NeedsAuth
from app.cloud.convert import RenderError, render
from app.cloud.google import GoogleDrive
from app.cloud.graph import Graph
from app.models import Credential
from app.security.vault import Vault

log = logging.getLogger(__name__)

KIND = "connection"
CLOUD_TYPES = ("google_drive", "onedrive")
STATE_TTL_S = 600
REFRESH_MARGIN_S = 120
MAX_SYNC_FILES = 200
SCHEDULE_TICK_S = 600
INTERVALS = {"hourly": timedelta(hours=1), "daily": timedelta(days=1)}
# Values that, when changed, invalidate the sign-in (different app, tenant or permissions).
AUTH_FIELDS = ("client_id", "tenant_id", "allow_write", "source", "site_url")

OAUTH = {
    "google_drive": {
        "label": "Google",
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "read": ("https://www.googleapis.com/auth/drive.readonly",),
        "write": ("https://www.googleapis.com/auth/drive",),
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
    "onedrive": {
        "label": "Microsoft",
        "authorize": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
        "token": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "read": ("offline_access", "User.Read", "Files.Read.All", "Sites.Read.All"),
        "write": ("offline_access", "User.Read", "Files.ReadWrite.All", "Sites.ReadWrite.All"),
        "extra": {"prompt": "select_account"},
    },
}


def vault_name(type_id: str, conn_id: str) -> str:
    return f"{type_id}:{conn_id}"


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class CloudService:
    def __init__(
        self, public_url: str, vault: Vault, sessionmaker: async_sessionmaker, docs: Any,
        transport: httpx.AsyncBaseTransport | None = None, *, schedule: bool = True,
    ):
        self._public = public_url.rstrip("/")
        self._vault = vault
        self._sm = sessionmaker
        self._docs = docs
        self._transport = transport
        self._schedule = schedule
        self._pending: dict[str, dict[str, Any]] = {}
        self._syncing: set[tuple[str, str]] = set()
        self._loop_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        if self._schedule:
            self._loop_task = asyncio.create_task(self._scheduler())

    async def aclose(self) -> None:
        for t in [self._loop_task, *self._tasks]:
            if t:
                t.cancel()
        await asyncio.gather(*(t for t in [self._loop_task, *self._tasks] if t), return_exceptions=True)

    @property
    def redirect_uri(self) -> str:
        return f"{self._public}/api/connections/oauth/callback"

    # ---------------------------------------------------------------- stored connection

    async def _load(self, user_id: str, type_id: str, conn_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        async with self._sm() as db:
            secret = await self._vault.get(db, user_id, KIND, vault_name(type_id, conn_id))
            info = next((i for i in await self._vault.info(db, user_id, KIND) if i.name == vault_name(type_id, conn_id)), None)
        if secret is None or info is None:
            raise CloudError("Connection not found.")
        return secret, info.meta

    async def _save(self, user_id: str, type_id: str, conn_id: str, secret: dict[str, Any], meta: dict[str, Any]) -> None:
        async with self._sm() as db:
            await self._vault.put(db, user_id, KIND, vault_name(type_id, conn_id), secret, meta)

    async def _save_secret(self, user_id: str, type_id: str, conn_id: str, secret: dict[str, Any]) -> None:
        """Store only the secret; metadata (sync result, test result) is left exactly as it is."""
        async with self._sm() as db:
            await self._vault.put(db, user_id, KIND, vault_name(type_id, conn_id), secret)

    async def _update_meta(self, user_id: str, type_id: str, conn_id: str, **meta: Any) -> None:
        async with self._sm() as db:
            await self._vault.update_meta(db, user_id, KIND, vault_name(type_id, conn_id), **meta)

    # ---------------------------------------------------------------- OAuth

    def _urls(self, type_id: str, values: dict[str, Any]) -> tuple[str, str]:
        spec = OAUTH[type_id]
        tenant = values.get("tenant_id", "common")
        return spec["authorize"].format(tenant=tenant), spec["token"].format(tenant=tenant)

    async def start_auth(self, user_id: str, type_id: str, conn_id: str) -> str:
        secret, meta = await self._load(user_id, type_id, conn_id)
        values = meta.get("values", {})
        if not values.get("client_id") or not secret.get("client_secret"):
            raise CloudError("Save the client ID and client secret first.")
        spec = OAUTH[type_id]
        authorize, _ = self._urls(type_id, values)
        self._expire_pending()
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        self._pending[state] = {"user": user_id, "type": type_id, "conn": conn_id, "verifier": verifier, "at": time.monotonic()}
        scopes = spec["write"] if values.get("allow_write") else spec["read"]
        params = {
            "response_type": "code", "client_id": values["client_id"], "redirect_uri": self.redirect_uri,
            "scope": " ".join(scopes), "state": state, "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256", **spec["extra"],
        }
        return f"{authorize}?{urlencode(params)}"

    async def complete_auth(self, state: str, code: str) -> tuple[str, str, str, str]:
        """Exchange the code, verify it works by reading the account, and store the tokens.
        Returns (user_id, type_id, conn_id, account)."""
        self._expire_pending()
        pending = self._pending.pop(state, None)
        if pending is None:
            raise CloudError("This sign-in link expired or was already used. Please try connecting again.")
        user, type_id, conn_id = pending["user"], pending["type"], pending["conn"]
        secret, meta = await self._load(user, type_id, conn_id)
        values = meta.get("values", {})
        token = await self._token_request(type_id, values, secret, {
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "code_verifier": pending["verifier"],
        })
        client = self._client(type_id, values, token["access_token"])
        try:
            account = await client.whoami()
        finally:
            await client.aclose()
        secret["oauth"] = self._token_record(token, None)
        await self._save_secret(user, type_id, conn_id, secret)
        await self._update_meta(user, type_id, conn_id, oauth={"account": account, "authorized": True,
                                "write": bool(values.get("allow_write"))}, test=None)
        return user, type_id, conn_id, account

    async def _token_request(self, type_id: str, values: dict[str, Any], secret: dict[str, Any], form: dict[str, str]) -> dict[str, Any]:
        _, token_url = self._urls(type_id, values)
        form = {**form, "client_id": values["client_id"], "client_secret": secret["client_secret"]}
        try:
            async with httpx.AsyncClient(timeout=30, transport=self._transport) as http:
                resp = await http.post(token_url, data=form, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise CloudError(f"Couldn't reach {OAUTH[type_id]['label']} to sign in.") from exc
        body = resp.json() if resp.content else {}
        if resp.status_code >= 400 or "access_token" not in body:
            reason = body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}"
            raise CloudError(f"{OAUTH[type_id]['label']} refused the sign-in: {str(reason).splitlines()[0]}")
        return body

    @staticmethod
    def _token_record(token: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
        record = dict(previous or {})
        record["access_token"] = token["access_token"]
        if token.get("refresh_token"):  # refresh responses may omit it
            record["refresh_token"] = token["refresh_token"]
        record["expires_at"] = time.time() + int(token["expires_in"]) if token.get("expires_in") else None
        return record

    async def _access_token(self, user_id: str, type_id: str, conn_id: str) -> tuple[str, dict[str, Any]]:
        secret, meta = await self._load(user_id, type_id, conn_id)
        record = secret.get("oauth")
        if not record:
            raise NeedsAuth("This connection isn't signed in yet. Use Connect on the Connections page.")
        expires_at = record.get("expires_at")
        if expires_at and expires_at - time.time() < REFRESH_MARGIN_S:
            if not record.get("refresh_token"):
                raise NeedsAuth("The sign-in expired. Reconnect it on the Connections page.")
            try:
                token = await self._token_request(type_id, meta.get("values", {}), secret, {
                    "grant_type": "refresh_token", "refresh_token": record["refresh_token"]})
            except CloudError as exc:
                raise NeedsAuth(f"Couldn't renew the sign-in ({exc}). Reconnect it on the Connections page.") from exc
            record = self._token_record(token, record)
            secret["oauth"] = record
            await self._save_secret(user_id, type_id, conn_id, secret)
        return record["access_token"], meta

    def _client(self, type_id: str, values: dict[str, Any], token: str) -> Any:
        if type_id == "google_drive":
            return GoogleDrive(token, self._transport)
        site = values.get("site_url") if values.get("source") == "sharepoint" else None
        return Graph(token, site, self._transport)

    async def client(self, user_id: str, type_id: str, conn_id: str) -> tuple[Any, dict[str, Any]]:
        token, meta = await self._access_token(user_id, type_id, conn_id)
        return self._client(type_id, meta.get("values", {}), token), meta

    async def verify(self, user_id: str, type_id: str, conn_id: str) -> str:
        """Real credential check: read the signed-in account."""
        client, _ = await self.client(user_id, type_id, conn_id)
        try:
            return await client.whoami()
        finally:
            await client.aclose()

    def _expire_pending(self) -> None:
        now = time.monotonic()
        for s in [s for s, p in self._pending.items() if now - p["at"] > STATE_TTL_S]:
            del self._pending[s]

    # ---------------------------------------------------------------- listing connections

    async def _authorized(self, user_id: str) -> list[tuple[str, str, dict[str, Any]]]:
        async with self._sm() as db:
            infos = await self._vault.info(db, user_id, KIND)
        out = []
        for i in infos:
            type_id, _, conn_id = i.name.partition(":")
            if type_id in CLOUD_TYPES and (i.meta.get("oauth") or {}).get("authorized"):
                out.append((type_id, conn_id, i.meta))
        return out

    async def scopes(self, user_id: str) -> set[str]:
        conns = await self._authorized(user_id)
        scopes = {"cloud"} if conns else set()
        if any(m.get("values", {}).get("allow_write") and m["oauth"].get("write") for _, _, m in conns):
            scopes.add("cloud_write")
        return scopes

    async def resolve(self, user_id: str, name: str | None, *, writable: bool = False) -> tuple[str, str, dict[str, Any]]:
        """Pick one authorized connection by (part of) its name or id; the only one if no name is given."""
        conns = [c for c in await self._authorized(user_id)
                 if not writable or (c[2].get("values", {}).get("allow_write") and c[2]["oauth"].get("write"))]
        if not conns:
            raise CloudError("No Drive/OneDrive connection allows writing. Turn on write access for one on the Connections page.")
        if name:
            n = name.strip().lower()
            hits = [c for c in conns if n in c[2].get("label", "").lower() or n == c[1] or n == c[0]]
            if len(hits) == 1:
                return hits[0]
            if not hits:
                raise CloudError(f"No connection matches '{name}'. Available: {', '.join(c[2].get('label', c[1]) for c in conns)}.")
            raise CloudError(f"'{name}' matches several connections: {', '.join(c[2].get('label', c[1]) for c in hits)}.")
        if len(conns) > 1:
            raise CloudError(f"Which connection? Available: {', '.join(c[2].get('label', c[1]) for c in conns)}.")
        return conns[0]

    # ---------------------------------------------------------------- sync

    def start_sync(self, user_id: str, type_id: str, conn_id: str) -> bool:
        """Begin a background sync. False if one is already running for this connection."""
        key = (user_id, vault_name(type_id, conn_id))
        if key in self._syncing:
            return False
        self._syncing.add(key)
        task = asyncio.create_task(self._sync_task(user_id, type_id, conn_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _sync_task(self, user_id: str, type_id: str, conn_id: str) -> None:
        key = (user_id, vault_name(type_id, conn_id))
        try:
            await self._update_meta(user_id, type_id, conn_id, sync={"state": "running", "at": _now()})
            result = await self.sync(user_id, type_id, conn_id)
            await self._update_meta(user_id, type_id, conn_id, sync={"state": "done", "at": _now(), **result})
        except asyncio.CancelledError:
            raise
        except CloudError as exc:
            await self._update_meta(user_id, type_id, conn_id, sync={"state": "error", "at": _now(), "error": str(exc)})
        except Exception:
            log.exception("Sync of %s failed", key)
            await self._update_meta(user_id, type_id, conn_id, sync={"state": "error", "at": _now(), "error": "Sync failed unexpectedly."})
        finally:
            self._syncing.discard(key)

    async def sync(self, user_id: str, type_id: str, conn_id: str) -> dict[str, Any]:
        """Mirror the folder into the document index: add new, update changed, remove deleted."""
        client, meta = await self.client(user_id, type_id, conn_id)
        source = vault_name(type_id, conn_id)
        added = updated = removed = skipped = 0
        errors: list[str] = []
        try:
            files = await client.list_files(meta.get("values", {}).get("folder") or None, MAX_SYNC_FILES + 1)
            truncated = len(files) > MAX_SYNC_FILES
            files = files[:MAX_SYNC_FILES]
            known = {d["external_id"]: d for d in await self._docs.list_source(user_id, source)}
            for f in files:
                prior = known.get(f.id)
                if prior and prior["version"] == f.version and prior["status"] != "error":
                    skipped += 1
                    continue
                if f.size > MAX_SYNC_FILE_BYTES:
                    errors.append(f"{f.name}: larger than {MAX_SYNC_FILE_BYTES // 1024 // 1024} MB")
                    continue
                try:
                    data = await client.download(f)
                    await self._docs.add(user_id, f.name, data, source=source, external_id=f.id,
                                         meta={"version": f.version, "path": f.path, "web_url": f.web_url})
                    added, updated = (added + 1, updated) if prior is None else (added, updated + 1)
                except NeedsAuth:
                    raise
                except CloudError as exc:
                    errors.append(f"{f.name}: {exc}")
            if not truncated:  # a partial listing can't tell us what was deleted
                live = {f.id for f in files}
                for ext_id, d in known.items():
                    if ext_id not in live:
                        await self._docs.delete(user_id, d["id"])
                        removed += 1
        finally:
            await client.aclose()
        return {"files": len(files), "added": added, "updated": updated, "removed": removed, "unchanged": skipped,
                "errors": errors[:5], "truncated": truncated}

    async def _scheduler(self) -> None:
        while True:
            try:
                await asyncio.sleep(SCHEDULE_TICK_S)
                await self._sync_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Scheduled sync pass failed")

    async def _sync_due(self) -> None:
        async with self._sm() as db:
            rows = (await db.execute(select(Credential.user_id, Credential.name, Credential.meta).where(Credential.kind == KIND))).all()
        now = datetime.now(UTC)
        for user_id, name, meta in rows:
            type_id, _, conn_id = name.partition(":")
            interval = INTERVALS.get((meta.get("values") or {}).get("sync", ""))
            if type_id not in CLOUD_TYPES or interval is None or not (meta.get("oauth") or {}).get("authorized"):
                continue
            last = (meta.get("sync") or {}).get("at")
            if last is None or now - datetime.fromisoformat(last) >= interval:
                self.start_sync(user_id, type_id, conn_id)

    # ---------------------------------------------------------------- tools: browse and write

    async def browse(self, user_id: str, name: str | None, folder: str | None) -> tuple[str, list[dict[str, Any]]]:
        type_id, conn_id, meta = await self.resolve(user_id, name)
        client, _ = await self.client(user_id, type_id, conn_id)
        try:
            return meta.get("label", conn_id), await client.browse(folder)
        finally:
            await client.aclose()

    async def write(self, user_id: str, name: str | None, path: str, content: str, overwrite: bool) -> tuple[CloudFile, str]:
        """Create (or, if asked, replace) one file. Never deletes anything."""
        type_id, conn_id, meta = await self.resolve(user_id, name, writable=True)
        try:
            data = render(path, content)
        except RenderError as exc:
            raise CloudError(str(exc)) from exc
        client, _ = await self.client(user_id, type_id, conn_id)
        try:
            written = await client.write(path, data, overwrite=overwrite, base_folder=meta.get("values", {}).get("folder") or None)
        finally:
            await client.aclose()
        # Keep the assistant's own knowledge current: index what was just written.
        try:
            await self._docs.add(user_id, written.name, data, source=vault_name(type_id, conn_id), external_id=written.id,
                                 meta={"version": written.version, "path": written.path, "web_url": written.web_url})
        except Exception:
            log.warning("Couldn't index the written file", exc_info=True)
        return written, meta.get("label", conn_id)


def _now() -> str:
    return datetime.now(UTC).isoformat()
