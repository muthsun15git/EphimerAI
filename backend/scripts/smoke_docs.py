"""Live check of the document pipeline against the real OpenAI embeddings and light LLM.

Indexes a small synthetic corpus (with look-alike distractors), then runs queries
that need paraphrase matching, exact-code matching, and a question the corpus can't
answer. Uses keys from .env (never printed); costs a few cents.

Run from backend/:  python scripts/smoke_docs.py
"""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.db import Database  # noqa: E402
from app.docs.service import DocumentService  # noqa: E402
from app.models import User  # noqa: E402
from app.router.modality_router import ModalityRouter  # noqa: E402
from app.security.vault import Vault  # noqa: E402

CORPUS = {
    "expense-policy.md": """# Expense Policy
## Travel
Staff must book flights at least 14 days ahead. Economy class is required for flights under 6 hours.
## Meals
The daily meal allowance while travelling is 60 dollars. Alcohol is never reimbursed.
## Lodging
Hotel nightly caps: Berlin 180, London 220, New York 310.
""",
    "pump-manual.md": """# Pump Station Manual
## Fault codes
Error E-4471 means the main seal has failed; shut the pump down and call maintenance.
Error E-4472 means low inlet pressure; check the upstream valve.
## Maintenance
Lubricate the bearings every 500 operating hours.
""",
    "hr-handbook.md": """# HR Handbook
## Leave
Full-time employees receive 25 days of paid annual leave. Unused days carry over up to 5 days.
## Remote work
Employees may work remotely up to 3 days per week with manager approval.
""",
    "q3-report.md": """# Q3 2026 Financial Report
## Revenue
Turnover for the third quarter was 4.2 million, up 12 percent on the previous quarter, driven by the EMEA region.
## Costs
Operating costs rose 3 percent to 2.9 million, mostly due to cloud hosting.
""",
}

# (query, expected document title or None for "should find nothing")
QUERIES = [
    ("how much can I spend on lunch when on a business trip", "expense-policy.md"),   # paraphrase
    ("what does fault E-4471 mean", "pump-manual.md"),                               # exact code
    ("how many vacation days do I get", "hr-handbook.md"),                           # synonym
    ("did sales grow last quarter", "q3-report.md"),                                 # synonym + inference
    ("what is the maximum hotel price in London", "expense-policy.md"),              # specific fact
    ("who won the world cup in 2018", None),                                         # not in corpus
]


async def main() -> int:
    settings = Settings(data_dir=Path(tempfile.mkdtemp(prefix="ephimerai-docs-smoke-")), database_url="")
    db = Database(settings)
    await db.create_all()
    async with db.sessionmaker() as s:
        user = User(display_name="smoke")
        s.add(user)
        await s.commit()
    router = ModalityRouter(settings, Vault(settings.vault_key or Vault.generate_key()), db.sessionmaker)
    svc = DocumentService(db.sessionmaker, router, settings.data_dir / "documents", contextual=True)

    t = time.monotonic()
    for name, body in CORPUS.items():
        await svc.add(user.id, name, body.encode())
    await svc.wait_idle()
    docs = await svc.list_docs(user.id)
    for d in docs:
        print(f"  {d['title']:<20} {d['status']:<6} chunks={d['chunks']} contextual={d['contextual']} {d['error'] or ''}")
    print(f"indexed in {time.monotonic() - t:.1f}s\n")
    if any(d["status"] != "ready" for d in docs):
        return 1

    failures = 0
    for query, expected in QUERIES:
        t = time.monotonic()
        hits = await svc.search(user.id, query, top_k=3)
        ms = (time.monotonic() - t) * 1000
        got = hits[0].title if hits else None
        ok = got == expected
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {ms:5.0f} ms  {query!r} -> {got} {hits[0].where if hits else ''}")
    await svc.aclose()
    await db.dispose()
    print(f"\n{len(QUERIES) - failures}/{len(QUERIES)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
