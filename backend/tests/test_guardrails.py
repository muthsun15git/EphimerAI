import asyncio

import pytest
from sqlalchemy import select

from app.models import AuditLog
from app.security.guardrails import (
    ActionContext,
    ActionDenied,
    BudgetExceeded,
    Decision,
    Guardrails,
    SessionBudget,
    ToolPolicy,
    redact,
)


def make_guardrails(db, timeout=5.0, per_hour=20, ttl=None) -> Guardrails:
    # ttl defaults to the wait time, i.e. no parking: an unanswered approval simply expires (see test_approvals.py for parking)
    g = Guardrails(db.sessionmaker, approval_timeout_seconds=timeout, mutating_actions_per_hour=per_hour,
                   approval_ttl_seconds=ttl if ttl is not None else timeout)
    g.register(
        ToolPolicy("search_emails", scope="email"),
        ToolPolicy("send_email", scope="email", mutating=True, label="Send email"),
    )
    return g


def make_ctx(user_id, events, scopes=("email",), budget=None) -> ActionContext:
    async def emit(event):
        events.append(event)

    return ActionContext(
        user_id=user_id,
        session_id="s1",
        budget=budget or SessionBudget(1000, 1.0),
        emit=emit,
        enabled_scopes=set(scopes),
    )


async def audit_rows(db):
    async with db.sessionmaker() as s:
        return (await s.scalars(select(AuditLog).order_by(AuditLog.id))).all()


async def echo(params):
    return params


async def test_read_only_tool_runs_without_approval(db, user_id):
    g, events = make_guardrails(db), []
    result = await g.run_tool(make_ctx(user_id, events), "search_emails", {"q": "invoice"}, echo)
    assert result == {"q": "invoice"}
    assert events == []
    [row] = await audit_rows(db)
    assert (row.action, row.decision, row.status) == ("search_emails", "auto", "ok")


async def test_unknown_tool_and_disabled_scope_are_denied(db, user_id):
    g, events = make_guardrails(db), []
    with pytest.raises(ActionDenied):
        await g.run_tool(make_ctx(user_id, events), "rm_rf", {}, echo)
    with pytest.raises(ActionDenied):
        await g.run_tool(make_ctx(user_id, events, scopes=()), "search_emails", {}, echo)
    assert [r.decision for r in await audit_rows(db)] == ["denied", "denied"]


async def test_mutating_tool_waits_for_approval_and_accepts_edits(db, user_id):
    g, events = make_guardrails(db), []
    ctx = make_ctx(user_id, events)
    task = asyncio.create_task(
        g.run_tool(ctx, "send_email", {"to": "a@b.c", "body": "hi"}, echo, summary="Email a@b.c")
    )
    await asyncio.sleep(0.01)
    [event] = events
    assert event["type"] == "approval_required" and event["label"] == "Send email"
    assert not task.done()

    # Another user cannot approve; unknown keys are ignored.
    assert not await g.gate.resolve(event["approval_id"], "someone-else", True)
    assert await g.gate.resolve(event["approval_id"], user_id, True, {"body": "hello", "bcc": "x@y.z"})

    assert await task == {"to": "a@b.c", "body": "hello"}
    assert [r.decision for r in await audit_rows(db)] == ["approved"]


async def test_rejection_and_timeout(db, user_id):
    g, events = make_guardrails(db, timeout=0.05), []
    ctx = make_ctx(user_id, events)

    task = asyncio.create_task(g.run_tool(ctx, "send_email", {"to": "x"}, echo))
    await asyncio.sleep(0.01)
    await g.gate.resolve(events[-1]["approval_id"], user_id, False)
    with pytest.raises(ActionDenied) as rejected:
        await task
    assert rejected.value.decision is Decision.REJECTED

    with pytest.raises(ActionDenied) as expired:
        await g.run_tool(ctx, "send_email", {"to": "x"}, echo)
    assert expired.value.decision is Decision.TIMEOUT
    assert events[-1]["type"] == "approval_expired"
    assert await g.gate.pending_for_user(user_id) == []


async def test_budget_and_rate_limit(db, user_id):
    g, events = make_guardrails(db, timeout=0.01, per_hour=1), []
    budget = SessionBudget(token_limit=100, cost_limit_usd=1.0)
    budget.charge(tokens=100)
    with pytest.raises(BudgetExceeded):
        await g.run_tool(make_ctx(user_id, events, budget=budget), "search_emails", {}, echo)

    ctx = make_ctx(user_id, events)
    with pytest.raises(ActionDenied):  # first call consumes the hourly slot, then times out
        await g.run_tool(ctx, "send_email", {}, echo)
    with pytest.raises(ActionDenied, match="Rate limit"):
        await g.run_tool(ctx, "send_email", {}, echo)


def test_redact():
    out = redact({"api_key": "sk", "nested": {"Authorization": "Bearer x"}, "body": "y" * 3000})
    assert out["api_key"] == "***" and out["nested"]["Authorization"] == "***"
    assert out["body"].endswith("chars truncated]")
