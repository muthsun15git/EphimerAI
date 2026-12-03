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
import logging
import os
import re
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.security.approvals import (
    CANCELLED,
    EXECUTED,
    EXPIRED,
    FAILED,
    PENDING,
    REJECTED,
    ApprovalIntegrityError,
    ApprovalStore,
    ApprovalView,
)
from app.policy.engine import Effect, Verdict
from app.security.audit import AuditTrail
from app.security.vault import Vault

log = logging.getLogger(__name__)
Emit = Callable[[dict[str, Any]], Awaitable[None]]


EGRESS_SCOPES = frozenset({"media"})  # tools whose input goes to an outside generation service
_STRICT = {Effect.ALLOW: 0, Effect.REQUIRE_APPROVAL: 1, Effect.DENY: 2}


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
    # Other tools whose rules also apply: whoever may not use those may not use this either (e.g. scheduling a post).
    also_requires: tuple[str, ...] = ()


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
class _Live:
    """A conversation currently waiting on this approval."""

    id: str
    user_id: str
    params: dict[str, Any]
    future: asyncio.Future = field(repr=False)


class ApprovalGate:
    """Asks the person, and waits while the conversation is open. The record itself lives in the ApprovalStore."""

    def __init__(self, store: ApprovalStore, timeout_seconds: float, ttl_seconds: float):
        self.store = store
        self.timeout_seconds = timeout_seconds
        self.ttl_seconds = max(ttl_seconds, timeout_seconds)
        self._live: dict[str, _Live] = {}

    async def request(
        self, *, user_id: str, session_id: str, action: str, label: str, summary: str, params: dict[str, Any], emit: Emit,
    ) -> tuple[Decision, dict[str, Any], ApprovalView]:
        view = await self.store.create(user_id=user_id, session_id=session_id, tool=action, label=label, summary=summary,
                                       args=params, ttl_seconds=self.ttl_seconds)
        live = _Live(view.id, user_id, params, asyncio.get_running_loop().create_future())
        self._live[view.id] = live
        try:
            # If this socket is gone the card is re-sent when any device reconnects.
            await _safe_emit(emit, view.event())
            decision, final = await asyncio.wait_for(live.future, self.timeout_seconds)
            return decision, final, view
        except TimeoutError:
            if self.ttl_seconds > self.timeout_seconds:
                # Nobody answered while the conversation was waiting. The action is kept (parked) in the Approvals
                # inbox, where it can still be approved until it expires; the conversation just moves on.
                await self.store.mark_parked(view.id)
                await _safe_emit(emit, {"type": "approval_parked", "approval_id": view.id, "expires_at": view.expires_at.isoformat()})
            else:
                await self.store.transition(view.id, (PENDING,), EXPIRED)
                await _safe_emit(emit, {"type": "approval_expired", "approval_id": view.id})
            return Decision.TIMEOUT, params, view
        except asyncio.CancelledError:
            # The turn was interrupted: the person changed their mind, so withdraw it everywhere.
            await self.store.transition(view.id, (PENDING,), CANCELLED)
            await _safe_emit(emit, {"type": "approval_expired", "approval_id": view.id})
            raise
        finally:
            self._live.pop(view.id, None)

    def is_live(self, approval_id: str) -> bool:
        return approval_id in self._live

    @staticmethod
    def merge_edits(original: dict[str, Any], edited: dict[str, Any] | None) -> dict[str, Any]:
        """Edits on the card may change only the keys the assistant originally proposed."""
        if not edited:
            return original
        return {**original, **{k: v for k, v in edited.items() if k in original}}

    async def resolve(self, approval_id: str, user_id: str, approved: bool, edited_params: dict[str, Any] | None = None) -> bool:
        """Answer an approval the conversation is still waiting on. Only the owner may; False if it isn't live."""
        live = self._live.get(approval_id)
        if live is None or live.user_id != user_id or live.future.done():
            return False
        params = self.merge_edits(live.params, edited_params) if approved else live.params
        row = await self.store.get(approval_id, user_id)
        if row is None or not await self.store.decide(row, approved, params):
            return False  # another device answered first
        live.future.set_result((Decision.APPROVED if approved else Decision.REJECTED, params))
        return True

    async def pending_for_user(self, user_id: str) -> list[ApprovalView]:
        """Open approvals (live or parked), used to re-send their cards when a device (re)connects."""
        return await self.store.pending_for_user(user_id)


# ---------------------------------------------------------------- facade


@dataclass
class ActionContext:
    user_id: str
    session_id: str
    budget: SessionBudget
    emit: Emit
    enabled_scopes: set[str]
    principal: Any = None  # app.policy.Principal; None means no organisation rules apply (tests, background jobs)
    actions_per_hour: int | None = None  # this person's limit; the server-wide setting when unset
    skill: Any = None  # the active role pack: may narrow the tools, never widen them
    sovereign: Any = None  # the conversation (data sensitivity): restricted data may not go to outside services


# Runs an approved action with no conversation attached: (user_id, tool, arguments) -> result text.
ParkedExecutor = Callable[[str, str, dict[str, Any]], Awaitable[Any]]


class Guardrails:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        *,
        approval_timeout_seconds: float,
        mutating_actions_per_hour: int,
        approval_ttl_seconds: float = 900,
        vault: Vault | None = None,
        trail: AuditTrail | None = None,
        orgs: Any = None,
    ):
        self._sessionmaker = sessionmaker
        # Without a vault (tests) approvals are still stored, encrypted with a key that lives only for this process.
        self.store = ApprovalStore(sessionmaker, vault or Vault(Vault.generate_key()))
        self.gate = ApprovalGate(self.store, approval_timeout_seconds, approval_ttl_seconds)
        self.trail = trail or AuditTrail(sessionmaker, os.urandom(32))
        self.rate_limiter = RateLimiter()
        self.orgs = orgs  # OrgService: organisation rules (who may use what, per-role limits)
        self.mutating_actions_per_hour = mutating_actions_per_hour
        self._policies: dict[str, ToolPolicy] = {}
        self.executor: ParkedExecutor | None = None  # set by the app: runs approved parked actions
        self.notify: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None  # (user_id, event) -> every device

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

        if ctx.sovereign is not None and policy.scope in EGRESS_SCOPES and await ctx.sovereign.level_for_call(policy.scope) == "restricted":
            await self._deny(ctx, tool, params, "This conversation holds restricted data, which can't be sent to an outside image or video service.")
        verdict = await self._org_verdict(ctx.principal, policy)
        if ctx.skill is not None:
            by_role = ctx.skill.check(tool, policy.scope)
            if _STRICT[by_role.effect] > _STRICT[verdict.effect]:
                verdict = by_role
        if not verdict.allowed:
            await self._deny(ctx, tool, params, verdict.reason)

        for name in policy.also_requires:
            other = self._policies.get(name) or ToolPolicy(name, scope=policy.scope)
            needed = await self._org_verdict(ctx.principal, other)
            if ctx.skill is not None and not ctx.skill.check(other.name, other.scope).allowed:
                needed = ctx.skill.check(other.name, other.scope)
            if not needed.allowed:
                await self._deny(ctx, tool, params, needed.reason)

        decision = Decision.AUTO
        approval_id: str | None = None
        limit = ctx.actions_per_hour if ctx.actions_per_hour is not None else self.mutating_actions_per_hour
        if policy.mutating or verdict.effect is Effect.REQUIRE_APPROVAL:
            key = f"{ctx.user_id}:mutating"
            if not self.rate_limiter.allow(key, limit, 3600):
                await self._deny(ctx, tool, params, f"Rate limit reached ({limit} actions per hour).")
            decision, params, view = await self.gate.request(
                user_id=ctx.user_id,
                session_id=ctx.session_id,
                action=tool,
                label=policy.label or tool,
                summary=summary,
                params=params,
                emit=ctx.emit,
            )
            approval_id = view.id
            if decision is not Decision.APPROVED:
                if decision is Decision.REJECTED:
                    reason, status = "The user rejected this action.", "skipped"
                elif self.gate.ttl_seconds > self.gate.timeout_seconds:
                    until = view.expires_at.astimezone().strftime("%H:%M")
                    reason, status = (
                        "The user hasn't answered yet. The action is saved in their Approvals inbox and will run only if "
                        f"they approve it there before {until}. Do not retry or ask again; just tell them briefly.", "parked")
                else:
                    reason, status = "The approval request expired before the user responded.", "expired"
                await self.audit(ctx, tool, decision, status, params, reason, approval_id=approval_id)
                raise ActionDenied(reason, decision)

        try:
            result = await execute(params)
        except Exception as exc:
            await self.audit(ctx, tool, decision, "error", params, f"{type(exc).__name__}: {exc}", approval_id=approval_id)
            if approval_id:
                await self.store.finish(approval_id, ok=False, error=f"{type(exc).__name__}: {exc}")
            raise
        await self.audit(ctx, tool, decision, "ok", params, approval_id=approval_id)
        if approval_id:
            await self.store.finish(approval_id, ok=True, result=str(result))
        return result

    async def _org_verdict(self, principal: Any, policy: ToolPolicy) -> Verdict:
        """The organisation's rule for this person and tool (everything is allowed when no organisation applies)."""
        if principal is None or self.orgs is None:
            return Verdict(Effect.ALLOW)
        return await self.orgs.check(principal, policy.name, policy.scope)

    async def decide_parked(self, approval_id: str, user_id: str, approved: bool,
                            edited_params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Answer an approval whose conversation is no longer waiting (parked, or left over from a restart).

        Approving runs the action right now with the person's own credentials; rejecting just closes it. Every path
        writes to the audit trail and notifies the person's devices.
        """
        if self.gate.is_live(approval_id):  # a conversation is still waiting: it handles the answer
            ok = await self.gate.resolve(approval_id, user_id, approved, edited_params)
            return {"ok": ok, "status": ("approved" if approved else "rejected") if ok else "unavailable"}
        row = await self.store.get(approval_id, user_id)
        if row is None:
            return {"ok": False, "error": "not_found", "message": "That approval wasn't found."}
        if row.status != PENDING:
            return {"ok": False, "error": "already_decided", "message": f"This approval is already {row.status}."}
        if row.expires_at.replace(tzinfo=row.expires_at.tzinfo or UTC) <= datetime.now(UTC):
            if await self.store.transition(row.id, (PENDING,), EXPIRED):
                await self._audit_for(user_id, row.session_id, row.tool, Decision.TIMEOUT, "expired", None, "Expired before it was answered.", row.id)
            return {"ok": False, "error": "expired", "message": "This approval has expired."}
        try:
            args = self.store.load_args(row)
        except ApprovalIntegrityError as exc:
            await self.store.transition(row.id, (PENDING,), FAILED, error=str(exc), decided_at=datetime.now(UTC))
            await self._audit_for(user_id, row.session_id, row.tool, Decision.DENIED, "skipped", None, f"Integrity check failed: {exc}", row.id)
            return {"ok": False, "error": "integrity", "message": "This approval was modified and can't be run."}

        params = self.gate.merge_edits(args, edited_params) if approved else args
        if not await self.store.decide(row, approved, params):
            return {"ok": False, "error": "already_decided", "message": "Someone else just answered this approval."}
        if not approved:
            await self._audit_for(user_id, row.session_id, row.tool, Decision.REJECTED, "skipped", params, "Rejected from the Approvals inbox.", row.id)
            await self._tell(user_id, {"type": "approval_update", "approval_id": row.id, "status": REJECTED})
            return {"ok": True, "status": REJECTED}

        policy = self._policies.get(row.tool)
        problem = None
        limit = self.mutating_actions_per_hour
        if policy is not None and self.orgs is not None:  # the rules may have changed since the action was proposed
            who = await self.orgs.principal(user_id)
            verdict = await self._org_verdict(who, policy)
            limit = (await self.orgs.limits(who)).actions_per_hour
            if await self.orgs.is_suspended(user_id):
                problem = "Your access has been suspended."
            elif not verdict.allowed:
                problem = verdict.reason
        if problem is not None:
            pass
        elif policy is None or self.executor is None:
            problem = f"'{row.tool}' can't be run right now."
        elif not self.rate_limiter.allow(f"{user_id}:mutating", limit, 3600):
            problem = f"Rate limit reached ({limit} actions per hour)."
        result: Any = None
        if problem is None:
            try:
                result = await self.executor(user_id, row.tool, params)
            except ActionDenied as exc:
                problem = str(exc)
            except GuardrailError as exc:
                problem = str(exc)
            except Exception as exc:
                problem = f"{type(exc).__name__}: {exc}"
        if problem is not None:
            await self.store.finish(row.id, ok=False, error=problem)
            await self._audit_for(user_id, row.session_id, row.tool, Decision.APPROVED, "error", params, problem, row.id)
            await self._tell(user_id, {"type": "approval_update", "approval_id": row.id, "status": FAILED, "error": problem})
            return {"ok": True, "status": FAILED, "error": problem}
        await self.store.finish(row.id, ok=True, result=str(result))
        await self._audit_for(user_id, row.session_id, row.tool, Decision.APPROVED, "ok", params, "Approved from the Approvals inbox.", row.id)
        await self._tell(user_id, {"type": "approval_update", "approval_id": row.id, "status": EXECUTED, "result": str(result)[:500]})
        return {"ok": True, "status": EXECUTED, "result": str(result)[:500]}

    async def sweep(self) -> int:
        """Close approvals that ran out of time (run periodically). Returns how many."""
        expired = await self.store.expire_due()
        for v in expired:
            await self._audit_for(v.user_id, v.session_id, v.tool, Decision.TIMEOUT, "expired", None, "Expired before it was answered.", v.id)
            await self._tell(v.user_id, {"type": "approval_expired", "approval_id": v.id})
        return len(expired)

    async def startup(self) -> None:
        """Run once at startup: seal the older audit entries, and park approvals left by the previous run."""
        await self.trail.seal_legacy()
        parked = await self.store.park_orphans()
        if parked:
            log.info("%d approval(s) from before the restart are waiting in the Approvals inbox", parked)
        await self.sweep()

    async def _tell(self, user_id: str, event: dict[str, Any]) -> None:
        if self.notify is not None:
            await _safe_notify(self.notify, user_id, event)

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
        approval_id: str | None = None,
    ) -> None:
        await self._audit_for(ctx.user_id, ctx.session_id, action, decision, status, params, detail, approval_id,
                              tokens=tokens, cost_usd=cost_usd)

    async def _audit_for(self, user_id: str, session_id: str | None, action: str, decision: Decision, status: str,
                         params: dict[str, Any] | None, detail: str | None, approval_id: str | None = None, *,
                         tokens: int = 0, cost_usd: float = 0.0) -> None:
        await self.trail.write(
            user_id=user_id, session_id=session_id, action=action, decision=decision.value, status=status,
            params=redact(params or {}), detail=detail, tokens=tokens, cost_usd=cost_usd, approval_id=approval_id,
        )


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


async def _safe_notify(notify: Callable[[str, dict[str, Any]], Awaitable[None]], user_id: str, event: dict[str, Any]) -> None:
    try:
        await notify(user_id, event)
    except Exception:
        log.debug("notify failed", exc_info=True)
