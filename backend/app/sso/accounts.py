"""Deciding which of our users a verified provider sign-in belongs to.

In order:
1. an identity already linked (issuer + the provider's stable subject id, never the email);
2. an account with the same email, but only if *both* sides have proven that address. Without our own proof someone
   could have registered with another person's email and would receive their sign-in, so that case is refused with
   instructions to link from Settings after signing in with the key;
3. a new account, only for email domains the administrator listed;
otherwise nothing is created.
"""

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.models import Account, ExternalIdentity, Membership, User
from app.security.accounts import AccountError, AccountService, clean_email, generate_key
from app.security.orgs import OrgService, clean_department
from app.sso.oidc import Claims, OidcError, Provider, allowed_domains


@dataclass
class SignIn:
    user_id: str
    how: str  # "known" | "linked_by_email" | "created"


class SsoAccounts:
    def __init__(self, settings: Settings, sessionmaker: async_sessionmaker, accounts: AccountService, orgs: OrgService):
        self.settings, self._sm, self._accounts, self._orgs = settings, sessionmaker, accounts, orgs

    async def identities(self, user_id: str) -> list[ExternalIdentity]:
        async with self._sm() as db:
            return list((await db.scalars(select(ExternalIdentity).where(ExternalIdentity.user_id == user_id))).all())

    def _domain_allowed(self, provider: Provider, claims: Claims) -> bool:
        domains = allowed_domains(self.settings)
        mail_domain = claims.email.rpartition("@")[2]
        # For Google the Workspace domain claim must agree: a consumer account can carry any address.
        return bool(domains) and mail_domain in domains and claims.hosted_domain == mail_domain

    async def _add_identity(self, db, user_id: str, provider: Provider, claims: Claims) -> None:
        db.add(ExternalIdentity(user_id=user_id, provider=provider.id, issuer=claims.issuer, subject=claims.subject,
                                email=claims.email, last_login_at=datetime.now(UTC)))

    async def link(self, user_id: str, provider: Provider, claims: Claims) -> None:
        """The signed-in person adds this provider to their account (they have proven both)."""
        async with self._sm() as db:
            existing = await db.scalar(select(ExternalIdentity).where(
                ExternalIdentity.issuer == claims.issuer, ExternalIdentity.subject == claims.subject))
            if existing is not None:
                if existing.user_id != user_id:
                    raise OidcError("linked_elsewhere")
                return
            if await db.get(Account, user_id) is None:
                raise OidcError("no_account")
            await self._add_identity(db, user_id, provider, claims)
            acct = await db.get(Account, user_id)
            if claims.email_verified and acct.email == claims.email:
                acct.email_verified = True
            await db.commit()

    async def sign_in(self, provider: Provider, claims: Claims) -> SignIn:
        async with self._sm() as db:
            identity = await db.scalar(select(ExternalIdentity).where(
                ExternalIdentity.issuer == claims.issuer, ExternalIdentity.subject == claims.subject))
            if identity is not None:  # domain rules govern new accounts only; an existing link stays valid
                identity.last_login_at = datetime.now(UTC)
                identity.email = claims.email or identity.email
                await db.commit()
                return SignIn(identity.user_id, "known")

            if not claims.email or not claims.email_verified:
                raise OidcError("email_unverified")
            try:
                email = clean_email(claims.email)
            except AccountError:
                raise OidcError("email_unverified") from None
            acct = await db.scalar(select(Account).where(Account.email == email))
            if acct is not None:
                if not acct.email_verified:
                    raise OidcError("link_required")
                await self._add_identity(db, acct.user_id, provider, claims)
                await db.commit()
                return SignIn(acct.user_id, "linked_by_email")

        if not self._domain_allowed(provider, claims):
            raise OidcError("not_invited")
        return SignIn(await self._create(provider, claims, email), "created")

    async def _create(self, provider: Provider, claims: Claims, email: str) -> str:
        async with self._sm() as db:
            user = User(display_name=claims.name or email.partition("@")[0])
            db.add(user)
            await db.flush()
            # No key has been issued: the stored hash is of a random one nobody has. "Lost your key?" can send one.
            db.add(Account(user_id=user.id, email=email, key_hash=self._accounts.hash_key(generate_key() + secrets.token_hex(8)),
                           has_photo=False, email_verified=True))
            await self._add_identity(db, user.id, provider, claims)
            try:
                await db.commit()
            except IntegrityError:  # two first sign-ins at once
                raise OidcError("expired") from None
            user_id = user.id
        who = await self._orgs.principal(user_id)  # owner if first, otherwise member
        if department := self._department(claims):
            async with self._sm() as db:
                m = await db.get(Membership, who.user_id)
                m.department = department
                await db.commit()
        return user_id

    def _department(self, claims: Claims) -> str:
        """Department from a mapped group. Groups never grant a role: that stays an administrator's decision."""
        for pair in self.settings.oidc_group_departments.split(","):
            group, _, department = pair.partition(":")
            if group.strip() and group.strip() in claims.groups:
                return clean_department(department)
        return ""

    async def unlink(self, user_id: str, provider_id: str) -> bool:
        async with self._sm() as db:
            res = await db.execute(delete(ExternalIdentity).where(
                ExternalIdentity.user_id == user_id, ExternalIdentity.provider == provider_id))
            await db.commit()
            return res.rowcount > 0
