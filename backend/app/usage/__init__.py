"""Per-call record of model use: what ran, how big, what it cost and how long it took. No message content is kept.

The router wraps every chat adapter it hands out, so no caller has to remember to record. What a call was for comes
from `task(...)`, set by the code that starts the work; it follows into the tasks that work spawns.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import ModelCall
from app.router.types import ChatDone

log = logging.getLogger(__name__)

_task: ContextVar[tuple[str, str]] = ContextVar("usage_task", default=("other", ""))


@contextlib.contextmanager
def task(name: str, turn_id: str = "") -> Iterator[None]:
    """Label the model calls made inside. Without a `turn_id` the surrounding one is kept."""
    token = _task.set((name, turn_id or _task.get()[1]))
    try:
        yield
    finally:
        _task.reset(token)


class MeteredLLM:
    """A chat adapter that records each call. Everything else passes through to the adapter."""

    def __init__(self, inner: Any, recorder: "UsageRecorder", user_id: str, modality: str):
        self._inner, self._recorder, self._user_id, self._modality = inner, recorder, user_id, modality

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def stream_chat(self, **kwargs: Any) -> AsyncIterator[Any]:
        name, turn_id = _task.get()
        started = time.perf_counter()
        result, outcome = None, "interrupted"
        try:
            async for event in self._inner.stream_chat(**kwargs):
                if isinstance(event, ChatDone):
                    result, outcome = event.result, event.result.stop_reason
                yield event
        except Exception:
            outcome = "error"
            raise
        finally:
            # An interrupted or failed call reports no usage, so it is recorded with none.
            usage = result.usage if result else None
            self._recorder.record(ModelCall(
                user_id=self._user_id, task=name, turn_id=turn_id, modality=self._modality,
                provider=self._inner.provider, model=result.model if result else self._inner.model,
                input_tokens=usage.input_tokens if usage else 0, output_tokens=usage.output_tokens if usage else 0,
                cache_read_tokens=usage.cache_read_tokens if usage else 0,
                cache_write_tokens=usage.cache_write_tokens if usage else 0,
                cost_usd=usage.cost_usd if usage else 0.0,
                latency_ms=round((time.perf_counter() - started) * 1000), outcome=outcome,
                tools=",".join(c.name for c in result.message.tool_calls)[:300] if result else "",
            ))


class UsageRecorder:
    def __init__(self, sessionmaker: async_sessionmaker):
        self._sm = sessionmaker
        self._pending: set[asyncio.Task] = set()

    def record(self, row: ModelCall) -> None:
        """Write in the background: measuring must not slow down or break the call being measured."""
        pending = asyncio.create_task(self._write(row))
        self._pending.add(pending)
        pending.add_done_callback(self._pending.discard)

    async def _write(self, row: ModelCall) -> None:
        try:
            async with self._sm() as db:
                db.add(row)
                await db.commit()
        except Exception:
            log.warning("Could not record model usage", exc_info=True)

    async def flush(self) -> None:
        while self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)

    async def summary(self, user_ids: list[str], days: int) -> dict[str, Any]:
        since = datetime.now(UTC) - timedelta(days=days)
        async with self._sm() as db:
            rows = (await db.scalars(
                select(ModelCall).where(ModelCall.user_id.in_(user_ids), ModelCall.ts >= since).order_by(ModelCall.id)
            )).all()
        return summarise(rows)


def summarise(rows: list[ModelCall]) -> dict[str, Any]:
    """Totals, then by kind of request and by model.

    A request is one turn of a conversation, or one background job step without a turn. A conversation turn is named
    after the first tool it asked for, so that the cost of, say, reading a document includes every call that took.
    """
    requests: dict[str, list[ModelCall]] = {}
    for r in rows:
        requests.setdefault(r.turn_id or f"call-{r.id}", []).append(r)
    by_kind: dict[str, list[list[ModelCall]]] = {}
    for calls in requests.values():
        first = calls[0].task
        if any(c.task == "chat" for c in calls):
            tool = next((c.tools.split(",")[0] for c in calls if c.task == "chat" and c.tools), "")
            first = f"chat: {tool}" if tool else "chat: reply only"
        by_kind.setdefault(first, []).append(calls)
    by_model: dict[str, list[ModelCall]] = {}
    for r in rows:
        by_model.setdefault(r.model, []).append(r)

    def total(calls: list[ModelCall]) -> dict[str, Any]:
        sent = sum(c.input_tokens for c in calls)
        return {
            "calls": len(calls), "input_tokens": sent, "output_tokens": sum(c.output_tokens for c in calls),
            "cached_share": round(sum(c.cache_read_tokens for c in calls) / sent, 3) if sent else 0.0,
            "cost_usd": round(sum(c.cost_usd for c in calls), 6),
            "avg_latency_ms": round(sum(c.latency_ms for c in calls) / len(calls)) if calls else 0,
            "errors": sum(c.outcome == "error" for c in calls),
        }

    kinds = []
    for kind, groups in by_kind.items():
        t = total([c for g in groups for c in g])
        kinds.append({"kind": kind, "requests": len(groups), "cost_per_request_usd": round(t["cost_usd"] / len(groups), 6), **t})
    return {
        "totals": {"requests": len(requests), **total(list(rows))},
        "by_kind": sorted(kinds, key=lambda k: (-k["cost_usd"], k["kind"])),
        "by_model": sorted(({"model": m, **total(c)} for m, c in by_model.items()), key=lambda m: (-m["cost_usd"], m["model"])),
    }
