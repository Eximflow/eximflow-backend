"""Data access for advances against orders, payments out, buyers' statements of account and
realised FX (ADR 0121-0123). Tenant-scoped by RLS; lists are keyset-paginated newest first; reads
that feed one screen use a fixed number of queries.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money_constants import (
    LIVE_ADVANCE_STATUSES,
    UNAPPLIED_ADVANCE_STATUSES,
    AdvanceStatus,
    OutgoingPaymentStatus,
)
from app.core.order_constants import SalesOrderStatus
from app.core.payment_constants import (
    ISSUED_INVOICE_STATUSES,
    InvoiceKind,
    InvoiceNoteStatus,
    InvoiceStatus,
)
from app.models.buying import VendorBill
from app.models.letter_of_credit import LCLink, LetterOfCredit
from app.models.money import OrderAdvance, OutgoingPayment
from app.models.orders import PurchaseOrder, SalesOrder
from app.models.party import Party
from app.models.payments import Invoice, InvoiceNote, PaymentAllocation, PaymentReceived
from app.models.shipment import Shipment
from app.repositories.base import BaseRepository

_ISSUED = tuple(s.value for s in ISSUED_INVOICE_STATUSES)
_UNAPPLIED = tuple(s.value for s in UNAPPLIED_ADVANCE_STATUSES)
_LIVE_ADVANCE = tuple(s.value for s in LIVE_ADVANCE_STATUSES)
_CLOSED_ORDER = (SalesOrderStatus.CLOSED.value, SalesOrderStatus.CANCELLED.value)


@dataclass(frozen=True)
class HeldTotal:
    """Unapplied advances of one currency (and buyer, when grouped)."""

    customer_id: uuid.UUID | None
    currency: str
    remaining: Decimal
    count: int


@dataclass(frozen=True)
class AdvanceTotal:
    """Live advances of an order in one currency: received, applied, remaining."""

    currency: str
    received: Decimal
    applied: Decimal
    count: int


@dataclass(frozen=True)
class LinkedLc:
    id: uuid.UUID
    lc_number: str
    status: str


class AdvanceRepository(BaseRepository[OrderAdvance]):
    model = OrderAdvance

    async def get_one(self, advance_id: uuid.UUID, *, lock: bool = False) -> OrderAdvance | None:
        stmt = select(OrderAdvance).where(OrderAdvance.id == advance_id)
        if lock:
            # Re-read under the lock even if this session holds the row already (#1081).
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        sales_order_id: uuid.UUID | None,
        customer_id: uuid.UUID | None,
        statuses: Sequence[str] | None,
        currency: str | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[OrderAdvance], str | None]:
        stmt = select(OrderAdvance)
        if sales_order_id is not None:
            stmt = stmt.where(OrderAdvance.sales_order_id == sales_order_id)
        if customer_id is not None:
            stmt = stmt.where(OrderAdvance.customer_id == customer_id)
        if statuses:
            stmt = stmt.where(OrderAdvance.status.in_(statuses))
        if currency is not None:
            stmt = stmt.where(OrderAdvance.currency == currency)
        return await self.page(
            stmt,
            sort=[OrderAdvance.created_at, OrderAdvance.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def for_payment(self, payment_id: uuid.UUID) -> builtins.list[OrderAdvance]:
        stmt = (
            select(OrderAdvance)
            .where(OrderAdvance.payment_id == payment_id)
            .order_by(OrderAdvance.created_at, OrderAdvance.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def for_order(self, sales_order_id: uuid.UUID) -> builtins.list[OrderAdvance]:
        stmt = (
            select(OrderAdvance)
            .where(OrderAdvance.sales_order_id == sales_order_id)
            .order_by(OrderAdvance.received_on, OrderAdvance.created_at, OrderAdvance.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def applications(
        self, advance_ids: Sequence[uuid.UUID], *, reversed_: bool = False
    ) -> builtins.list[PaymentAllocation]:
        """Allocations drawn from these advances: live ones, or with `reversed_` the undone."""
        if not advance_ids:
            return []
        flag = (
            PaymentAllocation.reversed_at.is_not(None)
            if reversed_
            else PaymentAllocation.reversed_at.is_(None)
        )
        stmt = (
            select(PaymentAllocation)
            .where(PaymentAllocation.advance_id.in_(advance_ids), flag)
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def application(
        self, advance_id: uuid.UUID, allocation_id: uuid.UUID, *, lock: bool = False
    ) -> PaymentAllocation | None:
        stmt = select(PaymentAllocation).where(
            PaymentAllocation.id == allocation_id, PaymentAllocation.advance_id == advance_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def held_totals(
        self,
        *,
        currency: str | None = None,
        customer_ids: Sequence[uuid.UUID] | None = None,
        by_customer: bool = False,
    ) -> builtins.list[HeldTotal]:
        """What is held and not yet applied, per currency (and buyer)."""
        remaining = func.sum(OrderAdvance.amount - OrderAdvance.applied_amount)
        where: list[ColumnElement[bool]] = [OrderAdvance.status.in_(_UNAPPLIED)]
        if currency is not None:
            where.append(OrderAdvance.currency == currency)
        if customer_ids is not None:
            if not customer_ids:
                return []
            where.append(OrderAdvance.customer_id.in_(customer_ids))
        out: list[HeldTotal] = []
        if by_customer:
            grouped = (
                select(OrderAdvance.customer_id, OrderAdvance.currency, remaining, func.count())
                .where(*where)
                .group_by(OrderAdvance.customer_id, OrderAdvance.currency)
            )
            for r in (await self.db.execute(grouped)).all():
                out.append(HeldTotal(r[0], r[1], Decimal(r[2] or 0), int(r[3])))
        else:
            totals = (
                select(OrderAdvance.currency, remaining, func.count())
                .where(*where)
                .group_by(OrderAdvance.currency)
            )
            for t in (await self.db.execute(totals)).all():
                out.append(HeldTotal(None, t[0], Decimal(t[1] or 0), int(t[2])))
        return sorted(out, key=lambda h: (str(h.customer_id or ""), h.currency))

    async def order_totals(self, sales_order_id: uuid.UUID) -> builtins.list[AdvanceTotal]:
        stmt = (
            select(
                OrderAdvance.currency,
                func.sum(OrderAdvance.amount),
                func.sum(OrderAdvance.applied_amount),
                func.count(),
            )
            .where(
                OrderAdvance.sales_order_id == sales_order_id,
                OrderAdvance.status.in_(_LIVE_ADVANCE),
            )
            .group_by(OrderAdvance.currency)
            .order_by(OrderAdvance.currency)
        )
        return [
            AdvanceTotal(r[0], Decimal(r[1] or 0), Decimal(r[2] or 0), int(r[3]))
            for r in (await self.db.execute(stmt)).all()
        ]

    async def on_closed_orders(self, *, sample: int = 5) -> tuple[int, builtins.list[str]]:
        """Unapplied advances whose order is closed or cancelled: how many, some order refs."""
        where = (
            OrderAdvance.status.in_(_UNAPPLIED),
            SalesOrder.status.in_(_CLOSED_ORDER),
        )
        stmt = (
            select(func.count(OrderAdvance.id), func.array_agg(func.distinct(SalesOrder.ref)))
            .join(SalesOrder, SalesOrder.id == OrderAdvance.sales_order_id)
            .where(*where)
        )
        count, refs = (await self.db.execute(stmt)).one()
        return int(count), sorted(str(r) for r in (refs or []) if r)[:sample]

    async def order_refs(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(SalesOrder.id, SalesOrder.ref).where(SalesOrder.id.in_(ids))
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def order_invoices(self, sales_order_id: uuid.UUID) -> builtins.list[Invoice]:
        """Every invoice of the order but cancelled ones, oldest first."""
        stmt = (
            select(Invoice)
            .where(
                Invoice.sales_order_id == sales_order_id,
                Invoice.status != InvoiceStatus.CANCELLED.value,
            )
            .order_by(Invoice.issue_date, Invoice.created_at, Invoice.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def order_letters_of_credit(self, sales_order_id: uuid.UUID) -> builtins.list[LinkedLc]:
        stmt = (
            select(LetterOfCredit.id, LetterOfCredit.lc_number, LetterOfCredit.status)
            .join(LCLink, LCLink.lc_id == LetterOfCredit.id)
            .where(LCLink.sales_order_id == sales_order_id, LCLink.archived_at.is_(None))
            .order_by(LetterOfCredit.lc_number)
        )
        # #349: an import LC application has no number yet (ADR 0397); it is never linked here.
        return [
            LinkedLc(lc_id, number, status)
            for lc_id, number, status in (await self.db.execute(stmt)).tuples()
            if number is not None
        ]


class OutgoingPaymentRepository(BaseRepository[OutgoingPayment]):
    model = OutgoingPayment

    async def get_one(
        self, outgoing_payment_id: uuid.UUID, *, lock: bool = False
    ) -> OutgoingPayment | None:
        stmt = select(OutgoingPayment).where(OutgoingPayment.id == outgoing_payment_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        statuses: Sequence[str] | None,
        kinds: Sequence[str] | None,
        payee_party_id: uuid.UUID | None,
        purchase_order_id: uuid.UUID | None,
        currency: str | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[OutgoingPayment], str | None]:
        stmt = select(OutgoingPayment)
        if statuses:
            stmt = stmt.where(OutgoingPayment.status.in_(statuses))
        if kinds:
            stmt = stmt.where(OutgoingPayment.kind.in_(kinds))
        if payee_party_id is not None:
            stmt = stmt.where(OutgoingPayment.payee_party_id == payee_party_id)
        if purchase_order_id is not None:
            stmt = stmt.where(OutgoingPayment.purchase_order_id == purchase_order_id)
        if currency is not None:
            stmt = stmt.where(OutgoingPayment.currency == currency)
        return await self.page(
            stmt,
            sort=[OutgoingPayment.created_at, OutgoingPayment.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def party_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(Party.id, func.coalesce(Party.display_name, Party.legal_name)).where(
            Party.id.in_(ids)
        )
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def order_refs(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(PurchaseOrder.id, PurchaseOrder.ref).where(PurchaseOrder.id.in_(ids))
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def committed_for_order(
        self, purchase_order_id: uuid.UUID, currency: str, *, exclude: uuid.UUID | None = None
    ) -> Decimal:
        """Drafted and recorded payments against the order in its currency."""
        stmt = select(func.coalesce(func.sum(OutgoingPayment.amount), 0)).where(
            OutgoingPayment.purchase_order_id == purchase_order_id,
            OutgoingPayment.currency == currency,
            OutgoingPayment.status != OutgoingPaymentStatus.CANCELLED.value,
        )
        if exclude is not None:
            stmt = stmt.where(OutgoingPayment.id != exclude)
        return Decimal((await self.db.execute(stmt)).scalar_one())

    # --- #396 Outgoing payments settle supplier bills (ADR 0372)
    async def bill_numbers(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        """The supplier's bill number of each linked bill (one query for a page)."""
        if not ids:
            return {}
        stmt = select(VendorBill.id, VendorBill.supplier_bill_number).where(VendorBill.id.in_(ids))
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def recorded_for_bill(self, vendor_bill_id: uuid.UUID) -> bool:
        """Whether any recorded payment settles the bill."""
        stmt = select(
            select(OutgoingPayment.id)
            .where(
                OutgoingPayment.vendor_bill_id == vendor_bill_id,
                OutgoingPayment.status == OutgoingPaymentStatus.RECORDED.value,
            )
            .exists()
        )
        return bool((await self.db.execute(stmt)).scalar_one())


# ---------------------------------------------------------------- statement of account (ADR 0121)


@dataclass(frozen=True)
class SettlementRow:
    """A live allocation to one of the buyer's invoices, with what the statement prints."""

    allocation: PaymentAllocation
    value_date: date
    payment_currency: str
    bank_reference: str | None
    invoice_ref: str | None
    invoice_currency: str
    invoice_issue_date: date
    advance_received_on: date | None


@dataclass(frozen=True)
class NoteRow:
    note: InvoiceNote
    invoice_ref: str | None


@dataclass(frozen=True)
class AdvanceRow:
    advance: OrderAdvance
    order_ref: str


class StatementRepository:
    """Everything a buyer's statement prints up to a date: four queries, whatever the size."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def invoices(self, customer_id: uuid.UUID, until: date) -> builtins.list[Invoice]:
        stmt = (
            select(Invoice)
            .where(
                Invoice.customer_id == customer_id,
                Invoice.kind == InvoiceKind.COMMERCIAL.value,
                Invoice.status.in_(_ISSUED),
                Invoice.issue_date <= until,
            )
            .order_by(Invoice.issue_date, Invoice.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def notes(self, customer_id: uuid.UUID, until: date) -> builtins.list[NoteRow]:
        stmt = (
            select(InvoiceNote, Invoice.ref)
            .join(Invoice, Invoice.id == InvoiceNote.invoice_id)
            .where(
                Invoice.customer_id == customer_id,
                InvoiceNote.status == InvoiceNoteStatus.ISSUED.value,
                InvoiceNote.note_date <= until,
            )
            .order_by(InvoiceNote.note_date, InvoiceNote.id)
        )
        return [NoteRow(r[0], r[1]) for r in (await self.db.execute(stmt)).all()]

    async def settlements(
        self, customer_id: uuid.UUID, until: date
    ) -> builtins.list[SettlementRow]:
        stmt = (
            select(
                PaymentAllocation,
                PaymentReceived.value_date,
                PaymentReceived.currency,
                PaymentReceived.bank_reference,
                Invoice.ref,
                Invoice.currency,
                Invoice.issue_date,
                OrderAdvance.received_on,
            )
            .join(PaymentReceived, PaymentReceived.id == PaymentAllocation.payment_id)
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .outerjoin(OrderAdvance, OrderAdvance.id == PaymentAllocation.advance_id)
            .where(
                Invoice.customer_id == customer_id,
                PaymentAllocation.reversed_at.is_(None),
                or_(
                    and_(
                        PaymentAllocation.advance_id.is_(None),
                        PaymentReceived.value_date <= until,
                    ),
                    and_(
                        PaymentAllocation.advance_id.is_not(None),
                        func.greatest(Invoice.issue_date, OrderAdvance.received_on) <= until,
                    ),
                ),
            )
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
        )
        return [
            SettlementRow(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7])
            for r in (await self.db.execute(stmt)).all()
        ]

    async def advances(self, customer_id: uuid.UUID, until: date) -> builtins.list[AdvanceRow]:
        stmt = (
            select(OrderAdvance, SalesOrder.ref)
            .join(SalesOrder, SalesOrder.id == OrderAdvance.sales_order_id)
            .where(
                OrderAdvance.customer_id == customer_id,
                OrderAdvance.status != AdvanceStatus.RELEASED.value,
                OrderAdvance.received_on <= until,
            )
            .order_by(OrderAdvance.received_on, OrderAdvance.id)
        )
        return [AdvanceRow(r[0], r[1]) for r in (await self.db.execute(stmt)).all()]

    async def unmatched(
        self, customer_id: uuid.UUID, until: date
    ) -> builtins.list[PaymentReceived]:
        """Receipts from the buyer with a part neither matched nor held as an advance."""
        stmt = (
            select(PaymentReceived)
            .where(
                PaymentReceived.payer_party_id == customer_id,
                PaymentReceived.amount > PaymentReceived.allocated_amount,
                PaymentReceived.value_date <= until,
            )
            .order_by(PaymentReceived.value_date, PaymentReceived.id)
        )
        return list((await self.db.execute(stmt)).scalars())


# ---------------------------------------------------------------- realised FX (ADR 0123)


@dataclass(frozen=True)
class FxRow:
    allocation: PaymentAllocation
    payment: PaymentReceived
    invoice: Invoice


@dataclass(frozen=True)
class FxFilters:
    date_from: date | None = None
    date_to: date | None = None
    customer_id: uuid.UUID | None = None
    shipment_id: uuid.UUID | None = None
    invoice_currency: str | None = None
    invoice_id: uuid.UUID | None = None
    payment_id: uuid.UUID | None = None


class RealisedFxRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def rows(self, f: FxFilters, *, limit: int) -> builtins.list[FxRow]:
        """Live allocations with their receipt and invoice, by the receipt's value date."""
        where: list[ColumnElement[bool]] = [PaymentAllocation.reversed_at.is_(None)]
        if f.date_from is not None:
            where.append(PaymentReceived.value_date >= f.date_from)
        if f.date_to is not None:
            where.append(PaymentReceived.value_date <= f.date_to)
        if f.customer_id is not None:
            where.append(Invoice.customer_id == f.customer_id)
        if f.shipment_id is not None:
            where.append(Invoice.shipment_id == f.shipment_id)
        if f.invoice_currency is not None:
            where.append(Invoice.currency == f.invoice_currency)
        if f.invoice_id is not None:
            where.append(PaymentAllocation.invoice_id == f.invoice_id)
        if f.payment_id is not None:
            where.append(PaymentAllocation.payment_id == f.payment_id)
        stmt = (
            select(PaymentAllocation, PaymentReceived, Invoice)
            .join(PaymentReceived, PaymentReceived.id == PaymentAllocation.payment_id)
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .where(*where)
            .order_by(
                PaymentReceived.value_date, PaymentAllocation.created_at, PaymentAllocation.id
            )
            .limit(limit)
        )
        return [FxRow(r[0], r[1], r[2]) for r in (await self.db.execute(stmt)).all()]

    async def shipment_refs(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(Shipment.id, Shipment.ref).where(Shipment.id.in_(ids))
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}
