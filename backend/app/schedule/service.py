"""Durable scheduled actions.

The person approves the exact content *and time* when it is scheduled. At that time the same rules are checked again
(still a member, still allowed, still connected, within the hourly limit, contents unchanged) and the action runs once.

Safety over delivery:
- a job is claimed with a compare-and-set before it runs, so it can't run twice;
- it is never retried: after a failure, or a restart in the middle of publishing, the person is told to check;
- if the server was down at the time and it is now more than an hour late, it is marked missed rather than posted late.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import ScheduledJob
from app.security.approvals import hash_args
from app.security.vault import Vault, VaultError

log = logging.getLogger(__name__)
GRACE = timedelta(hours=1)
MAX_AHEAD = timedelta(days=90)
MIN_AHEAD = timedelta(seconds=45)
MAX_PENDING = 50


class ScheduleError(Exception):
    """Safe to show."""


@dataclass
class Job:
    id: str
    user_id: str
    tool: str
    args: dict[str, Any]
    run_at: datetime
    status: str
    error: str | None

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "tool": self.tool, "args": self.args, "run_at": self.run_at.isoformat(), "status": self.status,
                "error": self.error}


def _utc(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=UTC)


class Scheduler:
    def __init__(self, sessionmaker: async_sessionmaker, vault: Vault):
        self._sm, self._vault = sessionmaker, vault
        # (user_id, tool, args) -> None to go ahead, or the reason it may not run
        self.allowed: Callable[[str, str, dict[str, Any]], Awaitable[str | None]] | None = None
        self.execute: Callable[[str, str, dict[str, Any]], Awaitable[Any]] | None = None
        self.report: Callable[[Job], Awaitable[None]] | None = None

    def _job(self, row: ScheduledJob) -> Job:
        try:
            args = self._vault.decrypt(row.args_enc)["args"]
        except (VaultError, KeyError):
            args = {}
        return Job(row.id, row.user_id, row.tool, args, _utc(row.run_at), row.status, row.error)

    async def add(self, user_id: str, tool: str, args: dict[str, Any], run_at: datetime) -> Job:
        now = datetime.now(UTC)
        run_at = run_at.astimezone(UTC)
        if run_at < now + MIN_AHEAD:
            raise ScheduleError("That time has already passed (or is less than a minute away). Choose a later time.")
        if run_at > now + MAX_AHEAD:
            raise ScheduleError("Posts can be scheduled at most 90 days ahead.")
        async with self._sm() as db:
            pending = await db.scalar(select(func.count()).select_from(ScheduledJob).where(
                ScheduledJob.user_id == user_id, ScheduledJob.status == "scheduled"))
            if (pending or 0) >= MAX_PENDING:
                raise ScheduleError(f"You already have {MAX_PENDING} posts waiting. Cancel some first.")
            row = ScheduledJob(id=uuid.uuid4().hex[:12], user_id=user_id, tool=tool, args_enc=self._vault.encrypt({"args": args}),
                               args_hash=hash_args(tool, args), run_at=run_at, status="scheduled")
            db.add(row)
            await db.commit()
            return self._job(row)

    async def list_for_user(self, user_id: str, limit: int = 50) -> list[Job]:
        async with self._sm() as db:
            rows = (await db.scalars(select(ScheduledJob).where(ScheduledJob.user_id == user_id)
                                     .order_by(ScheduledJob.run_at.desc()).limit(limit))).all()
        return [self._job(r) for r in rows]

    async def _move(self, job_id: str, frm: str, to: str, **values: Any) -> bool:
        async with self._sm() as db:
            res = await db.execute(update(ScheduledJob).where(ScheduledJob.id == job_id, ScheduledJob.status == frm)
                                   .values(status=to, **values))
            await db.commit()
            return res.rowcount == 1

    async def cancel(self, user_id: str, job_id: str) -> bool:
        async with self._sm() as db:
            res = await db.execute(update(ScheduledJob).where(
                ScheduledJob.id == job_id, ScheduledJob.user_id == user_id, ScheduledJob.status == "scheduled")
                .values(status="cancelled", finished_at=datetime.now(UTC)))
            await db.commit()
            return res.rowcount == 1

    async def recover(self) -> int:
        """At startup: anything left mid-publish may or may not have gone out. Say so; never send it again."""
        async with self._sm() as db:
            res = await db.execute(update(ScheduledJob).where(ScheduledJob.status == "running").values(
                status="failed", finished_at=datetime.now(UTC),
                error="The server restarted while publishing. Check whether it was posted before trying again."))
            await db.commit()
            return res.rowcount

    async def run_due(self, now: datetime | None = None) -> int:
        now = now or datetime.now(UTC)
        async with self._sm() as db:
            rows = (await db.scalars(select(ScheduledJob).where(ScheduledJob.status == "scheduled")
                                     .order_by(ScheduledJob.run_at).limit(200))).all()
        done = 0
        for row in rows:
            if _utc(row.run_at) > now or not await self._move(row.id, "scheduled", "running"):
                continue
            done += 1
            await self._run(row, now)
        return done

    async def _run(self, row: ScheduledJob, now: datetime) -> None:
        job = self._job(row)
        status, error = "done", None
        if now - job.run_at > GRACE:
            status, error = "missed", "The server wasn't running at the scheduled time, so it was not posted. Schedule it again if still wanted."
        elif not job.args or hash_args(job.tool, job.args) != row.args_hash:
            status, error = "failed", "The stored post doesn't match what was approved, so it was not sent."
        else:
            try:
                reason = await self.allowed(job.user_id, job.tool, job.args) if self.allowed else None
                if reason:
                    status, error = "failed", reason
                elif self.execute is None:
                    status, error = "failed", "Publishing isn't available."
                else:
                    await self.execute(job.user_id, job.tool, job.args)
            except Exception as exc:  # never retried: the network may already have accepted it
                log.warning("Scheduled job %s failed: %s", job.id, type(exc).__name__)
                status, error = "failed", f"{str(exc)[:300] or type(exc).__name__} Check whether it was posted before trying again."
        await self._move(job.id, "running", status, error=error, finished_at=datetime.now(UTC))
        job.status, job.error = status, error
        if self.report:
            try:
                await self.report(job)
            except Exception:
                log.warning("Couldn't report scheduled job %s", job.id, exc_info=True)
