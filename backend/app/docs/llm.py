"""LLM-assisted retrieval steps: contextual chunks, query rewriting, reranking.

All of them degrade gracefully: if the model call fails, indexing and search
still work, just with somewhat lower quality.
"""

import asyncio
import json
import logging
import re
from typing import Any

from app.router.types import Message, TextDelta

log = logging.getLogger(__name__)

CONTEXT_WINDOW_CHARS = 6000  # text around each chunk shown to the model
SUMMARY_INPUT_CHARS = 24_000
CONTEXT_CONCURRENCY = 6


async def complete(llm: Any, system: str, prompt: str, max_tokens: int = 300) -> str:
    out = []
    async for ev in llm.stream_chat(system=system, messages=[Message.user(prompt)], max_tokens=max_tokens):
        if isinstance(ev, TextDelta):
            out.append(ev.text)
    return "".join(out).strip()


# ---------------------------------------------------------------- contextual retrieval

_SUMMARY_SYSTEM = "You write concise, factual document summaries. Reply with the summary only."
_CONTEXT_SYSTEM = (
    "You situate a passage within its document so it can be found by search. Reply with 1-2 short sentences "
    "(under 60 words) saying what the document is, which part this passage comes from, and any entity, date, "
    "period or subject the passage assumes but doesn't name. Plain text only; do not repeat the passage."
)


async def summarize(llm: Any, title: str, full_text: str) -> str:
    try:
        return await complete(
            llm, _SUMMARY_SYSTEM,
            f"Document title: {title}\n\nSummarise this document in 2-3 sentences: what it is, who it concerns, and "
            f"its time period.\n\n{full_text[:SUMMARY_INPUT_CHARS]}",
            max_tokens=200,
        )
    except Exception:
        log.warning("Document summary failed", exc_info=True)
        return ""


async def contextualize(llm: Any, title: str, summary: str, texts: list[str]) -> list[str]:
    """One short situating sentence per chunk, using neighbouring text as the surrounding context."""
    sem = asyncio.Semaphore(CONTEXT_CONCURRENCY)

    async def one(i: int) -> str:
        around = "\n\n".join(texts[max(0, i - 1) : i + 2])[:CONTEXT_WINDOW_CHARS]
        prompt = (
            f"<document_title>{title}</document_title>\n<document_summary>{summary}</document_summary>\n"
            f"<surrounding_text>\n{around}\n</surrounding_text>\n<passage>\n{texts[i][:3000]}\n</passage>"
        )
        async with sem:
            try:
                return await complete(llm, _CONTEXT_SYSTEM, prompt, max_tokens=120)
            except Exception:
                log.warning("Chunk context failed", exc_info=True)
                return ""

    return list(await asyncio.gather(*(one(i) for i in range(len(texts)))))


# ---------------------------------------------------------------- query rewriting

_REWRITE_SYSTEM = (
    "You rewrite a search query to improve document retrieval. Output a JSON array of up to 2 alternative "
    "phrasings that use different wording (synonyms, the terms a document would actually use) while keeping the "
    "same meaning. Output only the JSON array."
)


async def rewrite(llm: Any, query: str) -> list[str]:
    try:
        data = _json(await complete(llm, _REWRITE_SYSTEM, query, max_tokens=150))
    except Exception:
        log.warning("Query rewrite failed", exc_info=True)
        return []
    return [q.strip() for q in data if isinstance(q, str) and q.strip() and q.strip().lower() != query.lower()][:2] if isinstance(data, list) else []


# ---------------------------------------------------------------- reranking

_RERANK_SYSTEM = (
    "You rank passages by how well they help answer a question. Score each passage 0-10: 10 = directly answers it, "
    "5 = related background, 0 = irrelevant. Be strict: a passage that only shares keywords scores low. "
    'Reply with only JSON: {"scores": {"<id>": <score>, ...}} covering every id.'
)


async def rerank(llm: Any, query: str, candidates: list[tuple[int, str]]) -> dict[int, float] | None:
    """Relevance scores by candidate id, or None if the model's reply can't be used."""
    listing = "\n\n".join(f"[{cid}] {text[:900]}" for cid, text in candidates)
    try:
        data = _json(await complete(llm, _RERANK_SYSTEM, f"Question: {query}\n\nPassages:\n{listing}", max_tokens=400))
        scores = data["scores"]
        return {int(k): float(v) for k, v in scores.items()}
    except Exception:
        log.warning("Rerank failed", exc_info=True)
        return None


def _json(text: str) -> Any:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start = min((i for i in (text.find("{"), text.find("[")) if i >= 0), default=0)
    value, _ = json.JSONDecoder().raw_decode(text[start:])  # ignores any trailing chatter after the JSON
    return value
