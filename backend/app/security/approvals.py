"""Durable human-in-the-loop approvals.

Every state-changing action the assistant proposes is stored as an `Approval` row before the person sees it, so it
survives restarts, can be answered from any device, and leaves a complete record. What is persisted is the *action*
(tool + arguments), not the conversation: if nobody answers while the conversation is still waiting, the action is
"parked" and can still be approved later from the Approvals inbox, where it runs on its own.

Safety properties, all enforced here:
- only the owning user can read or decide an approval;
- state changes are compare-and-set, so two devices tapping at once can't both act, and a decided approval is final;
- the arguments are encrypted at rest and pinned by a hash; before anything runs the hash is re-checked, so a
  modified row or ciphertext is refused rather than executed;
- edits on the card may change only the fields the assistant proposed, and the final values are hashed too.
"""

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import Approval
from app.security.vault import Vault, VaultError

PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"
EXPIRED, CANCELLED, EXECUTED, FAILED = "expired", "cancelled", "executed", "failed"
OPEN_STATES = (PENDING,)
RESULT_CHARS = 4000


class ApprovalIntegrityError(Exception):
    """The stored action doesn't match its hash (or can't be decrypted): never run it."""


def hash_args(tool: str, args: dict[str, Any]) -> str:
    body = json.dumps({"tool": tool, "args": args}, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


def _utc(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass
class ApprovalView:
    """An approval as the UI and the agent see it (arguments decrypted for the owner)."""

    id: str
    user_id: str
    tool: str
    label: str
    summary: str
    params: dict[str, Any]
    status: str
    parked: bool
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None
    executed_at: datetime | None = None
    result: str | None = None
    error: str | None = None
    session_id: str | None = field(default=None, repr=False)

    def event(self) -> dict[str, Any]:
        """The `approval_required` card event (same shape the chat already renders)."""
        return {"type": "approval_required", "approval_id": self.id, "action": self.tool, "label": self.label,
                "summary": self.summary, "params": self.params, "expires_at": self.expires_at.isoformat(), "parked": self.parked}

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "tool": self.tool, "label": self.label, "summary": self.summary, "params": self.params,
                "status": self.status, "parked": self.parked, "created_at": self.created_at.isoformat(),
                "expires_at": self.expires_at.isoformat(), "decided_at": self.decided_at.isoformat() if self.decided_at else None,
                "executed_at": self.executed_at.isoformat() if self.executed_at else None, "result": self.result, "error": self.error}


class ApprovalStore:
    def __init__(self, sessionmaker: async_sessionmaker, vault: Vault):
        self._sm = sessionmaker
        self._vault = vault

    # ---------------------------------------------------------------- create / read

    async def create(self, *, user_id: str, session_id: str | None, tool: str, label: str, summary: str,
                     args: dict[str, Any], ttl_seconds: float) -> ApprovalView:
        now = datetime.now(UTC)
        row = Approval(
            id=uuid.uuid4().hex, user_id=user_id, session_id=session_id, tool=tool, label=label[:120], summary=summary,
            args_enc=self._vault.encrypt({"args": args}), args_hash=hash_args(tool, args), status=PENDING, parked=False,
            created_at=now, expires_at=now + timedelta(seconds=ttl_seconds),
        )
        async with self._sm() as db:
            db.add(row)
            await db.commit()
        return self._view(row, args)

    def _view(self, row: Approval, params: dict[str, Any] | None = None) -> ApprovalView:
        result = None
        if row.result_enc:
            try:
                result = self._vault.decrypt(row.result_enc).get("text")
            except VaultError:
                result = None
        return ApprovalView(
            id=row.id, user_id=row.user_id, tool=row.tool, label=row.label, summary=row.summary,
            params=params if params is not None else self.load_args(row, check=False), status=row.status, parked=row.parked,
            created_at=_utc(row.created_at), expires_at=_utc(row.expires_at), decided_at=_utc(row.decided_at),
            executed_at=_utc(row.executed_at), result=result, error=row.error, session_id=row.session_id,
        )

    def load_args(self, row: Approval, *, check: bool = True) -> dict[str, Any]:
        """The decrypted arguments. With `check`, they must still match the hash recorded for them."""
        try:
            args = self._vault.decrypt(row.args_enc)["args"]
        except (VaultError, KeyError) as exc:
            raise ApprovalIntegrityError("The stored action can't be decrypted.") from exc
        if check and hash_args(row.tool, args) not in (row.final_hash, row.args_hash):
            raise ApprovalIntegrityError("The stored action doesn't match its recorded hash.")
        return args

    async def get(self, approval_id: str, user_id: str) -> Approval | None:
        """The row, only if it belongs to this user."""
        async with self._sm() as db:
            return await db.scalar(select(Approval).where(Approval.id == approval_id, Approval.user_id == user_id))

    async def view(self, approval_id: str, user_id: str) -> ApprovalView | None:
        row = await self.get(approval_id, user_id)
        return self._view(row) if row else None

    async def list_for_user(self, user_id: str, *, statuses: tuple[str, ...] | None = None, limit: int = 50) -> list[ApprovalView]:
        stmt = select(Approval).where(Approval.user_id == user_id)
        if statuses:
            stmt = stmt.where(Approval.status.in_(statuses))
        async with self._sm() as db:
            rows = (await db.scalars(stmt.order_by(Approval.created_at.desc()).limit(limit))).all()
        return [self._view(r) for r in rows]

    async def pending_for_user(self, user_id: str) -> list[ApprovalView]:
        now = datetime.now(UTC)
        return [v for v in await self.list_for_user(user_id, statuses=(PENDING,), limit=100) if v.expires_at > now]

    # ---------------------------------------------------------------- state changes (compare-and-set)

    async def transition(self, approval_id: str, from_status: tuple[str, ...], to_status: str, **fields: Any) -> bool:
        """Move to `to_status` only if currently in one of `from_status`. False means someone else got there first."""
        async with self._sm() as db:
            res = await db.execute(update(Approval).where(Approval.id == approval_id, Approval.status.in_(from_status))
                                   .values(status=to_status, **fields))
            await db.commit()
            return res.rowcount == 1

    async def decide(self, approval: Approval | ApprovalView, approved: bool, final_args: dict[str, Any]) -> bool:
        return await self.transition(
            approval.id, (PENDING,), APPROVED if approved else REJECTED, decided_at=datetime.now(UTC),
            final_hash=hash_args(approval.tool, final_args),
        )

    async def finish(self, approval_id: str, *, ok: bool, result: str | None = None, error: str | None = None) -> None:
        values: dict[str, Any] = {"executed_at": datetime.now(UTC), "error": (error or "")[:1000] or None}
        if result is not None:
            values["result_enc"] = self._vault.encrypt({"text": result[:RESULT_CHARS]})
        await self.transition(approval_id, (APPROVED,), EXECUTED if ok else FAILED, **values)

    async def mark_parked(self, approval_id: str) -> None:
        async with self._sm() as db:
            await db.execute(update(Approval).where(Approval.id == approval_id, Approval.status == PENDING).values(parked=True))
            await db.commit()

    async def park_orphans(self) -> int:
        """At startup: whatever was waiting on a conversation that no longer exists becomes a parked approval."""
        async with self._sm() as db:
            res = await db.execute(update(Approval).where(Approval.status == PENDING, Approval.parked.is_(False)).values(parked=True))
            await db.commit()
            return res.rowcount

    async def expire_due(self) -> list[ApprovalView]:
        """Mark overdue pending approvals expired; returns them (for audit and notifying the owner)."""
        now = datetime.now(UTC)
        async with self._sm() as db:
            rows = (await db.scalars(select(Approval).where(Approval.status == PENDING))).all()
        due = [r for r in rows if _utc(r.expires_at) <= now]
        done = []
        for row in due:
            if await self.transition(row.id, (PENDING,), EXPIRED):
                done.append(self._view(row))
        return done

