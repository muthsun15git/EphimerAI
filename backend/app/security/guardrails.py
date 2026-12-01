"""Action approval gates (HITL), rate/budget limiters and the audit trail.

Every tool call the agent makes goes through `Guardrails.run_tool`, which
enforces, in order:

1. Default-deny: only tools registered with a `ToolPolicy` may run, and only
   if their scope is enabled for the session (sandboxed permission boundary).
2. Session budget: deterministic token / USD ceilings.
3. Rate limit on mutating actions per user.
4. Human-in-the-loop: mutating tools emit `approval_required` over the
   WebSocket and block until the user approves, rejects, or it times out.
5. Audit: the attempt, decision and outcome are written to `audit_log`.
"""

import asyncio
import re
import time
import uuid
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import AuditLog

Emit = Callable[[dict[str, Any]], Awaitable[None]]


class Decision(StrEnum):
    AUTO = "auto"
    APPROVED = "approved"
    REJECTED = "rejected"
    TIMEOUT = "timeout"
    DENIED = "denied"


class GuardrailError(Exception):
    """Base class: the message is safe to show to the user and the LLM."""


class ActionDenied(GuardrailError):
    def __init__(self, message: str, decision: Decision = Decision.DENIED):
        super().__init__(message)
        self.decision = decision


class BudgetExceeded(GuardrailError):
    pass


@dataclass(frozen=True)
class ToolPolicy:
    name: str
    scope: str  # e.g. "email", "social", "erp", "media"
    mutating: bool = False
    # Human-readable verb for approval cards, e.g. "Send email".
    label: str = ""


# ---------------------------------------------------------------- budgets


@dataclass
class SessionBudget:
    token_limit: int
    cost_limit_usd: float
    tokens_used: int = 0
    cost_used_usd: float = 0.0

    def ensure_available(self) -> None:
        if self.tokens_used >= self.token_limit:
            raise BudgetExceeded(f"Session token budget of {self.token_limit:,} tokens is used up.")
        if self.cost_used_usd >= self.cost_limit_usd:
            raise BudgetExceeded(f"Session cost budget of ${self.cost_limit_usd:.2f} is used up.")

    def charge(self, tokens: int = 0, cost_usd: float = 0.0) -> None:
        self.tokens_used += max(tokens, 0)
        self.cost_used_usd += max(cost_usd, 0.0)

    def snapshot(self) -> dict[str, Any]:
        return {
            "tokens_used": self.tokens_used,
            "token_limit": self.token_limit,
            "cost_used_usd": round(self.cost_used_usd, 4),
            "cost_limit_usd": self.cost_limit_usd,
        }


class RateLimiter:
    """In-memory sliding-window limiter keyed by arbitrary strings."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        hits = self._hits[key]
        while hits and now - hits[0] > window_seconds:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True


# ---------------------------------------------------------------- approvals


@dataclass
class PendingApproval:
    id: str
    user_id: str
    session_id: str
    action: str
    label: str
    summary: str
    params: dict[str, Any]
    expires_at: datetime
    future: asyncio.Future = field(repr=False)

    def event(self) -> dict[str, Any]:
        return {
            "type": "approval_required",
            "approval_id": self.id,
            "action": self.action,
            "label": self.label,
            "summary": self.summary,
            "params": self.params,
            "expires_at": self.expires_at.isoformat(),
        }


class ApprovalGate:
    def __init__(self, timeout_seconds: float):
        self.timeout_seconds = timeout_seconds
        self._pending: dict[str, PendingApproval] = {}

    async def request(
        self,
        *,
        user_id: str,
        session_id: str,
        action: str,
        label: str,
        summary: str,
        params: dict[str, Any],
        emit: Emit,
    ) -> tuple[Decision, dict[str, Any]]:
        pending = PendingApproval(
            id=uuid.uuid4().hex,
            user_id=user_id,
            session_id=session_id,
            action=action,
            label=label,
            summary=summary,
            params=params,
            expires_at=datetime.now(UTC) + timedelta(seconds=self.timeout_seconds),
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending[pending.id] = pending
        try:
            # If this socket is gone the card is re-sent when any device reconnects.
            await _safe_emit(emit, pending.event())
            return await asyncio.wait_for(pending.future, self.timeout_seconds)
        except TimeoutError:
            await _safe_emit(emit, {"type": "approval_expired", "approval_id": pending.id})
            return Decision.TIMEOUT, params
        except asyncio.CancelledError:
            # The turn was interrupted: withdraw the card from every device.
            await _safe_emit(emit, {"type": "approval_expired", "approval_id": pending.id})
            raise
        finally:
            self._pending.pop(pending.id, None)

    def resolve(
        self,
        approval_id: str,
        user_id: str,
        approved: bool,
        edited_params: dict[str, Any] | None = None,
    ) -> bool:
        """Resolve a pending approval. Only the owning user may resolve it.

        `edited_params` lets the user tweak values on the card (e.g. fix an
        email body) but may only change keys the agent originally proposed.
        """
        pending = self._pending.get(approval_id)
        if pending is None or pending.user_id != user_id or pending.future.done():
            return False
        params = pending.params
        if approved and edited_params:
            params = {**params, **{k: v for k, v in edited_params.items() if k in params}}
        pending.future.set_result((Decision.APPROVED if approved else Decision.REJECTED, params))
        return True

    def pending_for_user(self, user_id: str) -> list[PendingApproval]:
        """Used to re-send open approval cards when a device (re)connects."""
        return [p for p in self._pending.values() if p.user_id == user_id and not p.future.done()]


# ---------------------------------------------------------------- facade


@dataclass
class ActionContext:
    user_id: str
    session_id: str
    budget: SessionBudget
    emit: Emit
    enabled_scopes: set[str]


class Guardrails:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        *,
        approval_timeout_seconds: float,
        mutating_actions_per_hour: int,
    ):
        self._sessionmaker = sessionmaker
        self.gate = ApprovalGate(approval_timeout_seconds)
        self.rate_limiter = RateLimiter()
        self.mutating_actions_per_hour = mutating_actions_per_hour
        self._policies: dict[str, ToolPolicy] = {}

    def register(self, *policies: ToolPolicy) -> None:
        for policy in policies:
            self._policies[policy.name] = policy

    def policy(self, tool: str) -> ToolPolicy | None:
        return self._policies.get(tool)

    async def run_tool(
        self,
        ctx: ActionContext,
        tool: str,
        params: dict[str, Any],
        execute: Callable[[dict[str, Any]], Awaitable[Any]],
        summary: str = "",
    ) -> Any:
        policy = self._policies.get(tool)
        if policy is None:
            await self._deny(ctx, tool, params, f"Tool '{tool}' is not permitted.")
        if policy.scope not in ctx.enabled_scopes:
            await self._deny(ctx, tool, params, f"The {policy.scope} connector is not connected.")
        try:
            ctx.budget.ensure_available()
        except BudgetExceeded as exc:
            await self.audit(ctx, tool, Decision.DENIED, "skipped", params, str(exc))
            raise

        decision = Decision.AUTO
        if policy.mutating:
            key = f"{ctx.user_id}:mutating"
            if not self.rate_limiter.allow(key, self.mutating_actions_per_hour, 3600):
                await self._deny(
                    ctx, tool, params,
                    f"Rate limit reached ({self.mutating_actions_per_hour} actions per hour).",
                )
            decision, params = await self.gate.request(
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                action=tool,
                label=policy.label or tool,
                summary=summary,
                params=params,
                emit=ctx.emit,
            )
            if decision is not Decision.APPROVED:
                reason = "The user rejected this action." if decision is Decision.REJECTED else (
                    "The approval request expired before the user responded."
                )
                await self.audit(ctx, tool, decision, "skipped", params, reason)
                raise ActionDenied(reason, decision)

        try:
            result = await execute(params)
        except Exception as exc:
            await self.audit(ctx, tool, decision, "error", params, f"{type(exc).__name__}: {exc}")
            raise
        await self.audit(ctx, tool, decision, "ok", params)
        return result

    async def _deny(self, ctx: ActionContext, tool: str, params: dict[str, Any], reason: str):
        await self.audit(ctx, tool, Decision.DENIED, "skipped", params, reason)
        raise ActionDenied(reason)

    async def audit(
        self,
        ctx: ActionContext,
        action: str,
        decision: Decision,
        status: str,
        params: dict[str, Any] | None = None,
        detail: str | None = None,
        *,
        tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        async with self._sessionmaker() as db:
            db.add(
                AuditLog(
                    user_id=ctx.user_id,
                    session_id=ctx.session_id,
                    action=action,
                    decision=decision.value,
                    status=status,
                    params=redact(params or {}),
                    detail=detail,
                    tokens=tokens,
                    cost_usd=cost_usd,
                )
            )
            await db.commit()


# ---------------------------------------------------------------- helpers

_SECRET_KEY_RE = re.compile(r"pass(word)?|secret|token|api[_-]?key|authorization|cookie", re.I)
_MAX_AUDIT_STR = 2000


def redact(value: Any, key: str = "") -> Any:
    """Mask secret-looking fields and truncate long strings before auditing."""
    if key and _SECRET_KEY_RE.search(key):
        return "***"
    if isinstance(value, dict):
        return {k: redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value[:100]]
    if isinstance(value, str) and len(value) > _MAX_AUDIT_STR:
        return value[:_MAX_AUDIT_STR] + f"... [{len(value) - _MAX_AUDIT_STR} chars truncated]"
    return value


async def _safe_emit(emit: Emit, event: dict[str, Any]) -> None:
    try:
        await emit(event)
    except Exception:  # the socket may already be gone; the timeout still stands
        pass
