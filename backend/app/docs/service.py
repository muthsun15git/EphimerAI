"""Document store and retrieval: ingest, index in the background, search with citations.

Pipeline per file:  extract -> structure-aware chunks -> (contextual retrieval) -> embeddings -> store.
Search per query:   rewrite -> dense + BM25 per phrasing -> RRF fusion -> LLM rerank -> neighbour expansion.
"""

import asyncio
import hashlib
import logging
import mimetypes
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import usage
from app.docs import llm as llm_steps
from app.docs.chunk import chunk_blocks
from app.docs.embed import EMBED_MODEL, Embedder, EmbeddingError, OpenAIEmbedder
from app.docs.extract import ExtractionError, extract
from app.docs.index import Entry, HybridIndex, rrf
from app.models import Chunk, Document

log = logging.getLogger(__name__)

MAX_CONTEXTUAL_CHUNKS = 1500  # beyond this, indexing uses heading paths only (cost guard)
CANDIDATES = 40  # per ranking, per phrasing
RERANK_POOL = 24
READ_PART_CHARS = 40_000  # one read of a long document; the rest is fetched as further parts
MIN_RERANK_SCORE = 4.0
NEIGHBOUR_CHARS = 450


class DocumentError(Exception):
    """User-facing failure (message is safe to show)."""


@dataclass
class Passage:
    n: int
    chunk_id: int
    doc_id: str
    title: str
    source: str
    page_start: int | None
    page_end: int | None
    section: str
    text: str
    score: float
    before: str = ""
    after: str = ""

    @property
    def where(self) -> str:
        parts = []
        if self.page_start is not None:
            parts.append(f"page {self.page_start}" if self.page_end in (None, self.page_start) else f"pages {self.page_start}-{self.page_end}")
        if self.section:
            parts.append(f"section \"{self.section}\"")
        return ", ".join(parts)

    def public(self) -> dict[str, Any]:
        return {
            "n": self.n, "doc_id": self.doc_id, "title": self.title, "where": self.where,
            "page": self.page_start, "section": self.section, "snippet": self.text[:320],
        }


@dataclass
class _UserIndex:
    index: HybridIndex
    chunks: list[dict[str, Any]]
    by_doc: dict[str, list[int]] = field(default_factory=dict)  # doc_id -> entry positions in ordinal order


def _doc_view(d: Document) -> dict[str, Any]:
    return {
        "id": d.id, "title": d.title, "source": d.source, "mime": d.mime, "size": d.size, "status": d.status,
        "error": d.error, "pages": d.pages, "chunks": d.chunk_count, "contextual": d.contextual,
        "updated_at": d.updated_at.isoformat() if d.updated_at else None, "meta": d.meta or {},
    }


class DocumentService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        router: Any,
        files_dir: Path,
        *,
        contextual: bool = True,
        embedder_factory: Callable[[str], Awaitable[Embedder]] | None = None,
    ):
        self._sm = sessionmaker
        self._router = router
        self._dir = files_dir
        self._contextual = contextual
        self._embedder_factory = embedder_factory or self._openai_embedder
        self._indexes: dict[str, _UserIndex | None] = {}
        self._build_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._gate = asyncio.Semaphore(2)

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Anything still indexing when the server stopped can't resume; mark it so the UI offers a retry."""
        async with self._sm() as db:
            await db.execute(
                update(Document).where(Document.status.in_(("pending", "indexing")))
                .values(status="error", error="Interrupted by a restart. Use Reindex to try again.")
            )
            await db.commit()

    async def aclose(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _openai_embedder(self, user_id: str) -> Embedder:
        cfg = await self._router.config(user_id)
        cred = cfg.creds.get("openai")
        if cred is None or not cred.api_key:
            raise DocumentError("Document search needs an OpenAI API key (for embeddings). Add one in Settings.")
        return OpenAIEmbedder(cred.api_key, cred.base_url or None)

    # ---------------------------------------------------------------- ingest

    async def add(
        self, user_id: str, filename: str, data: bytes, *, source: str = "upload",
        external_id: str | None = None, meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sha = hashlib.sha256(data).hexdigest()
        doc_id = str(uuid.uuid4())
        external_id = external_id or doc_id
        async with self._sm() as db:
            doc = await db.scalar(select(Document).where(
                Document.user_id == user_id, Document.source == source, Document.external_id == external_id))
            if doc is not None and doc.sha256 == sha and doc.status in ("ready", "pending", "indexing"):
                return _doc_view(doc)  # unchanged: nothing to do
            if doc is None:
                doc = Document(id=doc_id, user_id=user_id, source=source, external_id=external_id)
                db.add(doc)
            else:
                await db.execute(delete(Chunk).where(Chunk.doc_id == doc.id))
            doc.title = Path(filename).name[:300]
            doc.mime = mimetypes.guess_type(filename)[0] or ""
            doc.size, doc.sha256, doc.status, doc.error = len(data), sha, "pending", None
            doc.meta = {**(doc.meta or {}), **(meta or {})}
            doc.chunk_count = 0
            await db.commit()
            view = _doc_view(doc)
            doc_id = doc.id
        path = self._path(user_id, doc_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        self._invalidate(user_id)
        self._spawn(user_id, doc_id)
        return view

    async def reindex(self, user_id: str, doc_id: str) -> dict[str, Any]:
        async with self._sm() as db:
            doc = await db.scalar(select(Document).where(Document.id == doc_id, Document.user_id == user_id))
            if doc is None:
                raise DocumentError("Document not found.")
            if not self._path(user_id, doc_id).exists():
                raise DocumentError("The original file is no longer stored; upload it again.")
            await db.execute(delete(Chunk).where(Chunk.doc_id == doc_id))
            doc.status, doc.error, doc.chunk_count = "pending", None, 0
            await db.commit()
            view = _doc_view(doc)
        self._invalidate(user_id)
        self._spawn(user_id, doc_id)
        return view

    def _spawn(self, user_id: str, doc_id: str) -> None:
        task = asyncio.create_task(self._index(user_id, doc_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def wait_idle(self) -> None:
        """Wait for all background indexing to finish (used by tests and scripts)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _index(self, user_id: str, doc_id: str) -> None:
        async with self._gate:
            try:
                await self._set(doc_id, status="indexing")
                async with self._sm() as db:
                    doc = await db.get(Document, doc_id)
                    title = doc.title if doc else ""
                data = self._path(user_id, doc_id).read_bytes()
                blocks = await asyncio.to_thread(extract, title, data)
                drafts = chunk_blocks(blocks)
                if not drafts:
                    raise ExtractionError("No text could be extracted.")
                texts = [d.text for d in drafts]
                contexts = [""] * len(drafts)
                contextual = False
                if self._contextual and len(drafts) <= MAX_CONTEXTUAL_CHUNKS:
                    try:
                        light = await self._router.get_light_text(user_id)
                        with usage.task("document_index", f"index-{doc_id[:24]}"):
                            summary = await llm_steps.summarize(light, title, "\n\n".join(texts))
                            contexts = await llm_steps.contextualize(light, title, summary, texts)
                        contextual = any(contexts)
                    except Exception:
                        log.warning("Contextual retrieval skipped for %s", doc_id, exc_info=True)
                embedder = await self._embedder_factory(user_id)
                inputs = [self._embed_text(title, d.section, c, d.text) for d, c in zip(drafts, contexts, strict=True)]
                vectors = (await embedder.embed(inputs)).astype(np.float16)
                async with self._sm() as db:
                    db.add_all(
                        Chunk(
                            doc_id=doc_id, user_id=user_id, ordinal=d.ordinal, text=d.text, context=c,
                            page_start=d.page_start, page_end=d.page_end, section=d.section[:300],
                            embedding=vectors[i].tobytes(),
                        )
                        for i, (d, c) in enumerate(zip(drafts, contexts, strict=True))
                    )
                    await db.commit()
                pages = max((d.page_end or 0 for d in drafts), default=0)
                await self._set(doc_id, status="ready", chunk_count=len(drafts), pages=pages,
                                embed_model=getattr(embedder, "model", EMBED_MODEL), contextual=contextual, error=None)
            except (ExtractionError, DocumentError, EmbeddingError) as exc:
                await self._fail(doc_id, str(exc))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Indexing %s failed", doc_id)
                await self._fail(doc_id, "Indexing failed unexpectedly. Check the server log.")
            finally:
                self._invalidate(user_id)

    @staticmethod
    def _embed_text(title: str, section: str, context: str, text: str) -> str:
        head = f"{title}" + (f" > {section}" if section else "")
        return f"{head}\n{context}\n\n{text}" if context else f"{head}\n\n{text}"

    async def _set(self, doc_id: str, **values: Any) -> None:
        async with self._sm() as db:
            await db.execute(update(Document).where(Document.id == doc_id).values(**values))
            await db.commit()

    async def _fail(self, doc_id: str, message: str) -> None:
        async with self._sm() as db:
            await db.execute(delete(Chunk).where(Chunk.doc_id == doc_id))
            await db.commit()
        await self._set(doc_id, status="error", error=message, chunk_count=0)

    def _path(self, user_id: str, doc_id: str) -> Path:
        return self._dir / user_id / f"{doc_id}.bin"

    # ---------------------------------------------------------------- manage

    async def list_docs(self, user_id: str) -> list[dict[str, Any]]:
        async with self._sm() as db:
            rows = (await db.scalars(select(Document).where(Document.user_id == user_id).order_by(Document.created_at.desc()))).all()
        return [_doc_view(d) for d in rows]

    async def list_source(self, user_id: str, source: str) -> list[dict[str, Any]]:
        """What is indexed from one source (a synced folder): ids, the provider's file id and version."""
        async with self._sm() as db:
            rows = (await db.scalars(select(Document).where(Document.user_id == user_id, Document.source == source))).all()
        return [{"id": d.id, "external_id": d.external_id, "version": (d.meta or {}).get("version"), "status": d.status}
                for d in rows]

    async def delete(self, user_id: str, doc_id: str) -> bool:
        async with self._sm() as db:
            res = await db.execute(delete(Document).where(Document.id == doc_id, Document.user_id == user_id))
            await db.execute(delete(Chunk).where(Chunk.doc_id == doc_id))
            await db.commit()
        self._path(user_id, doc_id).unlink(missing_ok=True)
        self._invalidate(user_id)
        return res.rowcount > 0

    async def original(self, user_id: str, doc_id: str) -> tuple[str, bytes] | None:
        async with self._sm() as db:
            doc = await db.scalar(select(Document).where(Document.id == doc_id, Document.user_id == user_id))
        path = self._path(user_id, doc_id)
        return (doc.title, path.read_bytes()) if doc and path.exists() else None

    async def has_documents(self, user_id: str) -> bool:
        ui = await self._load(user_id)
        return ui is not None and len(ui.index) > 0

    # ---------------------------------------------------------------- index cache

    def _invalidate(self, user_id: str) -> None:
        self._indexes.pop(user_id, None)

    async def _load(self, user_id: str) -> _UserIndex | None:
        if user_id in self._indexes:
            return self._indexes[user_id]
        lock = self._build_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            if user_id in self._indexes:
                return self._indexes[user_id]
            async with self._sm() as db:
                rows = (await db.execute(
                    select(Chunk, Document.title, Document.source).join(Document, Document.id == Chunk.doc_id)
                    .where(Chunk.user_id == user_id, Document.status == "ready").order_by(Chunk.doc_id, Chunk.ordinal)
                )).all()
            if not rows:
                self._indexes[user_id] = None
                return None
            entries, chunks, by_doc = [], [], {}
            for pos, (c, title, source) in enumerate(rows):
                vec = np.frombuffer(c.embedding, dtype=np.float16).astype(np.float32)
                entries.append(Entry(c.id, c.doc_id, f"{title} {c.section} {c.context} {c.text}", vec))
                chunks.append({
                    "id": c.id, "doc_id": c.doc_id, "title": title, "source": source, "text": c.text,
                    "page_start": c.page_start, "page_end": c.page_end, "section": c.section,
                })
                by_doc.setdefault(c.doc_id, []).append(pos)
            ui = _UserIndex(await asyncio.to_thread(HybridIndex, entries), chunks, by_doc)
            self._indexes[user_id] = ui
            return ui

    # ---------------------------------------------------------------- search

    async def search(
        self, user_id: str, query: str, *, top_k: int = 6, doc_ids: set[str] | None = None,
        source: str | None = None, use_rewrite: bool = True, use_rerank: bool = True,
        local_only: bool = False,
    ) -> list[Passage]:
        """`local_only` keeps the query and the passages on this server: keyword search only, no embedding, rewriting or
        reranking by an outside model (used when the conversation holds restricted data)."""
        ui = await self._load(user_id)
        if ui is None:
            return []
        allowed_docs = doc_ids
        if source:
            in_source = {c["doc_id"] for c in ui.chunks if c["source"] == source or c["source"].split(":")[0] == source}
            allowed_docs = in_source if allowed_docs is None else allowed_docs & in_source
        mask = ui.index.mask(allowed_docs)
        if local_only:
            use_rewrite = use_rerank = False
        embedder = None if local_only else await self._embedder_factory(user_id)

        light = None
        if use_rewrite or use_rerank:
            try:
                light = await self._router.get_light_text(user_id)
            except Exception:
                log.info("No light model available; searching without rewrite/rerank")
        # Rewriting and embedding the user's own wording are independent, so run them together.
        if local_only:
            first, alternatives = None, []
        elif use_rewrite and light is not None:
            with usage.task("document_search"):
                first, alternatives = await asyncio.gather(embedder.embed([query]), llm_steps.rewrite(light, query))
        else:
            first, alternatives = await embedder.embed([query]), []
        queries = [query, *alternatives]
        qvecs = None if local_only else (first if not alternatives else np.vstack([first, await embedder.embed(alternatives)]))
        rankings: list[tuple[list[int], float]] = []
        for i, q in enumerate(queries):
            weight = 2.0 if i == 0 else 1.0  # the user's own wording counts double
            if qvecs is not None:
                rankings.append((ui.index.dense(qvecs[i], CANDIDATES, mask), weight))
            rankings.append((ui.index.bm25(q, CANDIDATES, mask), weight))
        fused = rrf(rankings)
        pool = fused[:RERANK_POOL]
        if not pool:
            return []

        scores: dict[int, float] = {idx: s for idx, s in pool}
        order = [idx for idx, _ in pool]
        if use_rerank and light is not None:
            with usage.task("document_search"):
                rr = await llm_steps.rerank(light, query, [(idx, ui.chunks[idx]["text"]) for idx in order])
            if rr is not None:
                kept = [idx for idx in order if rr.get(idx, 0.0) >= MIN_RERANK_SCORE]
                order = sorted(kept, key=lambda i: (-rr[i], order.index(i)))
                scores = {idx: rr[idx] for idx in order}
        # One document shouldn't crowd out everything else: cap near-duplicates per document.
        picked: list[int] = []
        per_doc: dict[str, int] = {}
        for idx in order:
            d = ui.chunks[idx]["doc_id"]
            if per_doc.get(d, 0) >= 4:
                continue
            per_doc[d] = per_doc.get(d, 0) + 1
            picked.append(idx)
            if len(picked) == top_k:
                break
        return [self._passage(ui, n, idx, scores.get(idx, 0.0)) for n, idx in enumerate(picked, 1)]

    @staticmethod
    def _passage(ui: _UserIndex, n: int, idx: int, score: float) -> Passage:
        c = ui.chunks[idx]
        order = ui.by_doc[c["doc_id"]]
        at = order.index(idx)
        before = ui.chunks[order[at - 1]]["text"][-NEIGHBOUR_CHARS:] if at > 0 else ""
        after = ui.chunks[order[at + 1]]["text"][:NEIGHBOUR_CHARS] if at + 1 < len(order) else ""
        return Passage(n, c["id"], c["doc_id"], c["title"], c["source"], c["page_start"], c["page_end"],
                       c["section"], c["text"], score, before, after)

    # ---------------------------------------------------------------- read

    async def read(
        self, user_id: str, doc_ref: str, *, page: int | None = None, part: int = 1, max_chars: int = READ_PART_CHARS,
    ) -> tuple[str, str]:
        """Text of a document (or one page/slide) found by id or title; "latest" is the newest one. A long text comes
        in parts of `max_chars`. Returns (title, text)."""
        async with self._sm() as db:
            docs = (await db.scalars(
                select(Document).where(Document.user_id == user_id, Document.status == "ready")
                .order_by(Document.created_at.desc())
            )).all()
        ref = doc_ref.strip().lower()
        match = next((d for d in docs if d.id == doc_ref), None) or next(
            (d for d in docs if ref and ref in d.title.lower()), None)
        if match is None and ref == "latest" and docs:
            match = docs[0]
        if match is None:
            titles = "; ".join(d.title for d in docs[:20])
            raise DocumentError(f"No indexed document matches '{doc_ref}'." + (f" Documents, newest first: {titles}" if titles else ""))
        async with self._sm() as db:
            stmt = select(Chunk).where(Chunk.doc_id == match.id).order_by(Chunk.ordinal)
            chunks = (await db.scalars(stmt)).all()
        if page is not None:
            chunks = [c for c in chunks if c.page_start is not None and c.page_start <= page <= (c.page_end or c.page_start)]
            if not chunks:
                raise DocumentError(f"'{match.title}' has no text on page {page}.")
        text = "\n\n".join(c.text for c in chunks)
        parts = max(1, -(-len(text) // max_chars))
        if not 1 <= part <= parts:
            raise DocumentError(f"'{match.title}' has {parts} part(s).")
        piece = text[(part - 1) * max_chars : part * max_chars]
        if parts > 1:
            more = f" Call read_document again with part={part + 1} for the next part." if part < parts else ""
            piece += f"\n\n[Part {part} of {parts}.{more}]"
        return match.title, piece
