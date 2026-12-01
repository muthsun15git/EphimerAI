import base64
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.connectors.oauth import NeedsReconnect, _challenge
from app.main import create_app


class FakeProviders:
    """Mock token / userinfo / revoke endpoints for Google, LinkedIn and X."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.refresh_fails = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        form = parse_qs(request.content.decode()) if request.method == "POST" else {}
        if url.endswith("/token") or "accessToken" in url:
            if form.get("grant_type") == ["refresh_token"]:
                if self.refresh_fails:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={"access_token": "at-2", "expires_in": 3600})
            if form.get("code") != ["good-code"]:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad code"})
            return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600, "scope": "s"})
        if "openidconnect.googleapis.com" in url:
            return httpx.Response(200, json={"email": "me@gmail.com"})
        if "api.linkedin.com/v2/userinfo" in url:
            return httpx.Response(200, json={"sub": "li-123", "name": "Ada Lovelace"})
        if url.endswith("/2/users/me"):
            return httpx.Response(200, json={"data": {"id": "x-9", "username": "ada"}})
        if "revoke" in url:
            return httpx.Response(200, json={})
        return httpx.Response(404)


@pytest.fixture
def app_client(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    fake = FakeProviders()
    with TestClient(create_app()) as client:
        client.app.state.oauth._transport = httpx.MockTransport(fake.handler)
        client.post("/api/auth/login", json={"code": "letmein"})
        yield client, fake


def _start(client, provider):
    resp = client.get(f"/api/auth/{provider}/start", follow_redirects=False)
    assert resp.status_code == 303
    location = urlparse(resp.headers["location"])
    return location, {k: v[0] for k, v in parse_qs(location.query).items()}


def test_google_flow_with_pkce_refresh_and_revoke(app_client):
    client, fake = app_client
    # Without an OAuth app the user is sent back to Settings with a clear error.
    resp = client.get("/api/auth/google/start", follow_redirects=False)
    assert "/settings/?error=" in resp.headers["location"]

    assert client.put("/api/connectors/apps/google", json={"client_id": "cid", "client_secret": "csecret"}).status_code == 204
    location, params = _start(client, "google")
    assert location.netloc == "accounts.google.com"
    assert params["client_id"] == "cid" and params["redirect_uri"] == "http://testserver/api/auth/google/callback"
    assert "https://www.googleapis.com/auth/gmail.send" in params["scope"]
    assert params["code_challenge_method"] == "S256" and params["access_type"] == "offline"

    resp = client.get(f"/api/auth/google/callback?code=good-code&state={params['state']}", follow_redirects=False)
    assert resp.headers["location"] == "/settings/?connected=google&account=me%40gmail.com"
    token_req = parse_qs(fake.requests[0].content.decode())
    assert _challenge(token_req["code_verifier"][0]) == params["code_challenge"]
    assert token_req["client_secret"] == ["csecret"]

    # The state is single-use.
    resp = client.get(f"/api/auth/google/callback?code=good-code&state={params['state']}", follow_redirects=False)
    assert "expired" in resp.headers["location"]

    status = client.get("/api/connectors").json()
    google = next(a for a in status["accounts"] if a["name"] == "google")
    assert google["connected"] and google["account"] == "me@gmail.com" and status["connected"] == ["email"]
    assert "at-1" not in str(status)

    state = client.app.state
    user_id = client.get("/api/auth/me").json()["user_id"]

    async def expire_and_access():
        async with state.db.sessionmaker() as db:
            record = await state.vault.get(db, user_id, "oauth", "google")
            record["expires_at"] = time.time() - 5
            await state.vault.put(db, user_id, "oauth", "google", record)
        return await state.oauth.access(user_id, "google")

    refreshed = client.portal.call(expire_and_access)
    assert refreshed["access_token"] == "at-2" and refreshed["refresh_token"] == "rt-1"

    assert client.delete("/api/connectors/google").status_code == 204
    assert any("revoke" in str(r.url) for r in fake.requests)
    assert client.get("/api/connectors").json()["connected"] == []


def test_x_uses_basic_auth_and_pkce(app_client):
    client, fake = app_client
    client.put("/api/connectors/apps/x", json={"client_id": "xid", "client_secret": "xsecret"})
    _, params = _start(client, "x")
    assert params["code_challenge_method"] == "S256" and "tweet.write" in params["scope"]
    resp = client.get(f"/api/auth/x/callback?code=good-code&state={params['state']}", follow_redirects=False)
    assert "connected=x" in resp.headers["location"] and "%40ada" in resp.headers["location"]
    token_req = next(r for r in fake.requests if r.url.path.endswith("/token"))
    assert token_req.headers["authorization"] == "Basic " + base64.b64encode(b"xid:xsecret").decode()


def test_linkedin_errors_and_expiry(app_client):
    client, fake = app_client
    client.put("/api/connectors/apps/linkedin", json={"client_id": "lid", "client_secret": "ls"})
    _, params = _start(client, "linkedin")
    assert "code_challenge" not in params and "w_member_social" in params["scope"]

    resp = client.get("/api/auth/linkedin/callback?error=access_denied&state=x", follow_redirects=False)
    assert "cancelled" in resp.headers["location"]
    resp = client.get(f"/api/auth/linkedin/callback?code=bad&state={params['state']}", follow_redirects=False)
    assert "Bad+code" in resp.headers["location"]

    _, params = _start(client, "linkedin")
    client.get(f"/api/auth/linkedin/callback?code=good-code&state={params['state']}", follow_redirects=False)
    state = client.app.state
    user_id = client.get("/api/auth/me").json()["user_id"]

    async def check():
        async with state.db.sessionmaker() as db:
            record = await state.vault.get(db, user_id, "oauth", "linkedin")
            assert record["person_id"] == "li-123"
            record["expires_at"] = time.time() - 5
            await state.vault.put(db, user_id, "oauth", "linkedin", record)
        fake.refresh_fails = True
        with pytest.raises(NeedsReconnect):
            await state.oauth.access(user_id, "linkedin")

    client.portal.call(check)
