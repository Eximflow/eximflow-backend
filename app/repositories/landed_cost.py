"""Read queries behind `GET /shipments/{id}/landed-cost` (#103, BM-119): one query per source.
Tenant-scoped through RLS; entity scope applies through the session filter."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Collection
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import TradeDirection
from app.core.customs_constants import CustomsDeclarationStatus
from app.core.tracking_constants import FreightQuoteStatus
from app.models.customs import (
    CustomsDeclaration,
    CustomsDeclarationLine,
    CustomsJob,
    CustomsJobCharge,
)
from app.models.freight import FreightQuote, FreightQuoteLine
from app.models.import_side import CustomsDutyLine
from app.models.payments import FxRateRecord
from app.models.shipment import Shipment, ShipmentLine
from app.models.tenant import Tenant
from app.repositories.shipment_costs import RateRow, ShipmentCostsRepository

# A quote counts as the shipment's freight once it is chosen (selected, or booked from).
CHOSEN_QUOTE_STATUSES = (
    FreightQuoteStatus.SELECTED.value,
    FreightQuoteStatus.BOOKING_REQUESTED.value,
)


type BillShares = list[tuple[uuid.UUID, Decimal, str, date]]


class LandedCostRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def base_currency(self, tenant_id: uuid.UUID) -> str | None:
        stmt = select(Tenant.base_currency).where(Tenant.id == tenant_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def shipment(self, shipment_id: uuid.UUID) -> Shipment | None:
        """The live shipment (archived ones are not found)."""
        stmt = select(Shipment).where(Shipment.id == shipment_id, Shipment.archived_at.is_(None))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lines(self, shipment_id: uuid.UUID) -> builtins.list[ShipmentLine]:
        stmt = (
            select(ShipmentLine)
            .where(ShipmentLine.shipment_id == shipment_id)
            .order_by(ShipmentLine.line_no)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def import_declaration(self, shipment_id: uuid.UUID) -> CustomsDeclaration | None:
        """The shipment's latest import declaration that isn't cancelled."""
        stmt = (
            select(CustomsDeclaration)
            .where(
                CustomsDeclaration.shipment_id == shipment_id,
                CustomsDeclaration.trade_direction == TradeDirection.IMPORT.value,
                CustomsDeclaration.status != CustomsDeclarationStatus.CANCELLED.value,
            )
            .order_by(CustomsDeclaration.created_at.desc(), CustomsDeclaration.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def duty_lines(self, declaration_id: uuid.UUID) -> builtins.list[CustomsDutyLine]:
        stmt = (
            select(CustomsDutyLine)
            .join(
                CustomsDeclarationLine,
                CustomsDeclarationLine.id == CustomsDutyLine.declaration_line_id,
            )
            .where(CustomsDeclarationLine.declaration_id == declaration_id)
            .order_by(CustomsDeclarationLine.line_no, CustomsDutyLine.position)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def billed_freight_and_bank(
        self, shipment_id: uuid.UUID
    ) -> tuple[BillShares, BillShares]:
        """Group direct allocations once per bill and cost category before converting."""
        shares = await ShipmentCostsRepository(self.db).billed_services(shipment_id, None)
        totals: dict[tuple[str, uuid.UUID, str, date], Decimal] = {}
        for share in shares:
            if share.cost_category in {"freight", "bank_charges"}:
                key = (share.cost_category, share.bill_id, share.currency, share.bill_date)
                totals[key] = totals.get(key, Decimal(0)) + share.amount
        freight: BillShares = []
        bank: BillShares = []
        for (category, bid, cur, day), amount in totals.items():
            target = freight if category == "freight" else bank
            target.append((bid, amount, cur, day))
        return freight, bank

    async def chosen_quote(self, shipment_id: uuid.UUID) -> FreightQuote | None:
        """The freight quote chosen for the shipment; the latest changed when several are."""
        stmt = (
            select(FreightQuote)
            .where(
                FreightQuote.shipment_id == shipment_id,
                FreightQuote.status.in_(CHOSEN_QUOTE_STATUSES),
            )
            .order_by(FreightQuote.updated_at.desc(), FreightQuote.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def quote_lines(self, quote_id: uuid.UUID) -> builtins.list[FreightQuoteLine]:
        stmt = (
            select(FreightQuoteLine)
            .where(FreightQuoteLine.quote_id == quote_id)
            .order_by(FreightQuoteLine.line_no)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def job_charges(self, shipment_id: uuid.UUID) -> builtins.list[CustomsJobCharge]:
        stmt = (
            select(CustomsJobCharge)
            .join(CustomsJob, CustomsJob.id == CustomsJobCharge.job_id)
            .where(CustomsJob.shipment_id == shipment_id)
            .order_by(CustomsJobCharge.position)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def rates(
        self, currencies: Collection[str], *, start: date, end: date
    ) -> builtins.list[RateRow]:
        """Live rates between any two of `currencies` recorded from `start` to `end`."""
        if len(set(currencies)) < 2:
            return []
        stmt = select(
            FxRateRecord.base,
            FxRateRecord.quote,
            FxRateRecord.rate_date,
            FxRateRecord.rate,
            FxRateRecord.id,
        ).where(
            FxRateRecord.base.in_(set(currencies)),
            FxRateRecord.quote.in_(set(currencies)),
            FxRateRecord.rate_date >= start,
            FxRateRecord.rate_date <= end,
            FxRateRecord.archived_at.is_(None),
        )
        return [RateRow(r[0], r[1], r[2], r[3], r[4]) for r in (await self.db.execute(stmt)).all()]
