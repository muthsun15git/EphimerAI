import sqlite3

import pytest
from sqlalchemy import text

from app.db import Database
from app.migrations import KEEP_BACKUPS, Migration, add_columns, run_migrations

LEGACY_AUDIT = """
CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, display_name VARCHAR(120) NOT NULL, created_at DATETIME);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY, ts DATETIME, user_id VARCHAR(36) NOT NULL, session_id VARCHAR(64), action VARCHAR(96) NOT NULL,
    decision VARCHAR(16) NOT NULL, status VARCHAR(16) NOT NULL, params JSON, detail TEXT, tokens INTEGER, cost_usd FLOAT
);
"""


def legacy_db(settings):
    """A database as it was before this migration existed, with rows in it."""
    path = settings.data_dir / "assistant.db"
    con = sqlite3.connect(path)
    con.executescript(LEGACY_AUDIT)
    con.execute("INSERT INTO users VALUES ('u1', 'Owner', '2026-01-01')")
    con.executemany("INSERT INTO audit_log (ts,user_id,action,decision,status,params,tokens,cost_usd) VALUES ('2026-01-01',?,?,?,?,?,0,0)",
                    [("u1", "send_email", "approved", "ok", '{"to": "a@b.c"}'), ("u1", "run_sql", "auto", "ok", "{}")])
    con.commit()
    con.close()
    return path


async def cols(db, table):
    async with db.engine.connect() as conn:
        return {r[1] for r in (await conn.execute(text(f"PRAGMA table_info({table})"))).all()}


async def test_a_legacy_database_is_upgraded_in_place_without_losing_rows(settings):
    path = legacy_db(settings)
    db = Database(settings)
    await db.create_all()  # creates the new tables, leaves the old audit_log alone
    assert "seq" not in await cols(db, "audit_log")

    applied = await run_migrations(db, settings)
    assert applied == ["0001_audit_chain", "0002_email_proof"]
    assert {"seq", "prev_hash", "entry_hash", "approval_id"} <= await cols(db, "audit_log")
    async with db.engine.connect() as conn:
        rows = (await conn.execute(text("SELECT action, decision, params FROM audit_log ORDER BY id"))).all()
        recorded = [r[0] for r in (await conn.execute(text("SELECT id FROM schema_migrations"))).all()]
        indexes = {r[0] for r in (await conn.execute(text("SELECT name FROM sqlite_master WHERE type='index'"))).all()}
    assert [r[0] for r in rows] == ["send_email", "run_sql"] and "a@b.c" in rows[0][2]  # data intact
    assert recorded == ["0001_audit_chain", "0002_email_proof"] and "ix_audit_log_seq" in indexes
    backups = list((settings.data_dir / "backups").glob("assistant-*-before-0001_audit_chain.db"))
    assert len(backups) == 1
    old = sqlite3.connect(backups[0])  # the backup is the pre-migration database
    assert "seq" not in {r[1] for r in old.execute("PRAGMA table_info(audit_log)")} and old.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 2
    await db.dispose()


async def test_running_again_does_nothing_and_a_fresh_database_just_records_it(settings):
    db = Database(settings)
    await db.create_all()  # fresh: the models already have the columns
    assert await run_migrations(db, settings) == ["0001_audit_chain", "0002_email_proof"]  # recorded, nothing altered, no backup of an empty db
    assert await run_migrations(db, settings) == []
    assert not (settings.data_dir / "backups").exists() or not list((settings.data_dir / "backups").glob("*.db"))
    await db.dispose()


async def test_a_failing_migration_rolls_back_completely_and_stops(settings):
    legacy_db(settings)
    db = Database(settings)
    await db.create_all()

    def good(conn):
        add_columns(conn, "audit_log", {"extra_a": "INTEGER"})

    def bad(conn):
        add_columns(conn, "audit_log", {"extra_b": "INTEGER"})
        raise RuntimeError("boom")

    def never(conn):
        add_columns(conn, "audit_log", {"extra_c": "INTEGER"})

    plan = (Migration("t1", "ok", good), Migration("t2", "fails after altering", bad), Migration("t3", "after the failure", never))
    with pytest.raises(RuntimeError, match="boom"):
        await run_migrations(db, settings, plan)
    have = await cols(db, "audit_log")
    assert "extra_a" in have            # the one that succeeded stays
    assert "extra_b" not in have        # the failed one left nothing half-done
    assert "extra_c" not in have        # and nothing after it ran
    async with db.engine.connect() as conn:
        assert [r[0] for r in (await conn.execute(text("SELECT id FROM schema_migrations ORDER BY id"))).all()] == ["t1"]
    # fix the migration and carry on: only the unfinished ones run
    fixed = (plan[0], Migration("t2", "now fine", good), plan[2])
    assert await run_migrations(db, settings, fixed) == ["t2", "t3"]
    await db.dispose()


async def test_old_backups_are_pruned(settings):
    legacy_db(settings)
    backup_dir = settings.data_dir / "backups"
    backup_dir.mkdir()
    for i in range(KEEP_BACKUPS + 4):
        (backup_dir / f"assistant-2026010{i % 9}T0000{i:02d}-before-x.db").write_bytes(b"old")
    db = Database(settings)
    await db.create_all()
    await run_migrations(db, settings)
    assert len(list(backup_dir.glob("assistant-*.db"))) == KEEP_BACKUPS
    assert any("before-0001_audit_chain" in f.name for f in backup_dir.glob("assistant-*.db"))  # the new one is kept
    await db.dispose()
