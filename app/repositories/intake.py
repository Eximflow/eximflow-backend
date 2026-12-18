"""Smart inbox and Orders "AI analysis" data access (ADR 0049-0051). Tenant-scoped by RLS.

Besides the three tables this module owns, `IntakeLookupRepository` reads the facts the deciders
need from master data and other modules: the sender's contact, candidate shipments and sales
orders for the references found in a message, the catalogue, and a customer's order history.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import cached_property

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import Channel
from app.core.intake_constants import PENDING_COMMITMENTS, LinkTargetType
from app.core.integration_constants import MessageDirection, ReferenceKind
from app.core.order_constants import SalesOrderStatus
from app.core.shipment_constants import TERMINAL_STATUSES
from app.models.document import Document
from app.models.intake import Commitment, MessageAnalysis, RequirementAnalysis
from app.models.message import Message, MessageAttachment, MessageThread
from app.models.orders import (
    PurchaseOrder,
    Quotation,
    Requirement,
    RequirementLine,
    SalesOrder,
    SalesOrderLine,
)
from app.models.party import Contact, Party
from app.models.product import Product
from app.models.shipment import Booking, Container, Shipment, ShipmentLine
from app.repositories.base import BaseRepository

CLOSED_STATUSES = tuple(s.value for s in TERMINAL_STATUSES)
CLOSED_ORDER_STATUSES = (SalesOrderStatus.CLOSED.value, SalesOrderStatus.CANCELLED.value)
# Sales orders that commit the customer's credit: confirmed and not yet closed.
EXPOSURE_STATUSES = (
    SalesOrderStatus.PI_ISSUED.value,
    SalesOrderStatus.CONFIRMED.value,
    SalesOrderStatus.PARTIALLY_SHIPPED.value,
    SalesOrderStatus.SHIPPED.value,
)
BL_TYPES = ("BL", "BL_DRAFT", "SWB")
INVOICE_TYPES = ("CI", "PI")
MAX_HITS_PER_KIND = 20
MAX_PARTY_CANDIDATES = 10
MAX_CATALOGUE = 5000


@dataclass(frozen=True, slots=True)
class RefHit:
    """A shipment or sales order that one reference value points at."""

    target_type: LinkTargetType
    target_id: uuid.UUID
    label: str
    party_id: uuid.UUID | None
    active: bool
    kind: ReferenceKind | None = None
    value: str | None = None
    sales_order_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class CatalogueItem:
    id: uuid.UUID
    sku: str
    name: str
    hs_code: str | None
    unit: str
    category: str
    description: str | None
    default_packing: str | None
    origin_country: str | None
    attributes: dict[str, object]
    version: int


@dataclass(frozen=True, slots=True)
class ExposureRow:
    currency: str
    amount: Decimal
    orders: int


@dataclass(frozen=True, slots=True)
class OrderHabit:
    incoterm: str | None
    payment_method: str | None
    currency: str


class MessageAnalysisRepository(BaseRepository[MessageAnalysis]):
    model = MessageAnalysis

    async def by_message(
        self, message_id: uuid.UUID, *, lock: bool = False
    ) -> MessageAnalysis | None:
        stmt = select(MessageAnalysis).where(MessageAnalysis.message_id == message_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_thread(self, thread_id: uuid.UUID, *, limit: int = 50) -> list[MessageAnalysis]:
        stmt = (
            select(MessageAnalysis)
            .where(MessageAnalysis.thread_id == thread_id)
            .order_by(MessageAnalysis.created_at.desc(), MessageAnalysis.id.desc())
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())


class CommitmentRepository(BaseRepository[Commitment]):
    model = Commitment

    async def by_message(self, message_id: uuid.UUID) -> Commitment | None:
        stmt = select(Commitment).where(Commitment.message_id == message_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_thread(self, thread_id: uuid.UUID) -> list[Commitment]:
        stmt = (
            select(Commitment)
            .where(Commitment.thread_id == thread_id)
            .order_by(Commitment.due_at, Commitment.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def open_for_thread(self, thread_id: uuid.UUID) -> list[Commitment]:
        """Promises not kept yet (open, overdue, or being chased by a follow-up)."""
        stmt = (
            select(Commitment)
            .where(
                Commitment.thread_id == thread_id,
                Commitment.status.in_([s.value for s in PENDING_COMMITMENTS]),
            )
            .order_by(Commitment.due_at, Commitment.id)
            .with_for_update()
        )
        return list((await self.db.execute(stmt)).scalars())


class RequirementAnalysisRepository(BaseRepository[RequirementAnalysis]):
    model = RequirementAnalysis

    async def for_requirement(
        self, requirement_id: uuid.UUID, *, lock: bool = False
    ) -> RequirementAnalysis | None:
        stmt = select(RequirementAnalysis).where(
            RequirementAnalysis.requirement_id == requirement_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()


def _ship_hit(row: Shipment, kind: ReferenceKind | None = None, value: str | None = None) -> RefHit:
    return RefHit(
        target_type=LinkTargetType.SHIPMENT,
        target_id=row.id,
        label=row.ref,
        party_id=row.customer_id,
        active=row.status not in CLOSED_STATUSES,
        kind=kind,
        value=value,
        sales_order_id=row.sales_order_id,
    )


def _order_hit(
    row: SalesOrder, kind: ReferenceKind | None = None, value: str | None = None
) -> RefHit:
    return RefHit(
        target_type=LinkTargetType.SALES_ORDER,
        target_id=row.id,
        label=row.pi_number or row.ref,
        party_id=row.customer_id,
        active=row.status not in CLOSED_ORDER_STATUSES,
        kind=kind,
        value=value,
    )


def _item(p: Product) -> CatalogueItem:
    return CatalogueItem(
        id=p.id,
        sku=p.sku,
        name=p.name,
        hs_code=p.hs_code,
        unit=p.unit,
        category=p.category,
        description=p.description,
        default_packing=p.default_packing,
        origin_country=p.origin_country,
        attributes=dict(p.attributes or {}),
        version=p.version,
    )


def _upper(values: Iterable[str]) -> list[str]:
    return sorted({v.upper() for v in values if v})


class IntakeLookupRepository(BaseRepository[Party]):
    model = Party

    # ------------------------------------------------------------ master data

    async def party(self, party_id: uuid.UUID) -> Party | None:
        stmt = select(Party).where(Party.id == party_id, Party.archived_at.is_(None))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def contact_for_address(self, party_id: uuid.UUID, address: str | None) -> Contact | None:
        if not address:
            return None
        stmt = select(Contact).where(
            Contact.party_id == party_id,
            Contact.archived_at.is_(None),
            (func.lower(Contact.email) == address.lower())
            | (Contact.whatsapp == address)
            | (Contact.phone == address),
        )
        return (await self.db.execute(stmt.limit(1))).scalar_one_or_none()

    async def reachable_contact(self, party_id: uuid.UUID, channel: str) -> Contact | None:
        """The party's primary (else first) live contact with an address on `channel`."""
        column = Contact.email if channel == Channel.EMAIL else Contact.whatsapp
        stmt = (
            select(Contact)
            .where(Contact.party_id == party_id, Contact.archived_at.is_(None), column.is_not(None))
            .order_by(Contact.is_primary.desc(), Contact.created_at, Contact.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def reply_contact(
        self, party_id: uuid.UUID, sender: str | None, channel: str
    ) -> Contact | None:
        """Whom to write to: the sender's own contact record when it has an address on this
        channel, else the party's primary contact on it. Master data only (hard rule 3)."""
        contact = await self.contact_for_address(party_id, sender)
        if contact is not None:
            usable = contact.email if channel == Channel.EMAIL else contact.whatsapp
            if usable:
                return contact
        return await self.reachable_contact(party_id, channel)

    async def catalogue(self) -> list[CatalogueItem]:
        stmt = (
            select(Product)
            .where(Product.archived_at.is_(None))
            .order_by(Product.sku)
            .limit(MAX_CATALOGUE)
        )
        return [_item(p) for p in (await self.db.execute(stmt)).scalars()]

    async def products(self, ids: Sequence[uuid.UUID]) -> list[CatalogueItem]:
        """Live products by id (deleted ones are left out)."""
        if not ids:
            return []
        stmt = (
            select(Product)
            .where(Product.id.in_(list(ids)), Product.archived_at.is_(None))
            .order_by(Product.sku)
        )
        return [_item(p) for p in (await self.db.execute(stmt)).scalars()]

    # ------------------------------------------------------------ link candidates

    async def hits_for_refs(
        self, refs: Sequence[tuple[ReferenceKind, str]]
    ) -> builtins.list[RefHit]:
        by_kind: dict[ReferenceKind, list[str]] = {}
        for kind, value in refs:
            by_kind.setdefault(kind, []).append(value)
        hits: list[RefHit] = []
        if values := _upper(by_kind.get(ReferenceKind.CONTAINER, [])):
            c_stmt = (
                select(Shipment, Container.container_number)
                .join(Container, Container.shipment_id == Shipment.id)
                .where(Container.container_number.in_(values))
                .limit(MAX_HITS_PER_KIND)
            )
            for ship, number in (await self.db.execute(c_stmt)).all():
                hits.append(_ship_hit(ship, ReferenceKind.CONTAINER, number))
        if values := _upper(by_kind.get(ReferenceKind.BOOKING, [])):
            b_stmt = (
                select(Shipment, Booking.booking_number, Booking.booking_request_ref)
                .join(Booking, Booking.shipment_id == Shipment.id)
                .where(
                    or_(
                        func.upper(Booking.booking_number).in_(values),
                        func.upper(Booking.booking_request_ref).in_(values),
                    )
                )
                .limit(MAX_HITS_PER_KIND)
            )
            for ship, number, request_ref in (await self.db.execute(b_stmt)).all():
                matched = (number if number and number.upper() in values else request_ref) or ""
                hits.append(_ship_hit(ship, ReferenceKind.BOOKING, matched.upper()))
        for kind, types in (
            (ReferenceKind.BILL_OF_LADING, BL_TYPES),
            (ReferenceKind.INVOICE, INVOICE_TYPES),
        ):
            if values := _upper(by_kind.get(kind, [])):
                hits += await self._document_hits(kind, values, types)
        internal = _upper(by_kind.get(ReferenceKind.INTERNAL, []))
        po_values = _upper(by_kind.get(ReferenceKind.PURCHASE_ORDER, []))
        invoice_values = _upper(by_kind.get(ReferenceKind.INVOICE, []))
        if internal:
            s_stmt = select(Shipment).where(func.upper(Shipment.ref).in_(internal))
            for shipment in (await self.db.execute(s_stmt.limit(MAX_HITS_PER_KIND))).scalars():
                hits.append(_ship_hit(shipment, ReferenceKind.INTERNAL, shipment.ref.upper()))
            q_stmt = (
                select(SalesOrder, Quotation.ref)
                .join(Quotation, SalesOrder.quotation_id == Quotation.id)
                .where(func.upper(Quotation.ref).in_(internal))
                .limit(MAX_HITS_PER_KIND)
            )
            for order, q_ref in (await self.db.execute(q_stmt)).all():
                hits.append(_order_hit(order, ReferenceKind.INTERNAL, q_ref.upper()))
        order_values = sorted({*internal, *invoice_values})
        if order_values:
            o_stmt = select(SalesOrder).where(
                or_(
                    func.upper(SalesOrder.ref).in_(order_values),
                    func.upper(SalesOrder.pi_number).in_(order_values),
                )
            )
            for order in (await self.db.execute(o_stmt.limit(MAX_HITS_PER_KIND))).scalars():
                matched = order.ref.upper()
                if order.pi_number and order.pi_number.upper() in order_values:
                    matched = order.pi_number.upper()
                kind = ReferenceKind.INTERNAL if matched in internal else ReferenceKind.INVOICE
                hits.append(_order_hit(order, kind, matched))
        if po_values or internal:
            values = sorted({*po_values, *internal})
            cp_stmt = select(SalesOrder).where(
                func.upper(SalesOrder.customer_po_number).in_(values)
            )
            for order in (await self.db.execute(cp_stmt.limit(MAX_HITS_PER_KIND))).scalars():
                assert order.customer_po_number is not None
                hits.append(
                    _order_hit(
                        order, ReferenceKind.PURCHASE_ORDER, order.customer_po_number.upper()
                    )
                )
            po_stmt = (
                select(SalesOrder, PurchaseOrder.ref)
                .join(PurchaseOrder, PurchaseOrder.sales_order_id == SalesOrder.id)
                .where(func.upper(PurchaseOrder.ref).in_(values))
                .limit(MAX_HITS_PER_KIND)
            )
            for order, po_ref in (await self.db.execute(po_stmt)).all():
                hits.append(_order_hit(order, ReferenceKind.INTERNAL, po_ref.upper()))
        return hits

    async def _document_hits(
        self, kind: ReferenceKind, values: list[str], types: Sequence[str]
    ) -> list[RefHit]:
        hits: list[RefHit] = []
        stmt = (
            select(Shipment, Document.doc_number)
            .join(Document, Document.shipment_id == Shipment.id)
            .where(
                Document.document_type_code.in_(list(types)),
                func.upper(Document.doc_number).in_(values),
            )
            .limit(MAX_HITS_PER_KIND)
        )
        for ship, number in (await self.db.execute(stmt)).all():
            hits.append(_ship_hit(ship, kind, (number or "").upper()))
        order_stmt = (
            select(SalesOrder, Document.doc_number)
            .join(Document, Document.sales_order_id == SalesOrder.id)
            .where(
                Document.document_type_code.in_(list(types)),
                func.upper(Document.doc_number).in_(values),
            )
            .limit(MAX_HITS_PER_KIND)
        )
        for order, number in (await self.db.execute(order_stmt)).all():
            hits.append(_order_hit(order, kind, (number or "").upper()))
        return hits

    async def shipments_of_orders(self, order_ids: Sequence[uuid.UUID]) -> list[RefHit]:
        if not order_ids:
            return []
        stmt = (
            select(Shipment)
            .where(Shipment.sales_order_id.in_(list(order_ids)))
            .limit(MAX_HITS_PER_KIND)
        )
        return [_ship_hit(s) for s in (await self.db.execute(stmt)).scalars()]

    async def open_for_party(self, party_id: uuid.UUID) -> list[RefHit]:
        """The party's active shipments and open sales orders (no reference matched)."""
        ships = (
            select(Shipment)
            .where(Shipment.customer_id == party_id, Shipment.status.not_in(CLOSED_STATUSES))
            .order_by(Shipment.created_at.desc())
            .limit(MAX_PARTY_CANDIDATES)
        )
        orders = (
            select(SalesOrder)
            .where(
                SalesOrder.customer_id == party_id,
                SalesOrder.status.not_in(CLOSED_ORDER_STATUSES),
            )
            .order_by(SalesOrder.created_at.desc())
            .limit(MAX_PARTY_CANDIDATES)
        )
        return [_ship_hit(s) for s in (await self.db.execute(ships)).scalars()] + [
            _order_hit(o) for o in (await self.db.execute(orders)).scalars()
        ]

    async def products_on(
        self, targets: Sequence[tuple[LinkTargetType, uuid.UUID]], product_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, int]:
        """How many of `product_ids` appear on each target's lines."""
        if not targets or not product_ids:
            return {}
        ship_ids = [t for k, t in targets if k is LinkTargetType.SHIPMENT]
        order_ids = [t for k, t in targets if k is LinkTargetType.SALES_ORDER]
        out: dict[uuid.UUID, int] = {}
        if ship_ids:
            stmt = (
                select(ShipmentLine.shipment_id, func.count(func.distinct(ShipmentLine.product_id)))
                .where(
                    ShipmentLine.shipment_id.in_(ship_ids),
                    ShipmentLine.product_id.in_(list(product_ids)),
                )
                .group_by(ShipmentLine.shipment_id)
            )
            out.update({sid: int(n) for sid, n in (await self.db.execute(stmt)).all()})
        if order_ids:
            stmt = (
                select(
                    SalesOrderLine.sales_order_id,
                    func.count(func.distinct(SalesOrderLine.product_id)),
                )
                .where(
                    SalesOrderLine.sales_order_id.in_(order_ids),
                    SalesOrderLine.product_id.in_(list(product_ids)),
                )
                .group_by(SalesOrderLine.sales_order_id)
            )
            out.update({oid: int(n) for oid, n in (await self.db.execute(stmt)).all()})
        return out

    # ------------------------------------------------------------ messages

    async def later_inbound(
        self,
        thread_id: uuid.UUID,
        after: datetime,
        *,
        with_attachments: bool,
        sent_after: datetime | None = None,
        candidate_id: uuid.UUID | None = None,
    ) -> Message | None:
        """The first inbound message in the thread created after `after`."""
        conditions = [
            Message.thread_id == thread_id,
            Message.direction == MessageDirection.INBOUND.value,
            Message.created_at > after,
        ]
        # Older mail can arrive during a backfill. Creation order alone is insufficient.
        if sent_after is not None:
            conditions.append(or_(Message.sent_at.is_(None), Message.sent_at >= sent_after))
        if candidate_id is not None:
            conditions.append(Message.id == candidate_id)
        if with_attachments:
            conditions.append(
                select(MessageAttachment.id)
                .where(
                    MessageAttachment.message_id == Message.id,
                    MessageAttachment.thread_id == thread_id,
                    MessageAttachment.risk_reason.is_(None),
                    MessageAttachment.storage_key.is_not(None),
                )
                .exists()
            )
        stmt = select(Message).where(and_(*conditions)).order_by(Message.created_at).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def thread(self, thread_id: uuid.UUID, *, lock: bool = False) -> MessageThread | None:
        stmt = select(MessageThread).where(MessageThread.id == thread_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def message(self, message_id: uuid.UUID) -> Message | None:
        stmt = select(Message).where(Message.id == message_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def thread_messages(self, thread_id: uuid.UUID, *, limit: int = 20) -> list[Message]:
        stmt = (
            select(Message)
            .where(Message.thread_id == thread_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit)
        )
        return list(reversed(list((await self.db.execute(stmt)).scalars())))

    async def attachments_of(self, message_id: uuid.UUID) -> list[MessageAttachment]:
        stmt = (
            select(MessageAttachment)
            .where(MessageAttachment.message_id == message_id)
            .order_by(MessageAttachment.created_at, MessageAttachment.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def requirement_for_message(self, message_id: uuid.UUID) -> Requirement | None:
        stmt = select(Requirement).where(Requirement.source_message_id == message_id).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def requirement_lines(self, requirement_id: uuid.UUID) -> list[RequirementLine]:
        stmt = (
            select(RequirementLine)
            .where(RequirementLine.requirement_id == requirement_id)
            .order_by(RequirementLine.line_no)
        )
        return list((await self.db.execute(stmt)).scalars())

    # ------------------------------------------------------------ customer history

    async def exposure(self, party_id: uuid.UUID) -> list[ExposureRow]:
        """Open (confirmed, not closed) sales order value per currency."""
        stmt = (
            select(SalesOrder.currency, func.sum(SalesOrder.total_amount), func.count())
            .where(
                SalesOrder.customer_id == party_id,
                SalesOrder.status.in_(EXPOSURE_STATUSES),
                SalesOrder.total_amount.is_not(None),
            )
            .group_by(SalesOrder.currency)
            .order_by(SalesOrder.currency)
        )
        return [
            ExposureRow(currency=c, amount=Decimal(a or 0), orders=int(n))
            for c, a, n in (await self.db.execute(stmt)).all()
        ]

    async def order_habits(self, party_id: uuid.UUID, *, limit: int = 20) -> list[OrderHabit]:
        stmt = (
            select(SalesOrder.incoterm, SalesOrder.payment_method, SalesOrder.currency)
            .where(
                SalesOrder.customer_id == party_id,
                SalesOrder.status.not_in((SalesOrderStatus.CANCELLED.value,)),
            )
            .order_by(SalesOrder.created_at.desc())
            .limit(limit)
        )
        return [
            OrderHabit(incoterm=i, payment_method=p, currency=c)
            for i, p, c in (await self.db.execute(stmt)).all()
        ]

    async def shipment_payment_days(self, party_id: uuid.UUID, *, limit: int = 20) -> list[int]:
        stmt = (
            select(Shipment.payment_terms_days)
            .where(Shipment.customer_id == party_id, Shipment.payment_terms_days.is_not(None))
            .order_by(Shipment.created_at.desc())
            .limit(limit)
        )
        return [int(d) for d in (await self.db.execute(stmt)).scalars() if d is not None]


@dataclass
class IntakeRepositories:
    """Everything the intake workflow's write step touches, on one tenant session."""

    db: AsyncSession

    @cached_property
    def analyses(self) -> MessageAnalysisRepository:
        return MessageAnalysisRepository(self.db)

    @cached_property
    def commitments(self) -> CommitmentRepository:
        return CommitmentRepository(self.db)

    @cached_property
    def requirement_analyses(self) -> RequirementAnalysisRepository:
        return RequirementAnalysisRepository(self.db)

    @cached_property
    def lookup(self) -> IntakeLookupRepository:
        return IntakeLookupRepository(self.db)
