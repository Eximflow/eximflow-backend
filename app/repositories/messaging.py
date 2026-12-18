"""Messages from records, their templates and merge values, and the communication log
(ADRs 0096, 0097). Tenant-scoped through RLS; recipients are always rows of `contacts`."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.compose_constants import reissuable
from app.core.integration_constants import MessageDirection, ThreadChannel
from app.core.subjects import SubjectType
from app.models.compose import GeneratedDocument
from app.models.document import Document
from app.models.document_set import DocumentSet, DocumentSetItem
from app.models.letter_of_credit import LetterOfCredit
from app.models.message import Message, MessageThread
from app.models.messaging import MessageTemplate, OutboundMessage
from app.models.orders import Quotation, SalesOrder
from app.models.outbox import OutboxItem
from app.models.party import Contact, Party
from app.models.payments import Invoice
from app.models.shipment import Booking, Container, Shipment
from app.repositories.base import BaseRepository

# ---------------------------------------------------------------- templates


class MessageTemplateRepository(BaseRepository[MessageTemplate]):
    model = MessageTemplate

    async def get_live(
        self, template_id: uuid.UUID, *, lock: bool = False
    ) -> MessageTemplate | None:
        stmt = select(MessageTemplate).where(MessageTemplate.id == template_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def name_taken(self, name: str, *, exclude: uuid.UUID | None = None) -> bool:
        stmt = select(MessageTemplate.id).where(
            func.lower(MessageTemplate.name) == name.lower(),
            MessageTemplate.archived_at.is_(None),
        )
        if exclude is not None:
            stmt = stmt.where(MessageTemplate.id != exclude)
        return (await self.db.execute(stmt.limit(1))).scalar_one_or_none() is not None

    async def search(
        self,
        *,
        purpose: str | None,
        channel: str | None,
        subject_type: str | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[MessageTemplate], str | None]:
        stmt: Select[MessageTemplate] = select(MessageTemplate)
        if not include_archived:
            stmt = stmt.where(MessageTemplate.archived_at.is_(None))
        if purpose:
            stmt = stmt.where(MessageTemplate.purpose == purpose)
        if channel:
            stmt = stmt.where(MessageTemplate.channel == channel)
        if subject_type:
            stmt = stmt.where(
                or_(
                    MessageTemplate.subject_type == subject_type,
                    MessageTemplate.subject_type.is_(None),
                )
            )
        return await self.page(
            stmt, sort=[MessageTemplate.name, MessageTemplate.id], cursor=cursor, limit=limit
        )


# ---------------------------------------------------------------- sent messages


@dataclass(frozen=True)
class SentRow:
    message: OutboundMessage
    outbox_status: str
    not_before: datetime | None
    sent_at: datetime | None
    last_error: str | None


@dataclass(frozen=True)
class ReceivedRow:
    message: Message
    thread: MessageThread


class OutboundMessageRepository(BaseRepository[OutboundMessage]):
    model = OutboundMessage

    async def pending_lc(
        self, lc_id: uuid.UUID, party_id: uuid.UUID, channel: str
    ) -> builtins.list[OutboundMessage]:
        from app.core.constants import OutboxStatus
        from app.models.letter_of_credit import LetterOfCredit

        await self.db.execute(
            select(LetterOfCredit.id).where(LetterOfCredit.id == lc_id).with_for_update()
        )
        stmt = (
            select(OutboundMessage)
            .join(OutboxItem, OutboxItem.id == OutboundMessage.outbox_item_id)
            .where(
                OutboundMessage.subject_type == "letter_of_credit",
                OutboundMessage.subject_id == lc_id,
                OutboundMessage.party_id == party_id,
                OutboundMessage.channel == channel,
                OutboxItem.status.in_([OutboxStatus.PENDING.value, OutboxStatus.DISPATCHING.value]),
            )
            .order_by(OutboundMessage.created_at.desc(), OutboundMessage.id.desc())
        )
        return list((await self.db.execute(stmt)).scalars())

    def _sent(
        self,
    ) -> Select[OutboundMessage, str, datetime | None, datetime | None, str | None]:
        return select(
            OutboundMessage,
            OutboxItem.status,
            OutboxItem.not_before,
            OutboxItem.sent_at,
            OutboxItem.last_error,
        ).join(OutboxItem, OutboxItem.id == OutboundMessage.outbox_item_id)

    async def get_row(self, message_id: uuid.UUID) -> SentRow | None:
        row = (
            await self.db.execute(self._sent().where(OutboundMessage.id == message_id))
        ).one_or_none()
        return SentRow(row[0], row[1], row[2], row[3], row[4]) if row is not None else None

    async def by_outbox_item(self, outbox_item_id: uuid.UUID) -> OutboundMessage | None:
        stmt = select(OutboundMessage).where(OutboundMessage.outbox_item_id == outbox_item_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def sent_for(
        self,
        where: ColumnElement[bool],
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> builtins.list[SentRow]:
        stmt = self._sent().where(where)
        if after is not None:
            stmt = stmt.where(
                tuple_(OutboundMessage.created_at, OutboundMessage.id) < tuple_(*after)
            )
        stmt = stmt.order_by(OutboundMessage.created_at.desc(), OutboundMessage.id.desc()).limit(
            limit
        )
        return [SentRow(r[0], r[1], r[2], r[3], r[4]) for r in (await self.db.execute(stmt)).all()]

    async def received_for(
        self,
        threads: ColumnElement[bool],
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> builtins.list[ReceivedRow]:
        at = func.coalesce(Message.sent_at, Message.created_at)
        stmt = (
            select(Message, MessageThread)
            .join(MessageThread, MessageThread.id == Message.thread_id)
            .where(threads, Message.direction == MessageDirection.INBOUND.value)
        )
        if after is not None:
            stmt = stmt.where(tuple_(at, Message.id) < tuple_(*after))
        stmt = stmt.order_by(at.desc(), Message.id.desc()).limit(limit)
        return [ReceivedRow(m, t) for m, t in (await self.db.execute(stmt)).all()]

    async def contact_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Names of these contacts (archived ones too: the log shows who it went to)."""
        if not ids:
            return {}
        stmt = select(Contact.id, Contact.name).where(Contact.id.in_(list(set(ids))))
        return {i: n for i, n in (await self.db.execute(stmt)).all()}

    async def last_whatsapp_from(self, number: str) -> datetime | None:
        """When this number last wrote to us on WhatsApp (the 24-hour window, ADR 0096)."""
        stmt = select(func.max(func.coalesce(Message.sent_at, Message.created_at))).where(
            Message.channel == ThreadChannel.WHATSAPP.value,
            Message.direction == MessageDirection.INBOUND.value,
            or_(Message.from_address == number, Message.from_address == number.lstrip("+")),
            Message.is_forwarded.is_(False),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def inbound_texts(
        self, thread_id: uuid.UUID, *, limit: int = 3
    ) -> builtins.list[Message]:
        stmt = (
            select(Message)
            .where(
                Message.thread_id == thread_id,
                Message.direction == MessageDirection.INBOUND.value,
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())


# --- #681 reissue (ADR 0711)
async def out_of_date_documents(
    db: AsyncSession, document_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Of these documents, those whose generated document is out of date now; a merged
    document-set file counts, with its out-of-date items, when any of its items is. Out of date is
    what a reissue acts on (`reissuable`, #1045): drafts and superseded versions never count."""
    if not document_ids:
        return set()
    own = (
        select(
            GeneratedDocument.document_id,
            GeneratedDocument.out_of_date,
            GeneratedDocument.status,
            Document.is_current,
        )
        .join(Document, Document.id == GeneratedDocument.document_id)
        .where(GeneratedDocument.document_id.in_(document_ids), GeneratedDocument.out_of_date)
    )
    flagged: set[uuid.UUID] = {
        doc_id
        for doc_id, flag, status, current in (await db.execute(own)).all()
        if reissuable(out_of_date=bool(flag), status=status, is_current=bool(current))
    }
    stmt = (
        select(
            DocumentSet.merged_document_id,
            GeneratedDocument.document_id,
            GeneratedDocument.out_of_date,
            GeneratedDocument.status,
            Document.is_current,
        )
        .join(DocumentSetItem, DocumentSetItem.set_id == DocumentSet.id)
        .join(GeneratedDocument, GeneratedDocument.document_id == DocumentSetItem.document_id)
        .join(Document, Document.id == GeneratedDocument.document_id)
        .where(DocumentSet.merged_document_id.in_(document_ids), GeneratedDocument.out_of_date)
    )
    for merged_id, item_id, flag, status, current in (await db.execute(stmt)).all():
        if merged_id is not None and reissuable(
            out_of_date=bool(flag), status=status, is_current=bool(current)
        ):
            flagged.update((merged_id, item_id))
    return flagged


async def generated_document_ids(
    db: AsyncSession, document_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Of these documents, those that are a generated document or a merged document-set file."""
    if not document_ids:
        return set()
    found: set[uuid.UUID] = set(
        (
            await db.execute(
                select(GeneratedDocument.document_id).where(
                    GeneratedDocument.document_id.in_(document_ids)
                )
            )
        ).scalars()
    )
    merged = select(DocumentSet.merged_document_id).where(
        DocumentSet.merged_document_id.in_(document_ids)
    )
    found.update(i for i in (await db.execute(merged)).scalars() if i is not None)
    return found


# --- end #681 reissue


def thread_filter(subject_type: SubjectType, subject_id: uuid.UUID) -> ColumnElement[bool] | None:
    """Conversations that belong to a record (the inbox links them, ADR 0035)."""
    column = {
        SubjectType.SHIPMENT: MessageThread.shipment_id,
        SubjectType.SALES_ORDER: MessageThread.order_id,
        SubjectType.PARTY: MessageThread.party_id,
        SubjectType.MESSAGE_THREAD: MessageThread.id,
    }.get(subject_type)
    return column == subject_id if column is not None else None


def sent_filter(subject_type: SubjectType, subject_id: uuid.UUID) -> ColumnElement[bool]:
    """Messages sent from the record, to it (a party), or in one of its conversations."""
    own = and_(
        OutboundMessage.subject_type == subject_type.value,
        OutboundMessage.subject_id == subject_id,
    )
    parts: list[ColumnElement[bool]] = [own]
    if subject_type is SubjectType.PARTY:
        parts.append(OutboundMessage.party_id == subject_id)
    threads = thread_filter(subject_type, subject_id)
    if threads is not None and subject_type is not SubjectType.MESSAGE_THREAD:
        parts.append(OutboundMessage.thread_id.in_(select(MessageThread.id).where(threads)))
    if subject_type is SubjectType.MESSAGE_THREAD:
        parts.append(OutboundMessage.thread_id == subject_id)
    return or_(*parts)


# ---------------------------------------------------------------- merge values


class MergeRepository:
    """Master-data values a message template may print, per record (never message text)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def party(self, party_id: uuid.UUID | None) -> Party | None:
        if party_id is None:
            return None
        return (
            await self.db.execute(select(Party).where(Party.id == party_id))
        ).scalar_one_or_none()

    async def contact(self, contact_id: uuid.UUID) -> Contact | None:
        stmt = select(Contact).where(Contact.id == contact_id, Contact.archived_at.is_(None))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def shipment(self, shipment_id: uuid.UUID | None) -> Shipment | None:
        if shipment_id is None:
            return None
        stmt = select(Shipment).where(Shipment.id == shipment_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def current_booking(self, shipment_id: uuid.UUID) -> Booking | None:
        stmt = (
            select(Booking)
            .where(Booking.shipment_id == shipment_id, Booking.is_current.is_(True))
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def container_numbers(self, shipment_id: uuid.UUID) -> builtins.list[str]:
        stmt = (
            select(Container.container_number)
            .where(Container.shipment_id == shipment_id, Container.container_number.is_not(None))
            .order_by(Container.container_number)
        )
        return [str(n) for n in (await self.db.execute(stmt)).scalars() if n]

    async def bl_number(self, shipment_id: uuid.UUID) -> str | None:
        stmt = (
            select(Document.doc_number)
            .where(
                Document.shipment_id == shipment_id,
                Document.document_type_code == "BL",
                Document.is_current.is_(True),
                Document.doc_number.is_not(None),
            )
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def sales_order(self, order_id: uuid.UUID | None) -> SalesOrder | None:
        if order_id is None:
            return None
        stmt = select(SalesOrder).where(SalesOrder.id == order_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def quotation(self, quotation_id: uuid.UUID) -> Quotation | None:
        stmt = select(Quotation).where(Quotation.id == quotation_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def invoice(self, invoice_id: uuid.UUID) -> Invoice | None:
        stmt = select(Invoice).where(Invoice.id == invoice_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def letter_of_credit(self, lc_id: uuid.UUID | None) -> LetterOfCredit | None:
        if lc_id is None:
            return None
        stmt = select(LetterOfCredit).where(LetterOfCredit.id == lc_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def document(self, document_id: uuid.UUID) -> Document | None:
        stmt = select(Document).where(Document.id == document_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def thread(self, thread_id: uuid.UUID) -> MessageThread | None:
        stmt = select(MessageThread).where(MessageThread.id == thread_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def generated_date(self, document_id: uuid.UUID) -> str | None:
        stmt = select(GeneratedDocument.doc_date).where(
            GeneratedDocument.document_id == document_id
        )
        value = (await self.db.execute(stmt)).scalar_one_or_none()
        return value.isoformat() if value else None
