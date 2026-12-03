"""Three-way match: invoice vs purchase order vs goods receipt. Pure functions, exact decimals, no model.

Findings are `fail` (do not pay without a person resolving it), `warn` (worth a look) or `info`. The verdict is
`mismatch` if anything fails, else `matched_with_warnings` if anything warns, else `matched`. Whatever can't be checked
is reported as a failure, never assumed to be fine.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

MAX_LINES = 500
_NUMBER = re.compile(r"^-?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")
_COMPANY_SUFFIX = {"ltd", "limited", "inc", "incorporated", "llc", "llp", "plc", "gmbh", "ag", "sa", "bv", "pvt", "private", "co",
                   "corp", "corporation", "company"}


class MatchInputError(ValueError):
    """The data can't be matched; the message says what is wrong."""


def number(value: Any, where: str) -> Decimal:
    """A non-negative amount. Accepts 1234.5, "1,234.50" and a leading currency sign; refuses anything ambiguous."""
    if isinstance(value, bool) or value is None or value == "":
        raise MatchInputError(f"{where} is missing")
    if isinstance(value, (int, float, Decimal)):
        text = str(value)
    else:
        text = re.sub(r"^\s*(?:[$€£₹¥]|[A-Z]{3}\s)\s*|\s*(?:[A-Z]{3})?\s*$", "", str(value).strip())
        if not _NUMBER.match(text):
            raise MatchInputError(f"{where}: '{str(value)[:40]}' isn't a number I can read safely (use digits like 1234.50)")
        text = text.replace(",", "")
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise MatchInputError(f"{where}: '{str(value)[:40]}' isn't a number") from None
    if not d.is_finite() or d < 0 or d > Decimal("1e12"):
        raise MatchInputError(f"{where} must be between 0 and 1,000,000,000,000 (credit notes aren't supported)")
    return d.normalize()  # 60.0 from a database and 60 on an invoice are the same figure and read the same


def norm_code(code: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (code or "").casefold())


def norm_name(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", (name or "").casefold())
    while len(words) > 1 and words[-1] in _COMPANY_SUFFIX:
        words.pop()
    return " ".join(words)


@dataclass(frozen=True)
class Line:
    item: str
    description: str
    qty: Decimal
    unit_price: Decimal | None = None

    @property
    def key(self) -> str:
        return norm_code(self.item) or "desc:" + norm_name(self.description)


def lines_from(raw: Any, where: str, *, priced: bool = True) -> list[Line]:
    if not isinstance(raw, list) or not raw:
        raise MatchInputError(f"{where} has no lines")
    if len(raw) > MAX_LINES:
        raise MatchInputError(f"{where} has more than {MAX_LINES} lines")
    out = []
    for i, row in enumerate(raw, 1):
        if not isinstance(row, dict):
            raise MatchInputError(f"{where} line {i} isn't a record")
        item = str(row.get("item") or "").strip()
        desc = str(row.get("description") or "").strip()
        if not item and not desc:
            raise MatchInputError(f"{where} line {i} has neither an item code nor a description")
        out.append(Line(item, desc, number(row.get("qty"), f"{where} line {i} quantity"),
                        number(row.get("unit_price"), f"{where} line {i} unit price") if priced else None))
    return out


@dataclass(frozen=True)
class Invoice:
    number: str
    vendor: str
    currency: str
    po_number: str
    lines: list[Line]
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Invoice":
        if not isinstance(data, dict):
            raise MatchInputError("The invoice isn't a record")
        opt = {k: number(data[k], f"invoice {k}") for k in ("subtotal", "tax", "total") if data.get(k) not in (None, "")}
        return cls(str(data.get("invoice_number") or "").strip(), str(data.get("vendor") or "").strip(),
                   str(data.get("currency") or "").strip().upper(), str(data.get("po_number") or "").strip(),
                   lines_from(data.get("lines"), "invoice"), **opt)


@dataclass(frozen=True)
class PurchaseOrder:
    number: str
    vendor: str
    currency: str
    lines: list[Line]


@dataclass(frozen=True)
class Tolerances:
    price_pct: Decimal = Decimal("0")
    qty_pct: Decimal = Decimal("0")
    amount_abs: Decimal = Decimal("0.01")  # rounding allowed in totals

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "Tolerances":
        raw = raw or {}
        return cls(**{k: number(raw[k], f"tolerance {k}") for k in ("price_pct", "qty_pct", "amount_abs") if k in raw})


@dataclass
class Finding:
    level: str  # fail | warn | info
    code: str
    message: str
    item: str = ""


@dataclass
class LineResult:
    item: str
    invoiced_qty: Decimal
    ordered_qty: Decimal | None
    received_qty: Decimal | None
    invoice_price: Decimal | None
    po_price: Decimal | None
    status: str  # ok | warn | fail


def verdict_for(findings: list["Finding"]) -> str:
    levels = {x.level for x in findings}
    return "mismatch" if "fail" in levels else "matched_with_warnings" if "warn" in levels else "matched"


@dataclass
class MatchReport:
    verdict: str
    findings: list[Finding] = field(default_factory=list)
    lines: list[LineResult] = field(default_factory=list)
    invoice_total: Decimal = Decimal("0")
    computed_total: Decimal = Decimal("0")

    def public(self) -> dict[str, Any]:
        s = lambda d: None if d is None else format(d, "f")
        return {"verdict": self.verdict, "invoice_total": s(self.invoice_total), "computed_total": s(self.computed_total),
                "findings": [vars(f) for f in self.findings],
                "lines": [{"item": r.item, "invoiced_qty": s(r.invoiced_qty), "ordered_qty": s(r.ordered_qty),
                           "received_qty": s(r.received_qty), "invoice_price": s(r.invoice_price), "po_price": s(r.po_price),
                           "status": r.status} for r in self.lines]}


def _over(value: Decimal, base: Decimal, pct: Decimal) -> bool:
    return value > base * (1 + pct / 100)


def _under(value: Decimal, base: Decimal, pct: Decimal) -> bool:
    return value < base * (1 - pct / 100)


def three_way_match(invoice: Invoice, po: PurchaseOrder | None, receipts: list[Line] | None,
                    tolerances: Tolerances = Tolerances()) -> MatchReport:
    f: list[Finding] = []
    results: list[LineResult] = []

    def add(level: str, code: str, message: str, item: str = "") -> None:
        f.append(Finding(level, code, message, item))

    if not invoice.number:
        add("fail", "no_invoice_number", "The invoice has no invoice number.")
    computed = sum((l.qty * l.unit_price for l in invoice.lines), Decimal("0"))
    tol = tolerances.amount_abs
    if invoice.subtotal is not None and abs(computed - invoice.subtotal) > tol:
        add("fail", "subtotal_arithmetic", f"The lines add up to {computed:f} but the invoice subtotal says {invoice.subtotal:f}.")
    base = invoice.subtotal if invoice.subtotal is not None else computed
    if invoice.total is not None:
        expected = base + (invoice.tax or Decimal("0"))
        if abs(expected - invoice.total) > tol:
            add("fail", "total_arithmetic", f"Subtotal plus tax is {expected:f} but the invoice total says {invoice.total:f}.")
    else:
        add("warn", "no_total", "The invoice total couldn't be read.")

    if po is None:
        add("fail", "po_not_found", f"No purchase order was found for '{invoice.po_number or 'this invoice'}'.")
    else:
        if invoice.po_number and norm_code(invoice.po_number) != norm_code(po.number):
            add("fail", "po_number", f"The invoice quotes order {invoice.po_number}, not {po.number}.")
        if not invoice.vendor or not po.vendor:
            add("fail", "vendor_unknown", "The supplier name is missing on the invoice or the order, so it can't be checked.")
        elif norm_name(invoice.vendor) != norm_name(po.vendor):
            add("fail", "vendor", f"The invoice is from '{invoice.vendor}' but the order is with '{po.vendor}'.")
        if not invoice.currency or not po.currency:
            add("warn", "currency_unknown", "The currency couldn't be confirmed.")
        elif invoice.currency != po.currency.upper():
            add("fail", "currency", f"The invoice is in {invoice.currency} but the order is in {po.currency}.")
    if receipts is None:
        add("fail", "no_receipt", "No goods receipt was found, so delivery isn't confirmed.")

    ordered: dict[str, list[Line]] = {}
    for l in po.lines if po else []:
        ordered.setdefault(l.key, []).append(l)
    received: dict[str, Decimal] = {}
    for l in receipts or []:
        received[l.key] = received.get(l.key, Decimal("0")) + l.qty
    billed: dict[str, list[Line]] = {}
    for l in invoice.lines:
        billed.setdefault(l.key, []).append(l)

    for key, inv_lines in billed.items():
        name = inv_lines[0].item or inv_lines[0].description
        qty = sum((l.qty for l in inv_lines), Decimal("0"))
        po_lines = ordered.get(key)
        ordered_qty = sum((l.qty for l in po_lines), Decimal("0")) if po_lines else None
        got = received.get(key, Decimal("0")) if receipts is not None else None
        before = len(f)
        po_price = po_lines[0].unit_price if po_lines else None
        if po is not None and not po_lines:
            add("fail", "not_on_order", f"{name} is billed but isn't on the purchase order.", name)
        if po_lines:
            prices = [l.unit_price for l in po_lines]
            for line in inv_lines:
                if all(_over(line.unit_price, p, tolerances.price_pct) for p in prices):
                    add("fail", "price_high", f"{name} is billed at {line.unit_price:f} each; the order says {max(prices):f}.", name)
                elif all(_under(line.unit_price, p, tolerances.price_pct) for p in prices):
                    add("warn", "price_low", f"{name} is billed at {line.unit_price:f} each, below the ordered {min(prices):f}.", name)
            if _over(qty, ordered_qty, tolerances.qty_pct):
                add("fail", "over_ordered", f"{name}: {qty:f} billed but only {ordered_qty:f} ordered.", name)
        if got is not None and _over(qty, got, tolerances.qty_pct):
            add("fail", "over_received", f"{name}: {qty:f} billed but {got:f} received.", name)
        elif got is not None and ordered_qty is not None and got < ordered_qty:
            add("info", "partial_delivery", f"{name}: {got:f} of {ordered_qty:f} delivered so far.", name)
        mine = {x.level for x in f[before:]}
        results.append(LineResult(name, qty, ordered_qty, got, inv_lines[0].unit_price, po_price,
                                  "fail" if "fail" in mine else "warn" if "warn" in mine else "ok"))

    verdict = verdict_for(f)
    total = invoice.total if invoice.total is not None else computed + (invoice.tax or Decimal("0"))
    return MatchReport(verdict, f, results, total, computed)
