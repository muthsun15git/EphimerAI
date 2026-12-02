"""Organisations: roles, invites, the policy engine, per-role limits and isolation between organisations."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from app.models import Invite, Membership, Organization, User
from app.policy import Effect, Limits, Principal, evaluate, limits_for, parse_policy
from app.policy.engine import PolicyError
from app.security.guardrails import ActionContext, ActionDenied, Guardrails, SessionBudget, ToolPolicy
from app.security.orgs import OrgService, generate_invite, normalize_invite
from app.security.ratelimit import HitLimiter
from tests.test_accounts import CODE, env, last_key, outbox, register, sign_in  # noqa: F401  (fixtures)

CEILING = Limits(200_000, 2.0, 20)


# ---------------------------------------------------------------- the policy engine (pure)


def who(role="member", dept=""):
    return Principal("u", "o", role, dept)


def test_policy_validation_rejects_typos_instead_of_ignoring_them():
    for bad in ({"budget": {}}, {"budgets": {"roles": {"boss": {}}}}, {"budgets": {"roles": {"member": {"tokens": 1}}}},
                {"budgets": {"roles": {"member": {"session_tokens": -1}}}}, {"tools": [{"match": "x", "effect": "maybe"}]},
                {"tools": [{"match": "", "effect": "deny"}]}, {"tools": [{"match": "x", "effect": "deny", "roles": ["god"]}]},
                {"tools": [{"match": "x", "effect": "deny", "oops": 1}]}, {"tools": "all"}):
        with pytest.raises(PolicyError):
            parse_policy(bad)
    assert parse_policy({}).tools == [] and parse_policy(None).tools == []


def test_tool_rules_match_by_name_scope_role_and_department_and_the_strictest_wins():
    p = parse_policy({"tools": [
        {"match": "scope:erp", "roles": ["member"], "effect": "require_approval"},
        {"match": "send_email", "departments": ["Sales"], "effect": "deny"},
        {"match": "send_email", "effect": "require_approval"},
    ]})
    assert evaluate(who("member"), "erp_create_order", "erp", p).effect is Effect.REQUIRE_APPROVAL
    assert evaluate(who("admin"), "erp_create_order", "erp", p).effect is Effect.ALLOW
    assert evaluate(who("member", "sales"), "send_email", "email", p).effect is Effect.DENY  # deny beats require_approval
    assert evaluate(who("member", "Finance"), "send_email", "email", p).effect is Effect.REQUIRE_APPROVAL
    assert evaluate(who("member"), "search_emails", "email", p).effect is Effect.ALLOW
    assert not evaluate(who("member", "Sales"), "send_email", "email", p).allowed


def test_limits_follow_department_over_role_and_never_exceed_the_server_ceiling():
    p = parse_policy({"budgets": {"roles": {"member": {"session_tokens": 50_000, "session_cost_usd": 0.5, "actions_per_hour": 5}},
                                  "departments": {"Finance": {"session_cost_usd": 1.5, "actions_per_hour": 500}}}})
    assert limits_for(who("owner"), p, CEILING) == CEILING
    assert limits_for(who("member"), p, CEILING) == Limits(50_000, 0.5, 5)
    assert limits_for(who("member", "finance"), p, CEILING) == Limits(50_000, 1.5, 20)  # 500 is capped by the ceiling


def test_invite_codes_are_forgiving_to_type():
    code = generate_invite()
    assert normalize_invite(code.lower().replace("-", " ")) == code
    assert normalize_invite("join-AAAAA") is None and normalize_invite("claw-AAAAA-AAAAA-AAAAA-AAAAA") is None


# ---------------------------------------------------------------- invites and joining (service level)


@pytest.fixture
async def svc(settings, db):
    return OrgService(settings, db.sessionmaker)


async def new_user(db, name="U") -> str:
    async with db.sessionmaker() as s:
        u = User(display_name=name)
        s.add(u)
        await s.commit()
        return u.id


async def member(db, svc, role="member", dept="") -> Principal:
    uid = await new_user(db)
    p = await svc.principal(uid)
    async with db.sessionmaker() as s:
        await s.execute(update(Membership).where(Membership.user_id == uid).values(role=role, department=dept))
        await s.commit()
    return Principal(uid, p.org_id, role, dept)


async def test_the_first_person_is_the_owner_and_the_rest_are_members(db, svc):
    a, b = await new_user(db), await new_user(db)
    assert (await svc.principal(a)).role == "owner"
    assert (await svc.principal(b)).role == "member"
    assert (await svc.principal(a)) == await svc.principal(a)  # stable


async def test_a_single_use_invite_admits_one_person_only_and_applies_its_role(db, svc):
    owner = await member(db, svc, "owner")
    issued = await svc.create_invite(owner, role="member", department="Finance", days=1, max_uses=1)
    inv = await svc.find_invite(issued.code.lower())
    assert inv is not None
    first, second = await new_user(db), await new_user(db)
    await svc.begin_join(first, inv)
    await svc.begin_join(second, inv)  # both hold the code; only registration uses it up
    p = await svc.activate(first)
    assert (p.role, p.department, p.org_id) == ("member", "Finance", owner.org_id)
    with pytest.raises(Exception) as exc:
        await svc.activate(second)
    assert getattr(exc.value, "code", "") == "invite_used"
    assert await svc.find_invite(issued.code) is None  # used up
    assert (await svc.list_invites(owner.org_id))[0]["state"] == "used_up"


async def test_expired_revoked_and_unknown_invites_do_not_work(db, svc):
    owner = await member(db, svc, "owner")
    a = await svc.create_invite(owner, role="member", department=None, days=1, max_uses=5)
    b = await svc.create_invite(owner, role="member", department=None, days=1, max_uses=5)
    async with db.sessionmaker() as s:
        await s.execute(update(Invite).where(Invite.id == a.id).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await s.commit()
    assert await svc.find_invite(a.code) is None
    assert await svc.revoke_invite(owner.org_id, b.id) and await svc.find_invite(b.code) is None
    assert await svc.find_invite(generate_invite()) is None and await svc.find_invite("nonsense") is None
    # an invite that expires between entering it and registering can't be completed
    c = await svc.create_invite(owner, role="member", department=None, days=1, max_uses=5)
    uid = await new_user(db)
    await svc.begin_join(uid, await svc.find_invite(c.code))
    async with db.sessionmaker() as s:
        await s.execute(update(Invite).where(Invite.id == c.id).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await s.commit()
    with pytest.raises(Exception) as exc:
        await svc.activate(uid)
    assert exc.value.code == "invite_used"


async def test_who_may_invite_whom(db, svc):
    owner, admin, plain = await member(db, svc, "owner"), await member(db, svc, "admin"), await member(db, svc, "member")
    await svc.create_invite(owner, role="admin", department=None, days=1, max_uses=1)
    await svc.create_invite(admin, role="member", department=None, days=1, max_uses=1)
    for by, role in ((admin, "admin"), (admin, "owner"), (owner, "boss")):
        with pytest.raises(Exception) as exc:
            await svc.create_invite(by, role=role, department=None, days=1, max_uses=1)
        assert exc.value.code in ("forbidden", "bad_role")
    for days, uses in ((0, 1), (91, 1), (1, 0), (1, 10_000)):
        with pytest.raises(Exception) as exc:
            await svc.create_invite(owner, role="member", department=None, days=days, max_uses=uses)
        assert exc.value.code == "bad_invite"
    assert plain.role == "member"  # members are stopped at the route (see the API tests)


async def test_invites_are_stored_hashed(db, svc):
    owner = await member(db, svc, "owner")
    issued = await svc.create_invite(owner, role="member", department=None, days=1, max_uses=1)
    async with db.sessionmaker() as s:
        row = await s.get(Invite, issued.id)
    assert issued.code not in (row.code_hash, row.code_hint) and row.code_hint == issued.code[-4:]


async def test_member_management_rules(db, svc):
    owner, admin, plain = await member(db, svc, "owner"), await member(db, svc, "admin"), await member(db, svc, "member")
    other_admin = await member(db, svc, "admin")

    await svc.update_member(admin, plain.user_id, department="Ops", status="suspended")
    assert await svc.is_suspended(plain.user_id)
    await svc.update_member(admin, plain.user_id, status="active")
    for by, target, kw, code in (
        (admin, other_admin.user_id, {"status": "suspended"}, "forbidden"),   # admins can't touch admins
        (admin, plain.user_id, {"role": "admin"}, "forbidden"),               # or promote
        (admin, admin.user_id, {"role": "member"}, "self"),                   # or demote themselves
        (owner, owner.user_id, {"role": "member"}, "self"),
    ):
        with pytest.raises(Exception) as exc:
            await svc.update_member(by, target, **kw)
        assert exc.value.code == code, (kw, exc.value.code)
    await svc.update_member(owner, other_admin.user_id, role="owner")        # owners can promote ...
    await svc.update_member(owner, other_admin.user_id, role="member")       # ... and demote
    second = Principal(other_admin.user_id, owner.org_id, "owner")
    await svc.update_member(owner, other_admin.user_id, role="owner")
    await svc.update_member(second, owner.user_id, role="admin")             # two owners: one may step down
    with pytest.raises(Exception) as exc:
        await svc.update_member(Principal(owner.user_id, owner.org_id, "owner"), other_admin.user_id, role="member")
    assert exc.value.code in ("forbidden", "last_owner")


async def test_organisations_cannot_see_or_change_each_other(db, svc):
    a_owner = await member(db, svc, "owner")
    async with db.sessionmaker() as s:
        other = Organization(name="Other Co")
        s.add(other)
        await s.commit()
        other_id = other.id
    b_user = await new_user(db)
    async with db.sessionmaker() as s:
        s.add(Membership(user_id=b_user, org_id=other_id, role="member"))
        await s.commit()
    b_owner = Principal(await new_user(db), other_id, "owner")
    async with db.sessionmaker() as s:
        s.add(Membership(user_id=b_owner.user_id, org_id=other_id, role="owner"))
        await s.commit()
    inv_b = await svc.create_invite(b_owner, role="member", department=None, days=1, max_uses=1)

    assert b_user not in [m["user_id"] for m in await svc.members(a_owner.org_id)]
    with pytest.raises(Exception) as exc:
        await svc.update_member(a_owner, b_user, status="suspended")
    assert exc.value.code == "not_found"
    assert not await svc.revoke_invite(a_owner.org_id, inv_b.id)
    assert await svc.list_invites(a_owner.org_id) == []
    await svc.set_policy(other_id, {"tools": [{"match": "*", "effect": "deny"}]})
    assert (await svc.check(a_owner, "x", "email")).effect is Effect.ALLOW  # A is unaffected by B's rules
    assert (await svc.check(Principal(b_user, other_id, "member"), "x", "email")).effect is Effect.DENY


# ---------------------------------------------------------------- enforcement in the guardrails


def guarded(db, svc) -> Guardrails:
    g = Guardrails(db.sessionmaker, approval_timeout_seconds=0.3, mutating_actions_per_hour=20, approval_ttl_seconds=0.3, orgs=svc)
    g.register(ToolPolicy("search_emails", scope="email"), ToolPolicy("send_email", scope="email", mutating=True, label="Send email"))
    return g


def ctx_for(p: Principal, events, per_hour=None) -> ActionContext:
    async def emit(e):
        events.append(e)

    return ActionContext(user_id=p.user_id, session_id="s", budget=SessionBudget(1000, 1.0), emit=emit,
                         enabled_scopes={"email"}, principal=p, actions_per_hour=per_hour)


async def echo(params):
    return params


async def test_a_deny_rule_stops_the_tool_even_though_the_model_asked_for_it(db, svc):
    owner = await member(db, svc, "owner")
    await svc.set_policy(owner.org_id, {"tools": [{"match": "send_email", "roles": ["member"], "effect": "deny"}]})
    g, events = guarded(db, svc), []
    plain = await member(db, svc, "member")
    with pytest.raises(ActionDenied) as exc:
        await g.run_tool(ctx_for(plain, events), "send_email", {"to": "a@b.c"}, echo)
    assert "organisation" in str(exc.value) and events == []  # no approval card was even shown
    assert await g.run_tool(ctx_for(plain, events), "search_emails", {"q": "x"}, echo) == {"q": "x"}


async def test_a_require_approval_rule_adds_a_card_to_a_read_only_tool(db, svc):
    owner = await member(db, svc, "owner")
    await svc.set_policy(owner.org_id, {"tools": [{"match": "search_emails", "roles": ["member"], "effect": "require_approval"}]})
    g, events = guarded(db, svc), []
    plain = await member(db, svc, "member")
    with pytest.raises(ActionDenied):  # nobody answers within the test's wait: it must not run
        await g.run_tool(ctx_for(plain, events), "search_emails", {"q": "x"}, echo)
    assert events[0]["type"] == "approval_required"
    events.clear()
    assert await g.run_tool(ctx_for(owner, events), "search_emails", {"q": "x"}, echo) == {"q": "x"}  # owners are not asked
    assert events == []


async def test_the_per_person_action_limit_applies_and_other_people_are_unaffected(db, svc):
    owner = await member(db, svc, "owner")
    await svc.set_policy(owner.org_id, {"budgets": {"roles": {"member": {"actions_per_hour": 1}}}})
    g = guarded(db, svc)
    plain = await member(db, svc, "member")
    lim = (await svc.limits(plain)).actions_per_hour
    assert lim == 1 and (await svc.limits(owner)).actions_per_hour == 20

    async def approve(events):  # answer the card as soon as it appears
        for _ in range(100):
            if events:
                await g.gate.resolve(events[0]["approval_id"], plain.user_id, True)
                return
            await asyncio.sleep(0.01)

    events: list = []
    task = asyncio.create_task(approve(events))
    assert await g.run_tool(ctx_for(plain, events, lim), "send_email", {"n": 1}, echo) == {"n": 1}
    await task
    with pytest.raises(ActionDenied) as exc:
        await g.run_tool(ctx_for(plain, [], lim), "send_email", {"n": 2}, echo)
    assert "Rate limit reached (1 actions per hour)" in str(exc.value)


# ---------------------------------------------------------------- the web API


def open_limits(state):
    state.mail_limiter = HitLimiter(limit=1000, window_s=3600)


def join_with(client, outbox, code, email, name="New Person"):
    """Sign out, enter a setup/invite code, register, and sign in with the emailed key."""
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"code": code})
    assert r.status_code == 200, r.text
    r = client.post("/api/account/register", json={"name": name, "email": email})
    assert r.status_code == 200, r.text
    return sign_in(client, last_key(outbox))


def test_first_registrant_owns_the_organisation_and_invites_bring_people_in(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    me = sign_in(client, last_key(outbox))
    assert (me["role"], me["department"]) == ("owner", "")

    r = client.post("/api/org/invites", json={"role": "member", "department": "Finance", "days": 2, "max_uses": 1, "note": "Bob"})
    assert r.status_code == 201
    code = r.json()["code"]
    assert code.startswith("join-")
    listed = client.get("/api/org/invites").json()
    assert listed[0]["state"] == "active" and code not in str(listed)  # the code is never shown again

    bob = join_with(client, outbox, code, "bob@example.com", "Bob Builder")
    assert (bob["role"], bob["department"]) == ("member", "Finance")

    # single use: the same code is now dead, and it fails like any wrong key
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"code": code}).status_code == 401


def test_privilege_matrix_members_cannot_administer(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    code = client.post("/api/org/invites", json={"role": "member"}).json()["code"]
    admin_code = client.post("/api/org/invites", json={"role": "admin"}).json()["code"]
    owner_id = client.get("/api/auth/me").json()["user_id"]

    join_with(client, outbox, code, "m@example.com")
    assert client.get("/api/org").json()["is_admin"] is False
    for method, url, body in (("get", "/api/org/members", None), ("get", "/api/org/invites", None), ("post", "/api/org/invites", {}),
                              ("get", "/api/org/policy", None), ("put", "/api/org/policy", {}),
                              ("patch", f"/api/org/members/{owner_id}", {"status": "suspended"}), ("delete", "/api/org/invites/x", None)):
        r = getattr(client, method)(url, **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (method, url, r.status_code)

    join_with(client, outbox, admin_code, "a@example.com")
    assert client.get("/api/org").json()["role"] == "admin"
    assert client.get("/api/org/members").status_code == 200
    assert client.post("/api/org/invites", json={"role": "member"}).status_code == 201
    assert client.post("/api/org/invites", json={"role": "admin"}).status_code == 403   # only owners invite admins
    assert client.patch(f"/api/org/members/{owner_id}", json={"status": "suspended"}).status_code == 403
    assert client.put("/api/org/policy", json={"tools": [{"match": "*", "effect": "nope"}]}).status_code == 422


def test_suspending_someone_cuts_them_off_at_once_and_reactivating_restores_them(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    owner_key = last_key(outbox)
    sign_in(client, owner_key)
    code = client.post("/api/org/invites", json={}).json()["code"]
    join_with(client, outbox, code, "bob@example.com")
    bob_key = last_key(outbox)
    bob_id = client.get("/api/auth/me").json()["user_id"]

    sign_in(client, owner_key)
    assert client.patch(f"/api/org/members/{bob_id}", json={"status": "suspended"}).status_code == 204
    state.orgs._status_cache.clear()
    members = {m["name"]: m for m in client.get("/api/org/members").json()}
    assert members["New Person"]["status"] == "suspended"

    client.cookies.clear()
    r = client.post("/api/auth/login", json={"code": bob_key})
    assert r.status_code == 403 and "suspended" in r.json()["detail"]
    assert client.patch(f"/api/org/members/{bob_id}", json={"status": "active"}).status_code == 401  # signed out now

    sign_in(client, owner_key)
    assert client.patch(f"/api/org/members/{bob_id}", json={"status": "active"}).status_code == 204
    state.orgs._status_cache.clear()
    assert sign_in(client, bob_key)["role"] == "member"


def test_an_existing_session_is_refused_as_soon_as_the_person_is_suspended(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    owner_key = last_key(outbox)
    sign_in(client, owner_key)
    code = client.post("/api/org/invites", json={}).json()["code"]
    join_with(client, outbox, code, "bob@example.com")
    bob_cookies = dict(client.cookies)
    bob_id = client.get("/api/auth/me").json()["user_id"]

    sign_in(client, owner_key)
    client.patch(f"/api/org/members/{bob_id}", json={"status": "suspended"})
    state.orgs._status_cache.clear()
    client.cookies.clear()
    for k, v in bob_cookies.items():
        client.cookies.set(k, v)
    assert client.get("/api/connections").status_code == 403


def test_setup_code_can_be_limited_to_the_first_owner(env, settings):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)  # the owner
    sign_in(client, last_key(outbox))
    # default: the setup code still lets someone join, as a plain member
    me = join_with(client, outbox, CODE, "late@example.com")
    assert me["role"] == "member"
    settings.access_code_joins = False
    client.cookies.clear()
    r = client.post("/api/auth/login", json={"code": CODE})
    assert r.status_code == 403 and "invitation" in r.json()["detail"]


def test_an_invite_used_up_between_entering_and_registering_stops_the_signup(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    code = client.post("/api/org/invites", json={"max_uses": 1}).json()["code"]
    client.cookies.clear()
    assert client.post("/api/auth/login", json={"code": code}).status_code == 200
    late = dict(client.cookies)
    join_with(client, outbox, code, "first@example.com")            # someone else registers first
    client.cookies.clear()
    for k, v in late.items():
        client.cookies.set(k, v)
    r = client.post("/api/account/register", json={"name": "Late", "email": "late@example.com"})
    assert r.status_code == 409 and "invite" in r.json()["detail"].lower()
    # nothing was created for them, so they can ask for a new invite and try again
    assert client.post("/api/auth/login", json={"code": "claw-AAAAA-AAAAA-AAAAA-AAAAA"}).status_code == 401


def test_admin_actions_are_written_to_the_tamper_evident_audit_trail(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    client.post("/api/org/invites", json={})
    client.put("/api/org/policy", json={"tools": [{"match": "scope:erp", "effect": "require_approval"}]})
    audit = client.get("/api/audit")
    assert audit.status_code == 200
    actions = [e["action"] for e in audit.json()["entries"]]
    assert "org.invite.create" in actions and "org.policy.update" in actions
    assert client.get("/api/audit/verify").json()["ok"] is True
    assert client.get("/api/org/policy").json()["tools"][0]["match"] == "scope:erp"


def test_limits_reach_the_session_budget(env):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    client.put("/api/org/policy", json={"budgets": {"roles": {"member": {"session_tokens": 1234, "session_cost_usd": 0.25}}}})
    code = client.post("/api/org/invites", json={}).json()["code"]
    join_with(client, outbox, code, "m@example.com")
    with client.websocket_connect("/ws/session") as ws:
        ready = next(m for m in (ws.receive_json() for _ in range(10)) if m["type"] == "ready")
    assert ready["budget"]["token_limit"] == 1234 and ready["budget"]["cost_limit_usd"] == 0.25
