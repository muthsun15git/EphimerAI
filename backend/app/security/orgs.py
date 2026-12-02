"""Organisations: membership, roles, invites and the policy that applies to each person.

Every person belongs to exactly one organisation. A personal install has one default organisation; the first person to
register becomes its owner. Others join with an invite code an administrator creates (a role, an optional department, an
expiry and a number of uses), or, if the server allows it, with the setup code as an ordinary member.

An invite is only *used up* when the person completes registration (compare-and-set on the use counter), so two people
racing for a single-use invite can't both get in, and a half-finished sign-up doesn't burn it.
"""

import asyncio
import hashlib
import hmac
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.models import Account, Invite, Membership, Organization, User
from app.policy.engine import (
    ADMIN_ROLES, ROLES, Effect, Limits, Policy, PolicyError, Principal, Verdict, dump_policy, evaluate, limits_for, parse_policy,
)

DEFAULT_ORG_NAME = "My organisation"
INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
MAX_INVITE_DAYS = 90
MAX_INVITE_USES = 500
STATUS_CACHE_S = 5.0


class OrgError(Exception):
    """User-facing problem; `code` is stable for the UI and tests."""

    def __init__(self, code: str, message: str, http: int = 422):
        super().__init__(message)
        self.code, self.message, self.http = code, message, http


def generate_invite() -> str:
    return "join-" + "-".join("".join(secrets.choice(INVITE_ALPHABET) for _ in range(5)) for _ in range(3))


def normalize_invite(raw: str) -> str | None:
    s = re.sub(r"[\s-]", "", raw or "").upper().removeprefix("JOIN")
    if len(s) != 15 or any(c not in INVITE_ALPHABET for c in s):
        return None
    return "join-" + "-".join(s[i : i + 5] for i in range(0, 15, 5))


def clean_department(raw: str | None) -> str:
    d = re.sub(r"[\x00-\x1f\x7f]", "", raw or "").strip()
    d = re.sub(r"\s+", " ", d)
    if len(d) > 64:
        raise OrgError("bad_department", "A department name can have at most 64 characters.")
    return d


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class IssuedInvite:
    id: str
    code: str  # shown once


class OrgService:
    def __init__(self, settings: Settings, sessionmaker: async_sessionmaker):
        self._settings = settings
        self._sm = sessionmaker
        self._secret = settings.app_secret.encode()
        self._lock = asyncio.Lock()  # one process: serialises "who is the first owner" and invite use
        self._policy_cache: dict[str, Policy] = {}
        self._status_cache: dict[str, tuple[float, str | None]] = {}

    # ---------------------------------------------------------------- organisation + membership

    def ceiling(self) -> Limits:
        s = self._settings
        return Limits(s.session_token_budget, s.session_cost_budget_usd, s.mutating_actions_per_hour)

    async def default_org(self, db: Any) -> Organization:
        org = await db.scalar(select(Organization).order_by(Organization.created_at, Organization.id).limit(1))
        if org is None:
            org = Organization(name=DEFAULT_ORG_NAME, policy={})
            db.add(org)
            await db.flush()
        return org

    async def _default_role(self, db: Any, org_id: str, user_id: str) -> str:
        """Owner when nobody owns the organisation yet and this is the earliest account (or there are no accounts at
        all, i.e. single-owner mode); otherwise an ordinary member."""
        has_owner = await db.scalar(select(Membership.user_id).where(
            Membership.org_id == org_id, Membership.role == "owner", Membership.status != "pending").limit(1))
        if has_owner:
            return "member"
        first = await db.scalar(select(Account.user_id).order_by(Account.registered_at, Account.user_id).limit(1))
        return "owner" if first in (None, user_id) else "member"

    async def principal(self, user_id: str) -> Principal:
        """Who this person is to the organisation. Creates the default membership the first time it is needed."""
        async with self._lock, self._sm() as db:
            m = await db.get(Membership, user_id)
            if m is None:
                org = await self.default_org(db)
                m = Membership(user_id=user_id, org_id=org.id, role=await self._default_role(db, org.id, user_id))
                db.add(m)
                await db.commit()
            return Principal(user_id, m.org_id, m.role, m.department)

    async def backfill(self) -> int:
        """At startup: give every existing account a membership (the earliest becomes owner)."""
        n = 0
        async with self._lock, self._sm() as db:
            org = await self.default_org(db)
            have = set((await db.scalars(select(Membership.user_id))).all())
            accounts = (await db.scalars(select(Account).order_by(Account.registered_at, Account.user_id))).all()
            for acct in accounts:
                if acct.user_id not in have:
                    db.add(Membership(user_id=acct.user_id, org_id=org.id, role=await self._default_role(db, org.id, acct.user_id)))
                    await db.flush()
                    n += 1
            await db.commit()
        return n

    async def has_owner(self) -> bool:
        async with self._sm() as db:
            return await db.scalar(select(Membership.user_id).where(Membership.role == "owner", Membership.status == "active").limit(1)) is not None

    async def status_of(self, user_id: str) -> str | None:
        """'active', 'suspended', 'pending' or None (no membership yet). Cached for a few seconds."""
        now = time.monotonic()
        hit = self._status_cache.get(user_id)
        if hit and now - hit[0] < STATUS_CACHE_S:
            return hit[1]
        async with self._sm() as db:
            m = await db.get(Membership, user_id)
        status = m.status if m else None
        self._status_cache[user_id] = (now, status)
        return status

    async def is_suspended(self, user_id: str) -> bool:
        return await self.status_of(user_id) == "suspended"

    def _forget(self, user_id: str) -> None:
        self._status_cache.pop(user_id, None)

    # ---------------------------------------------------------------- policy

    async def policy(self, org_id: str) -> Policy:
        cached = self._policy_cache.get(org_id)
        if cached is not None:
            return cached
        async with self._sm() as db:
            org = await db.get(Organization, org_id)
        try:
            parsed = parse_policy(org.policy if org else {})
        except PolicyError:  # a stored policy that no longer validates must not open everything up
            parsed = Policy(tools=[{"match": "*", "effect": Effect.REQUIRE_APPROVAL.value, "roles": [], "departments": []}])
        self._policy_cache[org_id] = parsed
        return parsed

    async def set_policy(self, org_id: str, raw: Any) -> dict[str, Any]:
        try:
            parsed = parse_policy(raw)
        except PolicyError as exc:
            raise OrgError("bad_policy", str(exc)) from exc
        stored = dump_policy(parsed)
        async with self._sm() as db:
            await db.execute(update(Organization).where(Organization.id == org_id).values(policy=stored))
            await db.commit()
        self._policy_cache.pop(org_id, None)
        return stored

    async def get_policy_json(self, org_id: str) -> dict[str, Any]:
        return dump_policy(await self.policy(org_id))

    async def check(self, who: Principal, tool: str, scope: str, *, skill: str | None = None) -> Verdict:
        return evaluate(who, tool, scope, await self.policy(who.org_id), skill=skill)

    async def limits(self, who: Principal) -> Limits:
        return limits_for(who, await self.policy(who.org_id), self.ceiling())

    # ---------------------------------------------------------------- invites

    def _hash(self, code: str) -> str:
        return hmac.new(self._secret, b"invite|" + code.encode(), hashlib.sha256).hexdigest()

    async def create_invite(self, by: Principal, *, role: str, department: str | None, days: float, max_uses: int, note: str = "") -> IssuedInvite:
        if role not in ROLES or role == "owner" and by.role != "owner":
            raise OrgError("bad_role", "That role can't be offered by you.", 403 if role == "owner" else 422)
        if role == "admin" and by.role != "owner":
            raise OrgError("forbidden", "Only an owner can invite administrators.", 403)
        if not 0 < days <= MAX_INVITE_DAYS or not 1 <= max_uses <= MAX_INVITE_USES:
            raise OrgError("bad_invite", f"Choose 1 to {MAX_INVITE_DAYS} days and 1 to {MAX_INVITE_USES} uses.")
        code = generate_invite()
        invite = Invite(
            id=uuid.uuid4().hex, org_id=by.org_id, code_hash=self._hash(code), code_hint=code[-4:], role=role,
            department=clean_department(department), note=(note or "").strip()[:120], max_uses=max_uses,
            expires_at=datetime.now(UTC) + timedelta(days=days), created_by=by.user_id,
        )
        async with self._sm() as db:
            db.add(invite)
            await db.commit()
        return IssuedInvite(invite.id, code)

    @staticmethod
    def _invite_state(inv: Invite) -> str:
        if inv.revoked_at is not None:
            return "revoked"
        if _utc(inv.expires_at) <= datetime.now(UTC):
            return "expired"
        return "used_up" if inv.uses >= inv.max_uses else "active"

    async def list_invites(self, org_id: str) -> list[dict[str, Any]]:
        async with self._sm() as db:
            rows = (await db.scalars(select(Invite).where(Invite.org_id == org_id).order_by(Invite.created_at.desc()).limit(200))).all()
        return [{"id": i.id, "hint": "…" + i.code_hint, "role": i.role, "department": i.department, "note": i.note,
                 "uses": i.uses, "max_uses": i.max_uses, "expires_at": _utc(i.expires_at).isoformat(),
                 "created_at": _utc(i.created_at).isoformat(), "state": self._invite_state(i)} for i in rows]

    async def revoke_invite(self, org_id: str, invite_id: str) -> bool:
        async with self._sm() as db:
            res = await db.execute(update(Invite).where(Invite.id == invite_id, Invite.org_id == org_id, Invite.revoked_at.is_(None))
                                   .values(revoked_at=datetime.now(UTC)))
            await db.commit()
            return res.rowcount == 1

    async def find_invite(self, raw: str) -> Invite | None:
        """The invite for this code if it can still be used, else None."""
        code = normalize_invite(raw)
        if code is None:
            return None
        async with self._sm() as db:
            inv = await db.scalar(select(Invite).where(Invite.code_hash == self._hash(code)))
        return inv if inv is not None and self._invite_state(inv) == "active" else None

    async def begin_join(self, user_id: str, invite: Invite) -> None:
        """A guest entered a valid invite: remember it so completing registration applies its role. Nothing is used up yet."""
        async with self._sm() as db:
            await db.merge(Membership(user_id=user_id, org_id=invite.org_id, role=invite.role, department=invite.department,
                                      status="pending", invite_id=invite.id))
            await db.commit()

    # ---------------------------------------------------------------- joining

    async def activate(self, user_id: str) -> Principal:
        """Finish joining when registration succeeds. Raises OrgError('invite_used') if the invite ran out meanwhile."""
        async with self._lock, self._sm() as db:
            m = await db.get(Membership, user_id)
            if m is not None and m.status == "pending" and m.invite_id:
                res = await db.execute(update(Invite).where(
                    Invite.id == m.invite_id, Invite.revoked_at.is_(None), Invite.uses < Invite.max_uses,
                    Invite.expires_at > datetime.now(UTC)).values(uses=Invite.uses + 1))
                if res.rowcount != 1:
                    await db.rollback()
                    raise OrgError("invite_used", "That invite has already been used or has expired. Ask for a new one.", 409)
                m.status = "active"
            elif m is None:
                org = await self.default_org(db)
                role = await self._default_role(db, org.id, user_id)
                if role != "owner" and not self._settings.access_code_joins:
                    raise OrgError("invite_required", "This server only accepts invitations. Ask your administrator for an invite code.", 403)
                m = Membership(user_id=user_id, org_id=org.id, role=role)
                db.add(m)
            elif m.status == "pending":
                m.status = "active"
            await db.commit()
            self._forget(user_id)
            return Principal(user_id, m.org_id, m.role, m.department)

    # ---------------------------------------------------------------- members

    async def members(self, org_id: str) -> list[dict[str, Any]]:
        async with self._sm() as db:
            rows = (await db.execute(
                select(Membership, User, Account).join(User, User.id == Membership.user_id)
                .outerjoin(Account, Account.user_id == Membership.user_id)
                .where(Membership.org_id == org_id, Membership.status != "pending")
                .order_by(Membership.created_at))).all()
        return [{"user_id": m.user_id, "name": u.display_name, "email": a.email if a else None, "role": m.role,
                 "department": m.department, "status": m.status, "joined_at": _utc(m.created_at).isoformat(),
                 "last_login_at": _utc(a.last_login_at).isoformat() if a and a.last_login_at else None} for m, u, a in rows]

    async def update_member(self, by: Principal, target_id: str, *, role: str | None = None, department: str | None = None,
                            status: str | None = None) -> None:
        if role is not None and role not in ROLES:
            raise OrgError("bad_role", "Unknown role.")
        if status is not None and status not in ("active", "suspended"):
            raise OrgError("bad_status", "Status must be active or suspended.")
        async with self._lock, self._sm() as db:
            m = await db.get(Membership, target_id)
            if m is None or m.org_id != by.org_id or m.status == "pending":  # another organisation's person looks like no one
                raise OrgError("not_found", "No such member.", 404)
            if target_id == by.user_id and (role not in (None, m.role) or status == "suspended"):
                raise OrgError("self", "You can't change your own role or suspend yourself.", 409)
            if by.role != "owner" and (m.role in ADMIN_ROLES or role in ADMIN_ROLES):
                raise OrgError("forbidden", "Only an owner can manage administrators and owners.", 403)
            if m.role == "owner" and (role not in (None, "owner") or status == "suspended"):
                owners = await db.scalar(select(func.count()).select_from(Membership).where(
                    Membership.org_id == by.org_id, Membership.role == "owner", Membership.status == "active"))
                if owners <= 1:
                    raise OrgError("last_owner", "An organisation needs at least one active owner.", 409)
            if role is not None:
                m.role = role
            if department is not None:
                m.department = clean_department(department)
            if status is not None:
                m.status = status
            await db.commit()
        self._forget(target_id)
