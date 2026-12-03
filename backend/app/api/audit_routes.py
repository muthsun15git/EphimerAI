"""The activity log: browse, filter, export and verify the tamper-evident audit trail (your own entries)."""

import csv
import io
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import Select, select

from app.models import AuditLog
from app.security.audit import _iso
from app.security.auth import current_user_id

router = APIRouter(prefix="/api/audit", tags=["audit"])
EXPORT_LIMIT = 100_000
COLUMNS = ["seq", "ts", "action", "decision", "status", "detail", "approval_id", "tokens", "cost_usd", "params", "entry_hash"]


def _view(r: AuditLog) -> dict[str, Any]:
    return {"seq": r.seq, "id": r.id, "ts": _iso(r.ts), "action": r.action, "decision": r.decision, "status": r.status,
            "detail": r.detail, "params": r.params or {}, "approval_id": r.approval_id, "tokens": r.tokens, "cost_usd": r.cost_usd,
            "entry_hash": r.entry_hash}


def _filtered(user_id: str, action: str | None, decision: str | None, status: str | None, q: str | None,
              since: datetime | None, until: datetime | None) -> Select:
    stmt = select(AuditLog).where(AuditLog.user_id == user_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if decision:
        stmt = stmt.where(AuditLog.decision == decision)
    if status:
        stmt = stmt.where(AuditLog.status == status)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(AuditLog.action.ilike(like) | AuditLog.detail.ilike(like))
    if since:
        stmt = stmt.where(AuditLog.ts >= since)
    if until:
        stmt = stmt.where(AuditLog.ts <= until)
    return stmt


@router.get("")
async def list_entries(
    request: Request, limit: int = Query(50, ge=1, le=500), before_id: int | None = None, action: str | None = None,
    decision: str | None = None, status: str | None = None, q: str | None = Query(None, max_length=100),
    since: datetime | None = None, until: datetime | None = None, user_id: str = Depends(current_user_id),
) -> dict[str, Any]:
    stmt = _filtered(user_id, action, decision, status, q, since, until)
    if before_id:
        stmt = stmt.where(AuditLog.id < before_id)
    async with request.app.state.db.sessionmaker() as db:
        rows = (await db.scalars(stmt.order_by(AuditLog.id.desc()).limit(limit + 1))).all()
        actions = (await db.scalars(select(AuditLog.action).where(AuditLog.user_id == user_id).distinct().order_by(AuditLog.action))).all()
    more = len(rows) > limit
    rows = rows[:limit]
    return {"entries": [_view(r) for r in rows], "next_before_id": rows[-1].id if more and rows else None, "actions": list(actions)}


@router.get("/export")
async def export(
    request: Request, format: str = Query("csv", pattern="^(csv|jsonl)$"), action: str | None = None, decision: str | None = None,
    status: str | None = None, q: str | None = Query(None, max_length=100), since: datetime | None = None,
    until: datetime | None = None, user_id: str = Depends(current_user_id),
) -> StreamingResponse:
    async with request.app.state.db.sessionmaker() as db:
        rows = (await db.scalars(_filtered(user_id, action, decision, status, q, since, until).order_by(AuditLog.id).limit(EXPORT_LIMIT))).all()

    def lines() -> Iterator[str]:
        if format == "jsonl":
            for r in rows:
                yield json.dumps(_view(r), ensure_ascii=False) + "\n"
            return
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(COLUMNS)
        yield buf.getvalue()
        for r in rows:
            buf.seek(0), buf.truncate()
            v = _view(r)
            # a leading = + - @ would make a spreadsheet run the cell as a formula
            w.writerow([("'" + c if isinstance(c, str) and c and c[0] in "=+-@" else c) for c in (
                v["seq"], v["ts"], v["action"], v["decision"], v["status"], v["detail"] or "", v["approval_id"] or "", v["tokens"],
                v["cost_usd"], json.dumps(v["params"], ensure_ascii=False), v["entry_hash"] or "")])
            yield buf.getvalue()

    ext = "jsonl" if format == "jsonl" else "csv"
    return StreamingResponse(lines(), media_type="application/x-ndjson" if ext == "jsonl" else "text/csv",
                             headers={"Content-Disposition": f'attachment; filename="ephimerai-activity.{ext}"'})


@router.get("/verify")
async def verify(request: Request, deep: bool = False, user_id: str = Depends(current_user_id)) -> dict[str, Any]:
    """Check the whole chain for edits, deletions and reordering. `deep` also compares with the off-database copy."""
    report = await request.app.state.guardrails.trail.verify(deep=deep)
    return report.public()
