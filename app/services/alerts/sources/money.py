"""Money kinds of the alerts feed (#668): realisation certificate missing, forward cover near
maturity, incentive claims not (fully) credited. Rules live in functions other tickets can reuse
(#661); the queries are in `AlertMoneyLcQueries`."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Final

from app.core.alert_constants import PROCEEDS_NEAR_DAYS, AlertKind
from app.core.money_constants import AlertSeverity
from app.core.payment_constants import IncentiveStatus
from app.core.permissions import Permission
from app.core.subjects import SubjectType
from app.db.session import DbSession
from app.packs.registry import get_pack
from app.repositories.alert_money_lc import AlertMoneyLcQueries
from app.services.alerts.registry import AlertContext, RawAlert, register

# A realisation record without its certificate is listed this many days after the money arrived.
EBRC_GRACE_DAYS: Final = 15
# Forward cover with a balance is listed this many days before it matures.
FORWARD_WINDOW_DAYS: Final = 15
FORWARD_CRITICAL_DAYS: Final = 3


def day_text(value: object) -> str:
    return value.strftime("%d %b %Y") if hasattr(value, "strftime") else str(value)


def when_text(days_left: int) -> str:
    """ "5 days left", "due today", "2 days late"."""
    if days_left == 0:
        return "due today"
    if days_left > 0:
        return f"{days_left} day{'s' if days_left != 1 else ''} left"
    late = -days_left
    return f"{late} day{'s' if late != 1 else ''} late"


def _money(actx: AlertContext, currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}" if actx.amounts_visible else f"an amount in {currency}"


async def ebrc_missing(db: DbSession, actx: AlertContext) -> list[RawAlert]:
    rows = await AlertMoneyLcQueries(db).ebrc_missing(
        realised_before=actx.today - timedelta(days=EBRC_GRACE_DAYS),
        deadline_after=actx.today + timedelta(days=PROCEEDS_NEAR_DAYS),
    )
    return [
        RawAlert(
            kind=AlertKind.EBRC_MISSING,
            severity=AlertSeverity.WARNING,
            subject_type="realisation",
            subject_id=r.id,
            subject_ref=r.invoice_ref,
            href=f"/payments/realisation?id={r.id}",
            due_on=r.realised_on + timedelta(days=EBRC_GRACE_DAYS),
            params={
                "ref": r.invoice_ref or "an export invoice",
                "amount": _money(actx, r.currency, r.amount),
                "date": day_text(r.realised_on),
            },
            amount=(r.currency, r.amount),
        )
        for r in rows
    ]


async def forward_cover(db: DbSession, actx: AlertContext) -> list[RawAlert]:
    rows = await AlertMoneyLcQueries(db).forwards_maturing(
        actx.today + timedelta(days=FORWARD_WINDOW_DAYS)
    )
    out: list[RawAlert] = []
    for r in rows:
        left = (r.maturity_date - actx.today).days
        out.append(
            RawAlert(
                kind=AlertKind.FORWARD_COVER_MATURING,
                severity=(
                    AlertSeverity.CRITICAL
                    if left <= FORWARD_CRITICAL_DAYS
                    else AlertSeverity.WARNING
                ),
                subject_type=SubjectType.FX_CONTRACT.value,
                subject_id=r.id,
                subject_ref=r.ref,
                href=f"/payments/forwards?id={r.id}",
                due_on=r.maturity_date,
                params={
                    "ref": r.ref,
                    "date": day_text(r.maturity_date),
                    "amount": _money(actx, r.base, r.balance_amount),
                    "when": when_text(left),
                },
                amount=(r.base, r.balance_amount),
            )
        )
    return out


async def incentive_shortfalls(db: DbSession, actx: AlertContext) -> list[RawAlert]:
    rows = await AlertMoneyLcQueries(db).incentive_shortfalls()
    out: list[RawAlert] = []
    for r in rows:
        program = get_pack(r.pack_code).incentive_program(r.programme_code)
        name = program.name if program is not None else r.programme_code
        claimed = r.status == IncentiveStatus.CLAIMED.value
        short_received = r.status == IncentiveStatus.RECEIVED.value
        out.append(
            RawAlert(
                kind=AlertKind.INCENTIVE_NOT_CREDITED,
                severity=AlertSeverity.INFO if claimed else AlertSeverity.WARNING,
                subject_type="incentive_claim",
                subject_id=r.id,
                subject_ref=f"{name} · {r.shipment_ref}",
                href=f"/payments/incentives?id={r.id}",
                due_on=r.claim_deadline,
                params={
                    "programme": name,
                    "shipment": r.shipment_ref,
                    "amount": _money(actx, r.currency, r.shortfall),
                    "state": (
                        "Received short of the claim"
                        if short_received
                        else "Claimed, waiting for the sanction"
                        if claimed
                        else "Sanctioned, waiting for the credit"
                    ),
                },
                amount=(r.currency, r.shortfall),
            )
        )
    return out


class MoneyAlertSource:
    kinds: tuple[AlertKind, ...] = (
        AlertKind.EBRC_MISSING,
        AlertKind.FORWARD_COVER_MATURING,
        AlertKind.INCENTIVE_NOT_CREDITED,
    )
    read_permission = Permission.FINANCE_READ
    write_permission = Permission.FINANCE_WRITE

    async def collect(self, db: DbSession, actx: AlertContext) -> list[RawAlert]:
        return [
            *await ebrc_missing(db, actx),
            *await forward_cover(db, actx),
            *await incentive_shortfalls(db, actx),
        ]


register(MoneyAlertSource())
