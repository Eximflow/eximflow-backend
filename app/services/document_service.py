"""Document storage, versions and reads (ADR 0030).

- Files are content-addressed: stored once per tenant under `documents/sha256/<aa>/<sha256>`.
- Uploading the file that is already the current document for the same subject and type (or the
  same unattached file of the same type) returns that document: nothing new is stored.
- Otherwise a new row is written. If a current document already exists for the same subject and
  type (or `replaces_document_id` names one), the new row is its next version and the old one
  stops being current. The subject is the shipment, else the sales order, else the purchase
  order. Uploads of type OTHER never supersede anything automatically.
- Writers of one (subject, type) are serialised with a transaction-scoped advisory lock.
- Rendering is queued in the same request (`ingest` queue); the task waits for this transaction
  to become visible, so a rolled-back upload renders nothing.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from app.clients.queue.base import TaskQueue
from app.clients.scanning.base import VirusScanner
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.compose_constants import ComposeDocType
from app.core.constants import AuditAction, TaskQueueName
from app.core.copy import stored_only_uploads as _stored_only_copy  # noqa: F401  (#812 keys)
from app.core.document_constants import (
    OTHER_DOCUMENT_TYPE,
    DocumentSource,
    DocumentStatus,
    RenderStatus,
)
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    FileRejectedError,
    NotFoundError,
    PayloadTooLargeError,
    UnsupportedMediaTypeError,
    ValidationFailedError,
)
from app.core.files import (
    STORED_ONLY_MIME_TYPES,
    safe_filename,
    sha256_hex,
    sniff_mime,
    sniff_stored_mime,
)
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.tenancy import TenantContext
from app.models.document import Document, DocumentType
from app.repositories.cost_documents import CostDocumentRepository
from app.repositories.document import DocumentRepositories
from app.schemas.document import (
    CanonicalFieldRead,
    DocumentDetail,
    DocumentPageRead,
    DocumentRead,
    DocumentReview,
    DocumentTypeRead,
    DocumentUploadMeta,
    DocumentUploadResult,
    DocumentVersionRef,
    GeneratedFile,
    SignedUrlRead,
    UploadedFile,
)
from app.schemas.pagination import Page
from app.services.cost_visibility import ensure_document_visible
from app.services.document_guards import ensure_writable

log = get_logger("documents")

SUBJECT = "document"
RENDER_TASK = "eximflow.documents.render"
_EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/tiff": ".tif",
    "image/heic": ".heic",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.ms-outlook": ".msg",
    "message/rfc822": ".eml",
}


BANK_STATEMENT_TYPE = "BANK_STATEMENT"  # --- #258


@dataclass(frozen=True, slots=True)
class DocumentSettings:
    max_bytes: int
    signed_url_ttl: timedelta
    api_prefix: str = "/api/v1"


def object_key(sha256: str) -> str:
    return f"documents/sha256/{sha256[:2]}/{sha256}"


def _subject(meta: DocumentUploadMeta) -> tuple[str, uuid.UUID] | None:
    for name, value in (
        ("shipment", meta.shipment_id),
        ("sales_order", meta.sales_order_id),
        ("purchase_order", meta.purchase_order_id),
    ):
        if value is not None:
            return name, value
    return None


class ShipmentFactsHook(Protocol):
    """Tells the shipment coordinator its documents changed, so it derives the documents track
    (ADR 0071). Optional: without it the track follows on the shipment's next change."""

    async def facts_changed(self, shipment_id: uuid.UUID | None) -> None: ...


class DocumentService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: DocumentRepositories,
        storage: ObjectStorage,
        scanner: VirusScanner,
        queue: TaskQueue,
        settings: DocumentSettings,
        *,
        shipment_facts: ShipmentFactsHook | None = None,
        costs_visible: bool = True,
        # --- #258 bank statement files are read only by roles that may read finance records
        finance_visible: bool = True,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._storage = storage
        self._scanner = scanner
        self._queue = queue
        self._settings = settings
        self._shipment_facts = shipment_facts
        # Documents that show supplier costs are hidden from roles that may not see costs.
        self._costs_visible = costs_visible
        self._finance_visible = finance_visible

    async def shipment_facts_changed(self, shipment_id: uuid.UUID | None) -> None:
        """Tell the shipment its documents changed (a document finalised elsewhere)."""
        await self._shipment_changed(shipment_id)

    async def _shipment_changed(self, shipment_id: uuid.UUID | None) -> None:
        if self._shipment_facts is not None and shipment_id is not None:
            await self._shipment_facts.facts_changed(shipment_id)

    # ---------------------------------------------------------------- registry

    async def list_types(self) -> list[DocumentTypeRead]:
        return [DocumentTypeRead.model_validate(t) for t in await self._r.types.list_active()]

    async def list_canonical_fields(self) -> list[CanonicalFieldRead]:
        return [CanonicalFieldRead.model_validate(f) for f in await self._r.fields_registry.all()]

    # ---------------------------------------------------------------- upload

    async def upload(
        self, meta: DocumentUploadMeta, file: UploadedFile, *, renderable_only: bool = False
    ) -> DocumentUploadResult:
        data = file.data
        if not data:
            raise BadRequestError(copy.DOCUMENTS["empty_file"])
        if len(data) > self._settings.max_bytes:
            raise PayloadTooLargeError(
                copy.DOCUMENTS["too_large"].format(limit_mb=self._settings.max_bytes // 2**20)
            )
        mime = (
            sniff_mime(data)
            if renderable_only
            else await asyncio.to_thread(sniff_stored_mime, data)
        )
        if mime is None:
            key = "unsupported_type" if renderable_only else "unsupported_upload_type"
            raise UnsupportedMediaTypeError(
                copy.DOCUMENTS[key],
                context={"declared": file.content_type},
            )
        stored_only = mime in STORED_ONLY_MIME_TYPES
        filename = safe_filename(file.filename, fallback="document" + _EXTENSIONS[mime])
        sha = sha256_hex(data)
        scan = await self._scanner.scan(data, filename)
        if not scan.clean:
            log.warning(
                "upload_blocked_by_scan",
                tenant_id=str(self._ctx.tenant_id),
                sha256=sha,
                signature=scan.signature,
            )
            raise FileRejectedError(copy.DOCUMENTS["rejected"])

        previous, existing = await self._find_lineage(meta, sha)
        if existing is not None:
            return DocumentUploadResult(
                document=DocumentRead.model_validate(existing), created=False
            )
        type_code = previous.document_type_code if previous else await self._type_code(meta)

        key = object_key(sha)
        if not await self._r.documents.sha_exists(sha):
            await self._storage.put(self._ctx, key, data, mime)

        doc_id = new_id()
        if previous is not None:
            previous.is_current = False
            previous.updated_by = self._ctx.actor_id
            await self._r.documents.flush()
        received = meta.source is DocumentSource.RECEIVED
        doc = await self._r.documents.add(
            Document(
                id=doc_id,
                tenant_id=self._ctx.tenant_id,
                lineage_id=previous.lineage_id if previous else doc_id,
                version=previous.version + 1 if previous else 1,
                is_current=True,
                supersedes_id=previous.id if previous else None,
                document_type_code=type_code,
                source=meta.source.value,
                status=(DocumentStatus.IN_REVIEW if received else DocumentStatus.DRAFT).value,
                shipment_id=previous.shipment_id if previous else meta.shipment_id,
                sales_order_id=previous.sales_order_id if previous else meta.sales_order_id,
                purchase_order_id=previous.purchase_order_id
                if previous
                else meta.purchase_order_id,
                doc_number=meta.doc_number or None,
                issued_on=meta.issued_on,
                received_at=clock.now() if received else None,
                received_via_message_id=meta.received_via_message_id,
                storage_key=key,
                sha256=sha,
                mime_type=mime,
                size_bytes=len(data),
                original_filename=filename,
                render_status=(RenderStatus.FAILED if stored_only else RenderStatus.PENDING).value,
                render_error=copy.DOCUMENTS["no_preview"] if stored_only else None,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._r.documents.refresh(doc)
        read = DocumentRead.model_validate(doc)
        summary = (
            copy.DOCUMENTS["uploaded_version"].format(version=doc.version, name=filename)
            if previous
            else copy.DOCUMENTS["uploaded"].format(name=filename)
        )
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=doc.id,
            summary=summary[:500],
            changes={"supersedes_id": {"from": None, "to": str(previous.id)}} if previous else None,
        )
        await self._r.events.append(
            self._ctx,
            type="document.version_added" if previous else "document.uploaded",
            subject_type=SUBJECT,
            subject_id=doc.id,
            payload={
                "document_type_code": type_code,
                "version": doc.version,
                "lineage_id": str(doc.lineage_id),
                "shipment_id": str(doc.shipment_id) if doc.shipment_id else None,
            },
        )
        if not stored_only:
            await self._enqueue_render(doc.id)
        await self._shipment_changed(doc.shipment_id)
        return DocumentUploadResult(document=read, created=True)

    async def store_bank_statement(self, data: GeneratedFile) -> DocumentUploadResult:
        """Keep the bank's statement file (CSV, MT940 or CAMT.053: types `upload` does not take)
        as a `BANK_STATEMENT` document (#258). It is scanned like an upload; reading it needs
        finance access (404 otherwise)."""
        scan = await self._scanner.scan(data.data, data.filename)
        if not scan.clean:
            log.warning(
                "upload_blocked_by_scan",
                tenant_id=str(self._ctx.tenant_id),
                sha256=sha256_hex(data.data),
                signature=scan.signature,
            )
            raise FileRejectedError(copy.DOCUMENTS["rejected"])
        return await self.store_generated(data)

    async def store_generated(self, data: GeneratedFile) -> DocumentUploadResult:
        """Store a document EximFlow drafted from master data (ADR 0052): `source=generated`,
        status `draft`, versioned per subject and type like uploads. The same bytes as the current
        version return that version (nothing stored)."""
        if not data.data:
            raise BadRequestError(copy.DOCUMENTS["empty_file"])
        tenant = self._ctx.tenant_id
        subject, subject_id = next(
            (
                (name, value)
                for name, value in (
                    ("shipment", data.shipment_id),
                    ("sales_order", data.sales_order_id),
                    ("quotation", data.quotation_id),
                    ("purchase_order", data.purchase_order_id),
                )
                if value is not None
            ),
            ("sales_order", None),
        )
        # A document with a lineage of its own (a container's VGM, an inspection's certificate of
        # analysis) needs no trade subject: its lineage is its identity.
        if subject_id is None and not data.own_lineage:
            raise BadRequestError(copy.COMPOSE["subject_required"])
        code = data.document_type_code
        if data.own_lineage:
            previous = await self._lineage_current(data)
        else:
            assert subject_id is not None
            await self._r.documents.lock_key(f"{tenant}:{subject}:{subject_id}:{code}")
            previous = await self._r.documents.current_for_subject(
                subject=subject, subject_id=subject_id, type_code=code
            )
        sha = sha256_hex(data.data)
        if previous is not None and previous.sha256 == sha:
            return DocumentUploadResult(
                document=DocumentRead.model_validate(previous), created=False
            )
        key = object_key(sha)
        if not await self._r.documents.sha_exists(sha):
            await self._storage.put(self._ctx, key, data.data, data.mime_type)
        doc_id = new_id()
        if previous is not None:
            previous.is_current = False
            previous.updated_by = self._ctx.actor_id
            await self._r.documents.flush()
        is_pdf = data.mime_type == "application/pdf"
        doc = await self._r.documents.add(
            Document(
                id=doc_id,
                tenant_id=tenant,
                lineage_id=previous.lineage_id if previous else doc_id,
                version=previous.version + 1 if previous else 1,
                is_current=True,
                supersedes_id=previous.id if previous else None,
                document_type_code=code,
                source=DocumentSource.GENERATED.value,
                status=DocumentStatus.DRAFT.value,
                shipment_id=data.shipment_id,
                sales_order_id=data.sales_order_id,
                quotation_id=data.quotation_id,
                purchase_order_id=data.purchase_order_id,
                doc_number=data.doc_number,
                issued_on=None,
                storage_key=key,
                sha256=sha,
                mime_type=data.mime_type,
                size_bytes=len(data.data),
                original_filename=safe_filename(data.filename, fallback="document.pdf"),
                # Only PDFs have pages to render; an HTML draft (no PDF renderer) says so.
                render_status=(RenderStatus.PENDING if is_pdf else RenderStatus.FAILED).value,
                render_error=None if is_pdf else copy.COMPOSE["html_only"],
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._r.documents.refresh(doc)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=doc.id,
            summary=copy.COMPOSE["stored"].format(name=doc.original_filename, version=doc.version)[
                :500
            ],
            changes={"supersedes_id": {"from": None, "to": str(previous.id)}} if previous else None,
        )
        await self._r.events.append(
            self._ctx,
            type="document.generated",
            subject_type=SUBJECT,
            subject_id=doc.id,
            payload={
                "document_type_code": code,
                "version": doc.version,
                "lineage_id": str(doc.lineage_id),
                "shipment_id": str(doc.shipment_id) if doc.shipment_id else None,
                "sales_order_id": str(doc.sales_order_id) if doc.sales_order_id else None,
            },
        )
        if is_pdf:
            await self._enqueue_render(doc.id)
        await self._shipment_changed(doc.shipment_id)
        return DocumentUploadResult(document=DocumentRead.model_validate(doc), created=True)

    async def _lineage_current(self, data: GeneratedFile) -> Document | None:
        """The current version of an explicit lineage (`own_lineage`, ADR 0091), locked; None to
        start a new one. A lineage of another subject or type is never continued."""
        if data.lineage_document_id is None:
            return None
        first = await self._r.documents.get_doc(data.lineage_document_id)
        if first is None:
            return None
        await self._r.documents.lock_key(f"{self._ctx.tenant_id}:lineage:{first.lineage_id}")
        current = next(
            (d for d in await self._r.documents.versions(first.lineage_id) if d.is_current), None
        )
        if current is None:
            return None
        same_subject = (
            current.shipment_id,
            current.sales_order_id,
            current.quotation_id,
            current.purchase_order_id,
        ) == (data.shipment_id, data.sales_order_id, data.quotation_id, data.purchase_order_id)
        if current.document_type_code != data.document_type_code or not same_subject:
            return None
        return await self._r.documents.get_doc(current.id, lock=True)

    async def store_revision(
        self, previous: Document, data: GeneratedFile, *, reason: str
    ) -> DocumentRead:
        """The next version of a finalised generated document (ADR 0095): always a new row, even
        when the bytes are the same, so the finalised version stays exactly as it was issued.
        The caller holds the previous version's row lock."""
        if not data.data:
            raise BadRequestError(copy.DOCUMENTS["empty_file"])
        tenant = self._ctx.tenant_id
        await self._r.documents.lock_key(f"{tenant}:lineage:{previous.lineage_id}")
        sha = sha256_hex(data.data)
        key = object_key(sha)
        if not await self._r.documents.sha_exists(sha):
            await self._storage.put(self._ctx, key, data.data, data.mime_type)
        previous.is_current = False
        previous.updated_by = self._ctx.actor_id
        await self._r.documents.flush()
        is_pdf = data.mime_type == "application/pdf"
        doc = await self._r.documents.add(
            Document(
                id=new_id(),
                tenant_id=tenant,
                lineage_id=previous.lineage_id,
                version=previous.version + 1,
                is_current=True,
                supersedes_id=previous.id,
                document_type_code=previous.document_type_code,
                source=DocumentSource.GENERATED.value,
                status=DocumentStatus.DRAFT.value,
                shipment_id=previous.shipment_id,
                sales_order_id=previous.sales_order_id,
                purchase_order_id=previous.purchase_order_id,
                doc_number=data.doc_number,
                issued_on=None,
                issuer_party_id=previous.issuer_party_id,
                issuer_name=previous.issuer_name,
                revision_reason=reason,
                storage_key=key,
                sha256=sha,
                mime_type=data.mime_type,
                size_bytes=len(data.data),
                original_filename=safe_filename(data.filename, fallback="document.pdf"),
                render_status=(RenderStatus.PENDING if is_pdf else RenderStatus.FAILED).value,
                render_error=None if is_pdf else copy.COMPOSE["html_only"],
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._r.documents.refresh(doc)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=doc.id,
            summary=copy.COMPOSE["stored"].format(name=doc.original_filename, version=doc.version)[
                :500
            ],
            changes={
                "supersedes_id": {"from": None, "to": str(previous.id)},
                "revision_reason": {"from": None, "to": reason},
            },
        )
        await self._r.events.append(
            self._ctx,
            type="document.revised",
            subject_type=SUBJECT,
            subject_id=doc.id,
            payload={
                "document_type_code": doc.document_type_code,
                "version": doc.version,
                "lineage_id": str(doc.lineage_id),
                "supersedes_id": str(previous.id),
                "shipment_id": str(doc.shipment_id) if doc.shipment_id else None,
            },
        )
        if is_pdf:
            await self._enqueue_render(doc.id)
        await self._shipment_changed(doc.shipment_id)
        return DocumentRead.model_validate(doc)

    async def replace_generated_file(self, doc: Document, data: GeneratedFile) -> None:
        """A draft's file after its data changed (ADR 0095): the same version, new bytes. Its
        pages are rendered again. Only for drafts nobody finalised (the caller checks)."""
        sha = sha256_hex(data.data)
        if sha == doc.sha256:
            return
        key = object_key(sha)
        if not await self._r.documents.sha_exists(sha):
            await self._storage.put(self._ctx, key, data.data, data.mime_type)
        is_pdf = data.mime_type == "application/pdf"
        doc.storage_key = key
        doc.sha256 = sha
        doc.mime_type = data.mime_type
        doc.size_bytes = len(data.data)
        doc.page_count = None
        doc.has_text_layer = None
        doc.rendered_at = None
        doc.render_status = (RenderStatus.PENDING if is_pdf else RenderStatus.FAILED).value
        doc.render_error = None if is_pdf else copy.COMPOSE["html_only"]
        doc.row_version += 1
        doc.updated_by = self._ctx.actor_id
        await self._r.documents.flush()
        if is_pdf:
            await self._enqueue_render(doc.id)

    async def _type_code(self, meta: DocumentUploadMeta) -> str:
        code = meta.document_type_code or OTHER_DOCUMENT_TYPE
        doc_type: DocumentType | None = await self._r.types.get_by_code(code)
        if doc_type is None or not doc_type.is_active:
            raise ValidationFailedError(
                copy.DOCUMENTS["unknown_type"].format(code=code),
                details={"field": "document_type_code"},
            )
        return doc_type.code

    async def _find_lineage(
        self, meta: DocumentUploadMeta, sha: str
    ) -> tuple[Document | None, Document | None]:
        """(the document the upload supersedes, an existing identical document to return)."""
        tenant = self._ctx.tenant_id
        if meta.replaces_document_id is not None:
            previous = await self._r.documents.get_doc(meta.replaces_document_id, lock=True)
            if previous is None:
                raise NotFoundError(copy.DOCUMENTS["not_found"])
            if not previous.is_current:
                raise ConflictError(copy.DOCUMENTS["newer_version_exists"])
            self._check_same_subject(meta, previous)
            await self._r.documents.lock_key(f"{tenant}:lineage:{previous.lineage_id}")
            return (None, previous) if previous.sha256 == sha else (previous, None)

        code = await self._type_code(meta)
        subject = _subject(meta)
        if subject is not None and code == OTHER_DOCUMENT_TYPE and meta.received_via_message_id:
            # OTHER files never supersede each other. A retry of the same inbox save,
            # however, must not create a second copy (ADR 0097).
            name, subject_id = subject
            message = meta.received_via_message_id
            await self._r.documents.lock_key(f"{tenant}:{name}:{subject_id}:{message}:{sha}")
            existing = await self._r.documents.current_attachment(
                subject=name, subject_id=subject_id, type_code=code, message_id=message, sha256=sha
            )
            return None, existing
        if subject is not None and code != OTHER_DOCUMENT_TYPE:
            name, subject_id = subject
            await self._r.documents.lock_key(f"{tenant}:{name}:{subject_id}:{code}")
            previous = await self._r.documents.current_for_subject(
                subject=name, subject_id=subject_id, type_code=code
            )
            if previous is not None and previous.sha256 == sha:
                return None, previous
            return previous, None
        if subject is None:
            await self._r.documents.lock_key(f"{tenant}:unattached:{code}:{sha}")
            existing = await self._r.documents.current_unattached(type_code=code, sha256=sha)
            return None, existing
        return None, None

    @staticmethod
    def _check_same_subject(meta: DocumentUploadMeta, previous: Document) -> None:
        if meta.document_type_code and meta.document_type_code != previous.document_type_code:
            raise ValidationFailedError(
                copy.DOCUMENTS["subject_mismatch"], details={"field": "document_type_code"}
            )
        for field, value in (
            ("shipment_id", meta.shipment_id),
            ("sales_order_id", meta.sales_order_id),
            ("purchase_order_id", meta.purchase_order_id),
        ):
            if value is not None and value != getattr(previous, field):
                raise ValidationFailedError(
                    copy.DOCUMENTS["subject_mismatch"], details={"field": field}
                )

    async def _enqueue_render(self, document_id: uuid.UUID) -> None:
        await self._queue.enqueue(
            RENDER_TASK,
            self._ctx,
            {"document_id": str(document_id)},
            queue=TaskQueueName.INGEST,
        )

    # ---------------------------------------------------------------- reads

    async def list(
        self,
        *,
        shipment_id: uuid.UUID | None = None,
        sales_order_id: uuid.UUID | None = None,
        purchase_order_id: uuid.UUID | None = None,
        document_type_code: str | None = None,
        status: DocumentStatus | None = None,
        include_superseded: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> Page[DocumentRead]:
        rows, next_cursor = await self._r.documents.search(
            shipment_id=shipment_id,
            sales_order_id=sales_order_id,
            purchase_order_id=purchase_order_id,
            type_code=document_type_code,
            status=status.value if status else None,
            include_superseded=include_superseded,
            cursor=cursor,
            limit=limit,
            hide_cost=not self._costs_visible,
            hide_types=() if self._finance_visible else (BANK_STATEMENT_TYPE,),
        )
        return Page(items=[DocumentRead.model_validate(d) for d in rows], next_cursor=next_cursor)

    async def get(self, document_id: uuid.UUID, *, signed_pages: bool = False) -> DocumentDetail:
        doc = await self._require(document_id)
        versions = await self._r.documents.versions(doc.lineage_id)
        pages = await self._r.pages.for_document(doc.id)
        current = next((v.id for v in versions if v.is_current), None)
        base = f"{self._settings.api_prefix}/documents/{doc.id}/pages"
        return DocumentDetail.model_validate(
            {
                **DocumentRead.model_validate(doc).model_dump(),
                "current_version_id": current,
                "versions": [DocumentVersionRef.model_validate(v) for v in versions],
                "pages": [
                    DocumentPageRead(
                        page_number=p.page_number,
                        width_px=p.width_px,
                        height_px=p.height_px,
                        has_text_layer=p.has_text_layer,
                        image_url=(
                            await self._storage.signed_url(
                                self._ctx, p.image_key, self._settings.signed_url_ttl
                            )
                            if signed_pages
                            else f"{base}/{p.page_number}.png"
                        ),
                    )
                    for p in pages
                ],
            }
        )

    async def download_url(self, document_id: uuid.UUID) -> SignedUrlRead:
        doc = await self._require(document_id)
        ttl = self._settings.signed_url_ttl
        name = doc.original_filename
        if (
            doc.source == DocumentSource.GENERATED.value
            and doc.document_type_code == ComposeDocType.SUPPLIER_PO.value
            and doc.mime_type == "application/pdf"
        ):
            # Keep stored metadata stable. The signed disposition controls the browser filename.
            stem = name[:-4] if name.lower().endswith(".pdf") else name
            name = f"{stem}-v{doc.version}.pdf"
        if doc.mime_type in STORED_ONLY_MIME_TYPES:
            # The sniffing of these types is loose: the extension we serve is the one we detected.
            name = (
                name.rsplit(".", 1)[0] + _EXTENSIONS[doc.mime_type]
                if "." in name
                else (name + _EXTENSIONS[doc.mime_type])
            )
        url = await self._storage.signed_url(self._ctx, doc.storage_key, ttl, download_name=name)
        return SignedUrlRead(url=url, expires_at=clock.now() + ttl)

    async def page_image_url(self, document_id: uuid.UUID, page_number: int) -> SignedUrlRead:
        doc = await self._require(document_id)
        page = await self._r.pages.get_page(doc.id, page_number)
        if page is None:
            waiting = doc.render_status in (RenderStatus.PENDING, RenderStatus.RENDERING)
            raise NotFoundError(
                copy.DOCUMENTS["page_not_ready" if waiting else "page_not_found"],
                context={"document_id": str(document_id), "page": page_number},
            )
        ttl = self._settings.signed_url_ttl
        url = await self._storage.signed_url(self._ctx, page.image_key, ttl)
        return SignedUrlRead(url=url, expires_at=clock.now() + ttl)

    async def request_render(self, document_id: uuid.UUID) -> DocumentRead:
        """Queue rendering again for a document whose pages are missing (failed, or the queue was
        down). A document already rendered or rendering is left as it is."""
        doc = await self._require(document_id, lock=True)
        if doc.mime_type in STORED_ONLY_MIME_TYPES:
            return DocumentRead.model_validate(doc)
        if doc.render_status in (RenderStatus.PENDING, RenderStatus.FAILED):
            doc.render_status = RenderStatus.PENDING.value
            doc.render_error = None
            doc.updated_by = self._ctx.actor_id
            await self._r.documents.flush()
            await self._r.documents.refresh(doc)
            await self._enqueue_render(doc.id)
        return DocumentRead.model_validate(doc)

    async def review(self, document_id: uuid.UUID, data: DocumentReview) -> DocumentRead:
        """Approve a document or send it back (ADR 0041). Internal: nothing leaves the company.
        The shipment's required-document status follows from the documents."""
        doc = await self._require(document_id, lock=True)
        ensure_writable(doc)
        if not doc.is_current:
            raise ConflictError(copy.DOCUMENTS["review_not_current"])
        approve = data.decision == "approve"
        if not approve and not data.reason:
            raise BadRequestError(copy.DOCUMENTS["review_reason"])
        target = DocumentStatus.APPROVED if approve else DocumentStatus.REJECTED
        if doc.status == target.value:
            return DocumentRead.model_validate(doc)
        before = doc.status
        doc.status = target.value
        doc.updated_by = self._ctx.actor_id
        await self._r.documents.flush()
        await self._r.documents.refresh(doc)
        name = copy.DOCUMENT_TYPES.get(doc.document_type_code, doc.document_type_code)
        line = (
            copy.DOCUMENTS["approved"].format(name=name)
            if approve
            else copy.DOCUMENTS["review_rejected"].format(name=name, reason=data.reason)
        )
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.APPROVE if approve else AuditAction.REJECT,
            subject_type=SUBJECT,
            subject_id=doc.id,
            summary=line[:500],
            changes={"status": {"from": before, "to": doc.status}},
        )
        await self._r.events.append(
            self._ctx,
            type="document.approved" if approve else "document.rejected",
            subject_type=SUBJECT,
            subject_id=doc.id,
            payload={
                "document_type_code": doc.document_type_code,
                "shipment_id": str(doc.shipment_id) if doc.shipment_id else None,
                "line": line,
            },
        )
        await self._shipment_changed(doc.shipment_id)
        return DocumentRead.model_validate(doc)

    async def _require(self, document_id: uuid.UUID, *, lock: bool = False) -> Document:
        doc = await self._r.documents.get_doc(document_id, lock=lock)
        if doc is None or (
            doc.document_type_code == BANK_STATEMENT_TYPE and not self._finance_visible
        ):
            raise NotFoundError(
                copy.DOCUMENTS["not_found"], context={"document_id": str(document_id)}
            )
        await ensure_document_visible(
            CostDocumentRepository(self._r.documents.db),
            doc.id,
            costs_visible=self._costs_visible,
        )
        return doc
