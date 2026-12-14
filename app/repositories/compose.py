"""Document drafting data access: templates, generated documents and the master-data reads the
compose service builds its context from (tenant-scoped, RLS)."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import Select, Text, cast, exists, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.compose_constants import ComposeDocType, GeneratedStatus
from app.core.money_constants import AdvanceStatus
from app.core.payment_constants import InvoiceKind, InvoiceStatus
from app.core.rules_constants import DiscrepancyStatus, Severity
from app.core.sell_constants import TERMS_SHEET_LIVE
from app.core.shipment_constants import ShipmentStatus
from app.models.check import Discrepancy
from app.models.compose import DocumentTemplate, GeneratedDocument
from app.models.document import Document, DocumentField
from app.models.lc_terms_sheet import LcTermsSheet
from app.models.letter_of_credit import LetterOfCredit
from app.models.money import OrderAdvance
from app.models.orders import (
    PurchaseOrder,
    PurchaseOrderLine,
    Quotation,
    QuotationLine,
    SalesOrder,
    SalesOrderLine,
)
from app.models.payments import (  # --- #680
    Invoice,
    InwardRemittance,
    PaymentAllocation,
    RemittanceAllocation,
)
from app.models.product import Product
from app.models.shipment import Shipment
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.approval import ApprovalRepositories
from app.repositories.base import BaseRepository
from app.repositories.check import CheckRuleRepository, CheckRunRepository, DiscrepancyRepository
from app.repositories.company import CompanyBankAccountRepository, CompanyRegistrationRepository
from app.repositories.document import DocumentRepositories
from app.repositories.entity import LegalEntityRepository, LocationRepository
from app.repositories.identity import TenantRepository
from app.repositories.letter_of_credit import (
    LCAmendmentRepository,
    LCConditionRepository,
    LCRequiredDocumentRepository,
    LetterOfCreditRepository,
)
from app.repositories.membership import MembershipRepository
from app.repositories.numbering import NumberingRepository
from app.repositories.party import ContactRepository, PartyAddressRepository
from app.repositories.product import ProductDGRepository
from app.repositories.quality import QualityRepositories
from app.repositories.shipment import ShipmentRepositories
from app.validators.iso import minor_units


class DocumentTemplateRepository(BaseRepository[DocumentTemplate]):
    model = DocumentTemplate

    async def get_live(
        self, template_id: uuid.UUID, *, lock: bool = False
    ) -> DocumentTemplate | None:
        stmt = select(DocumentTemplate).where(
            DocumentTemplate.id == template_id, DocumentTemplate.archived_at.is_(None)
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def find_key(
        self, document_type_code: str, variant: str, locale: str
    ) -> DocumentTemplate | None:
        stmt = select(DocumentTemplate).where(
            DocumentTemplate.document_type_code == document_type_code,
            DocumentTemplate.variant == variant,
            DocumentTemplate.locale == locale,
            DocumentTemplate.archived_at.is_(None),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        document_type_code: str | None,
        cursor: str | None,
        limit: int | None,
        include_archived: bool = False,
    ) -> tuple[builtins.list[DocumentTemplate], str | None]:
        stmt = select(DocumentTemplate)
        if not include_archived:
            stmt = stmt.where(DocumentTemplate.archived_at.is_(None))
        if document_type_code:
            stmt = stmt.where(DocumentTemplate.document_type_code == document_type_code)
        return await self.page(
            stmt,
            sort=[DocumentTemplate.document_type_code, DocumentTemplate.id],
            cursor=cursor,
            limit=limit,
        )

    async def candidates(
        self, document_type_code: str, locale: str
    ) -> builtins.list[DocumentTemplate]:
        """Active live templates of a type, defaults first, then the requested locale."""
        stmt = (
            select(DocumentTemplate)
            .where(
                DocumentTemplate.document_type_code == document_type_code,
                DocumentTemplate.archived_at.is_(None),
                DocumentTemplate.is_active.is_(True),
            )
            .order_by(
                (DocumentTemplate.locale == locale).desc(),
                DocumentTemplate.is_default.desc(),
                (DocumentTemplate.variant == "standard").desc(),
                DocumentTemplate.id,
            )
        )
        return list((await self.db.execute(stmt)).scalars())

    async def clear_default(self, document_type_code: str, locale: str) -> None:
        for row in await self.candidates(document_type_code, locale):
            if row.locale == locale and row.is_default:
                row.is_default = False
        await self.db.flush()


class GeneratedDocumentRepository(BaseRepository[GeneratedDocument]):
    model = GeneratedDocument

    async def by_document(
        self, document_id: uuid.UUID, *, lock: bool = False
    ) -> GeneratedDocument | None:
        stmt = select(GeneratedDocument).where(GeneratedDocument.document_id == document_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def by_approval(self, approval_id: uuid.UUID) -> GeneratedDocument | None:
        stmt = select(GeneratedDocument).where(GeneratedDocument.approval_id == approval_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def latest_in_lineage(self, lineage_id: uuid.UUID) -> builtins.list[GeneratedDocument]:
        stmt = (
            select(GeneratedDocument)
            .where(GeneratedDocument.lineage_id == lineage_id)
            .order_by(GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc())
            .with_for_update()
        )
        return list((await self.db.execute(stmt)).scalars())

    async def search(
        self,
        *,
        shipment_id: uuid.UUID | None,
        sales_order_id: uuid.UUID | None,
        document_type_code: str | None,
        cursor: str | None,
        limit: int | None,
        quotation_id: uuid.UUID | None = None,
        purchase_order_id: uuid.UUID | None = None,
        exclude_types: Sequence[str] = (),
        inspection_id: uuid.UUID | None = None,
        out_of_date: bool | None = None,  # --- #649
    ) -> tuple[builtins.list[GeneratedDocument], str | None]:
        stmt = select(GeneratedDocument)
        if out_of_date is not None:  # --- #649
            # Scoped like the documents themselves: a member limited to some entities never sees
            # a flagged document of another one (ADR 0130; the subquery is entity-filtered).
            # Current versions only (#1006): a superseded version keeps its flag as history but
            # is not a document to fix any more.
            stmt = stmt.where(
                GeneratedDocument.out_of_date.is_(out_of_date),
                GeneratedDocument.document_id.in_(
                    select(Document.id).where(Document.is_current.is_(True))
                ),
            )
        if inspection_id is not None:
            stmt = stmt.where(GeneratedDocument.inspection_id == inspection_id)
        if quotation_id is not None:
            stmt = stmt.where(GeneratedDocument.quotation_id == quotation_id)
        if purchase_order_id is not None:
            stmt = stmt.where(GeneratedDocument.purchase_order_id == purchase_order_id)
        if exclude_types:
            stmt = stmt.where(GeneratedDocument.document_type_code.not_in(list(exclude_types)))
        if shipment_id is not None:
            stmt = stmt.where(GeneratedDocument.shipment_id == shipment_id)
        if sales_order_id is not None:
            stmt = stmt.where(GeneratedDocument.sales_order_id == sales_order_id)
        if document_type_code:
            stmt = stmt.where(GeneratedDocument.document_type_code == document_type_code)
        return await self.page(
            stmt,
            sort=[GeneratedDocument.created_at, GeneratedDocument.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    # --- #680 one lineage per (type, purpose) of a pack letter (ADR 0710)
    async def latest_with_purpose(
        self, shipment_id: uuid.UUID, document_type_code: str, purpose: str
    ) -> GeneratedDocument | None:
        """The shipment's latest generated document of the type drafted for `purpose`
        (`context.master.pack_form.purpose`), any status; None when there is none."""
        stmt = (
            select(GeneratedDocument)
            .where(
                GeneratedDocument.shipment_id == shipment_id,
                GeneratedDocument.document_type_code == document_type_code,
                GeneratedDocument.context["master"]["pack_form"]["purpose"].astext == purpose,
            )
            .order_by(GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    # --- end #680


def _held_share(
    held: Decimal,
    currency: str,
    shipment_id: uuid.UUID,
    weights: dict[uuid.UUID, Decimal],
    unshipped: Decimal = Decimal(0),
) -> Decimal:
    """Split by cargo value in stable shipment order, assigning each minor unit once."""
    if shipment_id not in weights or not held:
        return Decimal(0)
    if len(weights) == 1 and not unshipped:
        return held
    total = sum(weights.values(), Decimal(0)) + unshipped
    if not total:
        # No priced cargo yet. Keep the advance held until there is a basis for splitting.
        return Decimal(0)
    digits = minor_units(currency)
    unit = Decimal(1).scaleb(-2 if digits is None else -digits)
    before = Decimal(0)
    for sid, weight in weights.items():
        if sid == shipment_id:
            # Round cumulative shares so adjacent slices agree even for odd cents.
            end = (held * (before + weight) / total).quantize(unit, rounding=ROUND_HALF_UP)
            return end - (held * before / total).quantize(unit, rounding=ROUND_HALF_UP)
        before += weight
    return Decimal(0)


class ComposeLookupRepository(BaseRepository[SalesOrder]):
    """Read-only master data the context is built from."""

    model = SalesOrder

    async def sales_order(self, sales_order_id: uuid.UUID) -> SalesOrder | None:
        return await self.db.get(SalesOrder, sales_order_id)

    async def sales_order_lines(self, sales_order_id: uuid.UUID) -> builtins.list[SalesOrderLine]:
        stmt = (
            select(SalesOrderLine)
            .where(SalesOrderLine.sales_order_id == sales_order_id)
            .order_by(SalesOrderLine.line_no, SalesOrderLine.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def quotation(self, quotation_id: uuid.UUID) -> Quotation | None:
        return await self.db.get(Quotation, quotation_id)

    async def live_lc_terms_sheet(self, sales_order_id: uuid.UUID) -> LcTermsSheet | None:
        """The order's draft or sent LC terms sheet (ADR 0137)."""
        stmt = select(LcTermsSheet).where(
            LcTermsSheet.sales_order_id == sales_order_id,
            LcTermsSheet.status.in_([s.value for s in TERMS_SHEET_LIVE]),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def quotation_lines(self, quotation_id: uuid.UUID) -> builtins.list[QuotationLine]:
        stmt = (
            select(QuotationLine)
            .where(QuotationLine.quotation_id == quotation_id)
            .order_by(QuotationLine.line_no, QuotationLine.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def purchase_order(self, purchase_order_id: uuid.UUID) -> PurchaseOrder | None:
        return await self.db.get(PurchaseOrder, purchase_order_id)

    async def purchase_order_lines(
        self, purchase_order_id: uuid.UUID
    ) -> builtins.list[PurchaseOrderLine]:
        stmt = (
            select(PurchaseOrderLine)
            .where(PurchaseOrderLine.purchase_order_id == purchase_order_id)
            .order_by(PurchaseOrderLine.line_no, PurchaseOrderLine.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def sales_order_lines_by_id(
        self, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, SalesOrderLine]:
        if not ids:
            return {}
        stmt = select(SalesOrderLine).where(SalesOrderLine.id.in_(list(ids)))
        return {row.id: row for row in (await self.db.execute(stmt)).scalars()}

    async def products(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Product]:
        """Live products by id, in one query (the loader's lines; no N+1)."""
        if not ids:
            return {}
        stmt = select(Product).where(Product.id.in_(list(set(ids))), Product.archived_at.is_(None))
        return {row.id: row for row in (await self.db.execute(stmt)).scalars()}

    async def letter_of_credit(self, lc_id: uuid.UUID) -> LetterOfCredit | None:
        return await self.db.get(LetterOfCredit, lc_id)

    async def supplier_ids_for_sales_order(self, sales_order_id: uuid.UUID) -> list[uuid.UUID]:
        stmt = (
            select(PurchaseOrder.supplier_id)
            .where(
                PurchaseOrder.sales_order_id == sales_order_id,
                PurchaseOrder.status != "cancelled",
            )
            .order_by(PurchaseOrder.created_at, PurchaseOrder.id)
        )
        return list(dict.fromkeys((await self.db.execute(stmt)).scalars()))

    async def open_blocking(
        self, shipment_id: uuid.UUID, *, sources: Sequence[str]
    ) -> builtins.list[Discrepancy]:
        """Open blocking discrepancies whose subject is one of `sources` (document types)."""
        stmt = select(Discrepancy).where(
            Discrepancy.shipment_id == shipment_id,
            Discrepancy.status == DiscrepancyStatus.OPEN,
            Discrepancy.severity == Severity.BLOCKING,
        )
        rows = list((await self.db.execute(stmt.order_by(Discrepancy.id))).scalars())
        wanted = set(sources)
        return [r for r in rows if r.subject_source and r.subject_source.split("#", 1)[0] in wanted]

    async def count_open_blocking(self, shipment_id: uuid.UUID) -> int:
        stmt = select(Discrepancy.id).where(
            Discrepancy.shipment_id == shipment_id,
            Discrepancy.status == DiscrepancyStatus.OPEN,
            Discrepancy.severity == Severity.BLOCKING,
        )
        return len(list((await self.db.execute(stmt)).scalars()))

    async def invoice_ref(self, shipment_id: uuid.UUID) -> str | None:
        """The number of the shipment's commercial invoice record when it has exactly one issued
        (not draft, not cancelled): the commercial invoice document prints that number."""
        stmt = (
            select(Invoice.ref)
            .where(
                Invoice.shipment_id == shipment_id,
                Invoice.kind == InvoiceKind.COMMERCIAL.value,
                Invoice.status.not_in((InvoiceStatus.DRAFT.value, InvoiceStatus.CANCELLED.value)),
                Invoice.ref.is_not(None),
            )
            .limit(2)
        )
        refs = list((await self.db.execute(stmt)).scalars())
        return refs[0] if len(refs) == 1 else None

    async def shipment_values(
        self, sales_order_id: uuid.UUID, currency: str
    ) -> dict[uuid.UUID, Decimal]:
        """Cargo weights in stable order for cumulative charge rounding."""
        stmt = (
            select(Shipment.id, Shipment.value_amount)
            .where(
                Shipment.sales_order_id == sales_order_id,
                Shipment.archived_at.is_(None),
                Shipment.status != ShipmentStatus.CANCELLED.value,
                or_(Shipment.value_currency == currency, Shipment.value_currency.is_(None)),
            )
            .order_by(Shipment.created_at, Shipment.id)
        )
        return {
            sid: value or Decimal(0) for sid, value in (await self.db.execute(stmt)).tuples().all()
        }

    async def advance_for_shipment(
        self,
        sales_order_id: uuid.UUID,
        currency: str,
        shipment_id: uuid.UUID,
        order_goods: Decimal | None = None,
    ) -> Decimal:
        """Print active applications first, then apportion held money without applying it.

        ADR 0121 keeps the unapplied balance in receipt currency. Explicit applications
        already carry the conversion to invoice currency. Read both in one snapshot.
        """
        held = (
            select(func.coalesce(func.sum(OrderAdvance.amount - OrderAdvance.applied_amount), 0))
            .where(
                OrderAdvance.sales_order_id == sales_order_id,
                OrderAdvance.currency == currency,
                OrderAdvance.status != AdvanceStatus.RELEASED.value,
            )
            .scalar_subquery()
        )
        applied = (
            select(Invoice.shipment_id, func.sum(PaymentAllocation.invoice_amount).label("amount"))
            .join(PaymentAllocation, PaymentAllocation.invoice_id == Invoice.id)
            .join(OrderAdvance, OrderAdvance.id == PaymentAllocation.advance_id)
            .where(
                OrderAdvance.sales_order_id == sales_order_id,
                OrderAdvance.status != AdvanceStatus.RELEASED.value,
                Invoice.currency == currency,
                PaymentAllocation.reversed_at.is_(None),
            )
            .group_by(Invoice.shipment_id)
            .subquery()
        )
        stmt = (
            select(Shipment.id, Shipment.value_amount, applied.c.amount, held)
            .outerjoin(applied, applied.c.shipment_id == Shipment.id)
            .where(
                Shipment.sales_order_id == sales_order_id,
                Shipment.archived_at.is_(None),
                Shipment.status != ShipmentStatus.CANCELLED.value,
                or_(Shipment.value_currency == currency, Shipment.value_currency.is_(None)),
            )
            .order_by(Shipment.created_at, Shipment.id)
        )
        weights: dict[uuid.UUID, Decimal] = {}
        rows = (await self.db.execute(stmt)).tuples().all()
        if not rows:
            return Decimal(0)
        for sid, value, allocated, _ in rows:
            if allocated is None:
                weights[sid] = value or Decimal(0)
            elif sid == shipment_id:
                return Decimal(allocated)
        # Reserve the unshipped share even before the next shipment exists.
        # Explicit applications already consume both their cargo and their money.
        shipped = sum((row[1] or Decimal(0) for row in rows), Decimal(0))
        unshipped = max(Decimal(0), (order_goods or Decimal(0)) - shipped)
        return _held_share(rows[0][3], currency, shipment_id, weights, unshipped)

    async def current_documents(self, shipment_id: uuid.UUID) -> builtins.list[Document]:
        stmt = (
            select(Document)
            .where(Document.shipment_id == shipment_id, Document.is_current.is_(True))
            .order_by(Document.document_type_code, Document.created_at, Document.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def generated_by_documents(
        self, document_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, GeneratedDocument]:
        """The generated rows behind documents, in one query."""
        if not document_ids:
            return {}
        stmt = select(GeneratedDocument).where(
            GeneratedDocument.document_id.in_(list(document_ids))
        )
        return {row.document_id: row for row in (await self.db.execute(stmt)).scalars()}

    async def document_fields(self, document_ids: Sequence[uuid.UUID]) -> list[DocumentField]:
        """Every stored field of these documents, whatever its review status."""
        if not document_ids:
            return []
        stmt = (
            select(DocumentField)
            .where(DocumentField.document_id.in_(list(document_ids)))
            .order_by(DocumentField.document_id, DocumentField.field_key, DocumentField.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def accepted_fields(self, document_ids: Sequence[uuid.UUID]) -> list[DocumentField]:
        """Fields people (or calibrated auto-accept) vouched for, on other current documents."""
        if not document_ids:
            return []
        stmt = (
            select(DocumentField)
            .where(
                DocumentField.document_id.in_(list(document_ids)),
                DocumentField.status.in_(["auto_accepted", "confirmed", "corrected"]),
            )
            .order_by(DocumentField.document_id, DocumentField.field_key, DocumentField.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    # --- #680 the inward remittances an AD bank letter lists (ADR 0710)
    async def remittance_allocations_for_shipment(
        self, shipment_id: uuid.UUID
    ) -> builtins.list[tuple[RemittanceAllocation, InwardRemittance]]:
        """The shipment's allocations that are not reversed, each with its remittance, oldest
        remittance first (one query)."""
        stmt = (
            select(RemittanceAllocation, InwardRemittance)
            .join(InwardRemittance, InwardRemittance.id == RemittanceAllocation.remittance_id)
            .where(
                RemittanceAllocation.shipment_id == shipment_id,
                RemittanceAllocation.reversed_at.is_(None),
            )
            .order_by(
                InwardRemittance.remittance_date,
                InwardRemittance.reference,
                RemittanceAllocation.created_at,
                RemittanceAllocation.id,
            )
        )
        return [(a, r) for a, r in (await self.db.execute(stmt)).all()]

    # --- end #680


@dataclass(frozen=True)
class ComposeRepositories:
    """Everything the compose service reads and writes, on one tenant session."""

    templates: DocumentTemplateRepository
    generated: GeneratedDocumentRepository
    lookups: ComposeLookupRepository
    shipments: ShipmentRepositories
    addresses: PartyAddressRepository
    contacts: ContactRepository
    product_dg: ProductDGRepository
    documents: DocumentRepositories
    approvals: ApprovalRepositories
    check_rules: CheckRuleRepository
    check_runs: CheckRunRepository
    discrepancies: DiscrepancyRepository
    lcs: LetterOfCreditRepository
    lc_documents: LCRequiredDocumentRepository
    lc_conditions: LCConditionRepository
    lc_amendments: LCAmendmentRepository
    numbering: NumberingRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    # Company setup (ADR 0078): the seller's registrations, default bank account and signatures.
    registrations: CompanyRegistrationRepository
    bank_accounts: CompanyBankAccountRepository
    memberships: MembershipRepository
    # Certificates of analysis (ADR 0135): the inspection, its spec version and results.
    quality: QualityRepositories
    # Legal entities (ADR 0130): the seller printed for a non-default entity's records.
    entities: LegalEntityRepository | None = None
    locations: LocationRepository | None = None

    @classmethod
    def on(cls, db: AsyncSession) -> ComposeRepositories:
        return cls(
            templates=DocumentTemplateRepository(db),
            generated=GeneratedDocumentRepository(db),
            lookups=ComposeLookupRepository(db),
            shipments=ShipmentRepositories.from_session(db),
            addresses=PartyAddressRepository(db),
            contacts=ContactRepository(db),
            product_dg=ProductDGRepository(db),
            documents=DocumentRepositories.for_session(db),
            approvals=ApprovalRepositories.on(db),
            check_rules=CheckRuleRepository(db),
            check_runs=CheckRunRepository(db),
            discrepancies=DiscrepancyRepository(db),
            lcs=LetterOfCreditRepository(db),
            lc_documents=LCRequiredDocumentRepository(db),
            lc_conditions=LCConditionRepository(db),
            lc_amendments=LCAmendmentRepository(db),
            numbering=NumberingRepository(db),
            tenants=TenantRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
            registrations=CompanyRegistrationRepository(db),
            bank_accounts=CompanyBankAccountRepository(db),
            memberships=MembershipRepository(db),
            quality=QualityRepositories.on(db),
            entities=LegalEntityRepository(db),
            locations=LocationRepository(db),
        )


# --- #649 out-of-date documents (ADR 0711)
STALENESS_CANDIDATE_CAP = 500
STALENESS_RECENT_DAYS = 180


class GeneratedStalenessRepository(BaseRepository[GeneratedDocument]):
    """Which issued, current generated documents a change to a record can affect. Every query
    is tenant-scoped by RLS; newest first; one more than the cap is read so the caller can log
    that it was reached."""

    model = GeneratedDocument

    def _issued(self) -> Select[GeneratedDocument]:
        return (
            select(GeneratedDocument)
            .join(Document, Document.id == GeneratedDocument.document_id)
            .where(
                GeneratedDocument.status == GeneratedStatus.ISSUED.value,
                Document.is_current.is_(True),
                GeneratedDocument.document_type_code != ComposeDocType.LABELS.value,
            )
            .order_by(GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc())
            .limit(STALENESS_CANDIDATE_CAP + 1)
        )

    async def _run(self, stmt: Select[GeneratedDocument]) -> builtins.list[GeneratedDocument]:
        return list((await self.db.execute(stmt)).scalars())

    async def any_issued(self) -> bool:
        stmt = select(exists().where(GeneratedDocument.status == GeneratedStatus.ISSUED.value))
        return bool((await self.db.execute(stmt)).scalar())

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[GeneratedDocument]:
        return await self._run(self._issued().where(GeneratedDocument.shipment_id == shipment_id))

    async def for_sales_order(self, sales_order_id: uuid.UUID) -> builtins.list[GeneratedDocument]:
        shipments = select(Shipment.id).where(Shipment.sales_order_id == sales_order_id)
        return await self._run(
            self._issued().where(
                or_(
                    GeneratedDocument.sales_order_id == sales_order_id,
                    GeneratedDocument.shipment_id.in_(shipments),
                )
            )
        )

    async def for_invoice(self, invoice_id: uuid.UUID) -> builtins.list[GeneratedDocument]:
        invoice = await self.db.get(Invoice, invoice_id)
        if invoice is None:
            return []
        if invoice.shipment_id is not None:
            return await self.for_shipment(invoice.shipment_id)
        if invoice.sales_order_id is not None:
            return await self.for_sales_order(invoice.sales_order_id)
        return []

    async def for_party(
        self, party_id: uuid.UUID, *, since: datetime
    ) -> builtins.list[GeneratedDocument]:
        matches = func.jsonb_path_exists(
            GeneratedDocument.context,
            literal_column("'$.** ? (@ == $id)'::jsonpath"),
            func.jsonb_build_object(literal_column("'id'"), cast(str(party_id), Text)),
        )
        return await self._run(self._issued().where(GeneratedDocument.created_at >= since, matches))

    async def recent(self, *, since: datetime) -> builtins.list[GeneratedDocument]:
        return await self._run(self._issued().where(GeneratedDocument.created_at >= since))

    async def template(self, template_id: uuid.UUID) -> DocumentTemplate | None:
        return await self.db.get(DocumentTemplate, template_id)


# --- end #649
