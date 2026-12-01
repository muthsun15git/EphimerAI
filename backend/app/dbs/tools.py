"""Agent tools for databases: look at the schema, run read-only SQL, and (if allowed) change data with approval."""

from typing import Any

from app.dbs.engine import DbError, QueryResult
from app.router.types import ToolSpec
from app.security.guardrails import ToolPolicy

MODEL_CHARS = 8000


def _format(res: QueryResult) -> str:
    """A compact text table for the model. The full table is shown to the user on screen."""
    if not res.rows:
        return f"The query ran in {res.seconds:.2f}s and returned no rows. Columns: {', '.join(res.columns)}."
    lines = [" | ".join(res.columns)]
    used = len(lines[0])
    shown = 0
    for row in res.rows:
        line = " | ".join("NULL" if v is None else str(v) for v in row)
        if used + len(line) > MODEL_CHARS:
            break
        lines.append(line)
        used += len(line) + 1
        shown += 1
    note = f"{len(res.rows)} row{'s' if len(res.rows) != 1 else ''} returned in {res.seconds:.2f}s"
    if res.truncated:
        note += f" (stopped at the {len(res.rows)}-row limit; more rows exist, so aggregate or filter for exact totals)"
    if shown < len(res.rows):
        note += f"; showing the first {shown} here, the user sees all {len(res.rows)} on screen"
    return "\n".join(lines) + f"\n[{note}]"


async def _describe(args: dict[str, Any], ctx: Any) -> str:
    try:
        return await ctx.dbs.describe(ctx.user_id, args.get("connection"), args.get("table"), args.get("schema"))
    except DbError as exc:
        return str(exc)


async def _run_sql(args: dict[str, Any], ctx: Any) -> str:
    try:
        conn, res, sql = await ctx.dbs.read(ctx.user_id, args.get("connection"), str(args.get("sql") or ""))
    except DbError as exc:
        return f"SQL problem: {exc}"
    await ctx.emit({"type": "table", "title": conn.label, "sql": sql, "columns": res.columns, "rows": res.rows,
                    "truncated": res.truncated})
    return _format(res)


async def _write_sql(args: dict[str, Any], ctx: Any) -> str:
    try:
        conn, res, sql = await ctx.dbs.write(ctx.user_id, args.get("connection"), str(args.get("sql") or ""))
    except DbError as exc:
        return f"Nothing was changed. {exc}"
    return f"Done on {conn.label}: {res.rowcount} row{'s' if res.rowcount != 1 else ''} affected."


def _tool(spec: ToolSpec, policy: ToolPolicy, handler: Any, summarize: Any, needs: str):
    from app.agent.tools import Tool

    return Tool(spec=spec, policy=policy, handler=handler, summarize=summarize, available=lambda env, n=needs: n in env.connected)


_CONN = {"type": "string", "description": "Which database connection, by name. Optional if there is only one."}


def database_tools() -> list:
    return [
        _tool(
            ToolSpec(
                "describe_database",
                "Look at a connected database's structure BEFORE writing SQL: with no table it lists tables and their columns "
                "(plus the SQL dialect); with a table it gives column types, keys and three sample rows. Never guess table or "
                "column names.",
                {"type": "object", "properties": {
                    "connection": _CONN,
                    "table": {"type": "string", "description": "A table or view to examine in detail."},
                    "schema": {"type": "string", "description": "Optional schema name."},
                }, "additionalProperties": False},
            ),
            ToolPolicy("describe_database", scope="database", label="Inspect database"),
            _describe, lambda a: str(a.get("table") or "tables")[:60], "database",
        ),
        _tool(
            ToolSpec(
                "run_sql",
                "Run ONE read-only SQL query (SELECT) on a connected database and show the result table to the user. Use the "
                "dialect shown by describe_database. Results are capped at 200 rows, so use aggregates (COUNT, SUM, GROUP BY) "
                "for totals and add ORDER BY/LIMIT for top-N. If it fails, read the error, fix the SQL and try again.",
                {"type": "object", "properties": {
                    "sql": {"type": "string", "description": "A single SELECT statement."},
                    "connection": _CONN,
                }, "required": ["sql"], "additionalProperties": False},
            ),
            ToolPolicy("run_sql", scope="database", label="Run SQL query"),
            _run_sql, lambda a: " ".join(str(a.get("sql", "")).split())[:90], "database",
        ),
        _tool(
            ToolSpec(
                "write_sql",
                "Change data with ONE INSERT, UPDATE or DELETE on a connection that allows changes. The user approves the exact "
                "statement first. UPDATE and DELETE must have a WHERE clause; schema changes are blocked. First use run_sql to "
                "check which rows will be affected, and tell the user what will change.",
                {"type": "object", "properties": {
                    "sql": {"type": "string", "description": "A single INSERT, UPDATE or DELETE statement."},
                    "connection": _CONN,
                }, "required": ["sql"], "additionalProperties": False},
            ),
            ToolPolicy("write_sql", scope="database", mutating=True, label="Change data in database"),
            _write_sql, lambda a: " ".join(str(a.get("sql", "")).split())[:120], "database_write",
        ),
    ]
