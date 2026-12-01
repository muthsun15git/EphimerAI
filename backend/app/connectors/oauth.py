"""OAuth2 authorization-code flows for the user's own Google, LinkedIn and X accounts.

Each user connects their own account; tokens are stored encrypted in the vault
under ("oauth", provider) and refreshed automatically before use. The OAuth
*app* (client id/secret) comes from the user's vault entry ("oauth_app",
provider), entered in /settings, or falls back to .env.
"""

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.security.vault import Vault

STATE_TTL_S = 600
REFRESH_MARGIN_S = 120


@dataclass(frozen=True)
class OAuthProvider:
    name: str
    label: str
    connector: str  # which connector scope this account enables
    authorize_url: str
    token_url: str
    scopes: tuple[str, ...]
    pkce: bool
    basic_client_auth: bool  # client credentials via HTTP Basic instead of the form body
    revoke_url: str | None = None
    extra_params: dict[str, str] = field(default_factory=dict)
    console_url: str = ""


PROVIDERS: dict[str, OAuthProvider] = {
    "google": OAuthProvider(
        name="google", label="Gmail", connector="email",
        authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
        token_url="https://oauth2.googleapis.com/token",
        scopes=("openid", "email", "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.send"),
        pkce=True, basic_client_auth=False,
        revoke_url="https://oauth2.googleapis.com/revoke",
        extra_params={"access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"},
        console_url="https://console.cloud.google.com/apis/credentials",
    ),
    "linkedin": OAuthProvider(
        name="linkedin", label="LinkedIn", connector="social",
        authorize_url="https://www.linkedin.com/oauth/v2/authorization",
        token_url="https://www.linkedin.com/oauth/v2/accessToken",
        scopes=("openid", "profile", "email", "w_member_social"),
        pkce=False, basic_client_auth=False,
        console_url="https://www.linkedin.com/developers/apps",
    ),
    "x": OAuthProvider(
        name="x", label="X (Twitter)", connector="social",
        authorize_url="https://x.com/i/oauth2/authorize",
        token_url="https://api.x.com/2/oauth2/token",
        scopes=("tweet.read", "tweet.write", "users.read", "offline.access"),
        pkce=True, basic_client_auth=True,
        revoke_url="https://api.x.com/2/oauth2/revoke",
        console_url="https://developer.x.com/en/portal/dashboard",
    ),
}

USERINFO = {
    "google": "https://openidconnect.googleapis.com/v1/userinfo",
    "linkedin": "https://api.linkedin.com/v2/userinfo",
    "x": "https://api.x.com/2/users/me",
}


class OAuthError(Exception):
    """Message is safe to show the user."""


class NeedsReconnect(OAuthError):
    pass


@dataclass
class _Pending:
    user_id: str
    provider: str
    verifier: str | None
    created: float


class OAuthFlows:
    def __init__(
        self,
        settings: Settings,
        vault: Vault,
        sessionmaker: async_sessionmaker,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.vault = vault
        self._sessionmaker = sessionmaker
        self._transport = transport
        self._pending: dict[str, _Pending] = {}

    def redirect_uri(self, provider: str) -> str:
        return f"{self.settings.public_url.rstrip('/')}/api/auth/{provider}/callback"

    async def app_credentials(self, user_id: str, provider: str) -> tuple[str, str]:
        async with self._sessionmaker() as db:
            stored = await self.vault.get(db, user_id, "oauth_app", provider) or {}
        client_id = stored.get("client_id") or getattr(self.settings, f"{provider}_client_id", "")
        client_secret = stored.get("client_secret") or getattr(self.settings, f"{provider}_client_secret", "")
        return client_id, client_secret

    # ---------------------------------------------------------------- authorize

    async def start(self, user_id: str, provider: str) -> str:
        spec = PROVIDERS[provider]
        client_id, _secret = await self.app_credentials(user_id, provider)
        if not client_id:
            raise OAuthError(f"Add your {spec.label} OAuth app's client ID in Settings first.")
        self._expire_pending()
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(48) if spec.pkce else None
        self._pending[state] = _Pending(user_id, provider, verifier, time.monotonic())
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.redirect_uri(provider),
            "scope": " ".join(spec.scopes),
            "state": state,
            **spec.extra_params,
        }
        if verifier:
            params["code_challenge"] = _challenge(verifier)
            params["code_challenge_method"] = "S256"
        return f"{spec.authorize_url}?{urlencode(params)}"

    async def complete(self, provider: str, state: str, code: str) -> tuple[str, str]:
        """Exchange the code, fetch the account identity and store the tokens.
        Returns (user_id, account label)."""
        self._expire_pending()
        pending = self._pending.pop(state, None)
        if pending is None or pending.provider != provider:
            raise OAuthError("This sign-in link expired or was already used. Please try connecting again.")
        spec = PROVIDERS[provider]
        client_id, client_secret = await self.app_credentials(pending.user_id, provider)
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri(provider)}
        if pending.verifier:
            form["code_verifier"] = pending.verifier
        token = await self._token_request(spec, client_id, client_secret, form)
        identity = await self._identity(provider, token["access_token"])
        await self._store(pending.user_id, provider, token, identity, previous=None)
        return pending.user_id, identity["account"]

    # ---------------------------------------------------------------- tokens

    async def access(self, user_id: str, provider: str) -> dict[str, Any] | None:
        """The stored token record with a valid access token (refreshed if needed), or None."""
        async with self._sessionmaker() as db:
            record = await self.vault.get(db, user_id, "oauth", provider)
        if not record:
            return None
        expires_at = record.get("expires_at")
        if expires_at and expires_at - time.time() < REFRESH_MARGIN_S:
            if not record.get("refresh_token"):
                raise NeedsReconnect(f"Your {PROVIDERS[provider].label} connection expired. Reconnect it in Settings.")
            spec = PROVIDERS[provider]
            client_id, client_secret = await self.app_credentials(user_id, provider)
            try:
                token = await self._token_request(
                    spec, client_id, client_secret,
                    {"grant_type": "refresh_token", "refresh_token": record["refresh_token"]},
                )
            except OAuthError as exc:
                raise NeedsReconnect(
                    f"Could not refresh your {spec.label} connection ({exc}). Reconnect it in Settings."
                ) from exc
            record = await self._store(user_id, provider, token, None, previous=record)
        return record

    async def disconnect(self, user_id: str, provider: str) -> None:
        spec = PROVIDERS[provider]
        async with self._sessionmaker() as db:
            record = await self.vault.get(db, user_id, "oauth", provider)
            await self.vault.delete(db, user_id, "oauth", provider)
        if record and spec.revoke_url:
            client_id, client_secret = await self.app_credentials(user_id, provider)
            token = record.get("refresh_token") or record.get("access_token")
            try:  # best effort: the local tokens are already gone
                async with self._client() as http:
                    if spec.basic_client_auth:
                        await http.post(spec.revoke_url, data={"token": token, "client_id": client_id},
                                        auth=(client_id, client_secret) if client_secret else None)
                    else:
                        await http.post(spec.revoke_url, data={"token": token})
            except httpx.HTTPError:
                pass

    # ---------------------------------------------------------------- internals

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=30, transport=self._transport)

    async def _token_request(
        self, spec: OAuthProvider, client_id: str, client_secret: str, form: dict[str, str]
    ) -> dict[str, Any]:
        auth = None
        if spec.basic_client_auth and client_secret:
            auth = (client_id, client_secret)
            form = {**form, "client_id": client_id}
        else:
            form = {**form, "client_id": client_id, **({"client_secret": client_secret} if client_secret else {})}
        try:
            async with self._client() as http:
                resp = await http.post(spec.token_url, data=form, auth=auth, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise OAuthError(f"Could not reach {spec.label}.") from exc
        body = resp.json() if resp.content else {}
        if resp.status_code >= 400 or "access_token" not in body:
            reason = body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}"
            raise OAuthError(f"{spec.label} refused the token request: {reason}")
        return body

    async def _identity(self, provider: str, access_token: str) -> dict[str, Any]:
        async with self._client() as http:
            resp = await http.get(USERINFO[provider], headers={"Authorization": f"Bearer {access_token}"})
        if resp.status_code >= 400:
            raise OAuthError(f"Connected, but reading your {PROVIDERS[provider].label} profile failed (HTTP {resp.status_code}).")
        data = resp.json()
        if provider == "google":
            return {"account": data.get("email", "Google account"), "email": data.get("email")}
        if provider == "linkedin":
            return {"account": data.get("name") or data.get("email") or "LinkedIn member",
                    "person_id": data["sub"], "email": data.get("email")}
        user = data.get("data", {})
        return {"account": f"@{user.get('username')}", "user_id": user["id"], "username": user.get("username")}

    async def _store(
        self, user_id: str, provider: str, token: dict[str, Any], identity: dict[str, Any] | None,
        previous: dict[str, Any] | None,
    ) -> dict[str, Any]:
        record = dict(previous or {})
        record.update(identity or {})
        record["access_token"] = token["access_token"]
        if token.get("refresh_token"):  # refresh responses may omit it
            record["refresh_token"] = token["refresh_token"]
        record["expires_at"] = time.time() + int(token["expires_in"]) if token.get("expires_in") else None
        record["scope"] = token.get("scope", record.get("scope", ""))
        meta = {
            "account": record.get("account"),
            "scope": record["scope"],
            "expires_at": record["expires_at"],
            "has_refresh_token": bool(record.get("refresh_token")),
        }
        async with self._sessionmaker() as db:
            await self.vault.put(db, user_id, "oauth", provider, record, meta)
        return record

    def _expire_pending(self) -> None:
        now = time.monotonic()
        for state in [s for s, p in self._pending.items() if now - p.created > STATE_TTL_S]:
            del self._pending[state]


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
