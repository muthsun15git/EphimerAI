"""Connects the scheduler to the app: the rules checked at publish time, execution, audit and telling the person."""

from typing import Any

from app.agent.parked import run_parked
from app.schedule.service import Job, Scheduler


def wire(scheduler: Scheduler, state: Any) -> None:
    guardrails = state.guardrails

    async def allowed(user_id: str, tool_name: str, args: dict[str, Any]) -> str | None:
        policy = guardrails.policy(tool_name)
        if policy is None:
            return "The social connector isn't available."
        limit = guardrails.mutating_actions_per_hour
        if state.settings.require_registration:
            if await state.orgs.is_suspended(user_id):
                return "Your access has been suspended."
            who = await state.orgs.principal(user_id)
            verdict = await state.orgs.check(who, policy.name, policy.scope)
            if not verdict.allowed:
                return verdict.reason
            limit = (await state.orgs.limits(who)).actions_per_hour
        if not guardrails.rate_limiter.allow(f"{user_id}:mutating", limit, 3600):
            return f"Rate limit reached ({limit} actions per hour)."
        return None

    async def report(job: Job) -> None:
        ok = job.status == "done"
        await guardrails.trail.write(user_id=job.user_id, session_id=None, action=job.tool, decision="approved",
                                     status="ok" if ok else "error", params=job.args,
                                     detail=f"Scheduled post {job.id}: {'published' if ok else job.error}")
        text = (f"Your scheduled {job.args.get('network', '')} post was published." if ok
                else f"Your scheduled {job.args.get('network', '')} post was not published: {job.error}")
        await state.hub.broadcast(job.user_id, {"type": "notice", "text": text})

    scheduler.allowed = allowed
    scheduler.report = report
    scheduler.execute = lambda uid, tool, args: run_parked(state, uid, tool, args)
