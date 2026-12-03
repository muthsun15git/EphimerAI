"""Versioned schema migrations.

`create_all` creates missing tables but never adds columns to existing ones, so any change to an existing table
needs a migration. Migrations are ordered, recorded in `schema_migrations`, and idempotent (a fresh database that
already has the columns just records them as applied). Before the first pending migration touches a SQLite
database it is copied to `data/backups/`, so a bad migration is always recoverable.
"""

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

from app.config import Settings
from app.db import Database

log = logging.getLogger(__name__)
KEEP_BACKUPS = 10


@dataclass(frozen=True)
class Migration:
    id: str
    description: str
    apply: Callable[[Connection], None]


def add_columns(conn: Connection, table: str, columns: dict[str, str]) -> list[str]:
    """ALTER TABLE ... ADD COLUMN for each missing column. Returns the names added."""
    existing = {c["name"] for c in inspect(conn).get_columns(table)}
    added = []
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(text(f'ALTER TABLE {table} ADD COLUMN {name} {ddl}'))
            added.append(name)
    return added


def _m0001_audit_chain(conn: Connection) -> None:
    add_columns(conn, "audit_log", {"seq": "INTEGER", "prev_hash": "VARCHAR(64)", "entry_hash": "VARCHAR(64)",
                                    "approval_id": "VARCHAR(32)"})
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_audit_log_seq ON audit_log (seq)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_log_approval_id ON audit_log (approval_id)"))


def _m0002_email_proof(conn: Connection) -> None:
    # Existing accounts start unproven: whether their key was ever emailed isn't known, so they link a provider once
    # from Settings (or get the flag with their next emailed key).
    add_columns(conn, "accounts", {"key_emailed": "BOOLEAN NOT NULL DEFAULT 0", "email_verified": "BOOLEAN NOT NULL DEFAULT 0"})


MIGRATIONS: tuple[Migration, ...] = (
    Migration("0001_audit_chain", "Hash-chain columns and approval link on the audit log", _m0001_audit_chain),
    Migration("0002_email_proof", "Record whether an account's email address is proven", _m0002_email_proof),
)


def _has_data(db_file: Path) -> bool:
    """False for a brand-new database (nothing worth backing up)."""
    con = sqlite3.connect(db_file)
    try:
        return con.execute("SELECT count(*) FROM users").fetchone()[0] > 0
    except sqlite3.OperationalError:
        return True  # no users table: an unusual database, so err on the side of keeping a copy
    finally:
        con.close()


def _backup_sqlite(db_file: Path, backup_dir: Path, tag: str) -> Path | None:
    if not db_file.exists() or db_file.stat().st_size == 0 or not _has_data(db_file):
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"assistant-{datetime.now(UTC):%Y%m%dT%H%M%S}-before-{tag}.db"
    src, dst = sqlite3.connect(db_file), sqlite3.connect(target)
    try:
        src.backup(dst)  # consistent even while the app has the database open
    finally:
        dst.close()
        src.close()
    old = sorted(backup_dir.glob("assistant-*.db"))[:-KEEP_BACKUPS]
    for f in old:
        f.unlink(missing_ok=True)
    return target


async def run_migrations(db: Database, settings: Settings, migrations: tuple[Migration, ...] | None = None) -> list[str]:
    """Apply pending migrations in order. Returns the ids applied (empty when up to date)."""
    todo_all = migrations if migrations is not None else MIGRATIONS

    def pending(conn: Connection) -> list[Migration]:
        conn.execute(text("CREATE TABLE IF NOT EXISTS schema_migrations (id VARCHAR(64) PRIMARY KEY, applied_at VARCHAR(40) NOT NULL)"))
        done = {r[0] for r in conn.execute(text("SELECT id FROM schema_migrations"))}
        return [m for m in todo_all if m.id not in done]

    async with db.engine.begin() as conn:
        todo = await conn.run_sync(pending)
    if not todo:
        return []
    if db.is_sqlite:
        backup = _backup_sqlite(settings.data_dir / "assistant.db", settings.data_dir / "backups", todo[0].id)
        if backup:
            log.info("Backed up the database to %s before migrating", backup)
    applied: list[str] = []
    for m in todo:
        async with db.engine.begin() as conn:  # one transaction per migration: it applies fully or not at all
            if db.is_sqlite:
                # Python's sqlite3 does not open a transaction before DDL, so without this a failed migration
                # would leave its ALTER TABLEs committed. An explicit BEGIN makes them roll back with the rest.
                await conn.exec_driver_sql("BEGIN")
            await conn.run_sync(m.apply)
            await conn.execute(text("INSERT INTO schema_migrations (id, applied_at) VALUES (:id, :at)"),
                               {"id": m.id, "at": datetime.now(UTC).isoformat()})
        log.info("Applied migration %s: %s", m.id, m.description)
        applied.append(m.id)
    return applied
