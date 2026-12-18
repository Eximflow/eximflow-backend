"""Subjects: does a record exist in this tenant, what is it called, and which records match a
reference or a search (ADR 0075).

One entry per `SubjectType`: the model, its display reference and title, and its `archived_at`
column when it has one. Queries run in the caller's RLS transaction, so a record of another
workspace is simply not found.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Float,
    Select,
    String,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.core.subjects import SubjectType
from app.core.tracking_constants import TrackingRefType
from app.db.base import Base
from app.models.bank_submission import BankSubmission
from app.models.buying import GoodsReceipt, Lot, VendorBill
from app.models.company import CompanyRegistration
from app.models.customs import CustomsDeclaration
from app.models.document import Document
from app.models.fx_contract import FxContract
from app.models.letter_of_credit import LetterOfCredit
from app.models.message import MessageThread
from app.models.money import OutgoingPayment
from app.models.orders import PurchaseOrder, Quotation, Requirement, SalesOrder
from app.models.party import Party
from app.models.party_merge import PartyMerge
from app.models.payments import (
    Invoice,
    InvoiceNote,
    InwardRemittance,
    PaymentReceived,
    RealisationCertificate,
)
from app.models.price_list import PriceList
from app.models.product import Product
from app.models.quality import Inspection, ProductCertificate
from app.models.sample import Sample
from app.models.shipment import Booking, Container, Shipment
from app.models.shipment_execution import TransportDocument
from app.models.task import Task
from app.models.tracking import TrackingSubscription
from app.repositories.cost_documents import CostDocumentRepository

# A column or expression of a mapped model (typed loosely: models mix nullable and not).
type _Col = ColumnElement[Any] | InstrumentedAttribute[Any]


@dataclass(frozen=True)
class SubjectRow:
    type: SubjectType
    id: uuid.UUID
    ref: str | None
    title: str | None
    archived_at: datetime | None
    # Tasks: the record the task is on (its access decides the task's).
    parent: tuple[str, uuid.UUID] | None = None


@dataclass(frozen=True)
class Hit:
    type: SubjectType
    id: uuid.UUID
    matched_on: str
    matched_text: str
    score: float


@dataclass(frozen=True)
class _Kind:
    model: type[Base]
    id: _Col
    ref: _Col | None
    title: _Col | None
    archived: _Col | None = None


def _kinds() -> dict[SubjectType, _Kind]:
    return {
        SubjectType.PARTY: _Kind(
            Party,
            Party.id,
            None,
            func.coalesce(Party.display_name, Party.legal_name),
            Party.archived_at,
        ),
        SubjectType.PRODUCT: _Kind(
            Product, Product.id, Product.sku, Product.name, Product.archived_at
        ),
        # Drafts of the commercial documents can be archived (ADR 0089).
        SubjectType.REQUIREMENT: _Kind(
            Requirement, Requirement.id, Requirement.ref, None, Requirement.archived_at
        ),
        SubjectType.QUOTATION: _Kind(
            Quotation, Quotation.id, Quotation.ref, None, Quotation.archived_at
        ),
        SubjectType.SALES_ORDER: _Kind(
            SalesOrder, SalesOrder.id, SalesOrder.ref, SalesOrder.pi_number, SalesOrder.archived_at
        ),
        SubjectType.PURCHASE_ORDER: _Kind(
            PurchaseOrder, PurchaseOrder.id, PurchaseOrder.ref, None, PurchaseOrder.archived_at
        ),
        SubjectType.SHIPMENT: _Kind(
            Shipment, Shipment.id, Shipment.ref, None, Shipment.archived_at
        ),
        SubjectType.DOCUMENT: _Kind(
            Document, Document.id, Document.doc_number, Document.original_filename
        ),
        SubjectType.LETTER_OF_CREDIT: _Kind(
            LetterOfCredit, LetterOfCredit.id, LetterOfCredit.lc_number, None
        ),
        SubjectType.INVOICE: _Kind(Invoice, Invoice.id, Invoice.ref, None),
        SubjectType.PAYMENT: _Kind(
            PaymentReceived,
            PaymentReceived.id,
            PaymentReceived.bank_reference,
            PaymentReceived.payer_name,
        ),
        SubjectType.MESSAGE_THREAD: _Kind(
            MessageThread, MessageThread.id, None, MessageThread.subject
        ),
        SubjectType.TASK: _Kind(Task, Task.id, None, Task.title, Task.archived_at),
        SubjectType.COMPANY_REGISTRATION: _Kind(
            CompanyRegistration,
            CompanyRegistration.id,
            CompanyRegistration.number,
            CompanyRegistration.type_code,
            CompanyRegistration.archived_at,
        ),
        SubjectType.INVOICE_NOTE: _Kind(InvoiceNote, InvoiceNote.id, InvoiceNote.ref, None),
        SubjectType.INWARD_REMITTANCE: _Kind(
            InwardRemittance,
            InwardRemittance.id,
            InwardRemittance.reference,
            InwardRemittance.remitter_name,
        ),
        SubjectType.REALISATION_CERTIFICATE: _Kind(
            RealisationCertificate, RealisationCertificate.id, RealisationCertificate.number, None
        ),
        SubjectType.CUSTOMS_DECLARATION: _Kind(
            CustomsDeclaration,
            CustomsDeclaration.id,
            CustomsDeclaration.number,
            CustomsDeclaration.type_code,
        ),
        SubjectType.BANK_SUBMISSION: _Kind(
            BankSubmission, BankSubmission.id, BankSubmission.ref, BankSubmission.bank_reference
        ),
        SubjectType.PRICE_LIST: _Kind(
            PriceList, PriceList.id, PriceList.ref, PriceList.name, PriceList.archived_at
        ),
        SubjectType.OUTGOING_PAYMENT: _Kind(
            OutgoingPayment, OutgoingPayment.id, OutgoingPayment.ref, OutgoingPayment.bank_reference
        ),
        SubjectType.SAMPLE: _Kind(
            Sample, Sample.id, Sample.ref, Sample.purpose, Sample.archived_at
        ),
        # Buying and stock (ADRs 0139-0141): receipts and lots are reversed, never archived;
        # draft bills can be archived.
        SubjectType.GOODS_RECEIPT: _Kind(
            GoodsReceipt, GoodsReceipt.id, GoodsReceipt.ref, GoodsReceipt.delivery_reference
        ),
        SubjectType.LOT: _Kind(Lot, Lot.id, Lot.ref, Lot.batch_number),
        SubjectType.VENDOR_BILL: _Kind(
            VendorBill,
            VendorBill.id,
            VendorBill.ref,
            VendorBill.supplier_bill_number,
            VendorBill.archived_at,
        ),
        # Product quality (ADRs 0134, 0135).
        SubjectType.PRODUCT_CERTIFICATE: _Kind(
            ProductCertificate,
            ProductCertificate.id,
            ProductCertificate.number,
            ProductCertificate.name,
            ProductCertificate.archived_at,
        ),
        SubjectType.INSPECTION: _Kind(
            Inspection, Inspection.id, Inspection.ref, Inspection.batch_number
        ),
    }


KINDS = _kinds()
# --- #236 fx contracts (ADR 0373)
KINDS[SubjectType.FX_CONTRACT] = _Kind(
    FxContract, FxContract.id, FxContract.ref, FxContract.bank_name, FxContract.archived_at
)
# --- #315 scrips (ADR 0377)
from app.models.scrip import Scrip  # noqa: E402

KINDS[SubjectType.SCRIP] = _Kind(
    Scrip, Scrip.id, Scrip.number, Scrip.programme_code, Scrip.archived_at
)
# --- #255 commissions (ADR 0411): an agreement is named, it has no reference number.
from app.models.commission import CommissionAgreement  # noqa: E402

KINDS[SubjectType.COMMISSION_AGREEMENT] = _Kind(
    CommissionAgreement,
    CommissionAgreement.id,
    None,
    CommissionAgreement.name,
    CommissionAgreement.archived_at,
)


# --- #318 claims (ADR 0378)
from app.models.claim import Claim  # noqa: E402

KINDS[SubjectType.CLAIM] = _Kind(Claim, Claim.id, Claim.ref, Claim.title, Claim.archived_at)

# --- #235 supplier rfqs
from app.models.supplier_rfq import SupplierRfq  # noqa: E402

KINDS[SubjectType.SUPPLIER_RFQ] = _Kind(
    SupplierRfq, SupplierRfq.id, SupplierRfq.ref, None, SupplierRfq.archived_at
)

# --- #308 cases
from app.models.case import Case  # noqa: E402

KINDS[SubjectType.CASE] = _Kind(Case, Case.id, Case.ref, Case.subject, Case.archived_at)


# --- #284 guarantees
from app.models.bank_guarantee import BankGuarantee  # noqa: E402

KINDS[SubjectType.BANK_GUARANTEE] = _Kind(
    BankGuarantee, BankGuarantee.id, None, BankGuarantee.our_ref, BankGuarantee.archived_at
)


def _null_text() -> ColumnElement[str]:
    return cast(literal(None), String)


def _null_time() -> ColumnElement[datetime]:
    return cast(literal(None), DateTime(timezone=True))


class SubjectRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def cost_bearing_documents(self, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        """Documents among `ids` that show supplier costs (ADR 0025)."""
        return await CostDocumentRepository(self.db).cost_bearing(ids)

    # ---------------------------------------------------------------- existence and labels

    async def get(self, subject_type: SubjectType, subject_id: uuid.UUID) -> SubjectRow | None:
        rows = await self.describe([(subject_type, subject_id)])
        return rows.get((subject_type, subject_id))

    async def describe(
        self, pairs: Iterable[tuple[SubjectType, uuid.UUID]]
    ) -> dict[tuple[SubjectType, uuid.UUID], SubjectRow]:
        """Reference, title and archive state of many records: one query per kind."""
        by_type: dict[SubjectType, set[uuid.UUID]] = defaultdict(set)
        for subject_type, subject_id in pairs:
            by_type[subject_type].add(subject_id)
        out: dict[tuple[SubjectType, uuid.UUID], SubjectRow] = {}
        for subject_type, ids in by_type.items():
            kind = KINDS[subject_type]
            columns: list[_Col] = [
                kind.id,
                kind.ref if kind.ref is not None else _null_text(),
                kind.title if kind.title is not None else _null_text(),
                kind.archived if kind.archived is not None else _null_time(),
            ]
            if subject_type is SubjectType.TASK:
                columns += [Task.record_type, Task.record_id]
            stmt = select(*columns).where(kind.id.in_(ids))
            for row in (await self.db.execute(stmt)).all():
                parent = (str(row[4]), row[5]) if subject_type is SubjectType.TASK else None
                out[(subject_type, row[0])] = SubjectRow(
                    subject_type, row[0], row[1], row[2], row[3], parent
                )
        return out

    async def shipment_owner(self, shipment_id: uuid.UUID) -> uuid.UUID | None:
        stmt = select(Shipment.owner_user_id).where(Shipment.id == shipment_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    # ---------------------------------------------------------------- lookup and search

    async def lookup(self, ref: str, types: Sequence[SubjectType], *, limit: int) -> list[Hit]:
        """Records whose number equals `ref` (case-insensitive), live ones only."""
        needle = ref.strip().upper()
        queries = [q for source in _sources(types) if (q := source.exact(needle)) is not None]
        return await self._run(queries, limit=limit, offset=0)

    async def search(
        self, q: str, types: Sequence[SubjectType], *, offset: int, limit: int
    ) -> list[Hit]:
        """Records whose names, references or numbers resemble `q`, best first (trigram)."""
        text = q.strip()
        queries = [source.fuzzy(text) for source in _sources(types)]
        # Document pickers also need uploads that have no assigned document number.
        if list(types) == [SubjectType.DOCUMENT]:
            filename = _Source(
                SubjectType.DOCUMENT,
                "original_filename",
                Document.original_filename,
                Document.id,
                select(Document.id).where(Document.is_current.is_(True)),
            )
            queries.append(filename.fuzzy(text))
        return await self._run(queries, limit=limit, offset=offset)

    async def _run(self, queries: list[Select[Any]], *, limit: int, offset: int) -> list[Hit]:
        if not queries:
            return []
        matches = union_all(*queries).subquery("matches")
        ranked = (
            select(
                matches.c.subject_type,
                matches.c.subject_id,
                matches.c.matched_on,
                matches.c.matched_text,
                matches.c.score,
                func.row_number()
                .over(
                    partition_by=(matches.c.subject_type, matches.c.subject_id),
                    order_by=(matches.c.score.desc(), matches.c.matched_on),
                )
                .label("rank"),
            )
        ).subquery("ranked")
        stmt = (
            select(
                ranked.c.subject_type,
                ranked.c.subject_id,
                ranked.c.matched_on,
                ranked.c.matched_text,
                ranked.c.score,
            )
            .where(ranked.c.rank == 1)
            .order_by(ranked.c.score.desc(), ranked.c.subject_type, ranked.c.subject_id)
            .offset(offset)
            .limit(limit)
        )
        return [
            Hit(SubjectType(r[0]), r[1], str(r[2]), str(r[3]), float(r[4]))
            for r in (await self.db.execute(stmt)).all()
        ]


# ---------------------------------------------------------------- searchable numbers


@dataclass(frozen=True)
class _Source:
    """One searchable text of one kind of record (the record's own number, or a number that
    leads to it: a container or BL number leads to its shipment)."""

    type: SubjectType
    matched_on: str
    text: _Col
    subject_id: _Col
    base: Select[Any]

    def _select(self, score: ColumnElement[float]) -> Select[Any]:
        return self.base.with_only_columns(
            literal(self.type.value, String).label("subject_type"),
            self.subject_id.label("subject_id"),
            literal(self.matched_on, String).label("matched_on"),
            self.text.label("matched_text"),
            cast(score, Float).label("score"),
        )

    def exact(self, needle: str) -> Select[Any] | None:
        return self._select(literal(1.0)).where(func.upper(self.text) == needle)

    def fuzzy(self, q: str) -> Select[Any]:
        pattern = f"%{_escape_like(q)}%"
        score = func.similarity(self.text, q) + case(
            (func.upper(self.text) == q.upper(), 2.0),
            (self.text.ilike(f"{_escape_like(q)}%", escape="\\"), 1.0),
            else_=0.0,
        )
        return self._select(score).where(
            self.text.is_not(None),
            or_(self.text.ilike(pattern, escape="\\"), self.text.op("%")(q)),
        )


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _own(subject_type: SubjectType, matched_on: str, column: _Col) -> _Source:
    kind = KINDS[subject_type]
    base = select(kind.id)
    if kind.archived is not None:
        base = base.where(kind.archived.is_(None))
    return _Source(subject_type, matched_on, column, kind.id, base)


def _via_shipment(
    matched_on: str,
    column: _Col,
    fk: _Col,
    *where: ColumnElement[bool],
) -> _Source:
    base = (
        select(fk).join(Shipment, Shipment.id == fk).where(Shipment.archived_at.is_(None), *where)
    )
    return _Source(SubjectType.SHIPMENT, matched_on, column, fk, base)


_MERGED = aliased(Party, name="merged_party")
_SURVIVOR = aliased(Party, name="survivor_party")


def _merged(matched_on: str, column: _Col) -> _Source:
    base = (
        select(PartyMerge.target_party_id)
        .join(_MERGED, _MERGED.id == PartyMerge.source_party_id)
        .join(_SURVIVOR, _SURVIVOR.id == PartyMerge.target_party_id)
        .where(_SURVIVOR.archived_at.is_(None))
    )
    return _Source(SubjectType.PARTY, matched_on, column, PartyMerge.target_party_id, base)


def _all_sources() -> dict[SubjectType, list[_Source]]:
    sources: dict[SubjectType, list[_Source]] = {
        SubjectType.PARTY: [
            _own(SubjectType.PARTY, "name", Party.legal_name),
            _own(SubjectType.PARTY, "trade_name", Party.display_name),
            # A merged party's names lead to the survivor (the redirect, ADR 0131).
            _merged("former_name", _MERGED.legal_name),
            _merged("former_name", _MERGED.display_name),
        ],
        SubjectType.PRODUCT: [
            _own(SubjectType.PRODUCT, "sku", Product.sku),
            _own(SubjectType.PRODUCT, "name", Product.name),
        ],
        SubjectType.REQUIREMENT: [_own(SubjectType.REQUIREMENT, "ref", Requirement.ref)],
        SubjectType.QUOTATION: [_own(SubjectType.QUOTATION, "ref", Quotation.ref)],
        SubjectType.SALES_ORDER: [
            _own(SubjectType.SALES_ORDER, "ref", SalesOrder.ref),
            _own(SubjectType.SALES_ORDER, "pi_number", SalesOrder.pi_number),
            _own(SubjectType.SALES_ORDER, "customer_po_number", SalesOrder.customer_po_number),
        ],
        SubjectType.PURCHASE_ORDER: [_own(SubjectType.PURCHASE_ORDER, "ref", PurchaseOrder.ref)],
        SubjectType.SHIPMENT: [
            _own(SubjectType.SHIPMENT, "ref", Shipment.ref),
            _via_shipment("booking_number", Booking.booking_number, Booking.shipment_id),
            _via_shipment("container_number", Container.container_number, Container.shipment_id),
            _via_shipment(
                "bl_number",
                TrackingSubscription.ref_value,
                TrackingSubscription.shipment_id,
                TrackingSubscription.ref_type == TrackingRefType.BILL_OF_LADING.value,
            ),
            # BL / AWB / CMR numbers recorded on the shipment's transport documents (ADR 0090).
            _via_shipment(
                "transport_document_number",
                TransportDocument.number,
                TransportDocument.shipment_id,
            ),
        ],
        SubjectType.DOCUMENT: [
            _Source(
                SubjectType.DOCUMENT,
                "doc_number",
                Document.doc_number,
                Document.id,
                select(Document.id).where(Document.is_current.is_(True)),
            )
        ],
        SubjectType.LETTER_OF_CREDIT: [
            _own(SubjectType.LETTER_OF_CREDIT, "lc_number", LetterOfCredit.lc_number)
        ],
        SubjectType.INVOICE: [
            _own(SubjectType.INVOICE, "ref", Invoice.ref),
            _own(SubjectType.INVOICE, "pi_number", Invoice.pi_number),
            _own(SubjectType.INVOICE, "buyer_reference", Invoice.buyer_reference),
        ],
        SubjectType.PAYMENT: [
            _own(SubjectType.PAYMENT, "bank_reference", PaymentReceived.bank_reference)
        ],
        SubjectType.CUSTOMS_DECLARATION: [
            _own(SubjectType.CUSTOMS_DECLARATION, "declaration_number", CustomsDeclaration.number)
        ],
        SubjectType.BANK_SUBMISSION: [
            _own(SubjectType.BANK_SUBMISSION, "ref", BankSubmission.ref),
            _own(SubjectType.BANK_SUBMISSION, "bank_reference", BankSubmission.bank_reference),
        ],
        SubjectType.PRICE_LIST: [
            _own(SubjectType.PRICE_LIST, "ref", PriceList.ref),
            _own(SubjectType.PRICE_LIST, "name", PriceList.name),
        ],
        SubjectType.SAMPLE: [
            _own(SubjectType.SAMPLE, "ref", Sample.ref),
            _own(SubjectType.SAMPLE, "tracking_number", Sample.tracking_number),
        ],
        SubjectType.GOODS_RECEIPT: [
            _own(SubjectType.GOODS_RECEIPT, "ref", GoodsReceipt.ref),
            _own(SubjectType.GOODS_RECEIPT, "delivery_reference", GoodsReceipt.delivery_reference),
        ],
        SubjectType.LOT: [
            _own(SubjectType.LOT, "ref", Lot.ref),
            _own(SubjectType.LOT, "batch_number", Lot.batch_number),
        ],
        SubjectType.VENDOR_BILL: [
            _own(SubjectType.VENDOR_BILL, "ref", VendorBill.ref),
            _own(SubjectType.VENDOR_BILL, "supplier_bill_number", VendorBill.supplier_bill_number),
        ],
        SubjectType.PRODUCT_CERTIFICATE: [
            _own(SubjectType.PRODUCT_CERTIFICATE, "certificate_number", ProductCertificate.number)
        ],
        SubjectType.INSPECTION: [
            _own(SubjectType.INSPECTION, "ref", Inspection.ref),
            _own(SubjectType.INSPECTION, "batch_number", Inspection.batch_number),
        ],
    }
    return sources


_SOURCES = _all_sources()
# --- #236 fx contracts (ADR 0373)
_SOURCES[SubjectType.FX_CONTRACT] = [
    _own(SubjectType.FX_CONTRACT, "ref", FxContract.ref),
    _own(SubjectType.FX_CONTRACT, "bank_reference", FxContract.bank_ref),
]
# --- #315 scrips (ADR 0377)
_SOURCES[SubjectType.SCRIP] = [_own(SubjectType.SCRIP, "ref", Scrip.number)]


# --- #318 claims (ADR 0378)
_SOURCES[SubjectType.CLAIM] = [
    _own(SubjectType.CLAIM, "ref", Claim.ref),
    _own(SubjectType.CLAIM, "title", Claim.title),
]

# --- #235 supplier rfqs
_SOURCES[SubjectType.SUPPLIER_RFQ] = [_own(SubjectType.SUPPLIER_RFQ, "ref", SupplierRfq.ref)]

# --- #308 cases
_SOURCES[SubjectType.CASE] = [
    _own(SubjectType.CASE, "ref", Case.ref),
    _own(SubjectType.CASE, "subject", Case.subject),
]

# --- #284 guarantees
_SOURCES[SubjectType.BANK_GUARANTEE] = [
    _own(SubjectType.BANK_GUARANTEE, "our_ref", BankGuarantee.our_ref),
    _own(SubjectType.BANK_GUARANTEE, "bank_reference", BankGuarantee.bank_ref),
]


def _sources(types: Sequence[SubjectType]) -> list[_Source]:
    return [s for t in types for s in _SOURCES.get(t, [])]


def searchable_types() -> frozenset[SubjectType]:
    return frozenset(_SOURCES)


# --- #294 returns (ADR 0413): a return is found by its reference.
from app.models.trade_return import TradeReturn  # noqa: E402

KINDS[SubjectType.RETURN] = _Kind(
    TradeReturn, TradeReturn.id, TradeReturn.ref, None, TradeReturn.archived_at
)
_SOURCES[SubjectType.RETURN] = [_own(SubjectType.RETURN, "ref", TradeReturn.ref)]
# --- end #294


# --- #301 job work (ADR 0414): a job work order is found by its reference.
from app.models.job_work import JobWorkOrder  # noqa: E402

KINDS[SubjectType.JOB_WORK_ORDER] = _Kind(
    JobWorkOrder, JobWorkOrder.id, JobWorkOrder.ref, JobWorkOrder.process, JobWorkOrder.archived_at
)
_SOURCES[SubjectType.JOB_WORK_ORDER] = [_own(SubjectType.JOB_WORK_ORDER, "ref", JobWorkOrder.ref)]
# --- end #301


# --- #631 subject entity: the legal entity of the record an approval or a desk case is about.
from app.db.entities import EntityScopedMixin  # noqa: E402
from app.models.check import Discrepancy  # noqa: E402


def _entity_of(model: Any, column: _Col) -> Any:
    return select(model.entity_id).where(model.id == column).scalar_subquery()


async def subject_entity(
    db: AsyncSession, subject_type: str | None, subject_id: uuid.UUID | None
) -> uuid.UUID | None:
    """The legal entity of a record (ADR 0130), whatever the caller's entity scope: its own
    `entity_id`; a document's shipment, else sales order, else purchase order, else quotation; a
    discrepancy's shipment; a message thread's shipment, else order. None for a kind without
    entities, an unlinked document or thread, or a missing record."""
    if subject_type is None or subject_id is None:
        return None
    stmt: Select[Any]
    if subject_type == SubjectType.DOCUMENT.value:
        stmt = select(
            func.coalesce(
                _entity_of(Shipment, Document.shipment_id),
                _entity_of(SalesOrder, Document.sales_order_id),
                _entity_of(PurchaseOrder, Document.purchase_order_id),
                _entity_of(Quotation, Document.quotation_id),
            )
        ).where(Document.id == subject_id)
    elif subject_type == "discrepancy":
        stmt = select(_entity_of(Shipment, Discrepancy.shipment_id)).where(
            Discrepancy.id == subject_id
        )
    elif subject_type == SubjectType.MESSAGE_THREAD.value:
        stmt = select(
            func.coalesce(
                _entity_of(Shipment, MessageThread.shipment_id),
                _entity_of(SalesOrder, MessageThread.order_id),
            )
        ).where(MessageThread.id == subject_id)
    else:
        try:
            kind = KINDS[SubjectType(subject_type)]
        except (ValueError, KeyError):
            return None
        model: Any = kind.model
        if not issubclass(model, EntityScopedMixin):
            return None
        stmt = select(model.entity_id).where(kind.id == subject_id)
    found: uuid.UUID | None = (
        await db.execute(stmt.execution_options(entity_scope=False))
    ).scalar_one_or_none()
    return found


# --- end #631
