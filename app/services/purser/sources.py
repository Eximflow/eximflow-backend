"""Purser's data from the payments, tracking and freight modules (ADR 0058, 0063).

Each call opens its own short tenant transaction (RLS scopes every query) and returns typed data
plus the records it read, the only things an answer may cite. Amounts are shown here: the tools
that reach these sources are finance-gated by the toolbox (receivables, incentives) or need cost
access (freight quotes, ADR 0025). Nothing here writes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from pydantic import JsonValue

from app.ai.purser.tools import RecordRef
from app.core.payment_constants import OPEN_INCENTIVE_STATUSES
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.repositories.activity import AuditRepository
from app.repositories.freight import QuoteFilters
from app.repositories.identity import TenantRepository
from app.repositories.numbering import NumberingRepository
from app.repositories.payments import PaymentLookups, PaymentRepositories
from app.repositories.tracking_unit import TrackingUnit
from app.schemas.freight import FreightCompareRequest, Lane
from app.services.approval_service import ApprovalService
from app.services.freight_quote_service import FreightQuoteService
from app.services.incentive_service import IncentiveService
from app.services.numbering_service import NumberingService
from app.services.receivables_service import ReceivablesService
from app.services.tracking_service import TrackingService

MAX_INVOICES = 25
MAX_EVENTS = 15
MAX_LANES = 5
MAX_QUOTES_SCANNED = 100
MAX_CLAIMS = 200
QUANT = Decimal("0.0001")


@dataclass(frozen=True)
class SourceResult:
    data: dict[str, JsonValue]
    records: list[RecordRef] = field(default_factory=list)


def _amount(value: Decimal | None) -> str | None:
    return format(value.quantize(QUANT), "f") if value is not None else None


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, date) else None


class ModuleSources:
    """Receivables, tracking, freight-quote comparison and incentives for Purser."""

    def __init__(self, sessions: SessionMaker) -> None:
        self._sessions = sessions

    # ------------------------------------------------------------------ payments

    async def receivables(
        self, ctx: TenantContext, *, party_id: uuid.UUID | None, overdue_only: bool
    ) -> SourceResult:
        async with tenant_session(ctx, self._sessions) as s:
            tenant = await TenantRepository(s).get(ctx.tenant_id)
            numbering = NumberingService(
                ctx,
                NumberingRepository(s),
                AuditRepository(s),
                fiscal_year_start_month=tenant.fiscal_year_start_month if tenant else 1,
            )
            repos = PaymentRepositories.on(s)
            service = ReceivablesService(
                ctx,
                repos,
                PaymentLookups.on(s),
                numbering,
                amounts_visible=True,
            )
            summary, invoices = await service.open_snapshot(
                customer_id=party_id, overdue_only=overdue_only, limit=MAX_INVOICES
            )
            # Approval counts are workspace-wide. Never present them as buyer or overdue totals.
            waiting = (
                await repos.reminders.waiting_count()
                if party_id is None and not overdue_only
                else None
            )
        data: dict[str, JsonValue] = {
            "outstanding": [
                {"currency": a.currency, "amount": _amount(a.amount), "invoices": a.count}
                for a in summary.money_in_motion
            ],
            "overdue": [
                {"currency": a.currency, "amount": _amount(a.amount), "invoices": a.count}
                for a in summary.overdue
            ],
            "ageing": [
                {
                    "bucket": b.label,
                    "currency": b.currency,
                    "amount": _amount(b.amount),
                    "invoices": b.count,
                }
                for b in summary.ageing
            ],
            "invoices": [
                {
                    "id": str(i.id),
                    "ref": i.ref,
                    "customer": i.customer_name,
                    "currency": i.currency,
                    "outstanding": _amount(i.outstanding_amount),
                    "due_date": i.due_date.isoformat(),
                    "days_overdue": i.days_overdue,
                    "bucket": i.bucket_label,
                    "status": i.status_label,
                }
                for i in invoices
            ],
        }
        if waiting is not None:
            data["reminders_waiting"] = waiting
        if party_id is not None:
            data["customer_id"] = str(party_id)
        return SourceResult(data, [RecordRef("invoice", i.id, i.ref or "") for i in invoices])

    async def incentives_pending(
        self, ctx: TenantContext, *, period_from: date | None, period_to: date | None
    ) -> SourceResult:
        async with tenant_session(ctx, self._sessions) as s:
            service = IncentiveService(
                ctx,
                PaymentRepositories.on(s),
                PaymentLookups.on(s),
                ApprovalService(ctx, TrackingUnit.on(s).approvals),
                amounts_visible=True,
            )
            page = await service.list(
                statuses=sorted(OPEN_INCENTIVE_STATUSES),
                programme=None,
                shipment_id=None,
                cursor=None,
                limit=MAX_CLAIMS,
            )
        claims = [
            c
            for c in page.items
            if (period_from is None or (c.declaration_date and c.declaration_date >= period_from))
            and (period_to is None or (c.declaration_date and c.declaration_date <= period_to))
        ]
        totals: dict[str, Decimal] = {}
        for c in claims:
            if c.expected_amount is not None and c.currency:
                totals[c.currency] = totals.get(c.currency, Decimal(0)) + c.expected_amount
        data: dict[str, JsonValue] = {
            "metric": "incentive_claims_pending",
            "period_from": _iso(period_from),
            "period_to": _iso(period_to),
            "count": len(claims),
            "expected": [{"currency": c, "amount": _amount(v)} for c, v in sorted(totals.items())],
            "blocked": sum(1 for c in claims if c.status.value == "blocked"),
            "claims": [
                {
                    "id": str(c.id),
                    "programme": c.programme_name,
                    "status": c.status.value,
                    "declaration_ref": c.declaration_ref,
                    "declaration_date": _iso(c.declaration_date),
                    "currency": c.currency,
                    "expected": _amount(c.expected_amount),
                    "blockers": [b.message for b in c.blockers],
                }
                for c in claims[:MAX_INVOICES]
            ],
        }
        records = [
            RecordRef("incentive_claim", c.id, c.declaration_ref or c.programme_name)
            for c in claims[:MAX_INVOICES]
        ]
        return SourceResult(data, records)

    # ------------------------------------------------------------------ tracking + freight

    async def tracking(self, ctx: TenantContext, shipment_id: uuid.UUID) -> SourceResult:
        async with tenant_session(ctx, self._sessions) as s:
            unit = TrackingUnit.on(s)
            t = await TrackingService(ctx, unit.tracking, unit.shipments).tracking(shipment_id)
        events = t.events[-MAX_EVENTS:]
        pos = t.latest_position
        ends = t.free_time_ends
        data: dict[str, JsonValue] = {
            "shipment_id": str(t.shipment_id),
            "ref": t.ref,
            "etd": t.etd.isoformat() if t.etd else None,
            "eta": t.eta.isoformat() if t.eta else None,
            "baseline_eta": t.baseline_eta.isoformat() if t.baseline_eta else None,
            "delay_hours": t.delay_hours,
            "tracked": [f"{x.ref_type.value} {x.ref_value}" for x in t.subscriptions],
            "events": [
                {
                    "at": e.event_at.isoformat(),
                    "event": e.label,
                    "classifier": e.classifier.value,
                    "location": e.location_unlocode,
                    "vessel": e.vessel_name,
                    "container": e.container_number,
                }
                for e in events
            ],
            "latest_position": (
                {
                    "vessel": pos.vessel_name,
                    "at": pos.position_at.isoformat(),
                    "speed_knots": pos.speed_knots,
                }
                if pos
                else None
            ),
            "free_time_ends": (
                {
                    "kind": ends.kind.value,
                    "container": ends.container_number,
                    "last_free_day": ends.last_free_day.isoformat(),
                    "days_left": ends.days_left,
                }
                if ends
                else None
            ),
            "open_exceptions": t.open_exceptions,
        }
        return SourceResult(data, [RecordRef("shipment", t.shipment_id, t.ref)])

    async def freight_comparison(
        self, ctx: TenantContext, *, shipment_id: uuid.UUID | None = None
    ) -> SourceResult:
        async with tenant_session(ctx, self._sessions) as s:
            service = FreightQuoteService(ctx, TrackingUnit.on(s))
            page = await service.list(
                QuoteFilters(shipment_id=shipment_id), cursor=None, limit=MAX_QUOTES_SCANNED
            )
            lanes: list[tuple[str, str, str]] = []
            for q in reversed(page.items):  # newest lanes first
                lane = (q.origin, q.destination, q.equipment)
                if lane not in lanes:
                    lanes.append(lane)
            comparisons = [
                await service.compare(
                    FreightCompareRequest(
                        lane=Lane(origin=o, destination=d), equipment=e, shipment_id=shipment_id
                    )
                )
                for o, d, e in lanes[:MAX_LANES]
            ]
        out: list[JsonValue] = []
        records: list[RecordRef] = []
        for c in comparisons:
            quotes: list[JsonValue] = []
            for x in c.quotes:
                q = x.quote
                label = f"{q.provider_name or 'Quote'} {q.origin}-{q.destination}"
                records.append(RecordRef("freight_quote", q.id, label))
                quotes.append(
                    {
                        "id": str(q.id),
                        "provider": q.provider_name,
                        "carrier": q.carrier_name,
                        "landed": (
                            {"amount": _amount(x.landed.amount), "currency": x.landed.currency}
                            if x.landed
                            else None
                        ),
                        "transit_days": q.transit_days,
                        "free_days_destination": q.free_days_destination,
                        "valid_until": _iso(q.valid_until),
                        "tags": [t.value for t in x.tags],
                        "reasons": list(x.reasons),
                        "excluded": x.excluded_reason,
                    }
                )
            out.append(
                {
                    "origin": c.origin,
                    "destination": c.destination,
                    "equipment": c.equipment,
                    "currency": c.currency,
                    "recommended_quote_id": (
                        str(c.recommended_quote_id) if c.recommended_quote_id else None
                    ),
                    "recommendation": list(c.recommendation),
                    "quotes": quotes,
                }
            )
        data: dict[str, JsonValue] = {"metric": "freight_quote_comparison", "lanes": out}
        return SourceResult(data, list({r.key: r for r in records}.values()))
