"""Money at risk #672 rules, hermetic: the agreed bank charge (flat, percent, min, max, tax,
rounding, the noise tolerance), which refund programmes can be "held", the tariff in effect, the
one-item-per-claim rule, the sentences and the resolutions."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.core.alert_constants import AlertKind
from app.core.money_at_risk_constants import (
    NO_FEED_KINDS,
    MoneyAtRiskKind,
    MoneyAtRiskResolution,
    SuggestedActionCode,
)
from app.core.money_constants import AlertSeverity
from app.models.bank_charge_tariff import BankChargeTariff
from app.packs.base import ProgrammeKind
from app.packs.registry import list_packs
from app.repositories.bank_charge_tariff import ChargedReceiptRow
from app.repositories.money_at_risk import SubjectState
from app.services.alerts.registry import RawAlert
from app.services.bank_charge_tariff_service import TariffTerms, agreed_charge, overcharge
from app.services.money_at_risk.refunds_and_charges import (
    DirectItem,
    refund_params,
    refund_programme_codes,
    tariff_for,
)
from app.services.money_at_risk.service import (
    RULES,
    direct_item,
    explanation,
    one_item_per_claim,
    resolution_for,
    risk_item,
)

TODAY = date(2026, 12, 9)
R = MoneyAtRiskResolution
D = Decimal


def terms(
    flat: str = "0",
    percent: str | None = None,
    lo: str | None = None,
    hi: str | None = None,
    tax: str = "0",
) -> TariffTerms:
    return TariffTerms(
        flat_amount=D(flat),
        percent=D(percent) if percent is not None else None,
        min_amount=D(lo) if lo is not None else None,
        max_amount=D(hi) if hi is not None else None,
        tax_percent=D(tax),
    )


def test_agreed_charge() -> None:
    # The worked example: gross 10,045 → 10 + 10.045 = 20.045 → x 1.18 = 23.6531 → 23.65.
    example = terms("10", "0.1", "15", "50", "18")
    assert agreed_charge(example, D("10000.00"), D("45.00")) == D("23.65")
    assert overcharge(D("23.65"), D("45.00")) == D("21.35")
    # Flat only, percent only.
    assert agreed_charge(terms("12.5"), D("1000"), D("20")) == D("12.50")
    assert agreed_charge(terms(percent="0.25"), D("9980"), D("20")) == D("25.00")
    # The minimum binds, the maximum binds.
    assert agreed_charge(terms("1", "0.1", lo="15"), D("1000"), D("5")) == D("15.00")
    assert agreed_charge(terms("10", "1", hi="50"), D("100000"), D("60")) == D("50.00")
    # Tax on top of the capped fee.
    assert agreed_charge(terms("10", "1", hi="50", tax="18"), D("100000"), D("60")) == D("59.00")
    # Rounded half-up to 2 decimals.
    assert agreed_charge(terms("0.125"), D("1"), D("1")) == D("0.13")
    assert agreed_charge(terms("0.124"), D("1"), D("1")) == D("0.12")
    # Nothing agreed: anything above 0.01 is an overcharge.
    assert agreed_charge(terms(), D("1000"), D("5")) == D("0.00")
    assert overcharge(D("0.00"), D("0.01")) is None
    assert overcharge(D("0.00"), D("0.02")) == D("0.02")
    # Tolerance: an excess of exactly max(1% of agreed, 0.01) is not listed; above it is.
    assert overcharge(D("23.65"), D("23.65") + D("0.2365")) is None
    assert overcharge(D("23.65"), D("23.89")) == D("0.24")
    assert overcharge(D("0.50"), D("0.51")) is None
    assert overcharge(D("0.50"), D("0.52")) == D("0.02")
    assert overcharge(D("23.65"), D("20.00")) is None


def test_refund_programmes() -> None:
    codes = refund_programme_codes()
    assert ("IN", "IGST_REFUND") in codes
    assert ("IN", "RODTEP") not in codes
    assert ("IN", "DRAWBACK") not in codes
    refunds_elsewhere = {
        (pack.code, p.code)
        for pack in list_packs()
        for p in pack.incentive_programs
        if p.kind is ProgrammeKind.REFUND and pack.code in ("CN", "EU")
    }
    assert refunds_elsewhere  # CN and EU do have refund programmes...
    assert not refunds_elsewhere & codes  # ...that are never "held" (no `opened_by_fact`)
    for pack_code, code in codes:
        program = next(
            p
            for pk in list_packs()
            if pk.code == pack_code
            for p in pk.incentive_programs
            if p.code == code
        )
        assert program.opened_by_fact is not None


def _tariff(
    effective_from: date, *, currency: str = "USD", account: uuid.UUID, archived: bool = False
) -> BankChargeTariff:
    return BankChargeTariff(
        id=uuid.uuid4(),
        bank_account_id=account,
        currency=currency,
        flat_amount=D(0),
        effective_from=effective_from,
        tax_percent=D(0),
        archived_at=datetime(2026, 12, 1, tzinfo=UTC) if archived else None,
    )


def test_tariff_in_effect() -> None:
    account = uuid.uuid4()
    receipt = ChargedReceiptRow(
        uuid.uuid4(), account, "USD a/c", "USD", D("100"), D("5"), date(2026, 11, 15), None
    )
    old = _tariff(date(2026, 1, 1), account=account)
    new = _tariff(date(2026, 11, 1), account=account)
    later = _tariff(date(2026, 11, 20), account=account)
    eur = _tariff(date(2026, 11, 10), currency="EUR", account=account)
    other = _tariff(date(2026, 11, 10), account=uuid.uuid4())
    gone = _tariff(date(2026, 11, 12), account=account, archived=True)
    assert tariff_for([old, new, later, eur, other, gone], receipt) is new
    assert tariff_for([later, eur, other], receipt) is None


def _raw(kind: AlertKind, subject_id: uuid.UUID, params: dict[str, str] | None = None) -> RawAlert:
    return RawAlert(
        kind=kind,
        severity=AlertSeverity.WARNING,
        subject_type="incentive_claim",
        subject_id=subject_id,
        subject_ref="IGST refund on exports · SHP-1",
        href="/payments/incentives",
        due_on=TODAY - timedelta(days=20),
        params=params or {},
        amount=("INR", D("18450")),
    )


def test_one_item_per_claim_and_sentence() -> None:
    claim, other = uuid.uuid4(), uuid.uuid4()
    held = direct_item(
        DirectItem(
            MoneyAtRiskKind.REFUND_HELD,
            _raw(
                AlertKind.INCENTIVE_NOT_CREDITED,
                claim,
                refund_params("IGST refund on exports", "4123456", date(2026, 10, 20), TODAY),
            ),
            "INR",
            D("18450"),
            SuggestedActionCode.FOLLOW_UP_REFUND,
        ),
        TODAY,
    )
    assert held is not None
    assert held.key == f"refund_held:incentive_claim:{claim}"
    assert held.passed is True
    unclaimed = risk_item(_raw(AlertKind.INCENTIVE_UNCLAIMED, claim), TODAY)
    not_credited = risk_item(_raw(AlertKind.INCENTIVE_NOT_CREDITED, other), TODAY)
    assert unclaimed is not None
    assert not_credited is not None
    kept = one_item_per_claim([unclaimed, held, not_credited])
    assert [i.kind for i in kept] == [
        MoneyAtRiskKind.REFUND_HELD,
        MoneyAtRiskKind.INCENTIVE_NOT_CREDITED,
    ]
    assert explanation(held, TODAY) == (
        "IGST refund on exports of INR 18,450.00 on 4123456 is still unpaid 50 days after the "
        "export. Check its status with the tax authority and record what you find."
    )
    no_ref = refund_params("IGST refund on exports", None, date(2026, 10, 20), TODAY)
    assert no_ref["declaration_ref"] == "the export declaration"
    # A zero amount is no item.
    zero = DirectItem(
        MoneyAtRiskKind.REFUND_HELD,
        _raw(AlertKind.INCENTIVE_NOT_CREDITED, claim),
        "INR",
        D(0),
        SuggestedActionCode.FOLLOW_UP_REFUND,
    )
    assert direct_item(zero, TODAY) is None


def test_resolutions_and_rules() -> None:
    held = MoneyAtRiskKind.REFUND_HELD
    assert (
        resolution_for(held, "incentive_claim", SubjectState("received", received_in_full=True))
        is R.RECOVERED
    )
    assert resolution_for(held, "incentive_claim", SubjectState("received")) is R.CLEARED
    assert resolution_for(held, "incentive_claim", SubjectState("rejected")) is R.LOST
    assert resolution_for(held, "incentive_claim", SubjectState("expired")) is R.LOST
    assert resolution_for(held, "incentive_claim", SubjectState("blocked")) is R.CLEARED
    assert resolution_for(held, "incentive_claim", None) is R.CLEARED
    charge = MoneyAtRiskKind.BANK_OVERCHARGE
    assert resolution_for(charge, "payment", None) is R.CLEARED
    assert resolution_for(charge, "payment", SubjectState("allocated")) is R.CLEARED
    assert set(NO_FEED_KINDS) <= set(RULES)
    assert [k.value for k in MoneyAtRiskKind][-4:] == [
        "refund_held",
        "bank_overcharge",
        "proceeds_caution_risk",  # --- #998
        "scrip_sale_unpaid",  # --- #909
    ]
