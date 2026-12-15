"""Money at risk (#672, ADR 0701 §"#672 refunds held and bank charges"): the two kinds computed
from records directly, with no alerts-feed kind behind them.

- `refund_held`: an automatic export refund (a pack programme of kind REFUND opened from the
  export declaration, `opened_by_fact`; today India's IGST refund) still owed
  `REFUND_HELD_AFTER_DAYS` after the declaration. Eligible without blockers, claimed or
  sanctioned; `blocked` claims stay "incentive not claimed" (clear the blocker).
- `bank_overcharge`: a receipt into a company account whose recorded bank charges exceed the
  account's agreed tariff (same currency, the latest live one in effect on the value date) by more
  than rounding noise, within `BANK_CHARGE_DISPUTE_DAYS`. No tariff, no finding; never converts.

Each collector reads in a constant number of statements. The items carry a `RawAlert` (its `kind`
is the feed kind whose source decides who may read the money kind) so #661's line builder is
reused unchanged.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import cache

from app.core.alert_constants import MAX_PER_SOURCE, AlertKind
from app.core.copy.bank_charge_tariffs import MONEY_AT_RISK_REFUND_TEXT
from app.core.money_at_risk_constants import (
    BANK_CHARGE_DISPUTE_DAYS,
    REFUND_HELD_AFTER_DAYS,
    ChargeDisputeOutcome,
    MoneyAtRiskKind,
    MoneyAtRiskResolution,
    SuggestedActionCode,
)
from app.core.money_constants import AlertSeverity
from app.core.payment_constants import IncentiveStatus
from app.db.session import DbSession
from app.models.bank_charge_tariff import BankChargeTariff
from app.packs.base import ProgrammeKind
from app.packs.registry import get_pack, list_packs
from app.repositories.bank_charge_tariff import (
    BankChargeTariffRepository,
    ChargedReceiptRow,
    RefundsAndChargesQueries,
)
from app.repositories.money_at_risk import SubjectState
from app.services.alerts.registry import AlertContext, RawAlert
from app.services.alerts.sources.money import day_text
from app.services.bank_charge_tariff_service import agreed_charge, overcharge

# The feed kind whose source's read permission gates each kind (both `finance:read`).
REFUND_HELD_FEED_KIND = AlertKind.INCENTIVE_NOT_CREDITED
BANK_OVERCHARGE_FEED_KIND = AlertKind.EBRC_MISSING


@dataclass(frozen=True)
class DirectItem:
    """One money-at-risk item computed without the alerts feed."""

    kind: MoneyAtRiskKind
    raw: RawAlert
    currency: str
    amount: Decimal
    action: SuggestedActionCode


@dataclass(frozen=True)
class Direct:
    items: list[DirectItem]
    # The query read as many records as it reads (more may exist).
    capped: bool


def _money(currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}"


# ---------------------------------------------------------------- refunds held


@cache
def refund_programme_codes() -> frozenset[tuple[str, str]]:
    """`(pack_code, programme_code)` of every refund paid automatically from the export
    declaration (pack data: kind REFUND with `opened_by_fact`)."""
    return frozenset(
        (pack.code, programme.code)
        for pack in list_packs()
        for programme in pack.incentive_programs
        if programme.kind is ProgrammeKind.REFUND and programme.opened_by_fact is not None
    )


async def collect_refunds_held(db: DbSession, actx: AlertContext) -> Direct:
    today = actx.today
    rows = await RefundsAndChargesQueries(db).refunds_held(
        refund_programme_codes(), today - timedelta(days=REFUND_HELD_AFTER_DAYS)
    )
    items: list[DirectItem] = []
    for r in rows:
        program = get_pack(r.pack_code).incentive_program(r.programme_code)
        name = program.name if program is not None else r.programme_code
        raw = RawAlert(
            kind=REFUND_HELD_FEED_KIND,
            severity=AlertSeverity.WARNING,
            subject_type="incentive_claim",
            subject_id=r.id,
            subject_ref=f"{name} · {r.shipment_ref}",
            href=f"/payments/incentives?id={r.id}",
            due_on=r.declaration_date + timedelta(days=REFUND_HELD_AFTER_DAYS),
            params=refund_params(name, r.declaration_ref, r.declaration_date, today),
            amount=(r.currency, r.owed),
        )
        items.append(
            DirectItem(
                MoneyAtRiskKind.REFUND_HELD,
                raw,
                r.currency,
                r.owed,
                SuggestedActionCode.FOLLOW_UP_REFUND,
            )
        )
    return Direct(items, len(rows) >= MAX_PER_SOURCE)


def refund_params(
    programme: str, declaration_ref: str | None, declared_on: date, today: date, reason: str = ""
) -> dict[str, str]:
    """The sentence's params; `reason` (filled by #864's pre-check later) is a whole sentence
    with a leading space, or empty."""
    return {
        "programme": programme,
        "declaration_ref": declaration_ref or MONEY_AT_RISK_REFUND_TEXT["no_declaration_ref"],
        "days": str((today - declared_on).days),
        "reason": reason,
    }


# ---------------------------------------------------------------- bank charges above the tariff


def tariff_for(
    tariffs: list[BankChargeTariff], receipt: ChargedReceiptRow
) -> BankChargeTariff | None:
    """The live tariff of the receipt's account and currency in effect on its value date (the
    latest `effective_from` on or before it)."""
    best: BankChargeTariff | None = None
    for t in tariffs:
        if (
            t.archived_at is None
            and t.bank_account_id == receipt.bank_account_id
            and t.currency == receipt.currency
            and t.effective_from <= receipt.value_date
            and (best is None or t.effective_from > best.effective_from)
        ):
            best = t
    return best


async def collect_bank_overcharges(db: DbSession, actx: AlertContext) -> Direct:
    today = actx.today
    receipts = await RefundsAndChargesQueries(db).charged_receipts(
        today - timedelta(days=BANK_CHARGE_DISPUTE_DAYS)
    )
    by_account: dict[uuid.UUID, list[BankChargeTariff]] = defaultdict(list)
    for t in await BankChargeTariffRepository(db).live_for_accounts(
        {r.bank_account_id for r in receipts}
    ):
        by_account[t.bank_account_id].append(t)
    items: list[DirectItem] = []
    for r in receipts:
        tariff = tariff_for(by_account.get(r.bank_account_id, []), r)
        if tariff is None:
            continue
        agreed = agreed_charge(tariff, r.amount, r.bank_charges)
        excess = overcharge(agreed, r.bank_charges)
        if excess is None:
            continue
        received = day_text(r.value_date)
        raw = RawAlert(
            kind=BANK_OVERCHARGE_FEED_KIND,
            severity=AlertSeverity.WARNING,
            subject_type="payment",
            subject_id=r.id,
            subject_ref=r.bank_reference
            or MONEY_AT_RISK_REFUND_TEXT["receipt_ref"].format(date=received),
            href="/payments/receipts",
            due_on=r.value_date + timedelta(days=BANK_CHARGE_DISPUTE_DAYS),
            params={
                "charged": _money(r.currency, r.bank_charges),
                "agreed": _money(r.currency, agreed),
                "bank": r.bank_label,
                "date": received,
            },
            amount=(r.currency, excess),
        )
        items.append(
            DirectItem(
                MoneyAtRiskKind.BANK_OVERCHARGE,
                raw,
                r.currency,
                excess,
                SuggestedActionCode.DISPUTE_BANK_CHARGES,
            )
        )
    return Direct(items, len(receipts) >= MAX_PER_SOURCE)


# ---------------------------------------------------------------- how the rows end


def resolve_refund_held(state: SubjectState | None) -> MoneyAtRiskResolution:
    """Received in full: recovered; rejected or expired: lost; anything else (received short,
    blocked, archived): cleared."""
    if state is None:
        return MoneyAtRiskResolution.CLEARED
    if state.received_in_full:
        return MoneyAtRiskResolution.RECOVERED
    if state.status in (IncentiveStatus.REJECTED.value, IncentiveStatus.EXPIRED.value):
        return MoneyAtRiskResolution.LOST
    return MoneyAtRiskResolution.CLEARED


# --- #876 from the bank's live answer to the charge dispute
def resolve_bank_overcharge(state: SubjectState | None) -> MoneyAtRiskResolution:
    """From the receipt's live answer from the bank (#876): refunded: recovered; declined: lost;
    no answer: cleared (never lost without a record)."""
    outcome = state.dispute_outcome if state is not None else None
    if outcome == ChargeDisputeOutcome.REFUNDED.value:
        return MoneyAtRiskResolution.RECOVERED
    if outcome == ChargeDisputeOutcome.DECLINED.value:
        return MoneyAtRiskResolution.LOST
    return MoneyAtRiskResolution.CLEARED


def overcharge_recovered(state: SubjectState | None, last_amount: Decimal) -> Decimal | None:
    """The money recovered on a refunded overcharge: the refund, capped at the overcharge (money
    refunded beyond it was not the item); None unless refunded."""
    if (
        state is None
        or state.dispute_outcome != ChargeDisputeOutcome.REFUNDED.value
        or state.refunded_amount is None
    ):
        return None
    return min(state.refunded_amount, last_amount)
