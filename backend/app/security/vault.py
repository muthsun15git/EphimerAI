"""Encrypted per-user credential & OAuth token storage.

Secrets are JSON dicts encrypted with Fernet (AES-128-CBC + HMAC-SHA256).
VAULT_KEY may contain several comma-separated keys: the first encrypts, all
decrypt, and `rotate()` re-encrypts every row with the first key.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Credential


class VaultError(RuntimeError):
    pass


@dataclass(frozen=True)
class CredentialInfo:
    """Non-secret view of a stored credential, safe to return to the UI."""

    kind: str
    name: str
    meta: dict[str, Any]
    updated_at: datetime


class Vault:
    def __init__(self, keys: str):
        parts = [k.strip() for k in keys.split(",") if k.strip()]
        if not parts:
            raise VaultError("VAULT_KEY is not set. Run setup.sh / setup.bat to generate one.")
        try:
            self._fernet = MultiFernet([Fernet(k.encode()) for k in parts])
        except ValueError as exc:
            raise VaultError("VAULT_KEY is not a valid Fernet key (32 url-safe base64 bytes).") from exc
        # Metadata is updated read-modify-write by several callers at once (the Test button, background sync,
        # token refresh). Without serialising them, the slower commit silently overwrites the other's change.
        self._write_lock = asyncio.Lock()

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    # ---- raw crypto ----
    def encrypt(self, secret: dict[str, Any]) -> str:
        return self._fernet.encrypt(json.dumps(secret, separators=(",", ":")).encode()).decode()

    def decrypt(self, token: str) -> dict[str, Any]:
        try:
            return json.loads(self._fernet.decrypt(token.encode()))
        except InvalidToken as exc:
            raise VaultError("Stored credential cannot be decrypted with the current VAULT_KEY.") from exc

    # ---- storage ----
    async def put(
        self,
        db: AsyncSession,
        user_id: str,
        kind: str,
        name: str,
        secret: dict[str, Any],
        meta: dict[str, Any] | None = None,
    ) -> None:
        async with self._write_lock:
            row = await self._row(db, user_id, kind, name)
            if row is None:
                row = Credential(user_id=user_id, kind=kind, name=name)
                db.add(row)
            row.ciphertext = self.encrypt(secret)
            if meta is not None:
                row.meta = meta
            await db.commit()

    async def update_meta(self, db: AsyncSession, user_id: str, kind: str, name: str, **meta: Any) -> None:
        async with self._write_lock:
            row = await self._row(db, user_id, kind, name)
            if row is None:
                raise VaultError(f"No credential {kind}/{name}")
            row.meta = {**(row.meta or {}), **meta}
            await db.commit()

    async def get(self, db: AsyncSession, user_id: str, kind: str, name: str) -> dict[str, Any] | None:
        row = await self._row(db, user_id, kind, name)
        return self.decrypt(row.ciphertext) if row else None

    async def info(self, db: AsyncSession, user_id: str, kind: str | None = None) -> list[CredentialInfo]:
        stmt = select(Credential).where(Credential.user_id == user_id)
        if kind:
            stmt = stmt.where(Credential.kind == kind)
        rows = (await db.scalars(stmt.order_by(Credential.kind, Credential.name))).all()
        return [CredentialInfo(r.kind, r.name, dict(r.meta or {}), r.updated_at) for r in rows]

    async def delete(self, db: AsyncSession, user_id: str, kind: str, name: str) -> bool:
        result = await db.execute(
            delete(Credential).where(
                Credential.user_id == user_id, Credential.kind == kind, Credential.name == name
            )
        )
        await db.commit()
        return result.rowcount > 0

    async def rotate(self, db: AsyncSession) -> int:
        rows = (await db.scalars(select(Credential))).all()
        for row in rows:
            row.ciphertext = self._fernet.rotate(row.ciphertext.encode()).decode()
        await db.commit()
        return len(rows)

    @staticmethod
    async def _row(db: AsyncSession, user_id: str, kind: str, name: str) -> Credential | None:
        return await db.scalar(
            select(Credential).where(
                Credential.user_id == user_id, Credential.kind == kind, Credential.name == name
            )
        )
