"""Tamper-evident audit trail.

Every entry stores `prev_hash` (the previous entry's hash) and its own `entry_hash`, an HMAC-SHA256 over the entry's
contents plus the previous hash, keyed with a key derived from APP_SECRET. Changing, reordering or deleting a row in
the middle of the log breaks the chain from that point on, and without the key the chain can't be recomputed
convincingly from database access alone.

A chain held only in the database can still be truncated at its end, so each entry is also sent to *sinks*: an
append-only JSONL file by default, optionally a webhook or syslog. `verify(deep=True)` cross-checks the database
against that off-database copy, which catches deleted tail entries and recomputed history.

Sinks are best effort: a failing sink is logged and never blocks or fails the action being audited.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import logging.handlers
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import AuditLog

log = logging.getLogger(__name__)
GENESIS = "0" * 64


def _iso(ts: datetime) -> str:
    """One stable text form for a timestamp whatever the database returns (naive means UTC)."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).isoformat(timespec="microseconds")


def canonical(entry: dict[str, Any]) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _fields(row: AuditLog) -> dict[str, Any]:
    return {
        "seq": row.seq, "ts": _iso(row.ts), "user_id": row.user_id, "session_id": row.session_id, "action": row.action,
        "decision": row.decision, "status": row.status, "params": row.params or {}, "detail": row.detail,
        "tokens": row.tokens or 0, "cost_usd": float(row.cost_usd or 0.0), "approval_id": row.approval_id,
    }


# ---------------------------------------------------------------- sinks


class AuditSink(Protocol):
    async def emit(self, entry: dict[str, Any]) -> None: ...


class FileSink:
    """Append-only JSONL, one file per month. The off-database copy that `verify(deep=True)` compares against."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self._lock = asyncio.Lock()

    async def emit(self, entry: dict[str, Any]) -> None:
        path = self.dir / f"audit-{entry['ts'][:7]}.jsonl"
        line = canonical(entry) + "\n"
        async with self._lock:
            await asyncio.to_thread(self._append, path, line)

    def _append(self, path: Path, line: str) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(line)

    def read_all(self) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for path in sorted(self.dir.glob("audit-*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                    out[int(e["seq"])] = e
                except (ValueError, KeyError):
                    continue
        return out


class WebhookSink:
    """POSTs each entry as JSON, signed with an HMAC header so the receiver can check it came from us."""

    def __init__(self, url: str, secret: str = "", transport: httpx.AsyncBaseTransport | None = None):
        self.url, self.secret, self._transport = url, secret, transport

    async def emit(self, entry: dict[str, Any]) -> None:
        body = canonical(entry).encode()
        headers = {"Content-Type": "application/json"}
        if self.secret:
            headers["X-EphimerAI-Signature"] = "sha256=" + hmac.new(self.secret.encode(), body, hashlib.sha256).hexdigest()
        async with httpx.AsyncClient(timeout=5, transport=self._transport) as http:
            resp = await http.post(self.url, content=body, headers=headers)
            resp.raise_for_status()


class SyslogSink:
    """Sends each entry to a syslog server ("host:port" over UDP, or a socket path such as /dev/log)."""

    def __init__(self, address: str):
        target: Any = address
        if ":" in address and not address.startswith("/"):
            host, _, port = address.rpartition(":")
            target = (host, int(port))
        handler = logging.handlers.SysLogHandler(address=target)
        self._logger = logging.getLogger("ephimerai.audit.syslog")
        self._logger.propagate = False
        self._logger.setLevel(logging.INFO)
        self._logger.handlers = [handler]

    async def emit(self, entry: dict[str, Any]) -> None:
        await asyncio.to_thread(self._logger.info, "ephimerai-audit %s", canonical(entry))


# ---------------------------------------------------------------- the trail


@dataclass
class VerifyReport:
    ok: bool
    checked: int
    legacy_unchained: int
    head_hash: str
    problems: list[dict[str, Any]] = field(default_factory=list)
    deep: dict[str, Any] | None = None

    def public(self) -> dict[str, Any]:
        return {"ok": self.ok, "checked": self.checked, "legacy_unchained": self.legacy_unchained,
                "head_hash": self.head_hash, "problems": self.problems[:20], "deep": self.deep}


class AuditTrail:
    def __init__(self, sessionmaker: async_sessionmaker, secret: str | bytes, sinks: list[AuditSink] | None = None,
                 file_sink: FileSink | None = None):
        raw = secret.encode() if isinstance(secret, str) else secret
        self._key = hashlib.sha256(b"claw-audit-chain|" + raw).digest()
        self._sm = sessionmaker
        self._lock = asyncio.Lock()
        self.file_sink = file_sink
        self._sinks: list[AuditSink] = ([file_sink] if file_sink else []) + list(sinks or [])
        self._tasks: set[asyncio.Task] = set()

    def _hash(self, prev_hash: str, fields: dict[str, Any]) -> str:
        return hmac.new(self._key, (prev_hash + "\n" + canonical(fields)).encode(), hashlib.sha256).hexdigest()

    async def _head(self, db: Any) -> tuple[int, str]:
        row = (await db.execute(select(AuditLog.seq, AuditLog.entry_hash).where(AuditLog.seq.is_not(None))
                                .order_by(AuditLog.seq.desc()).limit(1))).first()
        return (row[0], row[1]) if row else (0, GENESIS)

    async def seal_legacy(self) -> int:
        """Chain entries written before tamper-evidence existed. Their hashes attest to the log as it is now."""
        sealed = 0
        async with self._lock, self._sm() as db:
            rows = (await db.scalars(select(AuditLog).where(AuditLog.seq.is_(None)).order_by(AuditLog.id))).all()
            if not rows:
                return 0
            seq, prev = await self._head(db)
            for row in rows:
                seq += 1
                row.seq, row.prev_hash = seq, prev
                row.entry_hash = prev = self._hash(row.prev_hash, _fields(row))
                sealed += 1
            await db.commit()
        log.info("Sealed %d earlier audit entries into the hash chain", sealed)
        return sealed

    async def write(
        self, *, user_id: str, session_id: str | None, action: str, decision: str, status: str,
        params: dict[str, Any] | None = None, detail: str | None = None, tokens: int = 0, cost_usd: float = 0.0,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        async with self._lock, self._sm() as db:
            seq, prev = await self._head(db)
            row = AuditLog(
                ts=datetime.now(UTC), user_id=user_id, session_id=session_id, action=action, decision=decision, status=status,
                params=params or {}, detail=detail, tokens=tokens, cost_usd=cost_usd, approval_id=approval_id,
                seq=seq + 1, prev_hash=prev,
            )
            row.entry_hash = self._hash(prev, _fields(row))
            db.add(row)
            await db.commit()
            entry = {**_fields(row), "prev_hash": row.prev_hash, "entry_hash": row.entry_hash}
        await self._ship(entry)
        return entry

    async def _ship(self, entry: dict[str, Any]) -> None:
        for sink in self._sinks:
            if isinstance(sink, FileSink):  # cheap and ordered: write it before returning
                await self._safe(sink, entry)
            else:  # network sinks must never slow the action being audited
                task = asyncio.create_task(self._safe(sink, entry))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _safe(sink: AuditSink, entry: dict[str, Any]) -> None:
        try:
            await sink.emit(entry)
        except Exception as exc:
            log.warning("Audit sink %s failed: %s", type(sink).__name__, type(exc).__name__)

    async def aclose(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def verify(self, *, deep: bool = False) -> VerifyReport:
        problems: list[dict[str, Any]] = []
        checked, prev, expected = 0, GENESIS, None
        async with self._sm() as db:
            legacy = await db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.seq.is_(None))) or 0
            offset, page = 0, 1000
            while True:
                rows = (await db.scalars(select(AuditLog).where(AuditLog.seq.is_not(None)).order_by(AuditLog.seq)
                                         .offset(offset).limit(page))).all()
                if not rows:
                    break
                for row in rows:
                    if expected is None:
                        expected = row.seq
                    if row.seq != expected:
                        problems.append({"seq": row.seq, "kind": "gap", "message": f"entries {expected}..{row.seq - 1} are missing"})
                        prev, expected = row.prev_hash or prev, row.seq
                    if row.prev_hash != prev:
                        problems.append({"seq": row.seq, "kind": "chain", "message": "does not follow the entry before it"})
                    elif self._hash(row.prev_hash, _fields(row)) != row.entry_hash:
                        problems.append({"seq": row.seq, "kind": "modified", "message": "contents were changed after it was written"})
                    prev, expected, checked = row.entry_hash or "", row.seq + 1, checked + 1
                offset += page
        report = VerifyReport(ok=not problems, checked=checked, legacy_unchained=legacy, head_hash=prev, problems=problems)
        if deep and self.file_sink is not None:
            report.deep = await self._deep(report)
        return report

    async def _deep(self, report: VerifyReport) -> dict[str, Any]:
        """Compare the database with the append-only file copy."""
        copy = await asyncio.to_thread(self.file_sink.read_all)
        async with self._sm() as db:
            mine = {s: h for s, h in (await db.execute(select(AuditLog.seq, AuditLog.entry_hash).where(AuditLog.seq.is_not(None)))).all()}
        mismatched = sorted(s for s, h in mine.items() if s in copy and copy[s]["entry_hash"] != h)
        missing = sorted(s for s in copy if s not in mine)
        extra = sorted(s for s in mine if s not in copy)
        if mismatched or missing:
            report.ok = False
            for s in mismatched[:10]:
                report.problems.append({"seq": s, "kind": "differs_from_copy", "message": "differs from the off-database copy"})
            for s in missing[:10]:
                report.problems.append({"seq": s, "kind": "missing_from_database", "message": "is in the off-database copy but not the database"})
        return {"compared": len(mine) - len(extra), "differs": mismatched[:20], "missing_from_database": missing[:20],
                "not_in_copy": len(extra)}
