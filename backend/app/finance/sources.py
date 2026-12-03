"""Loading the purchase order and goods receipt from the organisation's own system of record.

An administrator gives two read-only queries (policy `finance.source`) containing `{po_number}`. The order number is the
only thing that changes, it is restricted to a safe character set before it is placed in the query, and the query still
goes through the same read-only validator as every other SQL the assistant runs. The figures come straight from the
database, so the model can't alter what the invoice is compared with.

    po_sql:  SELECT vendor, currency, item, description, qty, unit_price FROM ... WHERE po_number = {po_number}
    grn_sql: SELECT item, qty FROM ... WHERE po_number = {po_number}
"""

import re
from typing import Any

from app.dbs.engine import DbError
from app.finance.match import Line, MatchInputError, PurchaseOrder, lines_from

PO_NUMBER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,39}$")
PO_COLUMNS = ("vendor", "currency", "item", "description", "qty", "unit_price")
GRN_COLUMNS = ("item", "qty")


def fill(sql: str, po_number: str) -> str:
    if not PO_NUMBER.match(po_number or "") or "--" in po_number:
        raise MatchInputError(f"'{po_number[:40]}' isn't a purchase order number I can look up.")
    return sql.replace("{po_number}", f"'{po_number}'")


def _records(result: Any, wanted: tuple[str, ...], what: str) -> list[dict[str, Any]]:
    cols = [c.lower() for c in result.columns]
    missing = [c for c in wanted if c not in cols]
    if missing:
        raise MatchInputError(f"The {what} query must return the columns {', '.join(wanted)}; missing: {', '.join(missing)}.")
    if result.truncated:
        raise MatchInputError(f"The {what} query returned too many rows to match safely.")
    return [dict(zip(cols, row)) for row in result.rows]


async def load_from_database(dbs: Any, user_id: str, source: dict[str, Any], po_number: str) -> tuple[PurchaseOrder | None, list[Line] | None]:
    try:
        _, po_res, _ = await dbs.read(user_id, source.get("connection"), fill(source["po_sql"], po_number))
        po_rows = _records(po_res, PO_COLUMNS, "purchase order")
        _, grn_res, _ = await dbs.read(user_id, source.get("connection"), fill(source["grn_sql"], po_number))
        grn_rows = _records(grn_res, GRN_COLUMNS, "goods receipt")
    except DbError as exc:
        raise MatchInputError(f"Couldn't read the order from the database: {exc}") from exc
    po = None
    if po_rows:
        if len({(r["vendor"], r["currency"]) for r in po_rows}) > 1:
            raise MatchInputError("The purchase order query returned more than one supplier or currency for that number.")
        po = PurchaseOrder(po_number, str(po_rows[0]["vendor"] or ""), str(po_rows[0]["currency"] or ""),
                           lines_from(po_rows, "purchase order"))
    receipts = lines_from(grn_rows, "goods receipt", priced=False) if grn_rows else None
    return po, receipts
