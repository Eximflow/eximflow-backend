"""Documents, pages, fields, evidence and corrections (tenant-scoped through RLS), and the global
document type catalogue and canonical field registry (read-only for the app)."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import and_, delete, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.document_constants import RenderStatus
from app.core.tenancy import TenantContext
from app.db.session import SessionMaker, tenant_session
from app.models.document import (
    CanonicalField,
    Document,
    DocumentField,
    DocumentPage,
    DocumentType,
    FieldCorrection,
    FieldEvidence,
)
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.approval import FeedbackRepository
from app.repositories.base import BaseRepository
from app.repositories.cost_documents import cost_bearing

# ---------------------------------------------------------------- global registry


class DocumentTypeRepository(BaseRepository[DocumentType]):
    model = DocumentType

    async def get_by_code(self, code: str) -> DocumentType | None:
        return await self.db.get(DocumentType, code)

    async def list_active(self) -> builtins.list[DocumentType]:
        stmt = (
            select(DocumentType)
            .where(DocumentType.is_active.is_(True))
            .order_by(DocumentType.sort_order, DocumentType.code)
        )
        return list((await self.db.execute(stmt)).scalars())


class CanonicalFieldRepository(BaseRepository[CanonicalField]):
    model = CanonicalField

    async def get_by_key(self, key: str) -> CanonicalField | None:
        return await self.db.get(CanonicalField, key)

    async def all(self) -> builtins.list[CanonicalField]:
        stmt = select(CanonicalField).order_by(CanonicalField.sort_order, CanonicalField.key)
        return list((await self.db.execute(stmt)).scalars())

    async def by_keys(self, keys: Iterable[str]) -> dict[str, CanonicalField]:
        wanted = set(keys)
        if not wanted:
            return {}
        stmt = select(CanonicalField).where(CanonicalField.key.in_(wanted))
        return {f.key: f for f in (await self.db.execute(stmt)).scalars()}


# ---------------------------------------------------------------- documents

SUBJECT_COLUMNS = {
    "shipment": Document.shipment_id,
    "sales_order": Document.sales_order_id,
    "purchase_order": Document.purchase_order_id,
    "quotation": Document.quotation_id,
}


class DocumentRepository(BaseRepository[Document]):
    model = Document

    async def get_doc(self, document_id: uuid.UUID, *, lock: bool = False) -> Document | None:
        stmt = select(Document).where(Document.id == document_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lock_key(self, key: str) -> None:
        """Serialise writers of one (subject, type) or one file for the rest of the transaction.
        Hashed with the tenant's id so tenants never wait on each other."""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
        )

    async def current_for_subject(
        self, *, subject: str, subject_id: uuid.UUID, type_code: str
    ) -> Document | None:
        column = SUBJECT_COLUMNS[subject]
        stmt = (
            select(Document)
            .where(
                column == subject_id,
                Document.document_type_code == type_code,
                Document.is_current.is_(True),
            )
            .order_by(Document.created_at.desc(), Document.id.desc())
            .limit(1)
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def current_attachment(
        self,
        *,
        subject: str,
        subject_id: uuid.UUID,
        type_code: str,
        message_id: uuid.UUID,
        sha256: str,
    ) -> Document | None:
        """Match a saved file from the same inbound message on the same trade record."""
        stmt = (
            select(Document)
            .where(
                SUBJECT_COLUMNS[subject] == subject_id,
                Document.document_type_code == type_code,
                Document.received_via_message_id == message_id,
                Document.sha256 == sha256,
                Document.is_current.is_(True),
                Document.archived_at.is_(None),
            )
            .order_by(Document.created_at, Document.id)
            .limit(1)
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def current_unattached(self, *, type_code: str, sha256: str) -> Document | None:
        stmt = (
            select(Document)
            .where(
                Document.shipment_id.is_(None),
                Document.sales_order_id.is_(None),
                Document.purchase_order_id.is_(None),
                Document.document_type_code == type_code,
                Document.sha256 == sha256,
                Document.is_current.is_(True),
            )
            .order_by(Document.created_at, Document.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def sha_exists(self, sha256: str) -> bool:
        stmt = select(func.count()).select_from(Document).where(Document.sha256 == sha256)
        return (await self.db.execute(stmt)).scalar_one() > 0

    async def rendered_with_sha(self, sha256: str, *, exclude: uuid.UUID) -> Document | None:
        """Another document with the same bytes whose pages are already rendered."""
        stmt = (
            select(Document)
            .where(
                Document.sha256 == sha256,
                Document.id != exclude,
                Document.render_status == RenderStatus.READY.value,
            )
            .order_by(Document.created_at, Document.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def versions(self, lineage_id: uuid.UUID) -> builtins.list[Document]:
        stmt = (
            select(Document)
            .where(Document.lineage_id == lineage_id)
            .order_by(Document.version.desc())
        )
        return list((await self.db.execute(stmt)).scalars())

    async def search(
        self,
        *,
        shipment_id: uuid.UUID | None,
        sales_order_id: uuid.UUID | None,
        purchase_order_id: uuid.UUID | None,
        type_code: str | None,
        status: str | None,
        include_superseded: bool,
        cursor: str | None,
        limit: int | None,
        include_archived: bool = False,
        hide_cost: bool = False,
        hide_types: Sequence[str] = (),  # --- #258
    ) -> tuple[builtins.list[Document], str | None]:
        stmt = select(Document)
        if hide_types:
            stmt = stmt.where(Document.document_type_code.notin_(list(hide_types)))
        if hide_cost:
            # Supplier-cost documents stay out for roles that may not see costs (ADR 0025).
            stmt = stmt.where(~cost_bearing())
        if not include_archived:
            stmt = stmt.where(Document.archived_at.is_(None))
        if shipment_id is not None:
            stmt = stmt.where(Document.shipment_id == shipment_id)
        if sales_order_id is not None:
            stmt = stmt.where(Document.sales_order_id == sales_order_id)
        if purchase_order_id is not None:
            stmt = stmt.where(Document.purchase_order_id == purchase_order_id)
        if type_code is not None:
            stmt = stmt.where(Document.document_type_code == type_code)
        if status is not None:
            stmt = stmt.where(Document.status == status)
        if not include_superseded:
            # An archived document has no current version: show its latest one instead.
            newer = aliased(Document)
            latest_archived = and_(
                Document.archived_at.is_not(None),
                ~exists().where(
                    newer.lineage_id == Document.lineage_id, newer.version > Document.version
                ),
            )
            stmt = stmt.where(
                or_(Document.is_current.is_(True), latest_archived)
                if include_archived
                else Document.is_current.is_(True)
            )
        return await self.page(
            stmt,
            sort=[Document.created_at, Document.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )


class DocumentPageRepository(BaseRepository[DocumentPage]):
    model = DocumentPage

    async def for_document(self, document_id: uuid.UUID) -> builtins.list[DocumentPage]:
        stmt = (
            select(DocumentPage)
            .where(DocumentPage.document_id == document_id)
            .order_by(DocumentPage.page_number)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_page(self, document_id: uuid.UUID, page_number: int) -> DocumentPage | None:
        stmt = select(DocumentPage).where(
            DocumentPage.document_id == document_id, DocumentPage.page_number == page_number
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def replace(self, document_id: uuid.UUID, pages: Sequence[DocumentPage]) -> None:
        await self.db.execute(delete(DocumentPage).where(DocumentPage.document_id == document_id))
        self.db.add_all(pages)
        await self.db.flush()


class DocumentFieldRepository(BaseRepository[DocumentField]):
    model = DocumentField

    async def for_document(self, document_id: uuid.UUID) -> builtins.list[DocumentField]:
        stmt = (
            select(DocumentField)
            .where(DocumentField.document_id == document_id)
            .order_by(DocumentField.field_key, DocumentField.row_index.nulls_first())
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_field(
        self,
        document_id: uuid.UUID,
        field_key: str,
        row_index: int | None,
        *,
        lock: bool = False,
    ) -> DocumentField | None:
        row = (
            DocumentField.row_index.is_(None)
            if row_index is None
            else DocumentField.row_index == row_index
        )
        stmt = select(DocumentField).where(
            DocumentField.document_id == document_id, DocumentField.field_key == field_key, row
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()


class FieldEvidenceRepository(BaseRepository[FieldEvidence]):
    model = FieldEvidence

    async def for_fields(
        self, field_ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[FieldEvidence]]:
        ids = list(field_ids)
        out: dict[uuid.UUID, builtins.list[FieldEvidence]] = {i: [] for i in ids}
        if not ids:
            return out
        stmt = (
            select(FieldEvidence)
            .where(FieldEvidence.document_field_id.in_(ids))
            .order_by(FieldEvidence.page_number, FieldEvidence.created_at, FieldEvidence.id)
        )
        for evidence in (await self.db.execute(stmt)).scalars():
            out[evidence.document_field_id].append(evidence)
        return out

    async def delete_for_field(self, field_id: uuid.UUID) -> None:
        await self.db.execute(
            delete(FieldEvidence).where(FieldEvidence.document_field_id == field_id)
        )


class FieldCorrectionRepository(BaseRepository[FieldCorrection]):
    model = FieldCorrection

    async def for_document(self, document_id: uuid.UUID) -> builtins.list[FieldCorrection]:
        stmt = (
            select(FieldCorrection)
            .where(FieldCorrection.document_id == document_id)
            .order_by(FieldCorrection.created_at, FieldCorrection.id)
        )
        return list((await self.db.execute(stmt)).scalars())


# ---------------------------------------------------------------- assembly


@dataclass(frozen=True, slots=True)
class DocumentRepositories:
    types: DocumentTypeRepository
    fields_registry: CanonicalFieldRepository
    documents: DocumentRepository
    pages: DocumentPageRepository
    fields: DocumentFieldRepository
    evidence: FieldEvidenceRepository
    corrections: FieldCorrectionRepository
    audit: AuditRepository
    events: EventRepository
    # The general learning table: every field correction is mirrored there (ADR 0042).
    feedback: FeedbackRepository

    @classmethod
    def for_session(cls, db: AsyncSession) -> DocumentRepositories:
        return cls(
            types=DocumentTypeRepository(db),
            fields_registry=CanonicalFieldRepository(db),
            documents=DocumentRepository(db),
            pages=DocumentPageRepository(db),
            fields=DocumentFieldRepository(db),
            evidence=FieldEvidenceRepository(db),
            corrections=FieldCorrectionRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
            feedback=FeedbackRepository(db),
        )


type DocumentScope = Callable[[TenantContext], AbstractAsyncContextManager[DocumentRepositories]]


def document_scope(sessions: SessionMaker) -> DocumentScope:
    """Short tenant transactions for background work (rendering), one per `async with`."""

    @asynccontextmanager
    async def scope(ctx: TenantContext) -> AsyncIterator[DocumentRepositories]:
        async with tenant_session(ctx, sessions) as session:
            yield DocumentRepositories.for_session(session)

    return scope
