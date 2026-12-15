"""Incentives not claimed and scrips expiring (#661, ADR 0701): the two alert kinds money at risk
adds to the feed. Rules live in functions the money-at-risk list reuses; queries are in
`MoneyAtRiskQueries`.

- `incentive_unclaimed`: an eligible or blocked claim with an expected amount; information, a
  warning within 30 days of its claim deadline, critical once the deadline has passed.
- `scrip_expiring`: an open scrip with a balance expiring within 90 days; a warning, critical
  within 15 days. Scrips belong to no legal entity: a member limited to entities gets none."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.core.alert_constants import AlertKind
from app.core.copy.money_at_risk import MONEY_AT_RISK_INCENTIVE_STATES
from app.core.money_at_risk_constants import (
    INCENTIVE_CLAIM_WARNING_DAYS,
    SCRIP_CRITICAL_DAYS,
    SCRIP_WINDOW_DAYS,
)
from app.core.money_constants import AlertSeverity
from app.core.payment_constants import IncentiveStatus
from app.core.permissions import Permission
from app.db.session import DbSession
from app.models.scrip import SCRIP_SUBJECT
from app.packs.registry import get_pack
from app.repositories.money_at_risk import MoneyAtRiskQueries
from app.services.alerts.registry import AlertContext, RawAlert, register
from app.services.alerts.sources.money import day_text, when_text

INCENTIVES_HREF = "/payments/incentives"
SCRIPS_HREF = "/payments/incentives/scrips"


def _money(actx: AlertContext, currency: str, amount: Decimal) -> str:
    return f"{currency} {amount:,.2f}" if actx.amounts_visible else f"an amount in {currency}"


def unclaimed_severity(deadline: date | None, today: date) -> AlertSeverity:
    if deadline is None:
        return AlertSeverity.INFO
    if deadline < today:
        return AlertSeverity.CRITICAL
    if deadline <= today + timedelta(days=INCENTIVE_CLAIM_WARNING_DAYS):
        return AlertSeverity.WARNING
    return AlertSeverity.INFO


def scrip_severity(expires_on: date, today: date) -> AlertSeverity:
    if (expires_on - today).days <= SCRIP_CRITICAL_DAYS:
        return AlertSeverity.CRITICAL
    return AlertSeverity.WARNING


async def incentives_unclaimed(db: DbSession, actx: AlertContext) -> list[RawAlert]:
    rows = await MoneyAtRiskQueries(db).incentives_unclaimed()
    out: list[RawAlert] = []
    for r in rows:
        program = get_pack(r.pack_code).incentive_program(r.programme_code)
        name = program.name if program is not None else r.programme_code
        due = (
            MONEY_AT_RISK_INCENTIVE_STATES["due"].format(
                date=day_text(r.claim_deadline),
                when=when_text((r.claim_deadline - actx.today).days),
            )
            if r.claim_deadline is not None
            else MONEY_AT_RISK_INCENTIVE_STATES["no_deadline"]
        )
        blocked = r.status == IncentiveStatus.BLOCKED.value
        out.append(
            RawAlert(
                kind=AlertKind.INCENTIVE_UNCLAIMED,
                severity=unclaimed_severity(r.claim_deadline, actx.today),
                subject_type="incentive_claim",
                subject_id=r.id,
                subject_ref=f"{name} · {r.shipment_ref}",
                href=f"{INCENTIVES_HREF}?id={r.id}",
                due_on=r.claim_deadline,
                params={
                    "programme": name,
                    "shipment": r.shipment_ref,
                    "amount": _money(actx, r.currency, r.expected_amount),
                    "state": MONEY_AT_RISK_INCENTIVE_STATES[
                        "blocked" if blocked else "eligible"
                    ].format(due=due),
                    "status": r.status,
                },
                amount=(r.currency, r.expected_amount),
            )
        )
    return out


async def scrips_expiring(db: DbSession, actx: AlertContext) -> list[RawAlert]:
    rows = await MoneyAtRiskQueries(db).scrips_expiring(
        actx.today + timedelta(days=SCRIP_WINDOW_DAYS)
    )
    return [
        RawAlert(
            kind=AlertKind.SCRIP_EXPIRING,
            severity=scrip_severity(r.expires_on, actx.today),
            subject_type=SCRIP_SUBJECT,
            subject_id=r.id,
            subject_ref=r.number,
            href=SCRIPS_HREF,
            due_on=r.expires_on,
            params={
                "number": r.number,
                "date": day_text(r.expires_on),
                "amount": _money(actx, r.currency, r.balance_amount),
                "when": when_text((r.expires_on - actx.today).days),
            },
            amount=(r.currency, r.balance_amount),
        )
        for r in rows
    ]


class MoneyAtRiskAlertSource:
    kinds: tuple[AlertKind, ...] = (AlertKind.INCENTIVE_UNCLAIMED, AlertKind.SCRIP_EXPIRING)
    read_permission = Permission.FINANCE_READ
    write_permission = Permission.FINANCE_WRITE

    async def collect(self, db: DbSession, actx: AlertContext) -> list[RawAlert]:
        return [*await incentives_unclaimed(db, actx), *await scrips_expiring(db, actx)]


register(MoneyAtRiskAlertSource())
