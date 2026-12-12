"""Money at risk (#909, ADR 0701 §"#909 unpaid scrip sales"): the `scrip_sale_unpaid` kind, computed
from records directly like #672's kinds (no alerts-feed alert behind it).

A line is a live `transfer` movement of a live scrip whose sale is `unpaid` or `part_paid` and
whose payment due date has passed (tenant day). Amount = what the buyer still owes, in the scrip's
currency. The money counts once: while a sold scrip's sale is open, its `scrip_expiring` row stays
open; the sale's row ends `recovered` only when the scrip was never flagged `scrip_expiring`.
"""

from __future__ import annotations

# Importing the copy module registers the kind's labels, sentences and draft.
import app.core.copy.money_at_risk_scrip_sales  # noqa: F401
from app.core.alert_constants import MAX_PER_SOURCE, AlertKind
from app.core.money_at_risk_constants import (
    SCRIP_SALE_SUBJECT,
    MoneyAtRiskKind,
    MoneyAtRiskResolution,
    SuggestedActionCode,
)
from app.core.money_constants import AlertSeverity
from app.db.entities import entity_scope
from app.db.session import DbSession
from app.models.scrip import OPEN_SALE_PAYMENT_STATUSES, ScripSalePaymentStatus, ScripStatus
from app.repositories.money_at_risk import SubjectState
from app.repositories.scrip import ScripRepository
from app.services.alerts.registry import AlertContext, RawAlert
from app.services.alerts.sources.money import day_text
from app.services.money_at_risk.refunds_and_charges import Direct, DirectItem
from app.services.scrip_sales import outstanding

# The feed kind whose source's read permission (`finance:read`) gates this kind.
SCRIP_SALE_FEED_KIND = AlertKind.SCRIP_EXPIRING

_OPEN_STATUSES = sorted(s.value for s in OPEN_SALE_PAYMENT_STATUSES)


async def collect_scrip_sales_unpaid(db: DbSession, actx: AlertContext) -> Direct:
    """Overdue open sales, oldest due first, at most MAX_PER_SOURCE; [] for an entity-limited
    member (scrips belong to no legal entity, as `scrips_expiring`)."""
    if entity_scope(db.sync_session) is not None:
        return Direct([], False)
    pairs, _ = await ScripRepository(db).sales(
        statuses=_OPEN_STATUSES,
        buyer_party_id=None,
        due_before=actx.today,
        cursor=None,
        limit=MAX_PER_SOURCE,
    )
    items: list[DirectItem] = []
    for movement, scrip in pairs:
        due = movement.payment_due_on
        if due is None or movement.price is None or movement.payment_status is None:
            continue
        owed = outstanding(
            movement.price,
            movement.received_amount,
            ScripSalePaymentStatus(movement.payment_status),
        )
        if owed is None or owed <= 0:
            continue
        raw = RawAlert(
            kind=SCRIP_SALE_FEED_KIND,
            severity=AlertSeverity.CRITICAL,
            subject_type=SCRIP_SALE_SUBJECT,
            subject_id=movement.id,
            subject_ref=f"{scrip.number} · {movement.counterparty}",
            href="/payments/incentives/scrips",
            due_on=due,
            params={
                "number": scrip.number,
                "customer": movement.counterparty or "",
                "date": day_text(due),
                "status": str(movement.payment_status),
            },
            amount=(scrip.currency, owed),
        )
        items.append(
            DirectItem(
                MoneyAtRiskKind.SCRIP_SALE_UNPAID,
                raw,
                scrip.currency,
                owed,
                SuggestedActionCode.CHASE_SCRIP_BUYER,
            )
        )
    return Direct(items, len(pairs) >= MAX_PER_SOURCE)


def scrip_expiring_pending(state: SubjectState | None) -> bool:
    """A `scrip_expiring` row stays open while its used/transferred scrip has an open sale."""
    return (
        state is not None
        and state.open_sale
        and state.status in (ScripStatus.USED.value, ScripStatus.TRANSFERRED.value)
    )


def resolve_scrip_sale(state: SubjectState | None) -> MoneyAtRiskResolution:
    """`recovered`: the sale is paid and its scrip was never flagged `scrip_expiring` (that row
    counts the recovery otherwise); `cleared` in every other case. Never `lost`."""
    if (
        state is not None
        and not state.archived
        and state.status == ScripSalePaymentStatus.PAID.value
        and not state.scrip_flagged
    ):
        return MoneyAtRiskResolution.RECOVERED
    return MoneyAtRiskResolution.CLEARED
