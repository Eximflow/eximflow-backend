"""Money at risk #909 rules, hermetic: the line key, how a `scrip_sale_unpaid` row ends, when a
`scrip_expiring` row stays open, the sentence and the draft."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

from app.core.alert_constants import AlertKind
from app.core.copy.money_at_risk_ai import MONEY_AT_RISK_DRAFTS
from app.core.money_at_risk_constants import (
    NO_FEED_KINDS,
    SCRIP_SALE_SUBJECT,
    MoneyAtRiskKind,
    MoneyAtRiskResolution,
    SuggestedActionCode,
)
from app.core.money_constants import AlertSeverity
from app.repositories.money_at_risk import SubjectState
from app.services.alerts.registry import RawAlert
from app.services.money_at_risk.refunds_and_charges import DirectItem
from app.services.money_at_risk.scrip_sales import (
    SCRIP_SALE_FEED_KIND,
    resolve_scrip_sale,
    scrip_expiring_pending,
)
from app.services.money_at_risk.service import RULES, direct_item, explanation, resolution_for

TODAY = date(2026, 12, 1)
R = MoneyAtRiskResolution
SALE = uuid.UUID("9b1d0000-0000-4000-8000-000000000909")


def item(currency: str = "INR") -> DirectItem:
    raw = RawAlert(
        kind=SCRIP_SALE_FEED_KIND,
        severity=AlertSeverity.CRITICAL,
        subject_type=SCRIP_SALE_SUBJECT,
        subject_id=SALE,
        subject_ref="RODTEP/2026/0001 · Synthetic Imports LLP",
        href="/payments/incentives/scrips",
        due_on=date(2026, 11, 25),
        params={
            "number": "RODTEP/2026/0001",
            "customer": "Synthetic Imports LLP",
            "date": "25 Nov 2026",
            "status": "part_paid",
        },
        amount=(currency, Decimal("62500")),
    )
    return DirectItem(
        MoneyAtRiskKind.SCRIP_SALE_UNPAID,
        raw,
        currency,
        Decimal("62500"),
        SuggestedActionCode.CHASE_SCRIP_BUYER,
    )


def test_key_resolution_and_copy() -> None:
    # The key carries the sale and the scrip's currency.
    built = direct_item(item(), TODAY)
    assert built is not None
    assert built.key == f"scrip_sale_unpaid:scrip_sale:{SALE}:INR"
    assert built.passed is True
    other = direct_item(item("USD"), TODAY)
    assert other is not None
    assert other.key == f"scrip_sale_unpaid:scrip_sale:{SALE}:USD"

    # How a sale's row ends.
    assert resolve_scrip_sale(SubjectState("paid")) is R.RECOVERED
    assert resolve_scrip_sale(SubjectState("paid", scrip_flagged=True)) is R.CLEARED
    for status in ("unpaid", "part_paid", "not_tracked"):
        assert resolve_scrip_sale(SubjectState(status)) is R.CLEARED
    assert resolve_scrip_sale(None) is R.CLEARED
    assert resolve_scrip_sale(SubjectState("paid", archived=True)) is R.CLEARED
    kind = MoneyAtRiskKind.SCRIP_SALE_UNPAID
    assert resolution_for(kind, "scrip_sale", SubjectState("paid")) is R.RECOVERED
    assert resolution_for(kind, "scrip", SubjectState("paid")) is R.CLEARED
    assert resolution_for(kind, "scrip_sale", None) is R.CLEARED

    # A scrip_expiring row waits while its used/transferred scrip has an open sale.
    assert scrip_expiring_pending(SubjectState("transferred", open_sale=True)) is True
    assert scrip_expiring_pending(SubjectState("used", open_sale=True)) is True
    assert scrip_expiring_pending(SubjectState("active", open_sale=True)) is False
    assert scrip_expiring_pending(SubjectState("partly_used", open_sale=True)) is False
    assert scrip_expiring_pending(SubjectState("transferred")) is False
    assert scrip_expiring_pending(None) is False
    scrip = MoneyAtRiskKind.SCRIP_EXPIRING
    assert resolution_for(scrip, "scrip", SubjectState("transferred")) is R.RECOVERED

    # The sentence and the manual draft.
    assert built is not None
    text = explanation(built, TODAY)
    assert "INR 62,500.00" in text
    assert "RODTEP/2026/0001" in text
    assert "Synthetic Imports LLP" in text
    assert "25 Nov 2026" in text
    assert "agent" not in text.lower()
    assert set(MONEY_AT_RISK_DRAFTS[SuggestedActionCode.CHASE_SCRIP_BUYER.value]) == {
        "subject",
        "body",
    }
    assert kind in NO_FEED_KINDS
    assert SCRIP_SALE_FEED_KIND is AlertKind.SCRIP_EXPIRING
    assert set(RULES) == set(MoneyAtRiskKind)
    assert list(MoneyAtRiskKind)[-1] is kind
