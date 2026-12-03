"""The tamper-evident audit trail: chain, tampering, sealing older entries, concurrency, and the sinks."""

import asyncio
import json
import socket
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import delete, select, text, update

from app.models import AuditLog
from app.security.audit import GENESIS, AuditTrail, FileSink, SyslogSink, WebhookSink, canonical, _iso

SECRET = "test-secret-for-the-chain"


async def fill(trail, n=6, user="u1"):
    for i in range(n):
        await trail.write(user_id=user, session_id="s", action=f"tool_{i}", decision="auto", status="ok", params={"i": i, "nested": {"k": "v"}},
                          detail=f"entry {i}", tokens=i, cost_usd=i * 0.01)


@pytest.fixture
def trail(db, tmp_path, user_id):
    return AuditTrail(db.sessionmaker, SECRET, file_sink=FileSink(tmp_path / "audit"))


async def raw(db, sql, **params):
    async with db.engine.begin() as conn:
        await conn.execute(text(sql), params)


async def seqs(db):
    async with db.sessionmaker() as s:
        return [r.seq for r in (await s.scalars(select(AuditLog).order_by(AuditLog.seq))).all()]


async def test_entries_form_a_hash_chain_that_verifies(trail, db, user_id):
    await fill(trail, 6, user_id)
    rep = await trail.verify()
    assert rep.ok and rep.checked == 6 and rep.legacy_unchained == 0 and not rep.problems
    async with db.sessionmaker() as s:
        rows = (await s.scalars(select(AuditLog).order_by(AuditLog.seq))).all()
    assert [r.seq for r in rows] == [1, 2, 3, 4, 5, 6]
    assert rows[0].prev_hash == GENESIS and all(rows[i].prev_hash == rows[i - 1].entry_hash for i in range(1, 6))
    assert len({r.entry_hash for r in rows}) == 6 and rep.head_hash == rows[-1].entry_hash


async def test_changing_an_entry_is_detected_at_that_entry(trail, db, user_id):
    await fill(trail, 6, user_id)
    await raw(db, "UPDATE audit_log SET detail = 'nothing to see here' WHERE seq = 3")
    rep = await trail.verify()
    assert not rep.ok and [(p["seq"], p["kind"]) for p in rep.problems] == [(3, "modified")]  # only that entry is flagged


async def test_changing_what_was_decided_or_the_parameters_is_detected(trail, db, user_id):
    await fill(trail, 4, user_id)
    await raw(db, "UPDATE audit_log SET decision = 'approved' WHERE seq = 2")
    await raw(db, "UPDATE audit_log SET params = '{\"i\": 999}' WHERE seq = 4")
    assert {(p["seq"], p["kind"]) for p in (await trail.verify()).problems} == {(2, "modified"), (4, "modified")}


async def test_deleting_an_entry_from_the_middle_is_detected(trail, db, user_id):
    await fill(trail, 6, user_id)
    await raw(db, "DELETE FROM audit_log WHERE seq = 3")
    rep = await trail.verify()
    assert not rep.ok and rep.problems[0]["kind"] == "gap" and rep.problems[0]["seq"] == 4 and "3..3" in rep.problems[0]["message"]


async def test_reordering_or_rewriting_the_links_is_detected(trail, db, user_id):
    await fill(trail, 5, user_id)
    await raw(db, "UPDATE audit_log SET prev_hash = :h WHERE seq = 3", h="f" * 64)
    assert any(p["seq"] == 3 and p["kind"] == "chain" for p in (await trail.verify()).problems)


async def test_recomputing_the_chain_without_the_key_does_not_pass(trail, db, user_id):
    """An attacker with database access rewrites an entry AND recomputes the hashes, but doesn't have the key."""
    await fill(trail, 4, user_id)
    forger = AuditTrail(db.sessionmaker, "a-different-secret")
    async with db.sessionmaker() as s:
        rows = (await s.scalars(select(AuditLog).order_by(AuditLog.seq))).all()
        prev = GENESIS
        for row in rows:
            if row.seq == 2:
                row.detail = "forged"
            row.prev_hash = prev
            from app.security.audit import _fields

            row.entry_hash = prev = forger._hash(row.prev_hash, _fields(row))
        await s.commit()
    rep = await trail.verify()
    assert not rep.ok and rep.problems[0]["seq"] == 1  # the very first rewritten hash is already wrong


async def test_truncating_the_end_is_caught_by_the_off_database_copy(trail, db, user_id):
    await fill(trail, 5, user_id)
    assert (await trail.verify(deep=True)).ok
    await raw(db, "DELETE FROM audit_log WHERE seq IN (4, 5)")
    assert (await trail.verify()).ok  # the chain alone can't see a clipped tail...
    deep = await trail.verify(deep=True)  # ...but the copy kept elsewhere can
    assert not deep.ok and deep.deep["missing_from_database"] == [4, 5]
    assert {p["kind"] for p in deep.problems} == {"missing_from_database"}


async def test_the_copy_also_catches_a_database_that_was_rewritten_consistently(trail, db, user_id):
    await fill(trail, 3, user_id)
    async with db.sessionmaker() as s:
        await s.execute(update(AuditLog).where(AuditLog.seq == 2).values(entry_hash="0" * 64))
        await s.commit()
    deep = await trail.verify(deep=True)
    assert not deep.ok and deep.deep["differs"] == [2]


async def test_entries_from_before_tamper_evidence_are_sealed_once_and_the_chain_continues(trail, db, user_id):
    async with db.sessionmaker() as s:  # older rows, written without hashes
        for i in range(3):
            s.add(AuditLog(user_id=user_id, action=f"old_{i}", decision="auto", status="ok", params={}, ts=datetime(2026, 1, 1 + i, tzinfo=UTC)))
        await s.commit()
    assert (await trail.verify()).legacy_unchained == 3
    assert await trail.seal_legacy() == 3
    assert await trail.seal_legacy() == 0  # idempotent
    assert (await trail.verify()).ok and (await trail.verify()).legacy_unchained == 0
    await fill(trail, 2, user_id)
    assert await seqs(db) == [1, 2, 3, 4, 5] and (await trail.verify()).ok
    await raw(db, "UPDATE audit_log SET action = 'changed' WHERE seq = 1")  # even sealed history can no longer be altered quietly
    assert not (await trail.verify()).ok


async def test_many_simultaneous_writers_still_produce_one_unbroken_chain(trail, db, user_id):
    await asyncio.gather(*(trail.write(user_id=user_id, session_id=None, action=f"a{i}", decision="auto", status="ok") for i in range(40)))
    assert await seqs(db) == list(range(1, 41))
    assert (await trail.verify()).ok


async def test_a_second_trail_over_the_same_database_continues_the_chain(db, trail, tmp_path, user_id):
    await fill(trail, 3, user_id)
    after_restart = AuditTrail(db.sessionmaker, SECRET, file_sink=FileSink(tmp_path / "audit"))
    await fill(after_restart, 2, user_id)
    assert await seqs(db) == [1, 2, 3, 4, 5] and (await after_restart.verify(deep=True)).ok


async def test_the_chain_key_comes_from_the_secret_so_a_different_secret_fails_verification(db, trail, user_id):
    await fill(trail, 3, user_id)
    assert not (await AuditTrail(db.sessionmaker, "changed-secret").verify()).ok


def test_timestamps_hash_the_same_whatever_the_database_returns():
    aware = datetime(2026, 12, 2, 8, 30, 15, 123456, tzinfo=UTC)
    assert _iso(aware) == _iso(aware.replace(tzinfo=None)) == "2026-12-02T08:30:15.123456+00:00"
    assert canonical({"b": 1, "a": {"z": 1, "y": 2}}) == '{"a":{"y":2,"z":1},"b":1}'


# ---------------------------------------------------------------- sinks


async def test_the_file_copy_holds_every_entry_as_one_json_line(trail, tmp_path, user_id):
    await fill(trail, 3, user_id)
    lines = [json.loads(line) for f in sorted((tmp_path / "audit").glob("audit-*.jsonl")) for line in f.read_text().splitlines()]
    assert [e["seq"] for e in lines] == [1, 2, 3] and lines[2]["action"] == "tool_2" and lines[2]["prev_hash"] == lines[1]["entry_hash"]


async def test_a_webhook_receives_signed_entries_and_a_dead_webhook_never_blocks_the_action(db, tmp_path, user_id, caplog):
    got: list[httpx.Request] = []

    def handler(request):
        got.append(request)
        return httpx.Response(200)

    hook = WebhookSink("https://siem.example.com/audit", "whsec", transport=httpx.MockTransport(handler))
    trail = AuditTrail(db.sessionmaker, SECRET, [hook], FileSink(tmp_path / "a"))
    await fill(trail, 2, user_id)
    await trail.aclose()
    assert len(got) == 2
    import hashlib
    import hmac

    body = got[0].content
    assert got[0].headers["X-EphimerAI-Signature"] == "sha256=" + hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    assert json.loads(body)["seq"] == 1

    def dead(request):
        raise httpx.ConnectError("down")

    trail2 = AuditTrail(db.sessionmaker, SECRET, [WebhookSink("https://down.example.com", transport=httpx.MockTransport(dead))])
    entry = await trail2.write(user_id=user_id, session_id=None, action="still_audited", decision="auto", status="ok")
    await trail2.aclose()
    assert entry["seq"] == 3 and (await trail2.verify()).ok  # the failure is logged, the audit entry is not lost


async def test_a_syslog_server_receives_the_entries(db, user_id):
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(3)
    trail = AuditTrail(db.sessionmaker, SECRET, [SyslogSink(f"127.0.0.1:{udp.getsockname()[1]}")])
    await trail.write(user_id=user_id, session_id=None, action="send_email", decision="approved", status="ok")
    await trail.aclose()  # network sinks send in the background; wait for it (a blocking recv would stall the event loop)
    data = udp.recv(65535).decode()
    udp.close()
    assert "ephimerai-audit" in data and '"action":"send_email"' in data and '"entry_hash":"' in data
