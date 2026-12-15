"""Export proceeds whose realisation deadline passed or falls within a window (ADR 0123 §5).

Moved out of the owner dashboard unchanged (#651, ADR 0700) so the dashboard and the alerts feed
read one rule: open export commercial invoices by the pack's realisation scheme, and open
realisation records, most urgent first.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.core import copy
from app.core.constants import TradeDirection
from app.core.money_constants import ProceedsSource
from app.models.tenant import Tenant
from app.repositories.dashboard import DashboardRepository, ProceedsInvoice, ProceedsRecord
from app.schemas.dashboard import ProceedsItem
from app.services.payments_support import add_months, pack_for

PROCEEDS_WINDOW_DAYS = 30
# Upper bound on old open export invoices read to find proceeds deadlines (oldest first).
PROCEEDS_SCAN = 2000
PROCEEDS_RECORDS = 500


async def proceeds_at_risk(
    repo: DashboardRepository,
    tenant: Tenant | None,
    today: date,
    *,
    visible: bool,
    window_days: int = PROCEEDS_WINDOW_DAYS,
) -> tuple[list[ProceedsItem], bool]:
    """Export proceeds whose deadline passed or falls within the window, most urgent first."""
    scheme = pack_for(tenant).realisation_for(TradeDirection.EXPORT)
    months = (
        [p.months for p in scheme.periods]
        + ([scheme.deadline_months] if scheme.deadline_months else [])
        if scheme is not None
        else []
    )
    if scheme is None or not months:
        return [], False
    horizon = today + timedelta(days=window_days)
    # No invoice issued after this can have a deadline inside the window (3 days of slack for
    # month ends).
    cutoff = add_months(horizon, -min(months)) + timedelta(days=3)
    items: list[ProceedsItem] = []
    for inv in await repo.proceeds_invoices(cutoff, limit=PROCEEDS_SCAN):
        period = scheme.deadline_months_for(inv.issue_date, inv.currency)
        if period is None:
            continue
        deadline = add_months(inv.issue_date, period)
        if deadline <= horizon:
            items.append(_invoice_item(inv, deadline, today, visible))
    for rec in await repo.proceeds_records(horizon, limit=PROCEEDS_RECORDS):
        items.append(_record_item(rec, today, visible))
    items.sort(key=lambda i: (i.deadline, i.invoice_ref or "", i.source.value))
    return items, True


def _invoice_item(inv: ProceedsInvoice, deadline: date, today: date, visible: bool) -> ProceedsItem:
    return ProceedsItem(
        source=ProceedsSource.INVOICE,
        source_label=copy.PROCEEDS_SOURCE_LABELS[ProceedsSource.INVOICE.value],
        invoice_id=inv.id,
        invoice_ref=inv.ref,
        realisation_id=None,
        customer_name=inv.customer_name,
        shipment_id=inv.shipment_id,
        currency=inv.currency,
        amount=inv.outstanding if visible else None,
        deadline=deadline,
        days_left=(deadline - today).days,
        href=f"/payments/invoices/{inv.id}",
    )


def _record_item(rec: ProceedsRecord, today: date, visible: bool) -> ProceedsItem:
    return ProceedsItem(
        source=ProceedsSource.REALISATION,
        source_label=copy.PROCEEDS_SOURCE_LABELS[ProceedsSource.REALISATION.value],
        invoice_id=rec.invoice_id,
        invoice_ref=rec.invoice_ref,
        realisation_id=rec.id,
        customer_name=rec.customer_name,
        shipment_id=rec.shipment_id,
        currency=rec.currency,
        amount=rec.amount if visible else None,
        deadline=rec.deadline,
        days_left=(rec.deadline - today).days,
        href=f"/payments/realisation?id={rec.id}",
    )
