"""Credit limits, credit holds and the reads behind a customer's exposure (ADR 0132).

Exposure is group-wide: its reads lift the entity filter of restricted members
(`entity_scope=False`) and return amounts only, never the records themselves.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.masters_constants import CreditHoldStatus
from app.core.order_constants import SalesOrderStatus
from app.core.payment_constants import ISSUED_INVOICE_STATUSES, OPEN_INVOICE_STATUSES
from app.core.shipment_constants import OpsState, ShipmentStatus
from app.db.entities import ENTITY_SCOPE_OPTION
from app.models.credit import PartyCreditLimit, SalesOrderCreditHold
from app.models.orders import SalesOrder, SalesOrderLine
from app.models.payments import Invoice
from app.models.shipment import Shipment, ShipmentLine
from app.repositories.base import BaseRepository

_ALL_ENTITIES = {ENTITY_SCOPE_OPTION: False}
# Orders the customer committed to (ADR 0132 §2).
OPEN_ORDER_STATUSES = (SalesOrderStatus.CONFIRMED.value, SalesOrderStatus.PARTIALLY_SHIPPED.value)
# Cargo has left: it is owed for even before the invoice (ADR 0071 tracks).
SHIPPED_STATES = (OpsState.SAILED.value, OpsState.ARRIVED.value, OpsState.DELIVERED.value)
_OPEN_INVOICES = [s.value for s in OPEN_INVOICE_STATUSES]
# Invoices that make the shipment or order "invoiced": issued (numbered), not drafts or cancelled.
_ISSUED_INVOICES = [s.value for s in ISSUED_INVOICE_STATUSES]


class PartyCreditLimitRepository(BaseRepository[PartyCreditLimit]):
    model = PartyCreditLimit

    async def for_party(
        self, party_id: uuid.UUID, *, include_archived: bool = False
    ) -> builtins.list[PartyCreditLimit]:
        stmt = select(PartyCreditLimit).where(PartyCreditLimit.party_id == party_id)
        if not include_archived:
            stmt = stmt.where(PartyCreditLimit.archived_at.is_(None))
        stmt = stmt.order_by(
            PartyCreditLimit.source,
            PartyCreditLimit.valid_from.desc().nulls_last(),
            PartyCreditLimit.id,
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_party(
        self, party_id: uuid.UUID, limit_id: uuid.UUID, *, lock: bool = False
    ) -> PartyCreditLimit | None:
        stmt = select(PartyCreditLimit).where(
            PartyCreditLimit.id == limit_id, PartyCreditLimit.party_id == party_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def overlapping(
        self,
        party_id: uuid.UUID,
        source: str,
        valid_from: date | None,
        valid_to: date | None,
        *,
        exclude: uuid.UUID | None = None,
    ) -> builtins.list[PartyCreditLimit]:
        """Live limits of the same party and source whose validity overlaps [from, to]."""
        stmt = select(PartyCreditLimit).where(
            PartyCreditLimit.party_id == party_id,
            PartyCreditLimit.source == source,
            PartyCreditLimit.archived_at.is_(None),
        )
        if valid_to is not None:
            stmt = stmt.where(
                or_(PartyCreditLimit.valid_from.is_(None), PartyCreditLimit.valid_from <= valid_to)
            )
        if valid_from is not None:
            stmt = stmt.where(
                or_(PartyCreditLimit.valid_to.is_(None), PartyCreditLimit.valid_to >= valid_from)
            )
        if exclude is not None:
            stmt = stmt.where(PartyCreditLimit.id != exclude)
        return list((await self.db.execute(stmt)).scalars())

    async def active(self, party_id: uuid.UUID, on: date) -> builtins.list[PartyCreditLimit]:
        stmt = select(PartyCreditLimit).where(
            PartyCreditLimit.party_id == party_id,
            PartyCreditLimit.archived_at.is_(None),
            or_(PartyCreditLimit.valid_from.is_(None), PartyCreditLimit.valid_from <= on),
            or_(PartyCreditLimit.valid_to.is_(None), PartyCreditLimit.valid_to >= on),
        )
        return list((await self.db.execute(stmt)).scalars())

    async def has_any(self, party_id: uuid.UUID) -> bool:
        stmt = select(PartyCreditLimit.id).where(
            PartyCreditLimit.party_id == party_id, PartyCreditLimit.archived_at.is_(None)
        )
        return (await self.db.execute(stmt.limit(1))).scalar_one_or_none() is not None


class CreditHoldRepository(BaseRepository[SalesOrderCreditHold]):
    model = SalesOrderCreditHold

    async def pending(
        self, sales_order_id: uuid.UUID, *, lock: bool = False
    ) -> SalesOrderCreditHold | None:
        stmt = select(SalesOrderCreditHold).where(
            SalesOrderCreditHold.sales_order_id == sales_order_id,
            SalesOrderCreditHold.status == CreditHoldStatus.PENDING.value,
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def latest(self, sales_order_id: uuid.UUID) -> SalesOrderCreditHold | None:
        stmt = (
            select(SalesOrderCreditHold)
            .where(SalesOrderCreditHold.sales_order_id == sales_order_id)
            .order_by(SalesOrderCreditHold.requested_at.desc(), SalesOrderCreditHold.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()


@dataclass(frozen=True)
class Amount:
    currency: str
    amount: Decimal
    count: int


@dataclass(frozen=True)
class OpenOrder:
    id: uuid.UUID
    ref: str
    currency: str
    total: Decimal


@dataclass(frozen=True)
class ShippedNotInvoiced:
    shipment_id: uuid.UUID
    ref: str
    sales_order_id: uuid.UUID | None
    currency: str | None
    value: Decimal | None


class ExposureRepository:
    """Amounts owed or committed by one customer, across every entity of the workspace."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def projectable_order(
        self, party_id: uuid.UUID, order_id: uuid.UUID
    ) -> SalesOrder | None:
        """The draft itself must be visible in the current entity scope, unlike aggregates."""
        stmt = select(SalesOrder).where(
            SalesOrder.id == order_id,
            SalesOrder.customer_id == party_id,
            SalesOrder.archived_at.is_(None),
            SalesOrder.status.in_((SalesOrderStatus.DRAFT, SalesOrderStatus.PI_ISSUED)),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def unpaid_invoices(self, party_id: uuid.UUID) -> builtins.list[Amount]:
        stmt = (
            select(Invoice.currency, func.sum(Invoice.outstanding_amount), func.count(Invoice.id))
            .where(Invoice.customer_id == party_id, Invoice.status.in_(_OPEN_INVOICES))
            .group_by(Invoice.currency)
            .order_by(Invoice.currency)
            .execution_options(**_ALL_ENTITIES)
        )
        return [
            Amount(r[0], Decimal(str(r[1] or 0)), int(r[2]))
            for r in (await self.db.execute(stmt)).all()
        ]

    async def shipped_not_invoiced(self, party_id: uuid.UUID) -> builtins.list[ShippedNotInvoiced]:
        invoiced = exists().where(
            Invoice.shipment_id == Shipment.id, Invoice.status.in_(_ISSUED_INVOICES)
        )
        stmt = (
            select(
                Shipment.id,
                Shipment.ref,
                Shipment.sales_order_id,
                Shipment.value_currency,
                Shipment.value_amount,
            )
            .where(
                Shipment.customer_id == party_id,
                Shipment.archived_at.is_(None),
                Shipment.status != ShipmentStatus.CANCELLED.value,
                Shipment.ops_state.in_(SHIPPED_STATES),
                ~invoiced,
            )
            .order_by(Shipment.ref)
            .execution_options(**_ALL_ENTITIES)
        )
        rows = (await self.db.execute(stmt)).all()
        missing = [r[0] for r in rows if r[4] is None]
        line_values = await self._line_values(missing)
        out = []
        for sid, ref, so_id, currency, value in rows:
            if value is None and sid in line_values:
                currency, value = line_values[sid]
            out.append(ShippedNotInvoiced(sid, ref, so_id, currency, value))
        return out

    async def _line_values(
        self, shipment_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[str, Decimal]]:
        """The sum of a shipment's line values, when every line is valued in one currency."""
        if not shipment_ids:
            return {}
        stmt = (
            select(
                ShipmentLine.shipment_id,
                func.min(ShipmentLine.value_currency),
                func.count(func.distinct(ShipmentLine.value_currency)),
                func.count(ShipmentLine.id),
                func.count(ShipmentLine.value_amount),
                func.sum(ShipmentLine.value_amount),
            )
            .where(ShipmentLine.shipment_id.in_(shipment_ids))
            .group_by(ShipmentLine.shipment_id)
        )
        out: dict[uuid.UUID, tuple[str, Decimal]] = {}
        for sid, currency, currencies, lines, valued, total in (await self.db.execute(stmt)).all():
            if currency is not None and currencies == 1 and lines == valued and total is not None:
                out[sid] = (str(currency), Decimal(str(total)))
        return out

    async def open_orders(
        self, party_id: uuid.UUID, *, include: uuid.UUID | None = None
    ) -> builtins.list[OpenOrder]:
        """Confirmed and partly shipped orders of the customer, plus `include` (the order being
        confirmed) whatever its status."""
        condition = and_(
            SalesOrder.status.in_(OPEN_ORDER_STATUSES), SalesOrder.archived_at.is_(None)
        )
        if include is not None:
            condition = or_(condition, SalesOrder.id == include)
        # An order not fully priced yet (a CIF order without freight) counts at the value of its
        # priced lines: never less than what is known.
        lines_value = (
            select(func.coalesce(func.sum(SalesOrderLine.line_total), 0))
            .where(SalesOrderLine.sales_order_id == SalesOrder.id)
            .scalar_subquery()
        )
        stmt = (
            select(
                SalesOrder.id,
                SalesOrder.ref,
                SalesOrder.currency,
                func.coalesce(SalesOrder.total_amount, lines_value),
            )
            .where(SalesOrder.customer_id == party_id, condition)
            .order_by(SalesOrder.ref)
            .execution_options(**_ALL_ENTITIES)
        )
        return [
            OpenOrder(r[0], r[1], r[2], Decimal(str(r[3] or 0)))
            for r in (await self.db.execute(stmt)).all()
        ]

    async def order_value(self, sales_order_id: uuid.UUID) -> Decimal:
        """The order's total, or the value of its priced lines while it isn't fully priced."""
        stmt = select(
            func.coalesce(
                select(SalesOrder.total_amount)
                .where(SalesOrder.id == sales_order_id)
                .scalar_subquery(),
                select(func.coalesce(func.sum(SalesOrderLine.line_total), 0))
                .where(SalesOrderLine.sales_order_id == sales_order_id)
                .scalar_subquery(),
            )
        ).execution_options(**_ALL_ENTITIES)
        return Decimal(str((await self.db.execute(stmt)).scalar_one() or 0))

    async def invoiced_per_order(
        self, order_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, dict[str, Decimal]]:
        """Issued invoice totals per order and currency: invoices naming the order, or one of its
        shipments (each invoice counted once)."""
        if not order_ids:
            return {}
        order_of = func.coalesce(Invoice.sales_order_id, Shipment.sales_order_id)
        stmt = (
            select(order_of, Invoice.currency, func.sum(Invoice.total_amount))
            .select_from(Invoice)
            .outerjoin(Shipment, Shipment.id == Invoice.shipment_id)
            .where(Invoice.status.in_(_ISSUED_INVOICES), order_of.in_(order_ids))
            .group_by(order_of, Invoice.currency)
            .execution_options(**_ALL_ENTITIES)
        )
        out: dict[uuid.UUID, dict[str, Decimal]] = {}
        for order_id, currency, total in (await self.db.execute(stmt)).all():
            out.setdefault(order_id, {})[currency] = Decimal(str(total or 0))
        return out
