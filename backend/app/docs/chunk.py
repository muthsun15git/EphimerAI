"""Structure-aware chunking.

Chunks follow the document's own boundaries (pages, headings, table row groups)
instead of cutting every N characters. Long passages are split at sentence
boundaries with a small overlap so an answer spanning a boundary survives.
"""

import re
from dataclasses import dataclass

from app.docs.extract import Block

TARGET_WORDS = 280
MAX_WORDS = 380
OVERLAP_WORDS = 40


@dataclass
class ChunkDraft:
    text: str
    page_start: int | None
    page_end: int | None
    section: str
    ordinal: int = 0


def _words(text: str) -> int:
    return len(text.split())


def _split_long(text: str) -> list[str]:
    """Split one oversized paragraph at sentence boundaries, with overlap."""
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", text)
    pieces: list[str] = []
    cur: list[str] = []
    count = 0
    for sent in sentences:
        n = _words(sent)
        if n > MAX_WORDS:  # no sentence breaks (e.g. a code or log dump): hard split by words
            words = sent.split()
            for i in range(0, len(words), TARGET_WORDS - OVERLAP_WORDS):
                pieces.append(" ".join(words[i : i + TARGET_WORDS]))
            continue
        if count + n > TARGET_WORDS and cur:
            pieces.append(" ".join(cur))
            tail = " ".join(" ".join(cur).split()[-OVERLAP_WORDS:])
            cur, count = [tail], _words(tail)
        cur.append(sent)
        count += n
    if cur:
        pieces.append(" ".join(cur))
    return pieces


def chunk_blocks(blocks: list[Block]) -> list[ChunkDraft]:
    chunks: list[ChunkDraft] = []
    cur: list[Block] = []
    count = 0

    def flush() -> None:
        nonlocal cur, count
        if not cur:
            return
        pages = [b.page for b in cur if b.page is not None]
        chunks.append(ChunkDraft(
            "\n\n".join(b.text for b in cur), min(pages, default=None), max(pages, default=None), cur[0].section,
        ))
        cur, count = [], 0

    for block in blocks:
        n = _words(block.text)
        if block.atomic:
            flush()
            chunks.append(ChunkDraft(block.text, block.page, block.page, block.section))
            continue
        # A new heading starts a new chunk so sections stay together and citations stay accurate.
        if cur and block.section != cur[-1].section and count >= TARGET_WORDS // 3:
            flush()
        if n > MAX_WORDS:
            flush()
            for piece in _split_long(block.text):
                chunks.append(ChunkDraft(piece, block.page, block.page, block.section))
            continue
        if count + n > TARGET_WORDS and cur:
            flush()
        cur.append(block)
        count += n
    flush()
    for i, c in enumerate(chunks):
        c.ordinal = i
    return chunks
