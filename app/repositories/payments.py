"""Data access for receivables, payments, allocations, FX rates, settings, reminders, realisation
records and incentive claims (tenant-scoped by RLS; ADR 0043-0045).

Lists are keyset-paginated newest first. Ageing groups use one aggregate query with a CASE on the
due date relative to the tenant's today, and one window query for the first rows of every group.
"""

from __future__ import annotations

import builtins
import typing
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import ColumnElement, String, case, cast, func, or_, select, tuple_
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.approval_constants import ActionType, ApprovalStatus, AutomationKey
from app.core.customs_constants import LIVE_DECLARATION_STATUSES
from app.core.document_constants import DocumentSource
from app.core.exceptions import BadRequestError
from app.core.money_constants import UNAPPLIED_ADVANCE_STATUSES
from app.core.pagination import clamp_limit, decode_cursor, encode_cursor
from app.core.payment_constants import (
    ISSUED_INVOICE_STATUSES,
    OPEN_INCENTIVE_STATUSES,
    OPEN_INVOICE_STATUSES,
    AgeingBucket,
    CertificateMatch,
    InvoiceGroupBy,
    InvoiceKind,
    InvoiceNoteStatus,
    InvoiceStatus,
    PaymentStatus,
    RealisationStatus,
)
from app.models.approval import Approval
from app.models.customs import CustomsDeclaration
from app.models.document import Document
from app.models.money import OrderAdvance
from app.models.orders import SalesOrder
from app.models.party import Party
from app.models.payments import (
    FxRateRecord,
    IncentiveClaim,
    Invoice,
    InvoiceNote,
    InwardRemittance,
    PaymentAllocation,
    PaymentReceived,
    PaymentReminder,
    PaymentSettings,
    RealisationCertificate,
    RealisationRecord,
    RemittanceAllocation,
)
from app.models.shipment import Shipment
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.base import BaseRepository
from app.repositories.company import CompanyBankAccountRepository
from app.repositories.identity import TenantRepository
from app.repositories.money import AdvanceRepository, RealisedFxRepository
from app.repositories.orders import SalesOrderRepository
from app.repositories.party import ContactRepository, PartyRepository
from app.repositories.reliability import TimerRepository
from app.repositories.shipment import ShipmentRepository

_OPEN = tuple(s.value for s in OPEN_INVOICE_STATUSES)
_ISSUED = tuple(s.value for s in ISSUED_INVOICE_STATUSES)


def bucket_expr(today: date) -> ColumnElement[str]:
    """The ageing bucket of an invoice as SQL (mirrors `services/payments/ageing.bucket_for`)."""
    return case(
        (Invoice.due_date >= today, AgeingBucket.CURRENT.value),
        (Invoice.due_date >= today - timedelta(days=30), AgeingBucket.D1_30.value),
        (Invoice.due_date >= today - timedelta(days=60), AgeingBucket.D31_60.value),
        (Invoice.due_date >= today - timedelta(days=90), AgeingBucket.D61_90.value),
        else_=AgeingBucket.D90_PLUS.value,
    )


@dataclass(frozen=True)
class InvoiceFilters:
    statuses: tuple[str, ...] | None = None
    customer_id: uuid.UUID | None = None
    shipment_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    # Inclusive due-date bounds of an ageing bucket (open invoices only).
    due_from: date | None = None
    due_to: date | None = None
    q: str | None = None


@dataclass(frozen=True)
class GroupStat:
    key: str | None
    currency: str
    count: int
    outstanding: Decimal


@dataclass(frozen=True)
class AgeingRow:
    bucket: str
    currency: str
    count: int
    outstanding: Decimal


@dataclass(frozen=True)
class AgeingCell:
    """Open invoices of one bucket and currency (and buyer, when grouped)."""

    customer_id: uuid.UUID | None
    bucket: str
    currency: str
    count: int
    outstanding: Decimal
    secured: Decimal


@dataclass(frozen=True)
class MatchableInvoice:
    invoice: Invoice
    customer_name: str
    sales_order_ref: str | None
    shipment_ref: str | None


@dataclass(frozen=True)
class SettledRow:
    customer_id: uuid.UUID
    due_date: date
    settled_on: date


@dataclass(frozen=True)
class CurrencyTotal:
    currency: str
    amount: Decimal
    count: int


class InvoiceRepository(BaseRepository[Invoice]):
    model = Invoice

    async def get_one(self, invoice_id: uuid.UUID, *, lock: bool = False) -> Invoice | None:
        stmt = select(Invoice).where(Invoice.id == invoice_id)
        if lock:
            # Re-read under the lock even if this session holds the row already (#1081).
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def ref_taken(self, ref: str) -> bool:
        """An invoice of this workspace has this number (case-insensitive)."""
        stmt = select(Invoice.id).where(func.upper(Invoice.ref) == ref.upper()).limit(1)
        return (await self.db.execute(stmt)).first() is not None

    async def ref_in_use(self, ref: str, *, exclude: uuid.UUID | None = None) -> bool:
        """Whether any invoice (cancelled ones too: a number is never reused) carries `ref`."""
        stmt = select(Invoice.id).where(Invoice.ref == ref)
        if exclude is not None:
            stmt = stmt.where(Invoice.id != exclude)
        return (await self.db.execute(stmt.limit(1))).first() is not None

    async def printed_number(self, shipment_id: uuid.UUID, type_code: str) -> str | None:
        """The number printed on the shipment's current generated document of `type_code` (the
        commercial invoice EximFlow drew up), if any."""
        stmt = (
            select(Document.doc_number)
            .where(
                Document.shipment_id == shipment_id,
                Document.document_type_code == type_code,
                Document.source == DocumentSource.GENERATED.value,
                Document.is_current.is_(True),
                Document.doc_number.is_not(None),
            )
            .order_by(Document.created_at.desc(), Document.id.desc())
            .limit(1)
        )
        found: str | None = (await self.db.execute(stmt)).scalar_one_or_none()
        return found

    async def lock_many(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Invoice]:
        """Row locks in id order, so two allocations over the same invoices can't deadlock."""
        stmt = (
            select(Invoice)
            .where(Invoice.id.in_(ids))
            .order_by(Invoice.id)
            .with_for_update()
            .execution_options(populate_existing=True)  # fresh under the lock (#1081)
        )
        return {i.id: i for i in (await self.db.execute(stmt)).scalars()}

    def _where(self, f: InvoiceFilters) -> builtins.list[ColumnElement[bool]]:
        where: list[ColumnElement[bool]] = []
        if f.statuses:
            where.append(Invoice.status.in_(f.statuses))
        if f.customer_id:
            where.append(Invoice.customer_id == f.customer_id)
        if f.shipment_id:
            where.append(Invoice.shipment_id == f.shipment_id)
        if f.sales_order_id:
            where.append(Invoice.sales_order_id == f.sales_order_id)
        if f.due_from is not None or f.due_to is not None:
            where.append(Invoice.status.in_(_OPEN))
            if f.due_from is not None:
                where.append(Invoice.due_date >= f.due_from)
            if f.due_to is not None:
                where.append(Invoice.due_date <= f.due_to)
        if f.q:
            pattern = f"%{f.q.strip().replace('%', '').replace('_', '')}%"
            where.append(
                or_(
                    Invoice.ref.ilike(pattern),
                    Invoice.pi_number.ilike(pattern),
                    Invoice.buyer_reference.ilike(pattern),
                )
            )
        return where

    async def search(
        self, f: InvoiceFilters, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[Invoice], str | None]:
        stmt = select(Invoice).where(*self._where(f))
        return await self.page(
            stmt, sort=[Invoice.created_at, Invoice.id], cursor=cursor, limit=limit, descending=True
        )

    def _group_col(self, group: InvoiceGroupBy, today: date) -> ColumnElement[str]:
        if group is InvoiceGroupBy.BUCKET:
            return bucket_expr(today)
        return cast(Invoice.customer_id, String)

    async def group_stats(
        self, f: InvoiceFilters, group: InvoiceGroupBy, today: date
    ) -> builtins.list[GroupStat]:
        col = self._group_col(group, today).label("g")
        stmt = (
            select(col, Invoice.currency, func.count(), func.sum(Invoice.outstanding_amount))
            .where(*self._where(f))
            .group_by(col, Invoice.currency)
        )
        rows = (await self.db.execute(stmt)).tuples().all()
        return [
            GroupStat(
                typing.cast(str | None, r[0]), r[1], int(r[2]), typing.cast(Decimal, r[3] or 0)
            )
            for r in rows
        ]

    async def group_heads(
        self, f: InvoiceFilters, group: InvoiceGroupBy, today: date, per_group: int
    ) -> builtins.list[tuple[Invoice, str, int]]:
        """The newest `per_group + 1` invoices of every group (the extra one says "there is more")."""
        col = self._group_col(group, today)
        rn = (
            func.row_number()
            .over(partition_by=col, order_by=(Invoice.created_at.desc(), Invoice.id.desc()))
            .label("rn")
        )
        sub = select(Invoice).add_columns(col.label("g"), rn).where(*self._where(f)).subquery()
        row = aliased(Invoice, sub)
        stmt = select(row, sub.c.g, sub.c.rn).where(sub.c.rn <= per_group + 1).order_by(sub.c.rn)
        return [(r[0], str(r[1]), int(r[2])) for r in (await self.db.execute(stmt)).all()]

    async def earliest_open(self, filters: InvoiceFilters, limit: int) -> builtins.list[Invoice]:
        """Apply scope and due-date order before limiting the records available for citation."""
        stmt = (
            select(Invoice)
            .where(Invoice.status.in_(_OPEN), *self._where(filters))
            .order_by(Invoice.due_date, Invoice.ref, Invoice.id)
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def ageing(
        self, today: date, filters: InvoiceFilters = InvoiceFilters()
    ) -> builtins.list[AgeingRow]:
        col = bucket_expr(today).label("bucket")
        stmt = (
            select(col, Invoice.currency, func.count(), func.sum(Invoice.outstanding_amount))
            .where(Invoice.status.in_(_OPEN), *self._where(filters))
            .group_by(col, Invoice.currency)
        )
        rows = (await self.db.execute(stmt)).tuples().all()
        return [AgeingRow(r[0], r[1], int(r[2]), typing.cast(Decimal, r[3] or 0)) for r in rows]

    async def open_for_matching(self, *, limit: int = 500) -> builtins.list[MatchableInvoice]:
        """Open invoices with what a payer may quote: customer name, order and shipment refs."""
        stmt = (
            select(Invoice, Party.legal_name, SalesOrder.ref, Shipment.ref)
            .join(Party, Party.id == Invoice.customer_id)
            .outerjoin(SalesOrder, SalesOrder.id == Invoice.sales_order_id)
            .outerjoin(Shipment, Shipment.id == Invoice.shipment_id)
            .where(
                Invoice.status.in_(_OPEN),
                Invoice.outstanding_amount > 0,
                # A proforma is answered by an advance, never settled by a match (ADR 0121).
                Invoice.kind == InvoiceKind.COMMERCIAL.value,
            )
            .order_by(Invoice.due_date, Invoice.id)
            .limit(limit)
        )
        return [
            MatchableInvoice(r[0], r[1], r[2], r[3]) for r in (await self.db.execute(stmt)).all()
        ]

    async def invoiced_total(
        self,
        sales_order_id: uuid.UUID,
        kind: InvoiceKind,
        *,
        exclude: uuid.UUID | None = None,
        drafts: bool = True,
    ) -> Decimal:
        """What is invoiced on the order (cancelled not; drafts unless `drafts=False`),
        optionally without one invoice (the draft being edited or finalised)."""
        stmt = select(func.coalesce(func.sum(Invoice.total_amount), 0)).where(
            Invoice.sales_order_id == sales_order_id,
            Invoice.kind == kind.value,
            Invoice.status != InvoiceStatus.CANCELLED.value,
        )
        if not drafts:
            stmt = stmt.where(Invoice.status != InvoiceStatus.DRAFT.value)
        if exclude is not None:
            stmt = stmt.where(Invoice.id != exclude)
        return Decimal((await self.db.execute(stmt)).scalar_one())

    async def settled_history(
        self, customer_ids: Sequence[uuid.UUID], *, per_customer: int
    ) -> builtins.list[SettledRow]:
        """The most recent settled invoices per customer (by due date), for payment patterns."""
        if not customer_ids:
            return []
        rn = (
            func.row_number()
            .over(partition_by=Invoice.customer_id, order_by=Invoice.due_date.desc())
            .label("rn")
        )
        sub = (
            select(Invoice.customer_id, Invoice.due_date, Invoice.settled_on, rn)
            .where(
                Invoice.customer_id.in_(customer_ids),
                Invoice.status == InvoiceStatus.PAID.value,
                Invoice.settled_on.is_not(None),
            )
            .subquery()
        )
        stmt = select(sub.c.customer_id, sub.c.due_date, sub.c.settled_on).where(
            sub.c.rn <= per_customer
        )
        return [SettledRow(r[0], r[1], r[2]) for r in (await self.db.execute(stmt)).all()]

    async def overdue_count_for_shipment(self, shipment_id: uuid.UUID, today: date) -> int:
        stmt = select(func.count()).where(
            Invoice.shipment_id == shipment_id,
            Invoice.status.in_(_OPEN),
            Invoice.due_date < today,
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def overdue_totals(self, today: date) -> builtins.list[CurrencyTotal]:
        stmt = (
            select(Invoice.currency, func.sum(Invoice.outstanding_amount), func.count())
            .where(Invoice.status.in_(_OPEN), Invoice.due_date < today)
            .group_by(Invoice.currency)
            .order_by(Invoice.currency)
        )
        return [CurrencyTotal(r[0], r[1], int(r[2])) for r in (await self.db.execute(stmt)).all()]

    async def party_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(Party.id, func.coalesce(Party.display_name, Party.legal_name)).where(
            Party.id.in_(ids)
        )
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def first_for_shipment(self, shipment_id: uuid.UUID) -> Invoice | None:
        """The first issued commercial invoice of a shipment (for incentive claims)."""
        stmt = (
            select(Invoice)
            .where(
                Invoice.shipment_id == shipment_id,
                Invoice.kind == InvoiceKind.COMMERCIAL.value,
                Invoice.status.in_(_ISSUED),
            )
            .order_by(Invoice.created_at, Invoice.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def refs(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, tuple[str | None, str]]:
        """id → (ref, currency); a draft has no ref yet."""
        if not ids:
            return {}
        stmt = select(Invoice.id, Invoice.ref, Invoice.currency).where(Invoice.id.in_(ids))
        return {r[0]: (r[1], r[2]) for r in (await self.db.execute(stmt)).all()}

    # ---------------------------------------------------------------- ageing report (ADR 0103)

    def _ageing_where(self, currency: str | None) -> builtins.list[ColumnElement[bool]]:
        where: list[ColumnElement[bool]] = [Invoice.status.in_(_OPEN)]
        if currency is not None:
            where.append(Invoice.currency == currency)
        return where

    async def ageing_totals(self, today: date, currency: str | None) -> builtins.list[AgeingCell]:
        """Per currency and bucket: count, outstanding and the LC-secured part."""
        bucket = bucket_expr(today).label("bucket")
        secured = func.coalesce(
            func.sum(Invoice.outstanding_amount).filter(Shipment.lc_id.is_not(None)), 0
        )
        stmt = (
            select(
                bucket,
                Invoice.currency,
                func.count(),
                func.sum(Invoice.outstanding_amount),
                secured,
            )
            .outerjoin(Shipment, Shipment.id == Invoice.shipment_id)
            .where(*self._ageing_where(currency))
            .group_by(bucket, Invoice.currency)
        )
        return [
            AgeingCell(None, r[0], r[1], int(r[2]), Decimal(r[3] or 0), Decimal(r[4] or 0))
            for r in (await self.db.execute(stmt)).tuples().all()
        ]

    async def ageing_buyers(
        self, currency: str | None, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[tuple[uuid.UUID, str]], str | None]:
        """Buyers with open invoices, by name then id (keyset)."""
        size = clamp_limit(limit)
        name = func.coalesce(Party.display_name, Party.legal_name)
        held = select(OrderAdvance.customer_id).where(
            OrderAdvance.status.in_([s.value for s in UNAPPLIED_ADVANCE_STATUSES])
        )
        if currency is not None:
            held = held.where(OrderAdvance.currency == currency)
        stmt = (
            select(Party.id, name.label("name"))
            .where(
                or_(
                    Party.id.in_(
                        select(Invoice.customer_id).where(*self._ageing_where(currency)).distinct()
                    ),
                    # A buyer with only an advance held still has a line (ADR 0121 §7).
                    Party.id.in_(held.distinct()),
                )
            )
            .order_by(name, Party.id)
            .limit(size + 1)
        )
        if cursor is not None:
            after_name, after_id = decode_cursor(cursor, arity=2)
            if not isinstance(after_name, str) or not isinstance(after_id, uuid.UUID):
                raise BadRequestError("This page link is no longer valid. Reload the list.")
            stmt = stmt.where(tuple_(name, Party.id) > tuple_(after_name, after_id))
        rows = [(r[0], str(r[1])) for r in (await self.db.execute(stmt)).all()]
        if len(rows) <= size:
            return rows, None
        rows = rows[:size]
        return rows, encode_cursor((rows[-1][1], rows[-1][0]))

    async def ageing_by_buyer(
        self, today: date, currency: str | None, buyer_ids: Sequence[uuid.UUID]
    ) -> builtins.list[AgeingCell]:
        if not buyer_ids:
            return []
        bucket = bucket_expr(today).label("bucket")
        secured = func.coalesce(
            func.sum(Invoice.outstanding_amount).filter(Shipment.lc_id.is_not(None)), 0
        )
        stmt = (
            select(
                Invoice.customer_id,
                bucket,
                Invoice.currency,
                func.count(),
                func.sum(Invoice.outstanding_amount),
                secured,
            )
            .outerjoin(Shipment, Shipment.id == Invoice.shipment_id)
            .where(*self._ageing_where(currency), Invoice.customer_id.in_(buyer_ids))
            .group_by(Invoice.customer_id, bucket, Invoice.currency)
        )
        return [
            AgeingCell(r[0], r[1], r[2], int(r[3]), Decimal(r[4] or 0), Decimal(r[5] or 0))
            for r in (await self.db.execute(stmt)).tuples().all()
        ]

    # ---------------------------------------------------------------- reminders list (ADR 0103)

    async def for_reminders(
        self,
        *,
        due_from: date | None,
        due_until: date,
        customer_id: uuid.UUID | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[Invoice], str | None]:
        """Open invoices with something outstanding due in [`due_from`, `due_until`] (no lower
        bound: everything overdue too). Most overdue first."""
        stmt = select(Invoice).where(
            Invoice.status.in_(_OPEN),
            Invoice.outstanding_amount > 0,
            Invoice.due_date <= due_until,
        )
        if due_from is not None:
            stmt = stmt.where(Invoice.due_date >= due_from)
        if customer_id is not None:
            stmt = stmt.where(Invoice.customer_id == customer_id)
        return await self.page(
            stmt, sort=[Invoice.due_date, Invoice.id], cursor=cursor, limit=limit
        )


class PaymentRepository(BaseRepository[PaymentReceived]):
    model = PaymentReceived

    async def get_one(self, payment_id: uuid.UUID, *, lock: bool = False) -> PaymentReceived | None:
        stmt = select(PaymentReceived).where(PaymentReceived.id == payment_id)
        if lock:
            # Re-read under the lock even if this session holds the row already (#1081).
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        statuses: Sequence[str] | None,
        payer_party_id: uuid.UUID | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[PaymentReceived], str | None]:
        stmt = select(PaymentReceived)
        if statuses:
            stmt = stmt.where(PaymentReceived.status.in_(statuses))
        if payer_party_id:
            stmt = stmt.where(PaymentReceived.payer_party_id == payer_party_id)
        return await self.page(
            stmt,
            sort=[PaymentReceived.created_at, PaymentReceived.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def existing_dedupe_keys(self, keys: Sequence[str]) -> set[str]:
        if not keys:
            return set()
        stmt = select(PaymentReceived.dedupe_key).where(PaymentReceived.dedupe_key.in_(keys))
        return {k for k in (await self.db.execute(stmt)).scalars() if k is not None}

    async def other_with_reference(self, bank_reference: str, exclude: uuid.UUID) -> int:
        stmt = select(func.count()).where(
            func.upper(PaymentReceived.bank_reference) == bank_reference.upper(),
            PaymentReceived.id != exclude,
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def unallocated_totals(self) -> builtins.list[CurrencyTotal]:
        left = PaymentReceived.amount - PaymentReceived.allocated_amount
        stmt = (
            select(PaymentReceived.currency, func.sum(left), func.count())
            .where(PaymentReceived.status != PaymentStatus.ALLOCATED.value)
            .group_by(PaymentReceived.currency)
            .order_by(PaymentReceived.currency)
        )
        return [CurrencyTotal(r[0], r[1], int(r[2])) for r in (await self.db.execute(stmt)).all()]


class AllocationRepository(BaseRepository[PaymentAllocation]):
    model = PaymentAllocation

    async def for_payment(
        self, payment_id: uuid.UUID, *, reversed_: bool = False
    ) -> builtins.list[PaymentAllocation]:
        """Live allocations of the payment (or, with `reversed_`, the undone ones)."""
        flag = PaymentAllocation.reversed_at.is_not(None) if reversed_ else None
        stmt = (
            select(PaymentAllocation)
            .where(
                PaymentAllocation.payment_id == payment_id,
                flag if flag is not None else PaymentAllocation.reversed_at.is_(None),
            )
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def for_invoice(
        self, invoice_id: uuid.UUID, *, reversed_: bool = False
    ) -> builtins.list[PaymentAllocation]:
        flag = PaymentAllocation.reversed_at.is_not(None) if reversed_ else None
        stmt = (
            select(PaymentAllocation)
            .where(
                PaymentAllocation.invoice_id == invoice_id,
                flag if flag is not None else PaymentAllocation.reversed_at.is_(None),
            )
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_one(
        self, payment_id: uuid.UUID, allocation_id: uuid.UUID, *, lock: bool = False
    ) -> PaymentAllocation | None:
        stmt = select(PaymentAllocation).where(
            PaymentAllocation.id == allocation_id, PaymentAllocation.payment_id == payment_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def applied_to_invoice(self, invoice_id: uuid.UUID) -> Decimal:
        """What live allocations settled of the invoice (`invoice_amount + bank_charges`)."""
        stmt = select(
            func.coalesce(
                func.sum(PaymentAllocation.invoice_amount + PaymentAllocation.bank_charges), 0
            )
        ).where(PaymentAllocation.invoice_id == invoice_id, PaymentAllocation.reversed_at.is_(None))
        return Decimal((await self.db.execute(stmt)).scalar_one())

    async def live_count_for_invoice(self, invoice_id: uuid.UUID) -> int:
        stmt = select(func.count()).where(
            PaymentAllocation.invoice_id == invoice_id, PaymentAllocation.reversed_at.is_(None)
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def using_rate(self, rate_id: uuid.UUID, *, sample: int = 5) -> tuple[int, list[str]]:
        """Live allocations priced with this FX rate: how many, and some invoice numbers."""
        where = (
            PaymentAllocation.fx_rate_id == rate_id,
            PaymentAllocation.reversed_at.is_(None),
        )
        count = int((await self.db.execute(select(func.count()).where(*where))).scalar_one())
        if count == 0:
            return 0, []
        refs = (
            select(Invoice.ref)
            .join(PaymentAllocation, PaymentAllocation.invoice_id == Invoice.id)
            .where(*where)
            .distinct()
            .order_by(Invoice.ref)
            .limit(sample)
        )
        return count, [str(r) for r in (await self.db.execute(refs)).scalars() if r]


class FxRateRepository(BaseRepository[FxRateRecord]):
    model = FxRateRecord

    async def find(
        self,
        base: str,
        quote: str,
        rate_date: date,
        source: str,
        *,
        exclude: uuid.UUID | None = None,
    ) -> FxRateRecord | None:
        """The live rate for this pair, day and source."""
        stmt = select(FxRateRecord).where(
            FxRateRecord.base == base,
            FxRateRecord.quote == quote,
            FxRateRecord.rate_date == rate_date,
            FxRateRecord.source == source,
            FxRateRecord.archived_at.is_(None),
        )
        if exclude is not None:
            stmt = stmt.where(FxRateRecord.id != exclude)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_one(self, rate_id: uuid.UUID, *, lock: bool = False) -> FxRateRecord | None:
        stmt = select(FxRateRecord).where(FxRateRecord.id == rate_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def around(
        self, currencies: Sequence[str], *, on: date, max_age_days: int
    ) -> builtins.list[FxRateRecord]:
        """Live rates between any two of `currencies` recorded in the window before `on`."""
        stmt = select(FxRateRecord).where(
            FxRateRecord.base.in_(currencies),
            FxRateRecord.quote.in_(currencies),
            FxRateRecord.rate_date <= on,
            FxRateRecord.rate_date >= on - timedelta(days=max_age_days),
            FxRateRecord.archived_at.is_(None),
        )
        return list((await self.db.execute(stmt)).scalars())

    async def search(
        self,
        *,
        base: str | None,
        quote: str | None,
        cursor: str | None,
        limit: int | None,
        include_archived: bool = False,
    ) -> tuple[builtins.list[FxRateRecord], str | None]:
        stmt = select(FxRateRecord)
        if not include_archived:
            stmt = stmt.where(FxRateRecord.archived_at.is_(None))
        if base:
            stmt = stmt.where(FxRateRecord.base == base)
        if quote:
            stmt = stmt.where(FxRateRecord.quote == quote)
        return await self.page(
            stmt,
            sort=[FxRateRecord.created_at, FxRateRecord.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )


class PaymentSettingsRepository(BaseRepository[PaymentSettings]):
    model = PaymentSettings

    async def current(self, *, lock: bool = False) -> PaymentSettings | None:
        stmt = select(PaymentSettings).limit(1)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()


@dataclass(frozen=True)
class ReminderRow:
    reminder: PaymentReminder
    approval_status: str | None


class PaymentReminderRepository(BaseRepository[PaymentReminder]):
    model = PaymentReminder

    async def for_invoice(self, invoice_id: uuid.UUID) -> builtins.list[ReminderRow]:
        stmt = (
            select(PaymentReminder, Approval.status)
            .outerjoin(Approval, Approval.id == PaymentReminder.approval_id)
            .where(PaymentReminder.invoice_id == invoice_id)
            .order_by(PaymentReminder.created_at, PaymentReminder.id)
        )
        return [ReminderRow(r[0], r[1]) for r in (await self.db.execute(stmt)).all()]

    async def for_invoices(
        self, invoice_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[ReminderRow]]:
        """Reminders of many invoices in one query, oldest first per invoice."""
        out: dict[uuid.UUID, builtins.list[ReminderRow]] = {i: [] for i in invoice_ids}
        if not invoice_ids:
            return out
        stmt = (
            select(PaymentReminder, Approval.status)
            .outerjoin(Approval, Approval.id == PaymentReminder.approval_id)
            .where(PaymentReminder.invoice_id.in_(invoice_ids))
            .order_by(PaymentReminder.created_at, PaymentReminder.id)
        )
        for r in (await self.db.execute(stmt)).all():
            out[r[0].invoice_id].append(ReminderRow(r[0], r[1]))
        return out

    async def waiting_count(self) -> int:
        """Collections reminders waiting in Approvals."""
        stmt = select(func.count()).where(
            Approval.automation == AutomationKey.COLLECTIONS.value,
            Approval.action_type == ActionType.SEND_PAYMENT_REMINDER.value,
            Approval.status == ApprovalStatus.PENDING.value,
        )
        return int((await self.db.execute(stmt)).scalar_one())


class RealisationRepository(BaseRepository[RealisationRecord]):
    model = RealisationRecord

    async def get_one(
        self, record_id: uuid.UUID, *, lock: bool = False
    ) -> RealisationRecord | None:
        stmt = select(RealisationRecord).where(RealisationRecord.id == record_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        statuses: Sequence[str] | None,
        stage: str | None,
        invoice_id: uuid.UUID | None,
        shipment_id: uuid.UUID | None,
        realisation_id: uuid.UUID | None = None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[RealisationRecord], str | None]:
        stmt = select(RealisationRecord)
        if realisation_id:
            stmt = stmt.where(RealisationRecord.id == realisation_id)
        if statuses:
            stmt = stmt.where(RealisationRecord.status.in_(statuses))
        else:
            # Records of undone matches stay out of the register unless asked for.
            stmt = stmt.where(RealisationRecord.status != RealisationStatus.CANCELLED.value)
        if stage:
            stmt = stmt.where(RealisationRecord.current_stage == stage)
        if invoice_id:
            stmt = stmt.where(RealisationRecord.invoice_id == invoice_id)
        if shipment_id:
            stmt = stmt.where(RealisationRecord.shipment_id == shipment_id)
        return await self.page(
            stmt,
            sort=[RealisationRecord.created_at, RealisationRecord.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def opening_total(self, invoice_id: uuid.UUID) -> Decimal:
        """What the invoice's opening entries (no payment record, ADR 0114) realise, cancelled
        ones left out."""
        stmt = select(func.coalesce(func.sum(RealisationRecord.amount), 0)).where(
            RealisationRecord.invoice_id == invoice_id,
            RealisationRecord.payment_id.is_(None),
            RealisationRecord.status != RealisationStatus.CANCELLED.value,
        )
        return Decimal((await self.db.execute(stmt)).scalar_one())

    async def open_count(self) -> int:
        stmt = select(func.count()).where(RealisationRecord.status == "open")
        return int((await self.db.execute(stmt)).scalar_one())

    async def for_allocation(
        self, allocation_id: uuid.UUID, *, lock: bool = False
    ) -> RealisationRecord | None:
        stmt = select(RealisationRecord).where(RealisationRecord.allocation_id == allocation_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def ids_by_certificate(
        self, certificate_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[uuid.UUID]]:
        out: dict[uuid.UUID, builtins.list[uuid.UUID]] = {i: [] for i in certificate_ids}
        if not certificate_ids:
            return out
        stmt = (
            select(RealisationRecord.certificate_id, RealisationRecord.id)
            .where(RealisationRecord.certificate_id.in_(certificate_ids))
            .order_by(RealisationRecord.id)
        )
        for cert_id, record_id in (await self.db.execute(stmt)).tuples().all():
            if cert_id is not None:
                out[cert_id].append(record_id)
        return out

    async def open_for_declaration(
        self, declaration_id: uuid.UUID
    ) -> builtins.list[RealisationRecord]:
        """Open records that name this customs declaration, locked in id order."""
        stmt = (
            select(RealisationRecord)
            .where(
                RealisationRecord.customs_declaration_id == declaration_id,
                RealisationRecord.status == RealisationStatus.OPEN.value,
            )
            .order_by(RealisationRecord.id)
            .with_for_update()
        )
        return list((await self.db.execute(stmt)).scalars())

    async def open_for_invoice(self, invoice_id: uuid.UUID) -> builtins.list[RealisationRecord]:
        stmt = (
            select(RealisationRecord)
            .where(
                RealisationRecord.invoice_id == invoice_id,
                RealisationRecord.status == RealisationStatus.OPEN.value,
            )
            .order_by(RealisationRecord.created_at, RealisationRecord.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def open_candidates(
        self, currency: str, references: Sequence[str]
    ) -> builtins.list[tuple[RealisationRecord, str | None]]:
        """Open records in `currency` whose declaration or invoice number is one of
        `references` (compared upper-case, punctuation removed), with their invoice number."""
        if not references:
            return []
        keys = [r for r in references if r]

        def clean(col: typing.Any) -> ColumnElement[str]:
            return func.regexp_replace(func.upper(col), "[^A-Z0-9]", "", "g")

        stmt = (
            select(RealisationRecord, Invoice.ref)
            .join(Invoice, Invoice.id == RealisationRecord.invoice_id)
            .where(
                RealisationRecord.status == RealisationStatus.OPEN.value,
                RealisationRecord.currency == currency,
                or_(
                    clean(RealisationRecord.declaration_ref).in_(keys),
                    clean(Invoice.ref).in_(keys),
                ),
            )
            .order_by(RealisationRecord.realised_on, RealisationRecord.id)
            .with_for_update(of=RealisationRecord)
        )
        return [(r[0], r[1]) for r in (await self.db.execute(stmt)).all()]


class IncentiveRepository(BaseRepository[IncentiveClaim]):
    model = IncentiveClaim

    async def get_one(self, claim_id: uuid.UUID, *, lock: bool = False) -> IncentiveClaim | None:
        stmt = select(IncentiveClaim).where(IncentiveClaim.id == claim_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_shipment_programme(
        self, shipment_id: uuid.UUID, programme: str
    ) -> IncentiveClaim | None:
        stmt = select(IncentiveClaim).where(
            IncentiveClaim.shipment_id == shipment_id, IncentiveClaim.programme_code == programme
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[IncentiveClaim]:
        stmt = select(IncentiveClaim).where(IncentiveClaim.shipment_id == shipment_id)
        return list((await self.db.execute(stmt)).scalars())

    async def for_declaration(
        self, declaration_id: uuid.UUID, shipment_id: uuid.UUID
    ) -> builtins.list[IncentiveClaim]:
        """Claims linked to the declaration or on its shipment (they may link to it now), locked
        in id order."""
        stmt = (
            select(IncentiveClaim)
            .where(
                or_(
                    IncentiveClaim.customs_declaration_id == declaration_id,
                    IncentiveClaim.shipment_id == shipment_id,
                )
            )
            .order_by(IncentiveClaim.id)
            .with_for_update()
        )
        return list((await self.db.execute(stmt)).scalars())

    async def search(
        self,
        *,
        statuses: Sequence[str] | None,
        programme: str | None,
        shipment_id: uuid.UUID | None,
        cursor: str | None,
        limit: int | None,
        due_before: date | None = None,
    ) -> tuple[builtins.list[IncentiveClaim], str | None]:
        stmt = select(IncentiveClaim)
        if statuses:
            stmt = stmt.where(IncentiveClaim.status.in_(statuses))
        if programme:
            stmt = stmt.where(IncentiveClaim.programme_code == programme)
        if shipment_id:
            stmt = stmt.where(IncentiveClaim.shipment_id == shipment_id)
        if due_before is not None:
            stmt = stmt.where(IncentiveClaim.claim_deadline <= due_before)
        return await self.page(
            stmt,
            sort=[IncentiveClaim.created_at, IncentiveClaim.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def due_totals(self) -> builtins.list[CurrencyTotal]:
        """Expected minus received on claims still open, per currency."""
        due = func.coalesce(IncentiveClaim.expected_amount, 0) - func.coalesce(
            IncentiveClaim.received_amount, 0
        )
        stmt = (
            select(IncentiveClaim.currency, func.sum(due), func.count())
            .where(
                IncentiveClaim.status.in_([s.value for s in OPEN_INCENTIVE_STATUSES]),
                IncentiveClaim.currency.is_not(None),
            )
            .group_by(IncentiveClaim.currency)
            .order_by(IncentiveClaim.currency)
        )
        return [
            CurrencyTotal(typing.cast(str, r[0]), r[1], int(r[2]))
            for r in (await self.db.execute(stmt)).all()
        ]

    async def blocked_count(self) -> int:
        stmt = select(func.count()).where(IncentiveClaim.status == "blocked")
        return int((await self.db.execute(stmt)).scalar_one())

    # --- #880 refund account
    async def open_for_entity(
        self, entity_id: uuid.UUID, programme_codes: Sequence[str], statuses: Sequence[str]
    ) -> builtins.list[uuid.UUID]:
        """Ids of the entity's claims under `programme_codes` in `statuses`, in id order (the
        caller locks each as it re-evaluates it)."""
        if not programme_codes or not statuses:
            return []
        stmt = (
            select(IncentiveClaim.id)
            .where(
                IncentiveClaim.entity_id == entity_id,
                IncentiveClaim.programme_code.in_(list(programme_codes)),
                IncentiveClaim.status.in_(list(statuses)),
            )
            .order_by(IncentiveClaim.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    # --- end #880


class InvoiceNoteRepository(BaseRepository[InvoiceNote]):
    model = InvoiceNote

    async def get_one(
        self, invoice_id: uuid.UUID, note_id: uuid.UUID, *, lock: bool = False
    ) -> InvoiceNote | None:
        stmt = select(InvoiceNote).where(
            InvoiceNote.id == note_id, InvoiceNote.invoice_id == invoice_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_invoice(
        self, invoice_id: uuid.UUID, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[InvoiceNote], str | None]:
        stmt = select(InvoiceNote).where(InvoiceNote.invoice_id == invoice_id)
        return await self.page(
            stmt, sort=[InvoiceNote.created_at, InvoiceNote.id], cursor=cursor, limit=limit
        )

    async def live_count(self, invoice_id: uuid.UUID) -> int:
        stmt = select(func.count()).where(
            InvoiceNote.invoice_id == invoice_id,
            InvoiceNote.status == InvoiceNoteStatus.ISSUED.value,
        )
        return int((await self.db.execute(stmt)).scalar_one())


class RemittanceRepository(BaseRepository[InwardRemittance]):
    model = InwardRemittance

    async def get_one(
        self, remittance_id: uuid.UUID, *, lock: bool = False
    ) -> InwardRemittance | None:
        stmt = select(InwardRemittance).where(InwardRemittance.id == remittance_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def by_reference(self, reference: str) -> InwardRemittance | None:
        stmt = select(InwardRemittance).where(
            func.upper(InwardRemittance.reference) == reference.upper()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        statuses: Sequence[str] | None,
        customer_id: uuid.UUID | None,
        payment_id: uuid.UUID | None,
        q: str | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[InwardRemittance], str | None]:
        stmt = select(InwardRemittance)
        if statuses:
            stmt = stmt.where(InwardRemittance.status.in_(statuses))
        if customer_id:
            stmt = stmt.where(InwardRemittance.customer_id == customer_id)
        if payment_id:
            stmt = stmt.where(InwardRemittance.payment_id == payment_id)
        if q:
            pattern = f"%{q.strip().replace('%', '').replace('_', '')}%"
            stmt = stmt.where(
                or_(
                    InwardRemittance.reference.ilike(pattern),
                    InwardRemittance.remitter_name.ilike(pattern),
                )
            )
        return await self.page(
            stmt,
            sort=[InwardRemittance.created_at, InwardRemittance.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )


class RemittanceAllocationRepository(BaseRepository[RemittanceAllocation]):
    model = RemittanceAllocation

    async def for_remittance(self, remittance_id: uuid.UUID) -> builtins.list[RemittanceAllocation]:
        """Every mapping of the remittance, live and undone, oldest first."""
        stmt = (
            select(RemittanceAllocation)
            .where(RemittanceAllocation.remittance_id == remittance_id)
            .order_by(RemittanceAllocation.created_at, RemittanceAllocation.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_one(
        self, remittance_id: uuid.UUID, allocation_id: uuid.UUID
    ) -> RemittanceAllocation | None:
        stmt = select(RemittanceAllocation).where(
            RemittanceAllocation.id == allocation_id,
            RemittanceAllocation.remittance_id == remittance_id,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def mapped_to_invoices(
        self, invoice_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, Decimal]:
        """Live amounts mapped to each invoice, over every remittance."""
        if not invoice_ids:
            return {}
        stmt = (
            select(RemittanceAllocation.invoice_id, func.sum(RemittanceAllocation.amount))
            .where(
                RemittanceAllocation.invoice_id.in_(invoice_ids),
                RemittanceAllocation.reversed_at.is_(None),
            )
            .group_by(RemittanceAllocation.invoice_id)
        )
        return {
            typing.cast(uuid.UUID, r[0]): Decimal(r[1] or 0)
            for r in (await self.db.execute(stmt)).all()
        }

    async def live_for_declaration(
        self, declaration_id: uuid.UUID
    ) -> builtins.list[RemittanceAllocation]:
        stmt = (
            select(RemittanceAllocation)
            .where(
                RemittanceAllocation.customs_declaration_id == declaration_id,
                RemittanceAllocation.reversed_at.is_(None),
            )
            .order_by(RemittanceAllocation.id)
            .with_for_update()
        )
        return list((await self.db.execute(stmt)).scalars())

    async def live_for_invoice_with_remittances(
        self, invoice_id: uuid.UUID
    ) -> builtins.list[tuple[RemittanceAllocation, InwardRemittance]]:
        """The invoice's live mappings with their remittances, by remittance date then id."""
        stmt = (
            select(RemittanceAllocation, InwardRemittance)
            .join(InwardRemittance, InwardRemittance.id == RemittanceAllocation.remittance_id)
            .where(
                RemittanceAllocation.invoice_id == invoice_id,
                RemittanceAllocation.reversed_at.is_(None),
            )
            .order_by(InwardRemittance.remittance_date, RemittanceAllocation.id)
        )
        return [(a, r) for a, r in (await self.db.execute(stmt)).all()]

    async def live_for_invoice(self, invoice_id: uuid.UUID) -> int:
        stmt = select(func.count()).where(
            RemittanceAllocation.invoice_id == invoice_id,
            RemittanceAllocation.reversed_at.is_(None),
        )
        return int((await self.db.execute(stmt)).scalar_one())


class CertificateRepository(BaseRepository[RealisationCertificate]):
    model = RealisationCertificate

    async def by_numbers(self, numbers: Sequence[str]) -> dict[str, RealisationCertificate]:
        """Existing certificates by upper-cased number."""
        if not numbers:
            return {}
        stmt = select(RealisationCertificate).where(
            func.upper(RealisationCertificate.number).in_([n.upper() for n in numbers])
        )
        return {c.number.upper(): c for c in (await self.db.execute(stmt)).scalars()}

    async def search(
        self,
        *,
        match_statuses: Sequence[str] | None,
        q: str | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[RealisationCertificate], str | None]:
        stmt = select(RealisationCertificate)
        if match_statuses:
            stmt = stmt.where(RealisationCertificate.match_status.in_(match_statuses))
        if q:
            pattern = f"%{q.strip().replace('%', '').replace('_', '')}%"
            stmt = stmt.where(
                or_(
                    RealisationCertificate.number.ilike(pattern),
                    RealisationCertificate.declaration_ref.ilike(pattern),
                    RealisationCertificate.bill_ref.ilike(pattern),
                )
            )
        return await self.page(
            stmt,
            sort=[RealisationCertificate.created_at, RealisationCertificate.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def waiting_by_number(self, number: str) -> RealisationCertificate | None:
        """An imported certificate with this number not matched yet (for linking by hand)."""
        stmt = select(RealisationCertificate).where(
            func.upper(RealisationCertificate.number) == number.upper(),
            RealisationCertificate.match_status.in_(
                [CertificateMatch.UNMATCHED.value, CertificateMatch.AMBIGUOUS.value]
            ),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()


class ShippingBillLookupRepository:
    """Read-only: which live export declarations carry a number (ADR 0104 §3). The customs module
    owns the rows; the money module only finds them to link its records."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def reload_expired(self, declaration_id: uuid.UUID) -> None:
        """Load the declaration's expired columns (`updated_at` after a flush in the customs
        write that triggered us) so reading it never lazy-loads. Pending changes are kept."""
        row = self.db.identity_map.get(self.db.identity_key(CustomsDeclaration, declaration_id))
        if row is None:
            return
        expired = sa_inspect(row).expired_attributes
        if expired:
            await self.db.refresh(row, attribute_names=list(expired))

    async def ids_for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[uuid.UUID]:
        """The shipment's live export declarations, by filing date."""
        stmt = (
            select(CustomsDeclaration.id)
            .where(
                CustomsDeclaration.shipment_id == shipment_id,
                CustomsDeclaration.trade_direction == "export",
                CustomsDeclaration.status.in_([s.value for s in LIVE_DECLARATION_STATUSES]),
            )
            .order_by(CustomsDeclaration.declaration_date, CustomsDeclaration.id)
            .limit(100)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def ids_by_number(self, number: str, filed_on: date | None) -> builtins.list[uuid.UUID]:
        key = "".join(c for c in number.upper() if c.isalnum())
        if not key:
            return []
        stmt = (
            select(CustomsDeclaration.id)
            .where(
                func.regexp_replace(func.upper(CustomsDeclaration.number), "[^A-Z0-9]", "", "g")
                == key,
                CustomsDeclaration.trade_direction == "export",
                CustomsDeclaration.status.in_([s.value for s in LIVE_DECLARATION_STATUSES]),
            )
            .order_by(CustomsDeclaration.declaration_date, CustomsDeclaration.id)
            .limit(20)
        )
        if filed_on is not None:
            stmt = stmt.where(CustomsDeclaration.declaration_date == filed_on)
        return list((await self.db.execute(stmt)).scalars())


@dataclass(frozen=True)
class PaymentRepositories:
    invoices: InvoiceRepository
    payments: PaymentRepository
    allocations: AllocationRepository
    fx_rates: FxRateRepository
    settings: PaymentSettingsRepository
    reminders: PaymentReminderRepository
    realisation: RealisationRepository
    incentives: IncentiveRepository
    notes: InvoiceNoteRepository
    remittances: RemittanceRepository
    remittance_allocations: RemittanceAllocationRepository
    certificates: CertificateRepository
    # Advances held for orders (ADR 0121) and the realised FX reads (ADR 0123).
    advances: AdvanceRepository
    realised_fx: RealisedFxRepository

    @classmethod
    def on(cls, session: AsyncSession) -> PaymentRepositories:
        return cls(
            invoices=InvoiceRepository(session),
            payments=PaymentRepository(session),
            allocations=AllocationRepository(session),
            fx_rates=FxRateRepository(session),
            settings=PaymentSettingsRepository(session),
            reminders=PaymentReminderRepository(session),
            realisation=RealisationRepository(session),
            incentives=IncentiveRepository(session),
            notes=InvoiceNoteRepository(session),
            remittances=RemittanceRepository(session),
            remittance_allocations=RemittanceAllocationRepository(session),
            certificates=CertificateRepository(session),
            advances=AdvanceRepository(session),
            realised_fx=RealisedFxRepository(session),
        )


@dataclass(frozen=True)
class PaymentLookups:
    """Other modules' data the payments services read (and the shared audit/events/timers)."""

    parties: PartyRepository
    contacts: ContactRepository
    sales_orders: SalesOrderRepository
    shipments: ShipmentRepository
    tenants: TenantRepository
    timers: TimerRepository
    audit: AuditRepository
    events: EventRepository
    # Our own accounts: a payment lands in the default account of its currency (ADR 0078).
    bank_accounts: CompanyBankAccountRepository

    @classmethod
    def on(cls, session: AsyncSession) -> PaymentLookups:
        return cls(
            parties=PartyRepository(session),
            contacts=ContactRepository(session),
            sales_orders=SalesOrderRepository(session),
            shipments=ShipmentRepository(session),
            tenants=TenantRepository(session),
            timers=TimerRepository(session),
            audit=AuditRepository(session),
            events=EventRepository(session),
            bank_accounts=CompanyBankAccountRepository(session),
        )
