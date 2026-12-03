"""Runs an approved action that has no conversation attached (approved later from the Approvals inbox)."""

from typing import Any

from app.agent.tools import ToolContext, tool_env
from app.router.types import ToolCall, validate_tool_args
from app.security.guardrails import ActionDenied


async def run_parked(state: Any, user_id: str, tool_name: str, args: dict[str, Any]) -> str:
    """Execute `tool_name` for `user_id` with their own credentials. Raises ActionDenied with a plain reason if it can't run."""
    tool = state.tools.get(tool_name)
    if tool is None:
        raise ActionDenied(f"'{tool_name}' is no longer available.")
    env = await tool_env(state, user_id)
    if not tool.available(env):
        raise ActionDenied(f"The {tool.policy.scope} connection is no longer set up, so this can't run.")
    if error := validate_tool_args(tool.spec, ToolCall("inbox", tool_name, args)):
        raise ActionDenied(f"The details aren't valid: {error}")
    ctx = ToolContext(
        user_id=user_id, session_id="inbox", router=state.router, media=state.media, video_jobs=state.video_jobs,
        emit=lambda event: state.hub.broadcast(user_id, event), env=env, docs=getattr(state, "docs", None),
        cloud=getattr(state, "cloud", None), dbs=getattr(state, "dbs", None), apis=getattr(state, "apis", None),
        scheduler=getattr(state, "scheduler", None),
    )
    return str(await tool.handler(args, ctx))
