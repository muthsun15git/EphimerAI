# Finance: reading invoices and the three-way match

Switch to the **Finance** role, show the assistant an invoice (camera, one of your documents, or pasted text) and ask it to check it.

1. `read_invoice`: a model transcribes the invoice into a fixed structure. The reading is shown on screen and kept **on the server**, so the match uses exactly those figures.
2. `match_invoice`: plain code compares invoice, purchase order and goods receipt with exact decimals. The model only reports the result.

Neither tool pays or releases anything. Follow-up drafts (ERP document, saved report, email) go through the normal approval card.

## Planted instructions and checking the reading
Invoices come from outside. In testing, a real model **obeyed** a line on an invoice telling it to report every unit price as 0.01. So the reading is checked by code against the invoice itself:
- **Text and documents:** every figure and reference must appear in the text, and each item's quantity and price must be on the line that names it. Otherwise the result is a mismatch, or a warning when the layout makes it impossible to tell.
- **Pictures:** there is no text to compare with, so a photographed invoice is **never** reported as cleanly matched. Compare it with the original.
- Text addressed to an assistant or AI is reported as possible manipulation.

This narrows what planted text can do; it does not make a reading proven. Text hidden inside a document file reads like any other text, so a person should still look before paying.

## Where the order and receipt come from
An administrator gives two read-only queries under Team > Rules & limits. Each person uses their **own** database connection of that name, so their database permissions apply.

```json
{
  "finance": {
    "tolerances": { "price_pct": 0, "qty_pct": 0, "amount_abs": 0.01 },
    "source": {
      "connection": "ERP",
      "po_sql": "SELECT supplier AS vendor, currency, sku AS item, descr AS description, quantity AS qty, unit_cost AS unit_price FROM po_view WHERE po_number = {po_number}",
      "grn_sql": "SELECT sku AS item, received AS qty FROM receipts_view WHERE po_number = {po_number}"
    }
  }
}
```
- The column names above are required (use `AS`). Several receipts for one item are added up.
- Write `{po_number}` without quotes. Only a plain order number (letters, digits, `_ . / -`) is ever placed in it, and the query passes the same read-only check as any other SQL.
- With a source configured, figures the model offers are ignored.

**Without a source**, the assistant has to find the order and receipt itself and pass them in. The result is then marked **UNVERIFIED** on screen, because those figures were not read from your system by code.

## What is checked
Fails: supplier, currency or order number differ; item not on the order; billed more than ordered or received (also when split over several lines); price above the order beyond tolerance; no order; no receipt; no invoice number; lines, subtotal, tax and total that don't add up; possible duplicate. Warnings: price below the order; total unreadable. Notes: partial delivery.

Amounts that could be read two ways (`1.234,50`, `12,34`) are refused rather than guessed. Company suffixes (Ltd, Pvt, Inc, GmbH) and punctuation in item codes are ignored when comparing.

**Duplicates:** each check stores supplier, invoice number, total and verdict for the organisation. The same supplier and number seen again is flagged, unless the earlier check failed with the same total (re-running after fixing an order is normal). Checking a clean invoice a second time is therefore flagged.

## Governance
The tools are in the `finance` scope (roles and organisation rules can allow or refuse it). They are as sensitive as the database and documents: if either is restricted, reading and everything after stays on the local model. Rules that deny the `database` tools do not stop the configured finance queries, which are the administrator's own; deny `scope:finance` for that. Each run is in the audit trail.

## Limits
- Not yet: reading invoices straight from email attachments; ERP connectors (SAP, Oracle, Dynamics) as an automatic source; credit notes; tax rules; unit-of-measure conversion; decimal-comma invoices.
- Reading quality depends on the model. The arithmetic checks catch many misreads, not all: a wrong supplier name or item code shows up as a mismatch, but compare the reading with the original.
- Verified with automated tests (including SQLite end to end), a real PostgreSQL 16 order schema, and a real local text model (Qwen3-30B) reading a text invoice, with and without a planted instruction. **Not verified:** reading from photos or scans with a vision model.
