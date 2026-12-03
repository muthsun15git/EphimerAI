"""Signed session cookies for the web UI and WebSocket.

The cookie carries the user id and the kind of session, signed (not encrypted) with APP_SECRET:

- "user":   signed in with a personal access key (or, in single-owner mode, the access code).
- "guest":  signed in with the setup code (ACCESS_CODE) to register an account. Short-lived, and it can only
            run the onboarding; it never becomes a "user" session, so the emailed key is what proves the account
            belongs to whoever owns the email address.
- "legacy": cookies issued before accounts existed. Treated as signed out when registration is required.
"""

import time
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import HTTPException, Request, WebSocket, status
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.config import Settings

COOKIE_NAME = "mca_session"
GUEST_TTL_S = 2 * 3600
REGISTRATION_REQUIRED = "registration_required"
SUSPENDED = "Your access has been suspended. Please contact your administrator."


@dataclass(frozen=True)
class Identity:
    user_id: str
    kind: str  # "user" | "guest" | "legacy"


class SessionSigner:
    def __init__(self, settings: Settings):
        self._serializer = URLSafeTimedSerializer(settings.app_secret, salt="mca-session")
        self._values = URLSafeTimedSerializer(settings.app_secret, salt="mca-value")
        self.max_age = settings.session_max_age_days * 86400
        self._public = urlparse(settings.public_url)

    def issue(self, user_id: str, kind: str = "user") -> str:
        return self._serializer.dumps({"uid": user_id, "k": kind})

    def sign_value(self, value: str) -> str:
        """A signed short string for a one-off cookie (not a session: different salt)."""
        return self._values.dumps(value)

    def unsign_value(self, token: str | None, max_age: int) -> str | None:
        try:
            value = self._values.loads(token or "", max_age=max_age)
        except BadSignature:
            return None
        return value if isinstance(value, str) else None

    def max_age_for(self, kind: str) -> int:
        return min(self.max_age, GUEST_TTL_S) if kind == "guest" else self.max_age

    def verify(self, token: str | None) -> Identity | None:
        if not token:
            return None
        try:
            data, issued = self._serializer.loads(token, max_age=self.max_age, return_timestamp=True)
        except BadSignature:
            return None
        if not isinstance(data, dict) or not data.get("uid"):
            return None
        kind = data.get("k", "legacy")
        if kind == "guest" and time.time() - issued.timestamp() > GUEST_TTL_S:
            return None
        return Identity(data["uid"], kind)

    def cookie_secure(self, request: Request) -> bool:
        """Secure cookies whenever the browser is on HTTPS (directly or via a proxy/tunnel)."""
        if request.url.scheme == "https":
            return True
        host = (request.headers.get("host") or "").split(":")[0]
        return self._public.scheme == "https" and host == self._public.hostname


def current_identity(request: Request) -> Identity:
    """Any valid session (guest or user), or 401. For the onboarding endpoints."""
    ident = request.app.state.signer.verify(request.cookies.get(COOKIE_NAME))
    if ident is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    return ident


def allowed_user_id(request_settings: Settings, ident: Identity) -> str | None:
    """The user id if this session may use the app, else None (after the guest/legacy distinction is made by callers)."""
    if ident.kind == "user" or not request_settings.require_registration:
        return ident.user_id
    return None


async def current_user_id(request: Request) -> str:
    """FastAPI dependency: the id of a user who may use the app, or 401/403."""
    ident = current_identity(request)
    user_id = allowed_user_id(request.app.state.settings, ident)
    if user_id is not None:
        if await request.app.state.orgs.is_suspended(user_id):
            raise HTTPException(status.HTTP_403_FORBIDDEN, SUSPENDED)
        return user_id
    if ident.kind == "guest":
        raise HTTPException(status.HTTP_403_FORBIDDEN, REGISTRATION_REQUIRED)
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Please sign in again")


def websocket_identity(websocket: WebSocket) -> Identity | None:
    return websocket.app.state.signer.verify(websocket.cookies.get(COOKIE_NAME))
