"""What has been checked before, per organisation, so the same invoice arriving twice is caught."""

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.finance.match import Invoice, MatchReport, norm_code, norm_name
from app.models import InvoiceCheck


class InvoiceRecords:
    def __init__(self, sessionmaker: async_sessionmaker, orgs: Any):
        self._sm, self._orgs = sessionmaker, orgs

    async def record(self, user_id: str, invoice: Invoice, report: MatchReport) -> str | None:
        """Save this check. Returns the date of an earlier check of the same supplier and invoice number with a
        different amount or a clean result, which means it may be about to be paid twice; None otherwise.

        Re-running the identical check after it failed (to fix an order, say) is normal and isn't flagged."""
        vendor, number = norm_name(invoice.vendor), norm_code(invoice.number)
        if not vendor or not number:
            return None
        org_id = (await self._orgs.principal(user_id)).org_id
        total = format(report.invoice_total.quantize(Decimal("0.01")), "f")
        async with self._sm() as db:
            earlier = (await db.scalars(select(InvoiceCheck).where(
                InvoiceCheck.org_id == org_id, InvoiceCheck.vendor_key == vendor, InvoiceCheck.number_key == number)
                .order_by(InvoiceCheck.created_at))).all()
            db.add(InvoiceCheck(org_id=org_id, user_id=user_id, vendor_key=vendor, number_key=number, total=total, verdict=report.verdict))
            await db.commit()
        for row in earlier:
            if row.verdict != "mismatch" or row.total != total:
                return row.created_at.date().isoformat()
        return None
