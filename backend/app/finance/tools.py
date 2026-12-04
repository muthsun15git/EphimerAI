"""Two tools: `read_invoice` (camera, document or pasted text) and `match_invoice` (the three-way match).

The reading is kept on the server under an id, so the figures the match uses are exactly the figures that were read and
shown, not the model's retelling of them. With an organisation source configured the order and receipt come straight
from the database; without one they come from the caller and the result says so, loudly.
"""

import json
import uuid
from typing import Any

from app.finance import extract
from app.finance.ground import verify_reading
from app.finance.match import Invoice, MatchInputError, PurchaseOrder, Tolerances, lines_from, three_way_match, verdict_for
from app.finance.sources import load_from_database
from app.router.types import ProviderError, ToolSpec
from app.security.guardrails import ToolPolicy
from app.usage import task as usage_task

MAX_KEPT = 20
VERDICTS = {"matched": "MATCHED", "matched_with_warnings": "MATCHED WITH WARNINGS", "mismatch": "MISMATCH: do not pay yet"}


async def _read_invoice(args: dict[str, Any], ctx: Any) -> str:
    source = args.get("source")
    image = text = None
    if source == "camera":
        image = ctx.latest_frame
        if image is None:
            return "There's no camera picture yet. Ask the user to point the camera at the invoice and take a snapshot."
    elif source == "document":
        from app.docs.service import DocumentError

        try:
            title, text = await ctx.docs.read(ctx.user_id, str(args.get("document") or ""), max_chars=extract.MAX_TEXT)
        except DocumentError as exc:
            return str(exc)
    elif source == "text":
        text = str(args.get("text") or "")
        if not text.strip():
            return "Pass the invoice text."
    else:
        return "source must be camera, document or text."

    modality = "vision" if image is not None else "text"
    try:
        if ctx.local_only:
            llm = await ctx.router.get(ctx.user_id, modality, local_only=True)
        else:
            llm = await ctx.llm_for(modality) if ctx.llm_for else await ctx.router.get(ctx.user_id, modality)
        with usage_task("invoice"):
            data, usage = await extract.extract_invoice(llm, image=image, text=text)
    except extract.ExtractError as exc:
        return str(exc)
    except ProviderError as exc:
        return f"Couldn't read the invoice: {exc.message}"
    if ctx.charge:
        ctx.charge(usage.total_tokens, usage.cost_usd)

    kept = ctx.scratch.setdefault("invoices", {})
    invoice_id = "inv-" + uuid.uuid4().hex[:8]
    # Checked now, against exactly what the model was given; the verdict can only get stricter later.
    checks = verify_reading(data, None if image is not None else (text or "")[:extract.MAX_TEXT])
    kept[invoice_id] = {"data": data, "source": source, "checks": checks}
    while len(kept) > MAX_KEPT:
        kept.pop(next(iter(kept)))
    await ctx.emit({"type": "table", "title": f"Invoice {data.get('invoice_number') or '(no number)'} from {data.get('vendor') or 'unknown supplier'}",
                    "sql": "", "note": f"Read from {source}. Check it against the original.", "warn": any(c.level == "fail" for c in checks),
                    "findings": [f"{c.level.upper()}: {c.message}" for c in checks],
                    "columns": ["item", "description", "qty", "unit_price"],
                    "rows": [[l.get("item"), l.get("description"), l.get("qty"), l.get("unit_price")] for l in data["lines"][:100]],
                    "truncated": len(data["lines"]) > 100})
    problems = "".join(f"CHECK {c.level.upper()}: {c.message}\n" for c in checks)
    return (f"invoice_id: {invoice_id}\nRead from {source}; tell the user to check it against the original.\n" + problems
            + json.dumps(data, ensure_ascii=False)[:6000] + "\nNow call match_invoice with this invoice_id.")


async def _match_invoice(args: dict[str, Any], ctx: Any) -> str:
    kept = ctx.scratch.get("invoices", {}).get(str(args.get("invoice_id") or ""))
    if kept is None:
        return "Unknown invoice_id. Read the invoice first with read_invoice."
    config = ctx.finance_config or {}
    try:
        invoice = Invoice.from_dict(kept["data"])
        po_number = str(args.get("po_number") or invoice.po_number or "").strip()
        tolerances = Tolerances.from_dict(config.get("tolerances"))
        verified = bool(config.get("source"))
        if verified:
            if not po_number:
                return "The invoice shows no purchase order number. Ask the user for it, then call match_invoice with po_number."
            po, receipts = await load_from_database(ctx.dbs, ctx.user_id, config["source"], po_number)
        else:
            po_raw, grn_raw = args.get("purchase_order"), args.get("receipt_lines")
            po = None
            if isinstance(po_raw, dict):
                po = PurchaseOrder(str(po_raw.get("number") or po_number), str(po_raw.get("vendor") or ""),
                                   str(po_raw.get("currency") or ""), lines_from(po_raw.get("lines"), "purchase order"))
            receipts = lines_from(grn_raw, "goods receipt", priced=False) if grn_raw else None
        report = three_way_match(invoice, po, receipts, tolerances)
        report.findings[:0] = kept["checks"]  # how far the reading itself can be trusted
        report.verdict = verdict_for(report.findings)
    except MatchInputError as exc:
        return f"Couldn't match: {exc}"

    duplicate = None
    if ctx.finance_records is not None:
        duplicate = await ctx.finance_records.record(ctx.user_id, invoice, report)
    pub = report.public()
    if duplicate:
        report.verdict = pub["verdict"] = "mismatch"
        pub["findings"].insert(0, {"level": "fail", "code": "possible_duplicate", "item": "",
                                   "message": f"Invoice {invoice.number} from this supplier was already checked on {duplicate}. It may be a duplicate."})

    await ctx.emit({"type": "table", "title": f"Three-way match: {VERDICTS[report.verdict]}",
                    "sql": "", "warn": not verified,
                    "note": ("Order and receipt read from your database." if verified else
                             "UNVERIFIED: order and receipt figures were supplied in the conversation, not read from your system."),
                    "columns": ["item", "billed", "ordered", "received", "price billed", "price ordered", "result"],
                    "rows": [[r["item"], r["invoiced_qty"], r["ordered_qty"], r["received_qty"], r["invoice_price"], r["po_price"], r["status"]]
                             for r in pub["lines"]],
                    "truncated": False,
                    "findings": [f"{x['level'].upper()}: {x['message']}" for x in pub["findings"]]})
    lines = [f"Verdict: {VERDICTS[report.verdict]}. Invoice total {pub['invoice_total']} {invoice.currency}."]
    if not verified:
        lines.append("IMPORTANT: the order and receipt were NOT read from the system of record; say the result is unverified.")
    lines += [f"- {x['level'].upper()}: {x['message']}" for x in pub["findings"]] or ["- Every line agrees with the order and the receipt."]
    lines.append("Say the verdict and the failed points exactly. Do not recalculate. Never say a payment has been made or released.")
    return "\n".join(lines)


def finance_tools() -> list:
    from app.agent.tools import Tool

    return [
        Tool(
            spec=ToolSpec(
                "read_invoice",
                "Read a supplier invoice into a structured form, from the current camera picture, one of the user's documents, "
                "or pasted text. Always use this (not your own reading) before checking or matching an invoice.",
                {"type": "object", "properties": {
                    "source": {"type": "string", "enum": ["camera", "document", "text"]},
                    "document": {"type": "string", "description": "Title of the document, when source is document."},
                    "text": {"type": "string", "description": "The invoice text, when source is text."},
                }, "required": ["source"], "additionalProperties": False}),
            policy=ToolPolicy("read_invoice", scope="finance", label="Read invoice"),
            handler=_read_invoice, summarize=lambda a: str(a.get("source", "")), available=lambda env: True),
        Tool(
            spec=ToolSpec(
                "match_invoice",
                "Three-way match a read invoice against its purchase order and goods receipt. The comparison is done by code. "
                "If the organisation has an order source configured, the order and receipt are read from it automatically; "
                "otherwise pass purchase_order and receipt_lines exactly as found (the result will be marked unverified).",
                {"type": "object", "properties": {
                    "invoice_id": {"type": "string"}, "po_number": {"type": "string"},
                    "purchase_order": {"type": "object", "description": "{number, vendor, currency, lines:[{item, description, qty, unit_price}]}"},
                    "receipt_lines": {"type": "array", "items": {"type": "object"}, "description": "[{item, qty}] actually received."},
                }, "required": ["invoice_id"], "additionalProperties": False}),
            policy=ToolPolicy("match_invoice", scope="finance", label="Match invoice"),
            handler=_match_invoice, summarize=lambda a: str(a.get("po_number") or a.get("invoice_id", "")), available=lambda env: True),
    ]
