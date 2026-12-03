"""Single sign-on: ID-token validation, the browser flow, and which account a sign-in is allowed to reach.

The identity provider is a fake that signs real tokens with its own keys and serves discovery and JWKS, so validation is
exercised for real; only the provider's website is imitated.
"""

import base64
import hashlib
import json
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select, text

from app.db import Database
from app.migrations import run_migrations
from app.models import Account, ExternalIdentity
from app.sso.oidc import OidcClient, OidcError, providers
from tests.test_accounts import env, last_key, outbox, register, sign_in  # noqa: F401  (fixtures)
from tests.test_orgs import open_limits

ISSUER = "https://accounts.google.com"


def keypair():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


KEY, OTHER_KEY = keypair(), keypair()


class FakeIdP:
    def __init__(self, issuer=ISSUER):
        self.issuer, self.codes, self.token_requests, self.keys_served = issuer, {}, [], 0
        self.discovery_issuer = issuer

    def jwk(self):
        data = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
        return {**data, "kid": "k1", "use": "sig", "alg": "RS256"}

    def token(self, nonce, *, client_id="cid", key=KEY, kid="k1", alg="RS256", **over):
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": client_id, "sub": "sub-ada", "email": "ada@acme.com", "email_verified": True,
                  "hd": "acme.com", "name": "Ada L", "nonce": nonce, "iat": now, "exp": now + 300}
        claims.update(over)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, key, algorithm=alg, headers={"kid": kid})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": self.discovery_issuer, "authorization_endpoint": f"{self.issuer}/auth",
                                             "token_endpoint": f"{self.issuer}/token", "jwks_uri": f"{self.issuer}/jwks"})
        if url.endswith("/jwks"):
            self.keys_served += 1
            return httpx.Response(200, json={"keys": [self.jwk()]})
        if url.endswith("/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_requests.append(form)
            grant = self.codes.pop(form.get("code"), None)
            if grant is None or form.get("client_secret") != "csecret":
                return httpx.Response(400, json={"error": "invalid_grant"})
            challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if challenge != grant["challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": self.token(grant["nonce"], **grant["claims"]), "access_token": "at"})
        return httpx.Response(404)

    @property
    def transport(self):
        return httpx.MockTransport(self.handler)

    def approve(self, authorize_url, **claims):
        """The person signs in at the provider: returns the (code, state) the browser would carry back."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(authorize_url).query).items()}
        code = f"code-{len(self.codes)}-{len(self.token_requests)}"
        self.codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"], "claims": claims}
        return code, q["state"], q


def configure(settings, **extra):
    settings.oidc_google_client_id, settings.oidc_google_client_secret = "cid", "csecret"
    for k, v in extra.items():
        setattr(settings, k, v)
    return settings


# ---------------------------------------------------------------- configuration


def test_a_provider_is_offered_only_when_fully_configured(settings):
    assert providers(settings) == {}
    configure(settings)
    assert list(providers(settings)) == ["google"]
    settings.oidc_microsoft_client_id, settings.oidc_microsoft_client_secret = "m", "s"
    for tenant in ("", "common", "organizations", "consumers"):  # multi-tenant would accept any company's directory
        settings.oidc_microsoft_tenant_id = tenant
        assert "microsoft" not in providers(settings)
    settings.oidc_microsoft_tenant_id = "11111111-2222"
    assert providers(settings)["microsoft"].issuer == "https://login.microsoftonline.com/11111111-2222/v2.0"


# ---------------------------------------------------------------- ID-token validation


@pytest.fixture
def client(settings):
    idp = FakeIdP()
    c = OidcClient(configure(settings), idp.transport)
    c.idp = idp
    return c


async def test_a_good_token_is_accepted(client):
    p = client.providers()["google"]
    claims = await client.validate(p, client.idp.token("n1"), "n1")
    assert (claims.subject, claims.email, claims.email_verified, claims.hosted_domain) == ("sub-ada", "ada@acme.com", True, "acme.com")


@pytest.mark.parametrize("kw", [
    {"exp": int(time.time()) - 600}, {"iat": None}, {"exp": None}, {"sub": None}, {"sub": ""}, {"client_id": "someone-else"},
    {"iss": "https://evil.example"}, {"nonce_override": "other"}, {"key": OTHER_KEY}, {"kid": "unknown"},
    {"aud": ["cid", "another"], "azp": "another"}], ids=str)
async def test_bad_tokens_are_refused(client, kw):
    p = client.providers()["google"]
    nonce = kw.pop("nonce_override", "n1")
    with pytest.raises(OidcError) as exc:
        await client.validate(p, client.idp.token(nonce, **kw), "n1")
    assert exc.value.code == "invalid_token"


async def test_algorithm_confusion_and_unsigned_tokens_are_refused(client):
    p = client.providers()["google"]
    good = client.idp.token("n1")
    body = good.split(".")[1]
    b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    unsigned = f"{b64({'alg': 'none', 'kid': 'k1'})}.{body}."
    # HMAC "signed" with the provider's public key, the classic confusion attack
    public = KEY.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    head = b64({"alg": "HS256", "kid": "k1"})
    import hmac

    sig = base64.urlsafe_b64encode(hmac.new(public, f"{head}.{body}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    for forged in (unsigned, f"{head}.{body}.{sig}", good[:-4] + "AAAA", "not-a-token"):
        with pytest.raises(OidcError):
            await client.validate(p, forged, "n1")


async def test_a_discovery_document_for_another_issuer_is_not_trusted(client):
    client.idp.discovery_issuer = "https://evil.example"
    with pytest.raises(OidcError) as exc:
        await client.start("google")
    assert exc.value.code == "provider_unreachable"


async def test_the_state_is_single_use_and_bound_to_the_browser(client):
    url, state = await client.start("google")
    code, back_state, q = client.idp.approve(url)
    assert back_state == state and q["code_challenge_method"] == "S256" and q["redirect_uri"].endswith("/api/auth/oidc/google/callback")
    for browser in (None, "", "someone-elses-state"):  # a link prepared by an attacker, opened in the victim's browser
        with pytest.raises(OidcError) as exc:
            await client.finish("google", state, code, browser)
        assert exc.value.code == "expired"
    provider, claims, link = await client.finish("google", state, code, state)
    assert claims.subject == "sub-ada" and link is None
    with pytest.raises(OidcError):
        await client.finish("google", state, code, state)  # replay


# ---------------------------------------------------------------- the browser flow and account rules


def app_with_google(env, **settings_extra):
    client, state, outbox = env
    open_limits(state)
    configure(state.settings, **settings_extra)
    idp = FakeIdP()
    state.oidc.transport = idp.transport
    return client, state, outbox, idp


def google(client, idp, *, link=False, **claims):
    """Click the button, approve at the fake provider, follow the callback. Returns the final redirect location."""
    r = client.get(f"/api/auth/oidc/google/start{'?link=true' if link else ''}", follow_redirects=False)
    assert r.status_code == 303, r.text
    if not r.headers["location"].startswith(ISSUER):
        return r.headers["location"]
    code, state, _ = idp.approve(r.headers["location"], **claims)
    r = client.get("/api/auth/oidc/google/callback", params={"code": code, "state": state}, follow_redirects=False)
    assert r.status_code == 303
    return r.headers["location"]


def who(client):
    r = client.get("/api/auth/me")
    return r.json() if r.status_code == 200 and r.json()["registered"] else None


def test_buttons_appear_only_when_configured(env):
    client, state, _ = env
    assert client.get("/api/auth/oidc").json() == {"providers": []}
    configure(state.settings)
    assert client.get("/api/auth/oidc").json() == {"providers": [{"id": "google", "label": "Google"}]}


def test_a_stranger_gets_nothing_unless_their_domain_is_listed(env):
    client, state, outbox, idp = app_with_google(env)
    assert google(client, idp) == "/?signin_error=not_invited"
    assert who(client) is None and client.portal.call(state.accounts.exists_any) is False


def test_a_listed_workspace_domain_gets_an_account_and_a_membership(env):
    client, state, outbox, idp = app_with_google(env, oidc_allowed_domains="acme.com")
    assert google(client, idp) == "/"
    me = who(client)
    assert me["display_name"] == "Ada L" and me["role"] == "owner"  # the first person
    client.cookies.clear()
    assert google(client, idp, sub="sub-bob", email="bob@acme.com", name="Bob") == "/"
    assert who(client)["role"] == "member"
    client.cookies.clear()
    assert google(client, idp) == "/" and who(client)["user_id"] == me["user_id"]  # the same person next time
    audit = [e for e in client.get("/api/audit").json()["entries"] if e["action"] == "auth.sso.signin"]
    assert audit


@pytest.mark.parametrize("claims,why", [
    ({"email": "eve@gmail.com", "hd": None, "sub": "e1"}, "not_invited"),      # consumer account
    ({"email": "eve@acme.com", "hd": None, "sub": "e2"}, "not_invited"),       # address looks right, not a Workspace account
    ({"email": "eve@acme.com", "hd": "evil.com", "sub": "e3"}, "not_invited"),
    ({"email": "eve@evil.com", "hd": "acme.com", "sub": "e4"}, "not_invited"),
    ({"email_verified": False, "sub": "e5"}, "email_unverified"),
    ({"email": None, "sub": "e6"}, "email_unverified")])
def test_look_alike_identities_are_not_let_in(env, claims, why):
    client, state, outbox, idp = app_with_google(env, oidc_allowed_domains="acme.com")
    assert google(client, idp, **claims) == f"/?signin_error={why}" and who(client) is None


def test_an_account_that_proved_its_email_is_found_by_google(env):
    client, state, outbox, idp = app_with_google(env)
    register(client, outbox, photo=False, email="ada@acme.com")
    key = last_key(outbox)
    sign_in(client, key)  # using the emailed key proves the address
    mine = who(client)["user_id"]
    client.cookies.clear()
    assert google(client, idp) == "/" and who(client)["user_id"] == mine


def test_someone_who_registered_with_another_persons_email_cannot_capture_their_sign_in(env):
    """No mail server: the key is shown on screen, so the registrant proved nothing about the address they typed."""
    client, state, outbox, idp = app_with_google(env, oidc_allowed_domains="acme.com", smtp_host="")
    register(client, outbox, photo=False, email="ada@acme.com")
    client.cookies.clear()
    assert google(client, idp) == "/?signin_error=link_required"
    assert who(client) is None


def test_linking_from_settings_proves_both_sides_and_then_signing_in_works(env):
    client, state, outbox, idp = app_with_google(env)
    register(client, outbox, photo=False, email="ada.work@elsewhere.org")
    sign_in(client, last_key(outbox))
    mine = who(client)["user_id"]
    assert google(client, idp, link=True) == "/settings/?linked_signin=google"
    assert client.get("/api/auth/oidc/mine").json()["providers"] == [{"id": "google", "label": "Google", "email": "ada@acme.com"}]
    client.cookies.clear()
    assert google(client, idp) == "/" and who(client)["user_id"] == mine  # by subject id, though the emails differ
    assert client.delete("/api/auth/oidc/google").status_code == 204
    client.cookies.clear()
    assert google(client, idp) == "/?signin_error=not_invited"


def test_one_google_identity_cannot_be_linked_to_two_people(env):
    client, state, outbox, idp = app_with_google(env)
    register(client, outbox, photo=False, email="ada@x.org")
    sign_in(client, last_key(outbox))
    google(client, idp, link=True)
    code = client.post("/api/org/invites", json={}).json()["code"]
    client.cookies.clear()
    client.post("/api/auth/login", json={"code": code})
    client.post("/api/account/register", json={"name": "Bob", "email": "bob@x.org"})
    sign_in(client, last_key(outbox))
    assert google(client, idp, link=True) == "/settings/?signin_error=linked_elsewhere"


def test_linking_needs_a_signed_in_person(env):
    client, state, outbox, idp = app_with_google(env)
    r = client.get("/api/auth/oidc/google/start?link=true", follow_redirects=False)
    assert r.status_code == 401


def test_a_callback_opened_in_a_different_browser_is_refused(env):
    client, state, outbox, idp = app_with_google(env, oidc_allowed_domains="acme.com")
    url = client.get("/api/auth/oidc/google/start", follow_redirects=False).headers["location"]
    code, oidc_state, _ = idp.approve(url)
    client.cookies.clear()  # the victim's browser never started this
    r = client.get("/api/auth/oidc/google/callback", params={"code": code, "state": oidc_state}, follow_redirects=False)
    assert r.headers["location"] == "/?signin_error=expired" and who(client) is None and idp.token_requests == []


def test_suspended_people_cannot_get_back_in_with_google(env):
    client, state, outbox, idp = app_with_google(env, oidc_allowed_domains="acme.com")
    register(client, outbox, photo=False, email="boss@x.org")
    boss = last_key(outbox)
    client.cookies.clear()
    google(client, idp)
    ada = who(client)["user_id"]
    sign_in(client, boss)
    client.patch(f"/api/org/members/{ada}", json={"status": "suspended"})
    state.orgs._status_cache.clear()
    client.cookies.clear()
    assert google(client, idp) == "/?signin_error=suspended" and who(client) is None


def test_repeated_attempts_are_slowed_down(env):
    client, state, outbox, idp = app_with_google(env)
    for _ in range(8):  # forged callbacks count as failed sign-ins
        client.get("/api/auth/oidc/google/callback?code=x&state=y", follow_redirects=False)
    r = client.get("/api/auth/oidc/google/callback?code=x&state=y", follow_redirects=False)
    assert r.headers["location"] == "/?signin_error=too_many"
    assert client.get("/api/auth/oidc/google/start", follow_redirects=False).headers["location"] == "/?signin_error=too_many"


def test_cancelling_at_google_returns_to_the_sign_in_page(env):
    client, state, outbox, idp = app_with_google(env)
    r = client.get("/api/auth/oidc/google/callback?error=access_denied", follow_redirects=False)
    assert r.headers["location"] == "/?signin_error=cancelled"


def test_groups_set_a_department_but_never_a_role(env):
    client, state, outbox, idp = app_with_google(env, oidc_allowed_domains="acme.com", oidc_group_departments="g-fin:Finance, g-adm:Admins")
    register(client, outbox, photo=False, email="boss@x.org")
    client.cookies.clear()
    google(client, idp, groups=["other", "g-fin"])
    me = who(client)
    assert (me["department"], me["role"]) == ("Finance", "member")


# ---------------------------------------------------------------- migration


async def test_existing_accounts_gain_the_columns_and_start_unproven(settings):
    path = settings.data_dir / "assistant.db"
    con = sqlite3.connect(path)
    con.executescript("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, display_name VARCHAR(120) NOT NULL, created_at DATETIME);"
                      "CREATE TABLE accounts (user_id VARCHAR(36) PRIMARY KEY, email VARCHAR(254), phone VARCHAR(32), key_hash VARCHAR(64),"
                      " has_photo BOOLEAN, registered_at DATETIME, key_rotated_at DATETIME, last_login_at DATETIME);"
                      "INSERT INTO users VALUES ('u1','Owner','2026-01-01');"
                      "INSERT INTO accounts VALUES ('u1','a@b.co',NULL,'h',0,'2026-01-01','2026-01-01',NULL);")
    con.commit()
    con.close()
    db = Database(settings)
    await db.create_all()
    assert "0002_email_proof" in await run_migrations(db, settings)
    async with db.sessionmaker() as s:
        acct = await s.scalar(select(Account))
    assert (acct.email, acct.key_emailed, acct.email_verified) == ("a@b.co", False, False)
    await db.dispose()
