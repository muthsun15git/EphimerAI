"""SQL safety checks, run before anything reaches a database.

Read queries must parse as one plain SELECT (or SHOW / DESCRIBE): no data-modifying
statements anywhere in the tree (Postgres allows them inside CTEs), no SELECT INTO,
no row locks, and none of the functions that touch the server, files, the network or
sequences. Anything the parser can't understand is refused rather than guessed at.

This is one layer. The database session is also set read-only where the engine supports
it, and the user should connect with a read-only login (see docs).
"""

import sqlglot
from sqlglot import exp

DIALECTS = {"postgresql": "postgres", "mysql": "mysql", "mariadb": "mysql", "mssql": "tsql", "oracle": "oracle", "sqlite": "sqlite"}

_FORBIDDEN_NODES = {
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterTable", "AlterColumn", "Command", "TruncateTable",
    "Grant", "Revoke", "Copy", "LoadData", "Into", "Lock", "Set", "SetItem", "Pragma", "Use", "Analyze", "Kill", "Commit",
    "Rollback", "Transaction", "Attach", "Detach", "Declare", "Refresh", "Comment", "Cache", "Uncache", "Execute", "Call",
}
_BLOCKED_FUNCTIONS = {
    "pg_sleep", "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file", "pg_terminate_backend",
    "pg_cancel_backend", "pg_reload_conf", "set_config", "nextval", "setval", "load_file", "sleep", "benchmark", "get_lock",
    "release_lock", "sys_exec", "sys_eval", "openrowset", "opendatasource", "openquery", "sp_executesql", "waitfor",
}
_BLOCKED_PREFIXES = ("dblink", "lo_", "xp_", "utl_", "dbms_", "pg_advisory", "pg_file", "sp_oa")
_BLOCKED_PACKAGES = ("utl_", "dbms_", "xp_", "sp_oa", "dblink")

MAX_SQL_CHARS = 20_000


class SqlRejected(ValueError):
    """The statement isn't allowed; the message tells the model/user why."""


def dialect_for(name: str) -> str | None:
    return DIALECTS.get(name)


def _parse(sql: str, dialect: str | None) -> exp.Expression:
    sql = sql.strip().rstrip(";").strip()
    if not sql:
        raise SqlRejected("The SQL is empty.")
    if len(sql) > MAX_SQL_CHARS:
        raise SqlRejected("The SQL is too long.")
    try:
        statements = [s for s in sqlglot.parse(sql, read=dialect) if s is not None]
    except sqlglot.errors.SqlglotError as exc:
        raise SqlRejected(f"Couldn't parse that SQL ({str(exc).splitlines()[0][:120]}). Rewrite it more simply.") from exc
    if len(statements) != 1:
        raise SqlRejected("Send exactly one SQL statement at a time.")
    return statements[0]


def _check_node(node: exp.Expression) -> None:
    """Function and package checks shared by the read and write validators."""
    if isinstance(node, exp.Identifier):
        # Package-qualified calls (UTL_HTTP.REQUEST, DBMS_LOCK.SLEEP, sys.xp_cmdshell) carry the danger on the qualifier.
        low = str(node.this).lower()
        if low.startswith(_BLOCKED_PACKAGES):
            raise SqlRejected(f"'{node.this}' isn't allowed.")
        return
    fn = None
    if isinstance(node, exp.Anonymous):
        fn = str(node.name)
    elif isinstance(node, exp.Func):
        fn = node.sql_name()
    if fn:
        low = fn.lower()
        if low in _BLOCKED_FUNCTIONS or low.startswith(_BLOCKED_PREFIXES):
            raise SqlRejected(f"The function {fn}() isn't allowed.")


def _scan(tree: exp.Expression) -> None:
    for node in tree.walk():
        name = type(node).__name__
        if name in _FORBIDDEN_NODES:
            raise SqlRejected(f"{name.upper()} isn't allowed here.")
        _check_node(node)


def check_read(sql: str, dialect: str | None) -> str:
    """Return the cleaned statement if it is a safe, single, read-only query."""
    tree = _parse(sql, dialect)
    if not isinstance(tree, (exp.Select, exp.SetOperation, exp.Subquery, exp.Describe, exp.Show)):
        raise SqlRejected("Only SELECT queries are allowed on a read-only connection.")
    _scan(tree)
    return sql.strip().rstrip(";").strip()


def check_write(sql: str, dialect: str | None) -> tuple[str, str]:
    """For connections that allow changes: one INSERT, UPDATE or DELETE. Returns (sql, kind).

    UPDATE and DELETE must have a WHERE clause; schema changes, TRUNCATE, grants and the like are refused.
    """
    tree = _parse(sql, dialect)
    if not isinstance(tree, (exp.Insert, exp.Update, exp.Delete)):
        raise SqlRejected("Only a single INSERT, UPDATE or DELETE is allowed. Schema changes and other commands are blocked.")
    if isinstance(tree, (exp.Update, exp.Delete)) and tree.args.get("where") is None:
        raise SqlRejected(f"{type(tree).__name__.upper()} needs a WHERE clause so it can't change every row.")
    for node in tree.walk():
        name = type(node).__name__
        if node is not tree and name in _FORBIDDEN_NODES - {"Insert", "Update", "Delete"}:
            raise SqlRejected(f"{name.upper()} isn't allowed here.")
        _check_node(node)
    return sql.strip().rstrip(";").strip(), type(tree).__name__.upper()
