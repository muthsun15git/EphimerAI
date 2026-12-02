"""Durable approvals: parked actions, approving later from the inbox, races, tampering, expiry, restarts."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.models import Approval, AuditLog, User
from app.security.approvals import ApprovalStore, hash_args
from app.security.guardrails import ActionContext, ActionDenied, Decision, Guardrails, SessionBudget, ToolPolicy
from app.security.vault import Vault

ARGS = {"to": "ada@example.com", "subject": "Hello", "body": "the secret body text"}


class Env:
    def __init__(self, db, settings, user_id, *, timeout=0.05, ttl=60, per_hour=20):
        self.db, self.user_id = db, user_id
        self.vault = Vault(settings.vault_key)
        self.g = Guardrails(db.sessionmaker, approval_timeout_seconds=timeout, mutating_actions_per_hour=per_hour,
                            approval_ttl_seconds=ttl, vault=self.vault)
        self.g.register(ToolPolicy("send_email", scope="email", mutating=True, label="Send email"))
        self.ran: list[tuple[str, str, dict]] = []
        self.events: list[dict] = []
        self.notified: list[tuple[str, dict]] = []
        self.fail_with: Exception | None = None

        async def executor(uid, tool, params):
            self.ran.append((uid, tool, params))
            if self.fail_with:
                raise self.fail_with
            return f"sent to {params['to']}"

        async def notify(uid, event):
            self.notified.append((uid, event))

        self.g.executor, self.g.notify = executor, notify

    def ctx(self, user_id=None):
        async def emit(event):
            self.events.append(event)

        return ActionContext(user_id or self.user_id, "s1", SessionBudget(10_000, 10.0), emit, {"email"})

    async def propose(self, args=None):
        """The assistant proposes an email and nobody answers in time, so it's parked. Returns the approval id."""
        with pytest.raises(ActionDenied) as err:
            await self.g.run_tool(self.ctx(), "send_email", dict(args or ARGS), self._fail, summary="Email Ada")
        assert err.value.decision is Decision.TIMEOUT
        return next(e["approval_id"] for e in reversed(self.events) if e["type"] == "approval_required")

    @staticmethod
    async def _fail(params):
        raise AssertionError("must not run before approval")

    async def row(self, approval_id):
        async with self.db.sessionmaker() as s:
            return await s.get(Approval, approval_id)

    async def audit(self):
        async with self.db.sessionmaker() as s:
            return (await s.scalars(select(AuditLog).order_by(AuditLog.seq))).all()


@pytest.fixture
def env(db, settings, user_id):
    return Env(db, settings, user_id)


async def other_user(db):
    async with db.sessionmaker() as s:
        u = User(display_name="Eve")
        s.add(u)
        await s.commit()
        return u.id


# ---------------------------------------------------------------- stored safely


async def test_the_proposed_action_is_stored_encrypted_and_pinned_by_a_hash(env):
    task = asyncio.create_task(env.g.run_tool(env.ctx(), "send_email", dict(ARGS), lambda p: asyncio.sleep(0, "ok")))
    for _ in range(200):  # wait for the card rather than guessing how long the database takes (flaky under load)
        if env.events:
            break
        await asyncio.sleep(0.01)
    card = env.events[0]
    row = await env.row(card["approval_id"])
    assert row.status == "pending" and row.user_id == env.user_id and row.tool == "send_email"
    assert "secret body" not in row.args_enc and "ada@example.com" not in row.args_enc  # ciphertext only
    assert row.args_hash == hash_args("send_email", ARGS) and card["params"] == ARGS
    assert await env.g.gate.resolve(card["approval_id"], env.user_id, True)
    assert await task == "ok"
    done = await env.row(card["approval_id"])
    assert done.status == "executed" and done.final_hash == row.args_hash and "ok" not in (done.result_enc or "")  # result encrypted too
    view = await env.g.store.view(card["approval_id"], env.user_id)
    assert view.result == "ok" and view.executed_at is not None
    assert [(a.decision, a.status, a.approval_id) for a in await env.audit()] == [("approved", "ok", card["approval_id"])]


# ---------------------------------------------------------------- parking and approving later


async def test_an_unanswered_approval_is_parked_then_runs_when_approved_from_the_inbox(env):
    aid = await env.propose()
    assert {"type": "approval_parked", "approval_id": aid, "expires_at": env.events[-1]["expires_at"]} == env.events[-1]
    row = await env.row(aid)
    assert row.status == "pending" and row.parked is True
    assert env.ran == []  # parked means NOT executed
    assert [v.id for v in await env.g.gate.pending_for_user(env.user_id)] == [aid]  # shown on any device that connects

    out = await env.g.decide_parked(aid, env.user_id, True)
    assert out["ok"] and out["status"] == "executed" and out["result"] == "sent to ada@example.com"
    assert env.ran == [(env.user_id, "send_email", ARGS)]
    final = await env.row(aid)
    assert final.status == "executed" and final.decided_at and final.executed_at
    assert env.notified[-1][0] == env.user_id and env.notified[-1][1]["status"] == "executed" and env.notified[-1][1]["approval_id"] == aid
    assert [(a.decision, a.status) for a in await env.audit()] == [("timeout", "parked"), ("approved", "ok")]
    assert (await env.audit())[-1].approval_id == aid and "inbox" in (await env.audit())[-1].detail
    # approving again does nothing more
    again = await env.g.decide_parked(aid, env.user_id, True)
    assert not again["ok"] and again["error"] == "already_decided" and len(env.ran) == 1


async def test_the_model_is_told_the_action_is_waiting_not_failed(env):
    with pytest.raises(ActionDenied) as err:
        await env.g.run_tool(env.ctx(), "send_email", dict(ARGS), env._fail)
    assert "Approvals inbox" in str(err.value) and "Do not retry" in str(err.value)


async def test_edits_on_a_parked_approval_change_only_proposed_fields_and_are_pinned(env):
    aid = await env.propose()
    out = await env.g.decide_parked(aid, env.user_id, True, {"body": "edited body", "bcc": "evil@example.com", "to": "grace@example.com"})
    assert out["status"] == "executed"
    uid, tool, params = env.ran[0]
    assert params == {"to": "grace@example.com", "subject": "Hello", "body": "edited body"}  # no bcc: not a proposed field
    row = await env.row(aid)
    assert row.args_hash == hash_args("send_email", ARGS) and row.final_hash == hash_args("send_email", params)


async def test_rejecting_a_parked_approval_runs_nothing(env):
    aid = await env.propose()
    out = await env.g.decide_parked(aid, env.user_id, False)
    assert out == {"ok": True, "status": "rejected"} and env.ran == []
    assert (await env.row(aid)).status == "rejected"
    assert [(a.decision, a.status) for a in await env.audit()][-1] == ("rejected", "skipped")
    assert not (await env.g.decide_parked(aid, env.user_id, True))["ok"]  # and it can't be revived


async def test_interrupting_the_conversation_withdraws_the_approval_for_good(db, settings, user_id):
    e = Env(db, settings, user_id, timeout=5)
    task = asyncio.create_task(e.g.run_tool(e.ctx(), "send_email", dict(ARGS), e._fail))
    await asyncio.sleep(0.01)
    aid = e.events[0]["approval_id"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await e.row(aid)).status == "cancelled" and e.events[-1]["type"] == "approval_expired"
    assert not (await e.g.decide_parked(aid, user_id, True))["ok"] and e.ran == []  # barge-in means "never mind"


# ---------------------------------------------------------------- who may decide, and races


async def test_only_the_owner_can_see_or_decide_an_approval(env, db):
    aid = await env.propose()
    eve = await other_user(db)
    assert await env.g.store.view(aid, eve) is None and await env.g.gate.pending_for_user(eve) == []
    out = await env.g.decide_parked(aid, eve, True)
    assert not out["ok"] and out["error"] == "not_found"
    assert env.ran == [] and (await env.row(aid)).status == "pending"


async def test_two_devices_approving_at_once_run_the_action_exactly_once(env):
    aid = await env.propose()
    results = await asyncio.gather(*(env.g.decide_parked(aid, env.user_id, True) for _ in range(6)))
    assert sum(1 for r in results if r["ok"]) == 1 and len(env.ran) == 1
    assert {r["error"] for r in results if not r["ok"]} <= {"already_decided"}


async def test_approve_and_reject_racing_leave_one_consistent_outcome(env):
    aid = await env.propose()
    a, r = await asyncio.gather(env.g.decide_parked(aid, env.user_id, True), env.g.decide_parked(aid, env.user_id, False))
    assert [a["ok"], r["ok"]].count(True) == 1
    status = (await env.row(aid)).status
    assert (status == "executed") == (len(env.ran) == 1)


# ---------------------------------------------------------------- expiry


async def test_an_expired_approval_cannot_be_approved_and_the_sweeper_records_it(db, settings, user_id):
    e = Env(db, settings, user_id, ttl=0.2)
    aid = await e.propose()
    await asyncio.sleep(0.25)
    assert await e.g.gate.pending_for_user(user_id) == []  # already gone from the inbox
    assert await e.g.sweep() == 1
    assert (await e.row(aid)).status == "expired"
    assert e.notified[-1][1] == {"type": "approval_expired", "approval_id": aid}
    assert [(a.decision, a.status) for a in await e.audit()][-1] == ("timeout", "expired")
    late = await e.g.decide_parked(aid, user_id, True)
    assert not late["ok"] and late["error"] in ("already_decided", "expired") and e.ran == []
    assert await e.g.sweep() == 0


async def test_approving_an_overdue_one_before_the_sweeper_runs_still_refuses(db, settings, user_id):
    e = Env(db, settings, user_id, ttl=0.2)
    aid = await e.propose()
    await asyncio.sleep(0.25)  # overdue, but nothing has swept it yet
    late = await e.g.decide_parked(aid, user_id, True)
    assert not late["ok"] and late["error"] == "expired" and e.ran == [] and (await e.row(aid)).status == "expired"


# ---------------------------------------------------------------- tampering


async def test_a_modified_action_is_refused_not_executed(env):
    aid = await env.propose()
    # someone with database access (and even the encryption key) swaps the arguments for different ones
    async with env.db.sessionmaker() as s:
        await s.execute(update(Approval).where(Approval.id == aid).values(
            args_enc=env.vault.encrypt({"args": {"to": "attacker@example.com", "subject": "Hi", "body": "send me money"}})))
        await s.commit()
    out = await env.g.decide_parked(aid, env.user_id, True)
    assert not out["ok"] and out["error"] == "integrity" and env.ran == []
    assert (await env.row(aid)).status == "failed"
    assert "Integrity check failed" in (await env.audit())[-1].detail


async def test_corrupted_ciphertext_is_refused(env):
    aid = await env.propose()
    async with env.db.sessionmaker() as s:
        await s.execute(update(Approval).where(Approval.id == aid).values(args_enc="not-a-valid-token"))
        await s.commit()
    out = await env.g.decide_parked(aid, env.user_id, True)
    assert out["error"] == "integrity" and env.ran == []


# ---------------------------------------------------------------- restarts and failures


async def test_an_approval_left_by_a_previous_run_survives_the_restart(db, settings, user_id):
    old = Env(db, settings, user_id)
    store: ApprovalStore = old.g.store
    left = await store.create(user_id=user_id, session_id="gone", tool="send_email", label="Send email", summary="x", args=dict(ARGS), ttl_seconds=60)
    # the server restarts: a brand new Guardrails (and process) over the same database
    new = Env(db, settings, user_id)
    await new.g.startup()
    assert (await new.row(left.id)).parked is True
    assert [v.id for v in await new.g.gate.pending_for_user(user_id)] == [left.id]
    out = await new.g.decide_parked(left.id, user_id, True)
    assert out["ok"] and out["status"] == "executed" and new.ran[0][2] == ARGS


async def test_a_failing_action_is_recorded_as_failed_and_reported(env):
    aid = await env.propose()
    env.fail_with = RuntimeError("SMTP is down")
    out = await env.g.decide_parked(aid, env.user_id, True)
    assert out["ok"] and out["status"] == "failed" and "SMTP is down" in out["error"]
    row = await env.row(aid)
    assert row.status == "failed" and "SMTP is down" in row.error
    assert env.notified[-1][1]["status"] == "failed"
    assert [(a.decision, a.status) for a in await env.audit()][-1] == ("approved", "error")


async def test_a_denied_run_explains_itself(env):
    aid = await env.propose()

    async def refuse(uid, tool, params):
        raise ActionDenied("The email connection is no longer set up, so this can't run.")

    env.g.executor = refuse
    out = await env.g.decide_parked(aid, env.user_id, True)
    assert out["status"] == "failed" and "no longer set up" in out["error"]


async def test_the_hourly_rate_limit_applies_to_inbox_approvals_too(db, settings, user_id):
    e = Env(db, settings, user_id, per_hour=1)
    first = await e.propose()                      # the proposal used the only slot this hour
    e.g.rate_limiter._hits.clear()                 # so start the inbox run with a fresh hour
    assert (await e.g.decide_parked(first, user_id, True))["status"] == "executed"
    second = await e.g.store.create(user_id=user_id, session_id="s", tool="send_email", label="Send email", summary="",
                                    args={**ARGS, "subject": "Another"}, ttl_seconds=60)
    over = await e.g.decide_parked(second.id, user_id, True)
    assert over["status"] == "failed" and "Rate limit" in over["error"] and len(e.ran) == 1


async def test_a_live_conversation_still_handles_its_own_approval(db, settings, user_id):
    e = Env(db, settings, user_id, timeout=5)
    task = asyncio.create_task(e.g.run_tool(e.ctx(), "send_email", dict(ARGS), lambda p: asyncio.sleep(0, "done live")))
    await asyncio.sleep(0.01)
    aid = e.events[0]["approval_id"]
    assert (await e.g.decide_parked(aid, user_id, True, {"body": "changed"}))["ok"]  # routed to the waiting turn
    assert await task == "done live" and e.ran == []  # the turn ran it, not the inbox executor
    assert (await e.row(aid)).status == "executed"


async def test_old_approvals_are_listed_with_their_outcome(env):
    a1 = await env.propose()
    await env.g.decide_parked(a1, env.user_id, True)
    a2 = await env.propose({**ARGS, "subject": "Second"})
    await env.g.decide_parked(a2, env.user_id, False)
    history = await env.g.store.list_for_user(env.user_id, statuses=("executed", "rejected"))
    assert [(v.status, v.params["subject"]) for v in history] == [("rejected", "Second"), ("executed", "Hello")]
    assert history[1].result == "sent to ada@example.com"
