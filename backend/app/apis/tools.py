"""Three generic tools instead of one per endpoint, so the prompt stays small however big the API is.

api_search_operations finds operations by what they do; api_call_read runs a read-only one; api_call_write runs one that
changes data and always goes through the person's approval first.
"""

from typing import Any

from app.apis.service import ApiError
from app.router.types import ToolSpec
from app.security.guardrails import ToolPolicy

_CONN = {"type": "string", "description": "Which API connection, by name. Optional if there is only one."}


async def _search(args: dict[str, Any], ctx: Any) -> str:
    try:
        return await ctx.apis.search(ctx.user_id, args.get("connection"), str(args.get("query") or ""), writable="api_write" in ctx.env.connected)
    except ApiError as exc:
        return str(exc)


async def _read(args: dict[str, Any], ctx: Any) -> str:
    try:
        return await ctx.apis.call(ctx.user_id, args.get("connection"), str(args.get("operation") or ""), args, write=False)
    except ApiError as exc:
        return str(exc)


async def _write(args: dict[str, Any], ctx: Any) -> str:
    try:
        return await ctx.apis.call(ctx.user_id, args.get("connection"), str(args.get("operation") or ""), args, write=True)
    except ApiError as exc:
        return f"Nothing was changed. {exc}"


_CALL_PROPS = {
    "connection": _CONN,
    "operation": {"type": "string", "description": "The operation id from api_search_operations."},
    "path": {"type": "object", "description": "Values for {placeholders} in the path, e.g. {\"id\": \"42\"}."},
    "query": {"type": "object", "description": "Query parameters, e.g. {\"status\": \"open\", \"limit\": 20}."},
    "headers": {"type": "object", "description": "Only headers the operation declares."},
}


def api_tools() -> list:
    from app.agent.tools import Tool

    return [
        Tool(
            spec=ToolSpec(
                "api_search_operations",
                "Find what a connected API can do. Describe the task in a few words ('list open tickets', 'get customer by id'); "
                "you get matching operation ids with their parameters. Always search before calling an operation.",
                {"type": "object", "properties": {"connection": _CONN, "query": {"type": "string"}}, "required": ["query"], "additionalProperties": False}),
            policy=ToolPolicy("api_search_operations", scope="api", label="Search API operations"),
            handler=_search, summarize=lambda a: str(a.get("query", ""))[:80], available=lambda env: "api" in env.connected),
        Tool(
            spec=ToolSpec(
                "api_call_read",
                "Call a read-only operation (GET) of a connected API, using the operation id from api_search_operations. "
                "Say exactly what the API returned; don't invent fields.",
                {"type": "object", "properties": _CALL_PROPS, "required": ["operation"], "additionalProperties": False}),
            policy=ToolPolicy("api_call_read", scope="api", label="Call API (read)"),
            handler=_read, summarize=lambda a: str(a.get("operation", ""))[:80], available=lambda env: "api" in env.connected),
        Tool(
            spec=ToolSpec(
                "api_call_write",
                "Call an operation that CHANGES data in a connected API (create, update, delete). The user is shown the exact "
                "request and must approve it first. Only use when they asked for the change; check current values with a read call first.",
                {"type": "object", "properties": {**_CALL_PROPS, "body": {"type": "object", "description": "The JSON request body."}},
                 "required": ["operation"], "additionalProperties": False}),
            policy=ToolPolicy("api_call_write", scope="api", mutating=True, label="Change data through an API"),
            handler=_write, summarize=lambda a: f"{a.get('operation', '')} on {a.get('connection') or 'the API'}"[:100],
            available=lambda env: "api_write" in env.connected),
    ]
