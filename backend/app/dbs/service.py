"""Database connections: resolve by name, describe schemas, run guarded reads and approved writes."""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.dbs import engine as eng
from app.dbs.validate import SqlRejected, check_read, check_write, dialect_for
from app.security.vault import Vault

log = logging.getLogger(__name__)

KIND = "connection"
DB_TYPES = ("postgres", "mysql", "sqlserver", "oracle", "sqlite", "other_db")


@dataclass
class DbConn:
    type_id: str
    conn_id: str
    label: str
    read_only: bool
    meta: dict[str, Any]


class DatabaseService:
    def __init__(self, vault: Vault, sessionmaker: async_sessionmaker):
        self._vault = vault
        self._sm = sessionmaker
        self._engines: dict[tuple[str, str, bool], tuple[str, Engine]] = {}

    async def aclose(self) -> None:
        for _, e in self._engines.values():
            await asyncio.to_thread(e.dispose)
        self._engines.clear()

    # ---------------------------------------------------------------- connections

    async def connections(self, user_id: str) -> list[DbConn]:
        async with self._sm() as db:
            infos = await self._vault.info(db, user_id, KIND)
        out = []
        for i in infos:
            type_id, _, conn_id = i.name.partition(":")
            if type_id in DB_TYPES:
                out.append(DbConn(type_id, conn_id, i.meta.get("label", conn_id), bool((i.meta.get("values") or {}).get("read_only", True)), i.meta))
        return out

    async def scopes(self, user_id: str) -> set[str]:
        conns = await self.connections(user_id)
        scopes = {"database"} if conns else set()
        if any(not c.read_only for c in conns):
            scopes.add("database_write")
        return scopes

    async def resolve(self, user_id: str, name: str | None, *, writable: bool = False) -> DbConn:
        conns = [c for c in await self.connections(user_id) if not writable or not c.read_only]
        if not conns:
            raise eng.DbError("No database connection allows changes. Turn off read-only for one on the Connections page." if writable
                           else "No database is connected. Add one on the Connections page.")
        if name:
            n = name.strip().lower()
            hits = [c for c in conns if n in c.label.lower() or n == c.conn_id]
            exact = [c for c in hits if c.label.lower() == n]
            hits = exact or hits
            if len(hits) == 1:
                return hits[0]
            avail = ", ".join(c.label for c in (hits or conns))
            raise eng.DbError(f"'{name}' matches {'several connections' if hits else 'no connection'}. Available: {avail}.")
        if len(conns) > 1:
            raise eng.DbError(f"Which database? Available: {', '.join(c.label for c in conns)}.")
        return conns[0]

    async def _engine(self, user_id: str, conn: DbConn, *, write: bool) -> Engine:
        key = (user_id, f"{conn.type_id}:{conn.conn_id}", write)
        stamp = str(conn.meta.get("updated_at"))
        cached = self._engines.get(key)
        if cached and cached[0] == stamp:
            return cached[1]
        async with self._sm() as db:
            secret = await self._vault.get(db, user_id, KIND, f"{conn.type_id}:{conn.conn_id}") or {}
        try:
            e = await asyncio.to_thread(eng.make_engine, conn.type_id, conn.meta.get("values", {}), secret, read_only=not write)
        except eng.DbError:
            raise
        if cached:
            await asyncio.to_thread(cached[1].dispose)  # connection was edited: drop the old pool
        self._engines[key] = (stamp, e)
        return e

    async def forget(self, user_id: str, type_id: str, conn_id: str) -> None:
        for key in [k for k in self._engines if k[0] == user_id and k[1] == f"{type_id}:{conn_id}"]:
            _, e = self._engines.pop(key)
            await asyncio.to_thread(e.dispose)

    # ---------------------------------------------------------------- operations

    async def test(self, user_id: str, type_id: str, conn_id: str) -> dict[str, Any]:
        """A real check: sign in and ask the server for its version."""
        conn = next((c for c in await self.connections(user_id) if c.type_id == type_id and c.conn_id == conn_id), None)
        if conn is None:
            raise eng.DbError("Connection not found.")
        try:
            e = await self._engine(user_id, conn, write=not conn.read_only)
            version = await asyncio.to_thread(eng.server_version, e)
        except eng.DbError as exc:
            return {"ok": False, "level": "unreachable", "text": str(exc)}
        except Exception as exc:
            async with self._sm() as db:
                secret = await self._vault.get(db, user_id, KIND, f"{type_id}:{conn_id}") or {}
            return {"ok": False, "level": "unreachable", "text": str(eng.friendly(exc, secret))}
        name = e.dialect.name
        if conn.read_only:
            guard = ("Read-only is enforced by the database session and the assistant's SQL checks."
                     if name in eng.SESSION_ENFORCED else
                     "Read-only is enforced by the assistant's SQL checks only. For a hard guarantee, connect with a read-only database login.")
        else:
            guard = "Changes are allowed (one INSERT/UPDATE/DELETE at a time, each approved by you)."
        return {"ok": True, "level": "verified", "text": f"Connected to {version}. {guard}"}

    async def describe(self, user_id: str, name: str | None, table: str | None, schema: str | None) -> str:
        conn = await self.resolve(user_id, name)
        e = await self._engine(user_id, conn, write=False)
        try:
            text = await asyncio.to_thread(eng.describe_schema, e, schema, table)
        except eng.DbError:
            raise
        except Exception as exc:
            raise eng.friendly(exc, {}) from exc
        return f"Connection: {conn.label} ({'read-only' if conn.read_only else 'changes allowed with approval'})\n{text}"

    async def read(self, user_id: str, name: str | None, sql: str) -> tuple[DbConn, eng.QueryResult, str]:
        conn = await self.resolve(user_id, name)
        e = await self._engine(user_id, conn, write=False)
        try:
            clean = check_read(sql, dialect_for(e.dialect.name))
        except SqlRejected as exc:
            raise eng.DbError(str(exc)) from exc
        return conn, await asyncio.to_thread(eng.run_read, e, clean), clean

    async def write(self, user_id: str, name: str | None, sql: str) -> tuple[DbConn, eng.QueryResult, str]:
        conn = await self.resolve(user_id, name, writable=True)
        e = await self._engine(user_id, conn, write=True)
        try:
            clean, kind = check_write(sql, dialect_for(e.dialect.name))
        except SqlRejected as exc:
            raise eng.DbError(str(exc)) from exc
        return conn, await asyncio.to_thread(eng.run_write, e, clean), clean
