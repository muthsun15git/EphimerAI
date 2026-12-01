"""Turn a file into text blocks that keep their page and heading structure.

Keeping structure (page numbers, heading paths, table rows) is what makes
citations precise and lets the chunker avoid cutting a section in half.
"""

import csv
import io
import re
from dataclasses import dataclass
from pathlib import PurePath

MAX_BYTES = 50 * 1024 * 1024
SUPPORTED = (".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".html", ".htm", ".md", ".markdown", ".txt", ".json")
SHEET_ROWS_PER_BLOCK = 40


class ExtractionError(Exception):
    """The file can't be read; the message is safe to show the user."""


@dataclass
class Block:
    text: str
    page: int | None = None  # page, slide or sheet number
    section: str = ""  # heading path, e.g. "Budget > Q3"
    atomic: bool = False  # never merged with neighbours (spreadsheet row groups)


def extract(filename: str, data: bytes) -> list[Block]:
    if len(data) > MAX_BYTES:
        raise ExtractionError(f"File is larger than {MAX_BYTES // 1024 // 1024} MB.")
    ext = PurePath(filename).suffix.lower()
    reader = _READERS.get(ext)
    if reader is None:
        raise ExtractionError(f"Unsupported file type '{ext or filename}'. Supported: {', '.join(SUPPORTED)}.")
    try:
        blocks = reader(data)
    except ExtractionError:
        raise
    except Exception as exc:
        raise ExtractionError(f"Couldn't read this {ext} file ({type(exc).__name__}). It may be corrupted or password-protected.") from exc
    blocks = [Block(_clean(b.text), b.page, b.section, b.atomic) for b in blocks if b.text and b.text.strip()]
    if not blocks:
        hint = " It looks like a scanned document; OCR isn't supported yet." if ext == ".pdf" else ""
        raise ExtractionError(f"No text could be extracted.{hint}")
    return blocks


def _clean(text: str) -> str:
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeError:
            continue
    return data.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- pdf


def _pdf(data: bytes) -> list[Block]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ExtractionError("This PDF is password-protected.")
    return [Block(page.extract_text() or "", page=i) for i, page in enumerate(reader.pages, 1)]


# ---------------------------------------------------------------- office


def _table_md(rows: list[list[str]]) -> str:
    rows = [[c.replace("\n", " ").strip() for c in r] for r in rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
    lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def _docx(data: bytes) -> list[Block]:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(io.BytesIO(data))
    blocks: list[Block] = []
    path: list[str] = []
    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            para = Paragraph(child, doc)
            style = (para.style.name if para.style is not None else "") or ""
            m = re.match(r"Heading (\d)", style) or (re.match(r"Title", style) and re.match(r"(Title)", style))
            if m and para.text.strip():
                level = int(m.group(1)) if m.group(1).isdigit() else 1
                path = path[: level - 1] + [para.text.strip()]
                continue
            blocks.append(Block(para.text, section=" > ".join(path)))
        elif tag == "tbl":
            table = Table(child, doc)
            blocks.append(Block(_table_md([[c.text for c in row.cells] for row in table.rows]), section=" > ".join(path)))
    return blocks


def _pptx(data: bytes) -> list[Block]:
    from pptx import Presentation

    blocks = []
    for i, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        title = slide.shapes.title.text.strip() if slide.shapes.title is not None and slide.shapes.title.has_text_frame else ""
        parts = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape is not slide.shapes.title:
                parts.append(shape.text_frame.text)
            elif getattr(shape, "has_table", False) and shape.has_table:
                parts.append(_table_md([[c.text for c in r.cells] for r in shape.table.rows]))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            parts.append("Speaker notes: " + slide.notes_slide.notes_text_frame.text)
        blocks.append(Block("\n".join(p for p in parts if p.strip()), page=i, section=title))
    return blocks


def _rows_to_blocks(rows: list[list[str]], sheet: str, page: int | None) -> list[Block]:
    """Group rows, repeating the header so every group is understandable on its own."""
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return []
    header, body = rows[0], rows[1:]
    if not body:
        return [Block(_table_md([header]), page=page, section=sheet, atomic=True)]
    blocks = []
    for i in range(0, len(body), SHEET_ROWS_PER_BLOCK):
        group = body[i : i + SHEET_ROWS_PER_BLOCK]
        label = f"{sheet} rows {i + 2}-{i + 1 + len(group)}"
        blocks.append(Block(_table_md([header, *group]), page=page, section=label, atomic=True))
    return blocks


def _xlsx(data: bytes) -> list[Block]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    blocks: list[Block] = []
    for i, ws in enumerate(wb.worksheets, 1):
        rows = [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]
        blocks += _rows_to_blocks(rows, ws.title, i)
    return blocks


def _csv(data: bytes) -> list[Block]:
    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return _rows_to_blocks([list(r) for r in csv.reader(io.StringIO(text), dialect)], "Sheet", None)


# ---------------------------------------------------------------- text


def _html(data: bytes) -> list[Block]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(_decode(data), "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "noscript"]):
        tag.decompose()
    blocks: list[Block] = []
    path: list[str] = []
    for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre", "table"]):
        text = el.get_text(" ", strip=True)
        if not text:
            continue
        if el.name[0] == "h" and len(el.name) == 2:
            level = int(el.name[1])
            path = path[: level - 1] + [text]
        elif el.name == "table":
            rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])] for tr in el.find_all("tr")]
            blocks.append(Block(_table_md(rows), section=" > ".join(path)))
        elif el.find_parent("table") is None:
            blocks.append(Block(text, section=" > ".join(path)))
    return blocks


def _markdown(data: bytes) -> list[Block]:
    blocks: list[Block] = []
    path: list[str] = []
    buf: list[str] = []
    in_code = False

    def flush() -> None:
        if buf:
            blocks.append(Block("\n".join(buf), section=" > ".join(path)))
            buf.clear()

    for line in _decode(data).splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else re.match(r"(#{1,6})\s+(.*\S)", line)
        if m:
            flush()
            path = path[: len(m.group(1)) - 1] + [m.group(2)]
        elif not line.strip() and not in_code:
            flush()
        else:
            buf.append(line)
    flush()
    return blocks


def _text(data: bytes) -> list[Block]:
    return [Block(p) for p in re.split(r"\n\s*\n", _decode(data))]


_READERS = {
    ".pdf": _pdf, ".docx": _docx, ".pptx": _pptx, ".xlsx": _xlsx, ".csv": _csv,
    ".html": _html, ".htm": _html, ".md": _markdown, ".markdown": _markdown, ".txt": _text, ".json": _text,
}
