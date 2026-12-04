import io
import json
import re

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.docs.chunk import chunk_blocks
from app.docs.embed import normalize
from app.docs.extract import Block, ExtractionError, extract
from app.docs.index import HybridIndex, Entry, rrf, tokenize
from app.docs.service import DocumentError, DocumentService
from app.main import create_app
from app.router.types import ChatDone, ChatResult, TextDelta

# ---------------------------------------------------------------- file builders


def make_pdf(pages: list[str]) -> bytes:
    """A minimal valid PDF with one line of text per page."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for i, text in enumerate(pages):
        page_id, content_id = 4 + 2 * i, 5 + 2 * i
        kids.append(f"{page_id} 0 R")
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET"
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R /Resources << /Font << /F1 3 0 R >> >> >>")
        objs.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()


def make_docx() -> bytes:
    from docx import Document

    d = Document()
    d.add_heading("Travel Policy", 1)
    d.add_paragraph("Employees must book flights at least 14 days in advance.")
    d.add_heading("Meals", 2)
    d.add_paragraph("The daily meal allowance is 60 dollars.")
    t = d.add_table(rows=2, cols=2)
    t.rows[0].cells[0].text, t.rows[0].cells[1].text = "City", "Hotel cap"
    t.rows[1].cells[0].text, t.rows[1].cells[1].text = "Berlin", "180"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"
    ws.append(["SKU", "Name", "Qty"])
    for i in range(100):
        ws.append([f"SKU-{i:04d}", f"Widget {i}", i * 3])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation

    p = Presentation()
    s = p.slides.add_slide(p.slide_layouts[1])
    s.shapes.title.text = "Q3 roadmap"
    s.placeholders[1].text = "Launch the mobile app in October"
    s.notes_slide.notes_text_frame.text = "Mention the beta group"
    buf = io.BytesIO()
    p.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- extraction & chunking


def test_extract_each_format_keeps_structure():
    pdf = extract("a.pdf", make_pdf(["Alpha page one", "Beta page two"]))
    assert [(b.page, b.text) for b in pdf] == [(1, "Alpha page one"), (2, "Beta page two")]

    docx = extract("p.docx", make_docx())
    meals = next(b for b in docx if "meal allowance" in b.text)
    assert meals.section == "Travel Policy > Meals"
    assert any("| Berlin | 180 |" in b.text for b in docx)

    xlsx = extract("s.xlsx", make_xlsx())
    assert all(b.atomic for b in xlsx) and len(xlsx) == 3  # 100 rows in groups of 40
    assert xlsx[1].text.startswith("| SKU | Name | Qty |")  # header repeats in every group

    pptx = extract("d.pptx", make_pptx())
    assert pptx[0].page == 1 and pptx[0].section == "Q3 roadmap" and "beta group" in pptx[0].text

    md = extract("n.md", b"# Top\n\nintro\n\n## Sub\n\ndetail here")
    assert [b.section for b in md] == ["Top", "Top > Sub"]
    assert "Revenue" in extract("t.html", b"<h1>Report</h1><p>Revenue grew.</p><script>x</script>")[0].text
    assert extract("c.csv", b"a,b\n1,2\n3,4")[0].text.count("|") > 4


def test_extract_errors_are_friendly():
    with pytest.raises(ExtractionError, match="Unsupported"):
        extract("x.exe", b"MZ")
    with pytest.raises(ExtractionError, match="scanned"):
        extract("blank.pdf", make_pdf([""]))
    with pytest.raises(ExtractionError, match="Couldn't read"):
        extract("bad.docx", b"not a zip")


def test_chunking_respects_structure_and_overlaps_long_text():
    blocks = [Block("Intro text. " * 10, section="A"), Block("Other topic. " * 10, section="B")]
    assert [c.section for c in chunk_blocks(blocks)] == ["A", "B"] or len(chunk_blocks(blocks)) == 1
    long = Block(" ".join(f"Sentence number {i} says something useful." for i in range(200)), page=3, section="L")
    chunks = chunk_blocks([long])
    assert len(chunks) > 2 and all(c.page_start == 3 for c in chunks)
    assert max(len(c.text.split()) for c in chunks) <= 400
    # overlap: the end of one chunk reappears at the start of the next
    tail = chunks[0].text.split()[-5:]
    assert " ".join(tail) in chunks[1].text
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    atomic = chunk_blocks([Block("row group 1", atomic=True), Block("row group 2", atomic=True)])
    assert len(atomic) == 2


# ---------------------------------------------------------------- hybrid index


def test_tokenize_keeps_codes_searchable():
    assert "inv-2041" in tokenize("Invoice INV-2041 is overdue") and "2041" in tokenize("INV-2041")
    assert "the" not in tokenize("the invoice")


def _vec(*xs):
    return normalize(np.array([xs], dtype=np.float32))[0]


def test_hybrid_beats_either_alone_via_rrf():
    entries = [
        Entry(1, "d", "the quarterly turnover rose sharply", _vec(1, 0, 0)),      # semantically close, no keyword
        Entry(2, "d", "error code E-4471 means pump failure", _vec(0, 1, 0)),     # exact keyword
        Entry(3, "d", "unrelated cafeteria menu", _vec(0, 0, 1)),
    ]
    idx = HybridIndex(entries)
    q = _vec(0.9, 0.1, 0)
    assert idx.dense(q, 1) == [0]
    assert idx.bm25("E-4471", 3) == [1]
    fused = [i for i, _ in rrf([(idx.dense(q, 3), 1.0), (idx.bm25("E-4471", 3), 1.0)])]
    assert set(fused[:2]) == {0, 1} and fused[-1] == 2
    # a document filter excludes everything outside it
    assert idx.bm25("pump", 3, idx.mask({"other"})) == []


# ---------------------------------------------------------------- service (fake embedder + fake LLM)


class FakeEmbedder:
    """Bag-of-words hashing into 128 dims: lexical, but deterministic and good enough to test the pipeline."""

    model = "fake-embed"

    async def embed(self, texts):
        out = np.zeros((len(texts), 128), dtype=np.float32)
        for i, t in enumerate(texts):
            for tok in tokenize(t):
                out[i, hash(tok) % 128] += 1
        out[out.sum(1) == 0, 0] = 1
        return normalize(out)


class FakeLLM:
    provider, model, supports_vision = "fake", "fake", False

    def __init__(self):
        self.prompts: list[str] = []

    async def stream_chat(self, *, system, messages, tools=None, max_tokens=0):
        prompt = messages[-1].parts[-1].text
        self.prompts.append(prompt)
        if "rank passages" in system:
            ids = re.findall(r"^\[(\d+)\]", prompt, flags=re.M)
            # score a passage high only if it contains the query's key word
            word = re.search(r"Question: (.*)", prompt).group(1).split()[-1].lower()
            scores = {i: (9 if word in block.lower() else 1) for i, block in zip(ids, re.split(r"\n\n(?=\[\d+\])", prompt.split("Passages:\n")[1]))}
            reply = json.dumps({"scores": scores})
        elif "alternative" in system:
            reply = json.dumps(["policy for staying overnight"])
        elif "situate" in system:
            reply = "From the company handbook."
        else:
            reply = "A company handbook."
        yield TextDelta(reply)
        yield ChatDone(ChatResult("", [], "end", 1, 1))


class FakeRouter:
    def __init__(self, llm):
        self.llm = llm

    async def get_light_text(self, user_id):
        return self.llm

    async def config(self, user_id):
        raise AssertionError("not used with an injected embedder")


@pytest.fixture
async def svc(db, user_id, tmp_path):
    llm = FakeLLM()

    async def embedder(_uid):
        return FakeEmbedder()

    s = DocumentService(db.sessionmaker, FakeRouter(llm), tmp_path / "docs", contextual=True, embedder_factory=embedder)
    s.llm = llm
    yield s
    await s.aclose()


async def test_ingest_search_cite_and_delete(svc, user_id):
    view = await svc.add(user_id, "travel-policy.docx", make_docx())
    assert view["status"] == "pending"
    filler = " Background detail." * 150
    await svc.add(user_id, "budget.pdf", make_pdf(["Marketing budget for 2026 is 120000 dollars." + filler, "Hiring plan adds 4 engineers." + filler]))
    await svc.wait_idle()
    docs = {d["title"]: d for d in await svc.list_docs(user_id)}
    assert docs["travel-policy.docx"]["status"] == "ready" and docs["travel-policy.docx"]["contextual"]
    assert docs["budget.pdf"]["pages"] == 2

    hits = await svc.search(user_id, "what is the meal allowance")
    assert hits and hits[0].title == "travel-policy.docx"
    assert hits[0].section == "Travel Policy > Meals" or "meal allowance" in hits[0].text
    assert "Berlin" in " ".join(h.text for h in await svc.search(user_id, "hotel cap Berlin"))

    pdf_hit = (await svc.search(user_id, "engineers hiring"))[0]
    assert pdf_hit.title == "budget.pdf" and pdf_hit.page_start == 2 and pdf_hit.where == "page 2"
    assert (await svc.search(user_id, "marketing budget"))[0].where == "page 1"

    # the reranker drops passages that only share vague overlap
    assert await svc.search(user_id, "zebra") == []
    # filtering by source
    assert await svc.search(user_id, "meal allowance", source="google_drive") == []

    title, text = await svc.read(user_id, "budget", page=1)
    assert title == "budget.pdf" and "120000" in text and "engineers" not in text
    with pytest.raises(DocumentError):
        await svc.read(user_id, "budget", page=9)

    assert await svc.delete(user_id, view["id"])
    assert all(h.title != "travel-policy.docx" for h in await svc.search(user_id, "meal allowance"))


async def test_read_long_document_in_parts_and_latest(svc, user_id):
    await svc.add(user_id, "old.md", b"# Old\n\nEarlier file.")
    await svc.wait_idle()
    body = "# Report\n\n" + "\n\n".join(f"Paragraph {i} about operations." for i in range(60)) + "\n\nThe closing figure is 4711."
    await svc.add(user_id, "report.md", body.encode())
    await svc.wait_idle()

    title, first = await svc.read(user_id, "latest", max_chars=500)
    assert title == "report.md" and "part=2" in first and "4711" not in first
    count = int(first.rsplit("[Part 1 of ", 1)[1].split(".")[0])
    _, last = await svc.read(user_id, "report", part=count, max_chars=500)
    assert "4711" in last and f"part={count + 1}" not in last
    with pytest.raises(DocumentError):
        await svc.read(user_id, "report", part=count + 1, max_chars=500)
    with pytest.raises(DocumentError, match="report.md; old.md"):
        await svc.read(user_id, "nothing-like-this")


async def test_contextual_text_is_used_for_retrieval(svc, user_id):
    await svc.add(user_id, "handbook.md", b"# Leave\n\nEmployees receive 25 days.")
    await svc.wait_idle()
    assert any("company handbook" in p.lower() for p in svc.llm.prompts)  # context step ran
    async with svc._sm() as db:
        from sqlalchemy import select
        from app.models import Chunk

        assert (await db.scalar(select(Chunk))).context == "From the company handbook."


async def test_same_file_is_not_reindexed_and_changed_file_replaces(svc, user_id):
    a = await svc.add(user_id, "n.md", b"# A\n\nfirst version about apples", external_id="ext-1", source="onedrive:x")
    await svc.wait_idle()
    again = await svc.add(user_id, "n.md", b"# A\n\nfirst version about apples", external_id="ext-1", source="onedrive:x")
    assert again["id"] == a["id"] and again["status"] == "ready"
    await svc.add(user_id, "n.md", b"# A\n\nsecond version about pears", external_id="ext-1", source="onedrive:x")
    await svc.wait_idle()
    assert len(await svc.list_docs(user_id)) == 1
    assert await svc.search(user_id, "apples", source="onedrive") == []
    assert (await svc.search(user_id, "pears", source="onedrive"))[0].title == "n.md"


async def test_failures_are_reported_not_raised(svc, user_id):
    await svc.add(user_id, "scan.pdf", make_pdf([""]))
    await svc.wait_idle()
    (doc,) = await svc.list_docs(user_id)
    assert doc["status"] == "error" and "scanned" in doc["error"]
    assert not await svc.has_documents(user_id)


async def test_search_without_light_model_still_works(svc, user_id):
    await svc.add(user_id, "n.md", b"# Ops\n\nThe pump error code E-4471 means seal failure")
    await svc.wait_idle()

    async def boom(_uid):
        raise RuntimeError("no provider")

    svc._router.get_light_text = boom
    hits = await svc.search(user_id, "E-4471")
    assert hits and "seal failure" in hits[0].text


# ---------------------------------------------------------------- API


@pytest.fixture
def client(settings, monkeypatch):
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with TestClient(create_app()) as c:
        c.post("/api/auth/login", json={"code": "letmein"})
        yield c


def test_api_upload_validation_and_missing_key_message(client):
    assert client.get("/api/documents").json()["documents"] == []
    r = client.post("/api/documents", files=[("files", ("a.exe", b"MZ", "application/octet-stream")), ("files", ("n.md", b"# Hi\n\nthere", "text/markdown"))])
    assert r.status_code == 202
    body = r.json()
    assert body["rejected"][0]["title"] == "a.exe" and len(body["documents"]) == 1
    # no OpenAI key in the test settings: indexing fails with an actionable message instead of crashing
    import time

    for _ in range(50):
        docs = client.get("/api/documents").json()["documents"]
        if docs[0]["status"] in ("ready", "error"):
            break
        time.sleep(0.1)
    assert docs[0]["status"] == "error" and "OpenAI API key" in docs[0]["error"]
    assert client.post("/api/documents/search", json={"query": "x"}).json() == {"passages": []}
    assert client.delete(f"/api/documents/{docs[0]['id']}").status_code == 204
    assert client.delete(f"/api/documents/{docs[0]['id']}").status_code == 404


async def test_local_only_search_keeps_the_query_and_passages_on_this_server(svc, user_id):
    """Restricted conversations: keyword search only, so nothing is embedded, rewritten or reranked by an outside model."""
    await svc.add(user_id, "handbook.md", b"# Leave\n\nEmployees receive 25 days of annual leave.")
    await svc.wait_idle()

    async def forbidden(_uid):
        raise AssertionError("an outside embedding model was used")

    class Boom:
        async def get_light_text(self, user_id):
            raise AssertionError("an outside language model was used")

    svc._embedder_factory, svc._router = forbidden, Boom()
    hits = await svc.search(user_id, "annual leave days", local_only=True)
    assert hits and "25 days" in hits[0].text
