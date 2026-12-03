"""OpenID Connect: authorization code flow with PKCE, and strict ID-token validation.

Everything the browser brings back is untrusted. A sign-in is accepted only if the `state` matches a request this server
started *in this same browser* (a signed cookie), the code is exchanged with the PKCE verifier, and the ID token is signed
by the provider's published key with an allowed algorithm and names the expected issuer, audience and nonce, unexpired.
"""

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from app.config import Settings

STATE_TTL_S = 600
LEEWAY_S = 60
ALGORITHMS = ["RS256", "ES256"]  # never "none", never a shared-secret algorithm
KEYS_TTL_S = 3600
KEYS_REFETCH_S = 60
MAX_PENDING = 2000


class OidcError(Exception):
    """`code` is shown to the person (mapped to a fixed message); the text is only for the log and tests."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    issuer: str
    client_id: str
    client_secret: str


@dataclass(frozen=True)
class Claims:
    issuer: str
    subject: str
    email: str
    email_verified: bool
    name: str
    hosted_domain: str
    groups: tuple[str, ...]


@dataclass
class _Pending:
    provider: str
    nonce: str
    verifier: str
    link_user_id: str | None
    created: float


def providers(settings: Settings) -> dict[str, Provider]:
    out: dict[str, Provider] = {}
    if settings.oidc_google_client_id and settings.oidc_google_client_secret:
        out["google"] = Provider("google", "Google", "https://accounts.google.com", settings.oidc_google_client_id,
                                 settings.oidc_google_client_secret)
    tenant = settings.oidc_microsoft_tenant_id.strip().lower()
    if settings.oidc_microsoft_client_id and settings.oidc_microsoft_client_secret and tenant not in ("", "common", "organizations", "consumers"):
        out["microsoft"] = Provider("microsoft", "Microsoft", f"https://login.microsoftonline.com/{tenant}/v2.0",
                                    settings.oidc_microsoft_client_id, settings.oidc_microsoft_client_secret)
    return out


def allowed_domains(settings: Settings) -> set[str]:
    return {d.strip().lower().lstrip("@") for d in settings.oidc_allowed_domains.split(",") if d.strip()}


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class OidcClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport
        self._pending: dict[str, _Pending] = {}
        self._discovery: dict[str, tuple[float, dict[str, Any]]] = {}
        self._keys: dict[str, tuple[float, dict[str, Any]]] = {}

    def providers(self) -> dict[str, Provider]:
        return providers(self.settings)

    def redirect_uri(self, provider_id: str) -> str:
        return f"{self.settings.public_url.rstrip('/')}/api/auth/oidc/{provider_id}/callback"

    async def _get_json(self, url: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as http:
                resp = await http.get(url)
                resp.raise_for_status()
                data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OidcError("provider_unreachable", f"{type(exc).__name__}") from exc
        if not isinstance(data, dict):
            raise OidcError("provider_unreachable", "unexpected document")
        return data

    async def discovery(self, p: Provider) -> dict[str, Any]:
        cached = self._discovery.get(p.id)
        if cached and time.monotonic() - cached[0] < KEYS_TTL_S:
            return cached[1]
        doc = await self._get_json(f"{p.issuer}/.well-known/openid-configuration")
        if doc.get("issuer") != p.issuer:
            raise OidcError("provider_unreachable", "discovery names a different issuer")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not str(doc.get(key, "")).startswith("https://"):
                raise OidcError("provider_unreachable", f"missing or insecure {key}")
        self._discovery[p.id] = (time.monotonic(), doc)
        return doc

    async def _signing_key(self, p: Provider, kid: str | None) -> Any:
        cached = self._keys.get(p.id)
        age = time.monotonic() - cached[0] if cached else None
        if cached is None or age > KEYS_TTL_S or (kid not in cached[1] and age > KEYS_REFETCH_S):
            doc = await self._get_json((await self.discovery(p))["jwks_uri"])
            keys = {}
            for entry in doc.get("keys", []):
                try:
                    if entry.get("use", "sig") == "sig":
                        keys[entry.get("kid")] = jwt.PyJWK.from_dict(entry)
                except (jwt.PyJWTError, KeyError, ValueError):
                    continue
            cached = self._keys[p.id] = (time.monotonic(), keys)
        key = cached[1].get(kid)
        if key is None:
            raise OidcError("invalid_token", "unknown signing key")
        return key

    # ---------------------------------------------------------------- the flow

    async def start(self, provider_id: str, *, link_user_id: str | None = None) -> tuple[str, str]:
        """(URL to send the browser to, state). The caller stores the state in a cookie for this browser."""
        p = self.providers().get(provider_id)
        if p is None:
            raise OidcError("unknown_provider")
        doc = await self.discovery(p)
        now = time.monotonic()
        self._pending = {k: v for k, v in self._pending.items() if now - v.created < STATE_TTL_S}
        while len(self._pending) >= MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
        state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        self._pending[state] = _Pending(p.id, nonce, verifier, link_user_id, now)
        params = {
            "response_type": "code", "client_id": p.client_id, "redirect_uri": self.redirect_uri(p.id),
            "scope": "openid email profile", "state": state, "nonce": nonce,
            "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        domains = allowed_domains(self.settings)
        if p.id == "google" and len(domains) == 1:
            params["hd"] = next(iter(domains))  # a hint for the account chooser; the token is still checked
        return f"{doc['authorization_endpoint']}?{urlencode(params)}", state

    async def finish(self, provider_id: str, state: str, code: str, browser_state: str | None) -> tuple[Provider, Claims, str | None]:
        """Validate the callback. Returns (provider, verified claims, user id to link to or None)."""
        if not state or not browser_state or not secrets.compare_digest(state, browser_state):
            raise OidcError("expired", "state doesn't belong to this browser")
        pending = self._pending.pop(state, None)  # single use
        if pending is None or pending.provider != provider_id or time.monotonic() - pending.created > STATE_TTL_S:
            raise OidcError("expired")
        p = self.providers().get(provider_id)
        if p is None:
            raise OidcError("unknown_provider")
        doc = await self.discovery(p)
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri(p.id),
                "client_id": p.client_id, "client_secret": p.client_secret, "code_verifier": pending.verifier}
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as http:
                resp = await http.post(doc["token_endpoint"], data=form, headers={"Accept": "application/json"})
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OidcError("provider_unreachable", type(exc).__name__) from exc
        if resp.status_code != 200 or not isinstance(body, dict) or not isinstance(body.get("id_token"), str):
            raise OidcError("exchange_failed", f"token endpoint answered {resp.status_code}")
        return p, await self.validate(p, body["id_token"], pending.nonce), pending.link_user_id

    async def validate(self, p: Provider, token: str, nonce: str) -> Claims:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("alg") not in ALGORITHMS:
                raise OidcError("invalid_token", f"algorithm {header.get('alg')} not allowed")
            key = await self._signing_key(p, header.get("kid"))
            c = jwt.decode(token, key.key, algorithms=ALGORITHMS, audience=p.client_id, issuer=p.issuer, leeway=LEEWAY_S,
                           options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWTError as exc:
            raise OidcError("invalid_token", type(exc).__name__) from exc
        if not secrets.compare_digest(str(c.get("nonce", "")), nonce):
            raise OidcError("invalid_token", "nonce mismatch")
        if isinstance(c.get("aud"), list) and len(c["aud"]) > 1 and c.get("azp") != p.client_id:
            raise OidcError("invalid_token", "token was issued to another application")
        if not isinstance(c["sub"], str) or not c["sub"]:
            raise OidcError("invalid_token", "no subject")

        if p.id == "microsoft":
            # Entra sends no email_verified. The issuer is pinned to one tenant, so the address is as trustworthy as
            # that organisation's own directory (never accept a multi-tenant issuer here).
            email = str(c.get("email") or c.get("preferred_username") or "")
            verified, domain = "@" in email, email.rpartition("@")[2]
        else:
            email = str(c.get("email") or "")
            verified, domain = c.get("email_verified") in (True, "true"), str(c.get("hd") or "")
        groups = c.get("groups") if isinstance(c.get("groups"), list) else []
        return Claims(p.issuer, c["sub"], email.strip().lower(), verified, str(c.get("name") or "").strip()[:80],
                      domain.lower(), tuple(str(g) for g in groups[:200]))
