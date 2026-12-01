"""Render text the assistant wrote into the file format implied by the file name."""

import csv
import io
import re
from pathlib import PurePath

TEXT_EXTS = {".txt", ".md", ".markdown", ".csv", ".json", ".html", ".htm", ".xml", ".yaml", ".yml", ".log"}
SUPPORTED_WRITE = sorted(TEXT_EXTS | {".docx", ".xlsx"})


class RenderError(ValueError):
    pass


def render(filename: str, content: str) -> bytes:
    ext = PurePath(filename).suffix.lower()
    if ext in TEXT_EXTS:
        return content.encode("utf-8")
    if ext == ".docx":
        return _docx(content)
    if ext == ".xlsx":
        return _xlsx(content)
    raise RenderError(f"Can't create '{ext or filename}' files. I can write: {', '.join(SUPPORTED_WRITE)}.")


def _docx(content: str) -> bytes:
    """Markdown-lite to Word: # headings, - bullets, | tables, blank-line paragraphs."""
    from docx import Document

    doc = Document()
    table_rows: list[list[str]] = []

    def flush_table() -> None:
        if not table_rows:
            return
        t = doc.add_table(rows=len(table_rows), cols=max(len(r) for r in table_rows))
        t.style = "Table Grid"
        for i, row in enumerate(table_rows):
            for j, cell in enumerate(row):
                t.cell(i, j).text = cell
        table_rows.clear()

    for line in content.splitlines():
        s = line.rstrip()
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):  # skip the |---| separator row
                table_rows.append(cells)
            continue
        flush_table()
        if m := re.match(r"(#{1,4})\s+(.*)", s):
            doc.add_heading(m.group(2), level=len(m.group(1)))
        elif re.match(r"[-*]\s+", s):
            doc.add_paragraph(re.sub(r"^[-*]\s+", "", s), style="List Bullet")
        elif s:
            doc.add_paragraph(s)
    flush_table()
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _xlsx(content: str) -> bytes:
    """CSV text (or a markdown table) to a single-sheet workbook."""
    from openpyxl import Workbook

    lines = [ln for ln in content.splitlines() if ln.strip()]
    if lines and lines[0].lstrip().startswith("|"):
        rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines
                if not re.fullmatch(r"[|\s:-]+", ln)]
    else:
        rows = list(csv.reader(io.StringIO("\n".join(lines))))
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append([_num(c) for c in row])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _num(cell: str):
    try:
        return int(cell) if re.fullmatch(r"-?\d+", cell) else float(cell) if re.fullmatch(r"-?\d+\.\d+", cell) else cell
    except ValueError:
        return cell
