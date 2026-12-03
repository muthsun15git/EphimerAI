"""Scheduled posts: exact times, approval, the rules checked again at publish time, and never posting twice."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from app.agent.parked import run_parked
from app.agent.tools import Tool
from app.models import ScheduledJob
from app.router.types import ToolCall, ToolSpec
from app.schedule.service import ScheduleError, Scheduler
from app.schedule.tools import _prepare
from app.security.guardrails import ToolPolicy
from app.security.vault import Vault
from tests.test_accounts import env, events_until, last_key, outbox, register, sign_in  # noqa: F401  (fixtures)
from tests.test_orgs import join_with, open_limits
from tests.test_realtime import FakeLLM, FakeRouter

POST = {"network": "linkedin", "text": "We ship on Friday."}


def later(**kw):
    return datetime.now(UTC) + timedelta(**(kw or {"hours": 2}))


# ---------------------------------------------------------------- working out the time


def ctx(zone="Asia/Kolkata"):
    return SimpleNamespace(timezone=zone)


def test_times_are_resolved_to_one_exact_moment_in_the_persons_zone():
    out = _prepare({**POST, "run_at": "2027-01-05T09:00"}, ctx())
    assert out == {**POST, "run_at": "2027-01-05T09:00+05:30"}  # what the approval card will show
    assert _prepare({**POST, "run_at": "2027-01-05T09:00+00:00"}, ctx())["run_at"] == "2027-01-05T14:30+05:30"
    assert _prepare({**POST, "run_at": "2027-07-01 09:00"}, ctx("Europe/London"))["run_at"].endswith("+01:00")  # summer time
    soon = datetime.fromisoformat(_prepare({**POST, "in_minutes": 90}, ctx())["run_at"])
    assert timedelta(minutes=88) < soon - datetime.now(UTC) <= timedelta(minutes=90)
    assert _prepare({**POST, "run_at": "2027-01-05T09:00"}, ctx("Mars/Olympus"))["run_at"].endswith("+00:00")


@pytest.mark.parametrize("args,fragment", [
    ({**POST}, "run_at"), ({**POST, "run_at": "tomorrow"}, "YYYY"), ({**POST, "run_at": "2027-13-45T99:00"}, "valid date"),
    ({"network": "x", "text": "y" * 281, "in_minutes": 5}, "allows 280"), ({"network": "x", "text": "  ", "in_minutes": 5}, "empty")])
def test_unusable_requests_are_refused_before_any_card_is_shown(args, fragment):
    with pytest.raises(ValueError, match=fragment):
        _prepare(args, ctx())


# ---------------------------------------------------------------- the scheduler


@pytest.fixture
async def sched(db, settings, user_id):
    s = Scheduler(db.sessionmaker, Vault(settings.vault_key))
    s.sent, s.reports, s.user, s.db = [], [], user_id, db

    async def execute(uid, tool, args):
        s.sent.append((uid, tool, args))

    async def report(job):
        s.reports.append((job.status, job.error))

    s.execute, s.report = execute, report
    return s


async def status_of(s, job_id):
    return next(j for j in await s.list_for_user(s.user) if j.id == job_id)


async def test_a_post_runs_once_when_due_and_never_before(sched):
    job = await sched.add(sched.user, "publish_post", POST, later())
    assert await sched.run_due() == 0 and sched.sent == []
    due = later(hours=2, seconds=5)
    results = await asyncio.gather(sched.run_due(due), sched.run_due(due), sched.run_due(due))  # overlapping passes
    assert sum(results) == 1 and sched.sent == [(sched.user, "publish_post", POST)]
    assert (await status_of(sched, job.id)).status == "done" and sched.reports == [("done", None)]
    assert await sched.run_due(later(days=1)) == 0


async def test_a_failure_is_reported_and_never_retried(sched):
    async def boom(*_):
        sched.sent.append("attempt")
        raise RuntimeError("the network timed out")

    sched.execute = boom
    job = await sched.add(sched.user, "publish_post", POST, later())
    await sched.run_due(later(hours=2, minutes=1))
    await sched.run_due(later(hours=2, minutes=2))
    got = await status_of(sched, job.id)
    assert sched.sent == ["attempt"] and got.status == "failed" and "Check whether it was posted" in got.error


async def test_a_post_that_is_far_too_late_is_not_sent(sched):
    job = await sched.add(sched.user, "publish_post", POST, later())
    await sched.run_due(later(hours=5))
    assert sched.sent == [] and (await status_of(sched, job.id)).status == "missed"


async def test_the_rules_are_checked_again_at_publish_time(sched):
    async def no(*_):
        return "Your organisation no longer allows this."

    sched.allowed = no
    job = await sched.add(sched.user, "publish_post", POST, later())
    await sched.run_due(later(hours=2, minutes=1))
    got = await status_of(sched, job.id)
    assert sched.sent == [] and got.status == "failed" and got.error == "Your organisation no longer allows this."


async def test_a_post_changed_in_the_database_after_approval_is_not_sent(sched):
    job = await sched.add(sched.user, "publish_post", POST, later())
    forged = sched._vault.encrypt({"args": {**POST, "text": "Buy my coin"}})
    async with sched.db.sessionmaker() as s:
        await s.execute(update(ScheduledJob).where(ScheduledJob.id == job.id).values(args_enc=forged))
        await s.commit()
    await sched.run_due(later(hours=2, minutes=1))
    assert sched.sent == [] and "doesn't match what was approved" in (await status_of(sched, job.id)).error


async def test_a_post_cut_off_by_a_restart_is_flagged_not_resent(sched):
    job = await sched.add(sched.user, "publish_post", POST, later())
    assert await sched._move(job.id, "scheduled", "running")
    assert await sched.recover() == 1
    assert await sched.run_due(later(days=1)) == 0 and sched.sent == []
    assert "Check whether it was posted" in (await status_of(sched, job.id)).error


async def test_limits_cancelling_and_ownership(sched):
    for bad in (datetime.now(UTC) - timedelta(minutes=1), later(seconds=10), later(days=91)):
        with pytest.raises(ScheduleError):
            await sched.add(sched.user, "publish_post", POST, bad)
    job = await sched.add(sched.user, "publish_post", POST, later())
    assert not await sched.cancel("someone-else", job.id)
    assert await sched.cancel(sched.user, job.id) and not await sched.cancel(sched.user, job.id)
    assert await sched.run_due(later(days=1)) == 0 and sched.sent == []
    for _ in range(50):
        await sched.add(sched.user, "publish_post", POST, later())
    with pytest.raises(ScheduleError, match="already have 50"):
        await sched.add(sched.user, "publish_post", POST, later())


# ---------------------------------------------------------------- through the app


PUBLISHED: list[dict] = []


async def _publish(args, ctx):
    PUBLISHED.append(args)
    return "posted"


PUBLISH = Tool(
    spec=ToolSpec("publish_post", "Publish now", {"type": "object", "properties": {"network": {"type": "string"}, "text": {"type": "string"}},
                                                  "required": ["network", "text"], "additionalProperties": False}),
    policy=ToolPolicy("publish_post", scope="social", mutating=True, label="Publish post"), handler=_publish,
    available=lambda e: "social" in e.connected)


class Social:
    async def connected(self, user_id):
        return {"social"}

    async def aclose(self):
        pass


def social_app(env, script):
    client, state, outbox = env
    PUBLISHED.clear()
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    state.connectors = Social()
    state.tools.register(PUBLISH)
    state.guardrails.register(PUBLISH.policy)
    state.router = FakeRouter(FakeLLM(script))
    return client, state, outbox


def me(client):
    return client.get("/api/auth/me").json()["user_id"]


def ask(client, answer=True, zone="Asia/Kolkata"):
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False, "timezone": zone})
        ws.send_json({"type": "text", "text": "schedule that post"})
        events = []
        for _ in range(60):
            m = ws.receive_json()
            events.append(m)
            if m["type"] == "approval_required":
                ws.send_json({"type": "approval_response", "approval_id": m["approval_id"], "approved": answer})
            if m["type"] == "assistant_done":
                return events
    raise AssertionError("no reply")


def test_scheduling_shows_the_exact_time_for_approval_then_publishes_then(env):
    call = ToolCall("s1", "schedule_post", {**POST, "run_at": (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")})
    client, state, _ = social_app(env, [call, "Scheduled."])
    events = ask(client)
    card = next(e for e in events if e["type"] == "approval_required")
    assert card["action"] == "schedule_post" and card["params"]["run_at"].endswith("+05:30") and card["params"]["text"] == POST["text"]
    [job] = client.get("/api/scheduled").json()["jobs"]
    assert job["status"] == "scheduled" and job["args"] == POST and PUBLISHED == []  # approved, not yet posted
    client.portal.call(state.scheduler.run_due, later(hours=3, minutes=5))
    assert PUBLISHED == [POST]
    assert client.get("/api/scheduled").json()["jobs"][0]["status"] == "done"
    audit = client.get("/api/audit").json()["entries"]
    assert any(e["action"] == "publish_post" and "published" in (e["detail"] or "") for e in audit)


def test_rejecting_the_card_schedules_nothing(env):
    client, state, _ = social_app(env, [ToolCall("s1", "schedule_post", {**POST, "in_minutes": 60}), "Okay."])
    ask(client, answer=False)
    assert client.get("/api/scheduled").json()["jobs"] == []


def test_whatever_forbids_publishing_also_forbids_scheduling_and_is_rechecked_later(env):
    client, state, outbox = social_app(env, [ToolCall("s1", "schedule_post", {**POST, "in_minutes": 60}), "Done."])
    deny = {"tools": [{"match": "publish_post", "effect": "deny"}]}
    client.put("/api/org/policy", json=deny)
    events = ask(client)
    assert not [e for e in events if e["type"] == "approval_required"]
    assert any(e.get("type") == "tool_status" and e.get("status") == "denied" for e in events)
    # allowed when scheduled, forbidden by the time it is due: not posted
    client.put("/api/org/policy", json={})
    state.router = FakeRouter(FakeLLM([ToolCall("s2", "schedule_post", {**POST, "in_minutes": 60}), "Done."]))
    ask(client)
    client.put("/api/org/policy", json=deny)
    client.portal.call(state.scheduler.run_due, later(hours=1, minutes=5))
    [job] = client.get("/api/scheduled").json()["jobs"]
    assert PUBLISHED == [] and job["status"] == "failed" and "organisation" in job["error"]


def test_a_suspended_persons_posts_do_not_go_out_and_others_cannot_cancel_them(env):
    client, state, outbox = social_app(env, [])
    owner_key = last_key(outbox)
    code = client.post("/api/org/invites", json={}).json()["code"]
    join_with(client, outbox, code, "bob@example.com")
    bob_key, bob_id = last_key(outbox), me(client)
    state.router = FakeRouter(FakeLLM([ToolCall("s", "schedule_post", {**POST, "in_minutes": 60}), "Done."]))
    ask(client)
    job_id = client.get("/api/scheduled").json()["jobs"][0]["id"]
    sign_in(client, owner_key)
    assert client.delete(f"/api/scheduled/{job_id}").status_code == 404
    client.patch(f"/api/org/members/{bob_id}", json={"status": "suspended"})
    state.orgs._status_cache.clear()
    client.portal.call(state.scheduler.run_due, later(hours=1, minutes=5))
    assert PUBLISHED == []
    client.patch(f"/api/org/members/{bob_id}", json={"status": "active"})
    state.orgs._status_cache.clear()
    sign_in(client, bob_key)
    assert "suspended" in client.get("/api/scheduled").json()["jobs"][0]["error"]


def test_approving_later_from_the_inbox_schedules_but_not_in_the_past(env):
    client, state, _ = social_app(env, [])
    uid = me(client)
    args = {**POST, "run_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="minutes")}
    out = client.portal.call(run_parked, state, uid, "schedule_post", args)
    assert out.startswith("Scheduled for")
    past = {**POST, "run_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="minutes")}
    assert "already passed" in client.portal.call(run_parked, state, uid, "schedule_post", past)
    assert len(client.get("/api/scheduled").json()["jobs"]) == 1
