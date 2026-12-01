"""Help knowledge base: what the assistant can do, for this user, right now.

Articles live in `articles/*.md` with a small front matter block:

    ---
    title: Email
    summary: One line shown in lists.
    requires: email
    order: 40
    keywords: inbox, gmail
    suggest: Summarize my unread email
    examples:
      - Find the last invoice from Acme
      - Draft a reply saying I'll call tomorrow
    ---
    Body in plain markdown (paragraphs and "- " bullets). `requires` lists the
capabilities that must be set up, `order` sets the position in lists,
`keywords` adds search terms, and `suggest` is an optional chip for the empty
screen.

Requirement names are modalities (text, vision, stt, tts, image, video), which
are ready when any configured provider offers them, and connector scopes
(email, social, erp), which are ready when that account is connected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.agent.tools import ToolEnv

ARTICLES_DIR = Path(__file__).parent / "articles"

MODALITY_NEEDS = {
    "text": "an AI provider for chat (OpenAI, Anthropic, Gemini, NVIDIA NIM or a local model)",
    "vision": "an AI provider that can see images (OpenAI, Anthropic, Gemini, NVIDIA NIM or a local model)",
    "stt": "a speech-to-text provider (OpenAI or Deepgram)",
    "tts": "a voice provider (OpenAI, ElevenLabs or a local voice)",
    "image": "an image provider (OpenAI, Gemini or Flux)",
    "video": "a video provider (Kie.ai or Runway)",
}
CONNECTOR_NEEDS = {
    "email": "a connected email account (Gmail or IMAP)",
    "social": "a connected LinkedIn or X account",
    "erp": "a connected ERP (SAP, Odoo or ERPNext)",
    "documents": "an indexed document (upload one on the Documents page; needs an OpenAI key)",
    "database": "a connected database (add one on the Connections page)",
}
SETUP_LINKS = {
    **{m: "/settings/#providers" for m in MODALITY_NEEDS},
    **{c: "/settings/#connections" for c in CONNECTOR_NEEDS},
    "documents": "/documents/",
    "database": "/connections/",
}

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {
    "a", "an", "the", "i", "me", "my", "you", "your", "can", "do", "how", "what", "to", "is", "it", "of",
    "and", "or", "for", "with", "in", "on", "this", "that", "use", "about", "help", "please", "show", "tell",
    "make", "get", "want", "need", "is", "are", "be", "does",
}


@dataclass(frozen=True)
class Article:
    id: str
    title: str
    summary: str
    body: str
    requires: tuple[str, ...] = ()
    examples: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    suggest: str = ""
    order: int = 100
    _terms: frozenset[str] = field(default=frozenset(), repr=False, compare=False)


def parse_article(article_id: str, text: str) -> Article:
    match = re.match(r"---\s*\n(.*?)\n---\s*\n(.*)", text, re.S)
    if not match:
        raise ValueError(f"Help article '{article_id}' has no front matter")
    head, body = match.groups()
    meta: dict[str, Any] = {}
    current_list: list[str] | None = None
    for line in head.splitlines():
        if not line.strip():
            continue
        if line.lstrip().startswith("- ") and current_list is not None:
            current_list.append(line.lstrip()[2:].strip())
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if value:
            meta[key] = value
            current_list = None
        else:
            current_list = meta.setdefault(key, [])
    split = lambda v: tuple(s.strip() for s in v.split(",") if s.strip()) if isinstance(v, str) else tuple(v)  # noqa: E731
    requires = split(meta.get("requires", ""))
    unknown = [r for r in requires if r not in SETUP_LINKS]
    if unknown:
        raise ValueError(f"Help article '{article_id}' requires unknown capabilities: {unknown}")
    if "title" not in meta or "summary" not in meta:
        raise ValueError(f"Help article '{article_id}' needs a title and a summary")
    article = Article(
        id=article_id,
        title=meta["title"],
        summary=meta["summary"],
        body=body.strip(),
        requires=requires,
        examples=tuple(meta.get("examples", ())),
        keywords=split(meta.get("keywords", "")),
        suggest=meta.get("suggest", ""),
        order=int(meta.get("order", 100)),
    )
    terms = _tokens(" ".join([article.title, article.summary, " ".join(article.keywords), " ".join(article.examples)]))
    return Article(**{**article.__dict__, "_terms": frozenset(terms)})


def _tokens(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


class HelpCenter:
    def __init__(self, articles_dir: Path = ARTICLES_DIR):
        self.articles = sorted(
            (parse_article(p.stem, p.read_text(encoding="utf-8")) for p in articles_dir.glob("*.md")),
            key=lambda a: (a.order, a.title),
        )

    # ---------------------------------------------------------------- status

    @staticmethod
    def ready(env: "ToolEnv") -> set[str]:
        """Capabilities this user has set up right now."""
        from app.router.modality_router import PROVIDERS

        have = {m for name, info in PROVIDERS.items() if env.cfg.configured(name) for m in info.modalities}
        return {m for m in MODALITY_NEEDS if m in have} | (set(env.connected) & set(CONNECTOR_NEEDS))

    @staticmethod
    def missing(article: Article, ready: set[str]) -> list[str]:
        return [r for r in article.requires if r not in ready]

    def view(self, article: Article, ready: set[str], *, body: bool = True) -> dict[str, Any]:
        missing = self.missing(article, ready)
        needs = [MODALITY_NEEDS.get(m) or CONNECTOR_NEEDS[m] for m in missing]
        return {
            "id": article.id,
            "title": article.title,
            "summary": article.summary,
            "examples": list(article.examples),
            "status": "setup" if missing else "ready",
            "setup": {"needs": needs, "href": SETUP_LINKS[missing[0]]} if missing else None,
            **({"body": article.body} if body else {}),
        }

    # ---------------------------------------------------------------- search

    def search(self, query: str, limit: int = 3) -> list[Article]:
        words = _tokens(query)
        if not words:
            return []
        scored = []
        for article in self.articles:
            body_terms = set(_tokens(article.body))
            score = sum(3 if w in article._terms else 1 if w in body_terms else 0 for w in words)
            # Light stemming: "emails" ~ "email", "posting" ~ "post".
            score += sum(2 for w in words if w not in article._terms and any(t.startswith(w[:4]) for t in article._terms if len(w) > 4))
            if score:
                scored.append((score, -article.order, article))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        # Keep only strong matches: a passing word in another article's body isn't relevant.
        floor = scored[0][0] / 2 if scored else 0
        return [a for score, _, a in scored[:limit] if score >= floor]

    def suggestions(self, ready: set[str], limit: int = 4) -> list[str]:
        return [a.suggest for a in self.articles if a.suggest and not self.missing(a, ready)][:limit]

    # ---------------------------------------------------------------- tool output

    def answer(self, topic: str, env: "ToolEnv") -> tuple[str, list[dict[str, Any]]]:
        """Text for the model plus the articles to show as a help card."""
        ready = self.ready(env)
        matches = self.search(topic) if topic.strip() else []
        if matches:
            shown = matches
            lines = [f"Help for '{topic}':"]
            for a in matches:
                missing = self.missing(a, ready)
                state = "ready to use" if not missing else "not set up yet: needs " + "; ".join(
                    MODALITY_NEEDS.get(m) or CONNECTOR_NEEDS[m] for m in missing) + " (Settings)"
                lines.append(f"\n## {a.title} ({state})\n{a.body}")
                if a.examples:
                    lines.append("Things to try: " + " | ".join(a.examples))
        else:
            # The card shows feature areas; general articles (approvals, privacy...) stay in the Help panel.
            shown = [a for a in self.articles if a.requires]
            usable =[a for a in self.articles if not self.missing(a, ready) and a.requires]
            blocked = [a for a in self.articles if self.missing(a, ready)]
            lines = []
            if topic.strip():
                lines.append(f"No help article matched '{topic}'. Overview of everything instead.")
            lines.append("Ready to use now: " + ("; ".join(f"{a.title}: {a.summary}" for a in usable) or "nothing yet"))
            if blocked:
                lines.append("Not set up yet (point the user to Settings): " + "; ".join(
                    f"{a.title} (needs {', '.join(MODALITY_NEEDS.get(m) or CONNECTOR_NEEDS[m] for m in self.missing(a, ready))})"
                    for a in blocked))
            examples = [e for a in usable for e in a.examples[:1]]
            if examples:
                lines.append("Good first things to try: " + " | ".join(examples[:5]))
        lines.append("\nThe user's screen now shows these as a help card with tappable examples; keep the spoken answer short.")
        return "\n".join(lines), [self.view(a, ready, body=False) for a in shown]


@cache
def help_center() -> HelpCenter:
    return HelpCenter()
