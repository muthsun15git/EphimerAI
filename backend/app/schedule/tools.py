"""schedule_post (approval-gated), list_scheduled_posts and cancel_scheduled_post."""

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.router.types import ToolSpec
from app.schedule.service import ScheduleError
from app.security.guardrails import ToolPolicy

LIMITS = {"x": 280, "linkedin": 3000}  # the same limits the social connector enforces


def _zone(ctx: Any) -> ZoneInfo:
    try:
        return ZoneInfo(ctx.timezone or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _prepare(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
    """Before the approval card: turn "in 90 minutes" or a local time into one exact moment the person can read."""
    out = {"network": args.get("network"), "text": str(args.get("text") or "").strip()}
    if not out["text"]:
        raise ValueError("The post is empty.")
    limit = LIMITS.get(out["network"] or "", 280)
    if len(out["text"]) > limit:
        raise ValueError(f"The post is {len(out['text'])} characters; {out['network']} allows {limit}. Shorten it.")
    zone = _zone(ctx)
    if args.get("in_minutes") is not None:
        when = datetime.now(zone) + timedelta(minutes=int(args["in_minutes"]))
    else:
        raw = str(args.get("run_at") or "")
        if not re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", raw):
            raise ValueError("Give run_at as YYYY-MM-DDTHH:MM (the user's local time), or in_minutes.")
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("That isn't a valid date and time.") from None
        if when.tzinfo is None:
            when = when.replace(tzinfo=zone)
    out["run_at"] = when.astimezone(zone).replace(second=0, microsecond=0).isoformat(timespec="minutes")
    return out


async def _schedule(args: dict[str, Any], ctx: Any) -> str:
    try:
        when = datetime.fromisoformat(str(args.get("run_at") or ""))
        if when.tzinfo is None:
            raise ValueError
        job = await ctx.scheduler.add(ctx.user_id, "publish_post", {"network": args["network"], "text": args["text"]}, when)
    except ValueError:
        return "Nothing was scheduled: the time must include its time zone."
    except ScheduleError as exc:
        return f"Nothing was scheduled. {exc}"
    return f"Scheduled for {args['run_at']} (id {job.id}). It is not posted yet; it appears under Scheduled, where it can be cancelled."


async def _list(args: dict[str, Any], ctx: Any) -> str:
    jobs = await ctx.scheduler.list_for_user(ctx.user_id, 20)
    if not jobs:
        return "Nothing is scheduled."
    zone = _zone(ctx)
    return "\n".join(f"- {j.id}: {j.status}, {j.run_at.astimezone(zone):%a %d %b %H:%M}, {j.args.get('network')}: {str(j.args.get('text'))[:100]}"
                     + (f" ({j.error})" if j.error else "") for j in jobs)


async def _cancel(args: dict[str, Any], ctx: Any) -> str:
    ok = await ctx.scheduler.cancel(ctx.user_id, str(args.get("id") or ""))
    return "Cancelled." if ok else "No waiting post has that id (it may already have run)."


def schedule_tools() -> list:
    from app.agent.tools import Tool

    available = lambda env: "social" in env.connected
    return [
        Tool(
            spec=ToolSpec(
                "schedule_post",
                "Schedule a LinkedIn or X post to be published later. The user approves the exact text and time now. "
                "Give either run_at (the user's local time, YYYY-MM-DDTHH:MM) or in_minutes. Use publish_post for 'now'.",
                {"type": "object", "properties": {
                    "network": {"type": "string", "enum": ["linkedin", "x"]}, "text": {"type": "string"},
                    "run_at": {"type": "string"}, "in_minutes": {"type": "integer", "minimum": 1, "maximum": 129600},
                }, "required": ["network", "text"], "additionalProperties": False}),
            # whatever stops someone publishing must also stop them scheduling a publication
            policy=ToolPolicy("schedule_post", scope="social", mutating=True, label="Schedule post", also_requires=("publish_post",)),
            handler=_schedule, prepare=_prepare, available=available,
            summarize=lambda a: f"{a.get('network')} at {a.get('run_at')}"),
        Tool(
            spec=ToolSpec("list_scheduled_posts", "List the user's scheduled posts and what happened to recent ones.",
                          {"type": "object", "properties": {}, "additionalProperties": False}),
            policy=ToolPolicy("list_scheduled_posts", scope="social", label="List scheduled posts"), handler=_list, available=available),
        Tool(
            spec=ToolSpec("cancel_scheduled_post", "Cancel a scheduled post that hasn't been published, by its id.",
                          {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"], "additionalProperties": False}),
            policy=ToolPolicy("cancel_scheduled_post", scope="social", label="Cancel scheduled post"), handler=_cancel,
            summarize=lambda a: str(a.get("id", "")), available=available),
    ]
