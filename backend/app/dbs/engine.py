"""Engines, read-only sessions and bounded query execution for the Database connector.

SQLAlchemy sync engines run in worker threads (drivers differ in async support).
Read-only is enforced twice: by the SQL validator, and by putting the database
session itself into read-only mode where the engine supports it. Every query ends
with a rollback, so nothing is ever committed on the read path.
"""

import datetime as dt
import decimal
import ssl
import time
import uuid
from urllib.parse import quote
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import Engine, create_engine, event, literal_column, select, table
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError, NoSuchModuleError, SQLAlchemyError
from sqlalchemy.pool import QueuePool

CONNECT_TIMEOUT_S = 10
QUERY_TIMEOUT_S = 20
MAX_ROWS = 200
MAX_WRITE_ROWS = 1000
CELL_CHARS = 500

DIALECT_LABEL = {"postgresql": "PostgreSQL", "mysql": "MySQL", "mariadb": "MariaDB", "mssql": "SQL Server",
                 "oracle": "Oracle", "sqlite": "SQLite"}
LIMIT_HINT = {
    "postgresql": "LIMIT n", "mysql": "LIMIT n", "mariadb": "LIMIT n", "sqlite": "LIMIT n",
    "mssql": "SELECT TOP n ... or ORDER BY ... OFFSET 0 ROWS FETCH NEXT n ROWS ONLY",
    "oracle": "FETCH FIRST n ROWS ONLY",
}
# Which connection types guarantee read-only at the database session (vs. only our SQL checks).
SESSION_ENFORCED = {"postgresql", "mysql", "mariadb", "sqlite", "oracle"}


class DbError(Exception):
    """Message is safe to show the user and the model (credentials are scrubbed)."""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    seconds: float
    rowcount: int = -1
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- URLs


def build_url(type_id: str, values: dict[str, Any], secret: dict[str, Any]) -> tuple[URL, dict[str, Any]]:
    """The SQLAlchemy URL and connect_args for a saved connection."""
    read_only = bool(values.get("read_only", True))
    tls = bool(values.get("ssl", True))
    if type_id == "other_db":
        try:
            return make_url(secret["url"]), {}
        except Exception as exc:
            raise DbError("The connection URL isn't valid. It should look like dialect+driver://user:password@host:port/database.") from exc
    if type_id == "sqlite":
        # mode=ro makes SQLite itself refuse writes; uri=true lets SQLAlchemy build the file: URI correctly.
        # The file: prefix is required, otherwise SQLite treats "x.db?mode=ro" as a literal (new, writable) file name.
        return URL.create("sqlite", database="file:" + quote(values["path"]), query={"mode": "ro" if read_only else "rw", "uri": "true"}), {}
    common = dict(username=values.get("username"), password=secret.get("password"), host=values.get("host"),
                  port=int(values["port"]) if values.get("port") else None, database=values.get("database"))
    if type_id == "postgres":
        return URL.create("postgresql+psycopg", **common, query={"sslmode": "require" if tls else "prefer"}), {"connect_timeout": CONNECT_TIMEOUT_S}
    if type_id == "mysql":
        ctx = None
        if tls:  # encrypt without verifying the server certificate, like Postgres sslmode=require
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        return URL.create("mysql+pymysql", **common), {"connect_timeout": CONNECT_TIMEOUT_S, **({"ssl": ctx} if ctx else {})}
    if type_id == "sqlserver":
        return URL.create("mssql+pymssql", **common, query={"charset": "utf8"}), {"login_timeout": CONNECT_TIMEOUT_S, "timeout": QUERY_TIMEOUT_S}
    if type_id == "oracle":
        common["database"] = None
        return URL.create("oracle+oracledb", **common, query={"service_name": values.get("database", "")}), {"tcp_connect_timeout": CONNECT_TIMEOUT_S}
    raise DbError(f"Unsupported database type '{type_id}'.")


def scrub(message: str, secret: dict[str, Any]) -> str:
    for v in secret.values():
        if isinstance(v, str) and len(v) >= 3:
            message = message.replace(v, "***")
    return message


def friendly(exc: Exception, secret: dict[str, Any]) -> DbError:
    """Turn a driver/SQLAlchemy exception into a short, safe message."""
    if isinstance(exc, NoSuchModuleError):
        return DbError("The database driver for this connection isn't installed on the server.")
    if isinstance(exc, ModuleNotFoundError):
        return DbError(f"The driver '{exc.name}' isn't installed on the server. Install it (pip install {exc.name}) and try again.")
    orig = getattr(exc, "orig", exc)
    text_ = str(orig).strip().splitlines()[0] if str(orig).strip() else type(orig).__name__
    low = text_.lower()
    if any(k in low for k in ("password authentication", "access denied", "login failed", "invalid username/password", "ora-01017")):
        text_ = "Sign-in was rejected: check the username and password."
    elif any(k in low for k in ("does not exist", "unknown database", "cannot open database", "ora-12514", "ora-12154")) and "relation" not in low and "column" not in low:
        text_ = "That database or service name wasn't found on the server."
    elif any(k in low for k in ("timed out", "timeout", "could not connect", "can't connect", "connection refused", "unable to connect", "name or service not known", "getaddrinfo")):
        text_ = "Couldn't reach the database server (check host, port, firewall and VPN)."
    return DbError(scrub(text_[:300], secret))


# ---------------------------------------------------------------- engines


def make_engine(type_id: str, values: dict[str, Any], secret: dict[str, Any], *, read_only: bool) -> Engine:
    url, connect_args = build_url(type_id, values, secret)
    try:
        engine = create_engine(url, poolclass=QueuePool, pool_size=2, max_overflow=0, pool_pre_ping=True,
                               pool_recycle=300, connect_args=connect_args)
    except (NoSuchModuleError, ModuleNotFoundError, ValueError, SQLAlchemyError) as exc:
        raise friendly(exc, secret) from exc
    name = engine.dialect.name
    timeout_ms = QUERY_TIMEOUT_S * 1000

    @event.listens_for(engine, "connect")
    def _session(dbapi, _rec):  # runs on every new physical connection
        def attempt(*statements: str) -> None:
            """Try each statement independently: a setting an older server doesn't know must not skip the others."""
            for stmt in statements:
                cur = dbapi.cursor()
                try:
                    cur.execute(stmt)
                    return
                except Exception:
                    try:
                        dbapi.rollback()
                    except Exception:
                        pass
                finally:
                    cur.close()

        if name == "postgresql":
            if read_only:
                attempt("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
            attempt(f"SET statement_timeout = {timeout_ms}")
        elif name in ("mysql", "mariadb"):
            if read_only:
                attempt("SET SESSION TRANSACTION READ ONLY")
            # MySQL counts milliseconds (SELECT only); MariaDB uses max_statement_time in seconds.
            attempt(f"SET SESSION MAX_EXECUTION_TIME = {timeout_ms}", f"SET SESSION max_statement_time = {QUERY_TIMEOUT_S}")
        elif name == "sqlite" and read_only:
            attempt("PRAGMA query_only = ON")
        elif name == "oracle":
            try:
                dbapi.call_timeout = timeout_ms
            except Exception:
                pass

    return engine


# ---------------------------------------------------------------- execution (blocking; run in a thread)


def _cell(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        return f"<binary {len(bytes(v))} bytes>"
    s = str(v)
    return s if len(s) <= CELL_CHARS else s[:CELL_CHARS] + "…"


def _execute(conn: Any, sql: str):
    """Run user SQL on the raw driver cursor with NO parameters.

    SQLAlchemy would pass an empty parameter tuple, and drivers that use '%' placeholders (pymysql, psycopg)
    then treat a literal '%' (LIKE 'A%') as a format character and fail. A bare execute(sql) is correct here.
    """
    cur = conn.connection.cursor()
    cur.execute(sql)
    return cur


def run_read(engine: Engine, sql: str, *, max_rows: int = MAX_ROWS) -> QueryResult:
    start = time.monotonic()
    name = engine.dialect.name
    try:
        with engine.connect() as conn:
            # Begin explicitly: the raw cursor below bypasses SQLAlchemy's autobegin, and a rollback or
            # commit on a transaction it doesn't know about would do nothing.
            trans = conn.begin()
            try:
                if name == "oracle":
                    conn.exec_driver_sql("SET TRANSACTION READ ONLY")
                cur = _execute(conn, sql)
                if not cur.description:
                    raise DbError("That statement doesn't return rows. Use a SELECT.")
                cols = [d[0] for d in cur.description]
                fetched = cur.fetchmany(max_rows + 1)
                cur.close()
            finally:
                trans.rollback()  # never commit on the read path
    except DbError:
        raise
    except Exception as exc:  # raw driver errors (not wrapped by SQLAlchemy) end up here too
        raise friendly(exc, {}) from exc
    truncated = len(fetched) > max_rows
    rows = [[_cell(v) for v in r] for r in fetched[:max_rows]]
    return QueryResult(cols, rows, truncated, time.monotonic() - start)


def run_write(engine: Engine, sql: str, *, max_rows: int = MAX_WRITE_ROWS) -> QueryResult:
    """One INSERT/UPDATE/DELETE in a transaction; rolled back if it touches more rows than allowed."""
    start = time.monotonic()
    try:
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                cur = _execute(conn, sql)
                count = cur.rowcount
                cur.close()
                if count is not None and count > max_rows:
                    trans.rollback()
                    raise DbError(f"That would change {count:,} rows, over the limit of {max_rows:,}. Nothing was changed; narrow the WHERE clause.")
                trans.commit()
            except DbError:
                raise
            except Exception:
                if trans.is_active:
                    trans.rollback()
                raise
    except DbError:
        raise
    except Exception as exc:
        raise friendly(exc, {}) from exc
    return QueryResult([], [], False, time.monotonic() - start, rowcount=count if count is not None else -1)


def server_version(engine: Engine) -> str:
    name = engine.dialect.name
    sql = {"postgresql": "SELECT version()", "mysql": "SELECT version()", "mariadb": "SELECT version()",
           "mssql": "SELECT @@VERSION", "oracle": "SELECT banner FROM v$version FETCH FIRST 1 ROWS ONLY",
           "sqlite": "SELECT sqlite_version()"}.get(name, "SELECT 1")
    with engine.connect() as conn:
        try:
            row = conn.exec_driver_sql(sql).fetchone()
        except DBAPIError:
            row = conn.exec_driver_sql("SELECT 1 FROM DUAL" if name == "oracle" else "SELECT 1").fetchone()
            return "version unavailable"
        finally:
            conn.rollback()
    return str(row[0]).splitlines()[0][:120] if row else ""


def describe_schema(engine: Engine, schema: str | None, table_name: str | None) -> str:
    """Compact, model-friendly description of the tables (or one table in detail, with sample rows)."""
    from sqlalchemy import inspect

    insp = inspect(engine)
    name = engine.dialect.name
    head = f"Dialect: {DIALECT_LABEL.get(name, name)}. Row limit syntax: {LIMIT_HINT.get(name, 'LIMIT n')}."
    if schema and schema not in insp.get_schema_names():
        return f"{head}\nNo schema named '{schema}'. Schemas: {', '.join(insp.get_schema_names()[:30])}."
    tables = sorted(insp.get_table_names(schema=schema))
    views = sorted(insp.get_view_names(schema=schema))
    where = f"Schema: {schema}" if schema else f"Schema: {insp.default_schema_name or '(default)'}"
    if table_name:
        match = next((t for t in tables + views if t.lower() == table_name.lower()), None)
        if match is None:
            close = [t for t in tables + views if table_name.lower() in t.lower()][:10]
            return f"{head}\nNo table '{table_name}' in {where}." + (f" Similar: {', '.join(close)}." if close else f" Tables: {', '.join((tables + views)[:40])}.")
        pk = set(insp.get_pk_constraint(match, schema=schema).get("constrained_columns") or [])
        fks = {c: f"{fk['referred_table']}.{fk['referred_columns'][i]}" for fk in insp.get_foreign_keys(match, schema=schema)
               for i, c in enumerate(fk["constrained_columns"])}
        lines = [f"{head}\n{where}\nTable {match}:"]
        for col in insp.get_columns(match, schema=schema):
            flags = (" PK" if col["name"] in pk else "") + (f" -> {fks[col['name']]}" if col["name"] in fks else "") + ("" if col.get("nullable", True) else " NOT NULL")
            lines.append(f"  {col['name']} {str(col['type'])}{flags}")
        try:
            sample = select(literal_column("*")).select_from(table(match, schema=schema)).limit(3)
            res = run_read(engine, str(sample.compile(engine, compile_kwargs={"literal_binds": True})), max_rows=3)
            if res.rows:
                lines.append("Sample rows:")
                lines += ["  " + " | ".join(str(v) for v in r) for r in res.rows]
        except Exception:
            pass
        return "\n".join(lines)
    lines = [f"{head}\n{where}. {len(tables)} tables, {len(views)} views."]
    detailed = len(tables) + len(views) <= 40
    for t in tables + views:
        if detailed:
            cols = ", ".join(c["name"] for c in insp.get_columns(t, schema=schema)[:25])
            lines.append(f"  {t}{' (view)' if t in views else ''}: {cols}")
        else:
            lines.append(f"  {t}")
    if not detailed:
        lines.append("Too many tables to list columns; call describe_database again with a table name for its columns.")
    return "\n".join(lines)
