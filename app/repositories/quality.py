"""Product quality data access (ADRs 0133-0135): specifications and their parameters, product
certificates, approved suppliers, inspections and their results. Tenant-scoped through RLS.

Lists load children for a whole page in one query per kind, never per row.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.order_constants import PurchaseOrderStatus
from app.core.quality_constants import InspectionStatus, SpecStatus
from app.core.subjects import SubjectType
from app.models.buying import Lot
from app.models.compose import GeneratedDocument
from app.models.document import Document, DocumentField
from app.models.orders import PurchaseOrder, PurchaseOrderLine
from app.models.party import Party
from app.models.product import Product
from app.models.quality import (
    Inspection,
    InspectionResult,
    ProductCertificate,
    ProductSpec,
    ProductSpecParameter,
    ProductSupplier,
)
from app.models.shipment import Shipment, ShipmentLine
from app.repositories.archive import SAMPLE, Dependents
from app.repositories.base import BaseRepository
from app.schemas.quality import InspectionFilters


@dataclass(frozen=True)
class PartyRef:
    id: uuid.UUID
    name: str
    roles: tuple[str, ...]
    archived: bool


@dataclass(frozen=True)
class PurchasePrice:
    """The newest price we agreed with a supplier for a product on a purchase order."""

    supplier_id: uuid.UUID
    unit_price: Decimal
    currency: str
    unit: str
    on: date
    purchase_order_id: uuid.UUID
    purchase_order_ref: str


@dataclass(frozen=True)
class OrderLineRef:
    header_id: uuid.UUID
    line_id: uuid.UUID
    product_id: uuid.UUID | None
    header_ref: str | None


# ---------------------------------------------------------------- specifications


class ProductSpecRepository(BaseRepository[ProductSpec]):
    model = ProductSpec

    async def get_for_product(
        self, product_id: uuid.UUID, spec_id: uuid.UUID, *, lock: bool = False
    ) -> ProductSpec | None:
        stmt = select(ProductSpec).where(
            ProductSpec.id == spec_id, ProductSpec.product_id == product_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        product_id: uuid.UUID,
        *,
        grade: str | None,
        status: str | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[ProductSpec], str | None]:
        stmt = select(ProductSpec).where(ProductSpec.product_id == product_id)
        if not include_archived:
            stmt = stmt.where(ProductSpec.archived_at.is_(None))
        if grade is not None:
            stmt = stmt.where(func.lower(ProductSpec.grade) == grade.strip().lower())
        if status is not None:
            stmt = stmt.where(ProductSpec.status == status)
        return await self.page(
            stmt,
            sort=[ProductSpec.grade, ProductSpec.revision, ProductSpec.id],
            cursor=cursor,
            limit=limit,
        )

    async def next_revision(self, product_id: uuid.UUID, grade: str) -> int:
        stmt = select(func.coalesce(func.max(ProductSpec.revision), 0)).where(
            ProductSpec.product_id == product_id, ProductSpec.grade == grade
        )
        return int((await self.db.execute(stmt)).scalar_one()) + 1

    async def active_for(
        self, product_id: uuid.UUID, grade: str, *, lock: bool = False
    ) -> ProductSpec | None:
        stmt = select(ProductSpec).where(
            ProductSpec.product_id == product_id,
            ProductSpec.grade == grade,
            ProductSpec.status == SpecStatus.ACTIVE.value,
            ProductSpec.archived_at.is_(None),
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def applying_on(
        self, product_id: uuid.UUID, on: date, *, grade: str | None = None
    ) -> builtins.list[ProductSpec]:
        """Frozen versions whose period contains `on` (newest revision first)."""
        stmt = select(ProductSpec).where(
            ProductSpec.product_id == product_id,
            ProductSpec.archived_at.is_(None),
            ProductSpec.status.in_([SpecStatus.ACTIVE.value, SpecStatus.SUPERSEDED.value]),
            ProductSpec.effective_from <= on,
            or_(ProductSpec.effective_to.is_(None), ProductSpec.effective_to >= on),
        )
        if grade is not None:
            stmt = stmt.where(ProductSpec.grade == grade)
        stmt = stmt.order_by(ProductSpec.grade, ProductSpec.revision.desc())
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def by_ids(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, ProductSpec]:
        if not ids:
            return {}
        stmt = select(ProductSpec).where(ProductSpec.id.in_(set(ids)))
        return {s.id: s for s in (await self.db.execute(stmt)).scalars()}


class ProductSpecParameterRepository(BaseRepository[ProductSpecParameter]):
    model = ProductSpecParameter

    async def for_spec(self, spec_id: uuid.UUID) -> builtins.list[ProductSpecParameter]:
        stmt = (
            select(ProductSpecParameter)
            .where(ProductSpecParameter.spec_id == spec_id)
            .order_by(ProductSpecParameter.position, ProductSpecParameter.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def for_specs(
        self, spec_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[ProductSpecParameter]]:
        out: dict[uuid.UUID, builtins.list[ProductSpecParameter]] = {s: [] for s in spec_ids}
        if not spec_ids:
            return out
        stmt = (
            select(ProductSpecParameter)
            .where(ProductSpecParameter.spec_id.in_(set(spec_ids)))
            .order_by(ProductSpecParameter.position, ProductSpecParameter.id)
        )
        for row in (await self.db.execute(stmt)).scalars():
            out[row.spec_id].append(row)
        return out

    async def replace(self, spec_id: uuid.UUID, rows: Sequence[ProductSpecParameter]) -> None:
        await self.db.execute(
            delete(ProductSpecParameter).where(ProductSpecParameter.spec_id == spec_id)
        )
        await self.db.flush()
        self.db.add_all(rows)
        await self.db.flush()


# ---------------------------------------------------------------- certificates


class ProductCertificateRepository(BaseRepository[ProductCertificate]):
    model = ProductCertificate

    async def get_for_product(
        self, product_id: uuid.UUID, certificate_id: uuid.UUID, *, lock: bool = False
    ) -> ProductCertificate | None:
        stmt = select(ProductCertificate).where(
            ProductCertificate.id == certificate_id, ProductCertificate.product_id == product_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_live(self, certificate_id: uuid.UUID) -> ProductCertificate | None:
        stmt = select(ProductCertificate).where(
            ProductCertificate.id == certificate_id, ProductCertificate.archived_at.is_(None)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        product_id: uuid.UUID,
        *,
        certificate_type: str | None,
        expires_before: date | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[ProductCertificate], str | None]:
        stmt = select(ProductCertificate).where(ProductCertificate.product_id == product_id)
        if not include_archived:
            stmt = stmt.where(ProductCertificate.archived_at.is_(None))
        if certificate_type is not None:
            stmt = stmt.where(ProductCertificate.certificate_type == certificate_type)
        if expires_before is not None:
            stmt = stmt.where(ProductCertificate.valid_to <= expires_before)
        return await self.page(
            stmt,
            sort=[ProductCertificate.certificate_type, ProductCertificate.id],
            cursor=cursor,
            limit=limit,
        )

    async def live_for_product(self, product_id: uuid.UUID) -> builtins.list[ProductCertificate]:
        stmt = (
            select(ProductCertificate)
            .where(
                ProductCertificate.product_id == product_id,
                ProductCertificate.archived_at.is_(None),
            )
            .order_by(ProductCertificate.certificate_type, ProductCertificate.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())


# ---------------------------------------------------------------- suppliers


class ProductSupplierRepository(BaseRepository[ProductSupplier]):
    model = ProductSupplier

    async def get_for_product(
        self, product_id: uuid.UUID, row_id: uuid.UUID, *, lock: bool = False
    ) -> ProductSupplier | None:
        stmt = select(ProductSupplier).where(
            ProductSupplier.id == row_id, ProductSupplier.product_id == product_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def live_for(
        self, product_id: uuid.UUID, supplier_id: uuid.UUID
    ) -> ProductSupplier | None:
        stmt = select(ProductSupplier).where(
            ProductSupplier.product_id == product_id,
            ProductSupplier.supplier_id == supplier_id,
            ProductSupplier.archived_at.is_(None),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        product_id: uuid.UUID,
        *,
        approval_status: str | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[ProductSupplier], str | None]:
        stmt = select(ProductSupplier).where(ProductSupplier.product_id == product_id)
        if not include_archived:
            stmt = stmt.where(ProductSupplier.archived_at.is_(None))
        if approval_status is not None:
            stmt = stmt.where(ProductSupplier.approval_status == approval_status)
        return await self.page(
            stmt,
            sort=[ProductSupplier.created_at, ProductSupplier.id],
            cursor=cursor,
            limit=limit,
        )

    async def clear_preferred(self, product_id: uuid.UUID, *, keep: uuid.UUID | None) -> None:
        stmt = update(ProductSupplier).where(
            ProductSupplier.product_id == product_id, ProductSupplier.preferred.is_(True)
        )
        if keep is not None:
            stmt = stmt.where(ProductSupplier.id != keep)
        # A displaced supplier can still be open in another editor.
        await self.db.execute(stmt.values(preferred=False, version=ProductSupplier.version + 1))

    async def purchase_prices(
        self, product_id: uuid.UUID, supplier_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, PurchasePrice]:
        """Per supplier, the newest purchase-order price for the product (orders issued, not
        drafts or cancelled ones). One query for the page."""
        if not supplier_ids:
            return {}
        ranked = (
            select(
                PurchaseOrder.supplier_id.label("supplier_id"),
                PurchaseOrderLine.unit_price.label("unit_price"),
                PurchaseOrder.currency.label("currency"),
                PurchaseOrderLine.unit.label("unit"),
                func.date(PurchaseOrder.created_at).label("on"),
                PurchaseOrder.id.label("po_id"),
                PurchaseOrder.ref.label("po_ref"),
                func.row_number()
                .over(
                    partition_by=PurchaseOrder.supplier_id,
                    order_by=(PurchaseOrder.created_at.desc(), PurchaseOrderLine.id.desc()),
                )
                .label("rank"),
            )
            .join(PurchaseOrderLine, PurchaseOrderLine.purchase_order_id == PurchaseOrder.id)
            .where(
                PurchaseOrderLine.product_id == product_id,
                PurchaseOrder.supplier_id.in_(set(supplier_ids)),
                PurchaseOrderLine.unit_price.is_not(None),
                PurchaseOrder.status.not_in(
                    [PurchaseOrderStatus.DRAFT.value, PurchaseOrderStatus.CANCELLED.value]
                ),
            )
            .subquery()
        )
        stmt = select(ranked).where(ranked.c.rank == 1)
        out: dict[uuid.UUID, PurchasePrice] = {}
        for row in (await self.db.execute(stmt)).mappings():
            out[row["supplier_id"]] = PurchasePrice(
                supplier_id=row["supplier_id"],
                unit_price=row["unit_price"],
                currency=row["currency"],
                unit=row["unit"],
                on=row["on"],
                purchase_order_id=row["po_id"],
                purchase_order_ref=row["po_ref"],
            )
        return out


# ---------------------------------------------------------------- inspections


class InspectionRepository(BaseRepository[Inspection]):
    model = Inspection

    async def get_one(self, inspection_id: uuid.UUID, *, lock: bool = False) -> Inspection | None:
        stmt = select(Inspection).where(Inspection.id == inspection_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self, filters: InspectionFilters, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[Inspection], str | None]:
        where: list[ColumnElement[bool]] = []
        f = filters
        for column, value in (
            (Inspection.status, f.status),
            (Inspection.outcome, f.outcome),
            (Inspection.product_id, f.product_id),
            (Inspection.spec_id, f.spec_id),
            (Inspection.purchase_order_id, f.purchase_order_id),
            (Inspection.shipment_id, f.shipment_id),
            (Inspection.lot_id, f.lot_id),
            (Inspection.goods_receipt_id, f.goods_receipt_id),
        ):
            if value is not None:
                where.append(column == value)
        if f.inspected_from is not None:
            where.append(Inspection.inspected_on >= f.inspected_from)
        if f.inspected_to is not None:
            where.append(Inspection.inspected_on <= f.inspected_to)
        if f.q:
            pattern = f"%{f.q.strip()}%"
            where.append(or_(Inspection.ref.ilike(pattern), Inspection.batch_number.ilike(pattern)))
        stmt = select(Inspection).where(and_(*where)) if where else select(Inspection)
        return await self.page(
            stmt,
            sort=[Inspection.inspected_on, Inspection.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def using_spec(self, spec_id: uuid.UUID) -> Dependents | None:
        """Inspections (not cancelled) judged against a spec version: they block archiving it."""
        live = (
            Inspection.spec_id == spec_id,
            Inspection.status != InspectionStatus.CANCELLED.value,
        )
        count = int(
            (
                await self.db.execute(select(func.count()).select_from(Inspection).where(*live))
            ).scalar_one()
        )
        if count == 0:
            return None
        refs = (
            await self.db.execute(
                select(Inspection.ref).where(*live).order_by(Inspection.ref).limit(SAMPLE)
            )
        ).scalars()
        return Dependents(SubjectType.INSPECTION, count, [str(r) for r in refs])

    async def latest_for_lot(self, lot_id: uuid.UUID) -> Inspection | None:
        """The newest completed quality check of a lot (the stock module's QC status)."""
        stmt = (
            select(Inspection)
            .where(
                Inspection.lot_id == lot_id,
                Inspection.status == InspectionStatus.COMPLETED.value,
            )
            .order_by(Inspection.inspected_on.desc(), Inspection.completed_at.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def coa_documents(
        self, inspection_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, GeneratedDocument]:
        """Each inspection's newest generated certificate of analysis."""
        if not inspection_ids:
            return {}
        stmt = (
            select(GeneratedDocument)
            .where(GeneratedDocument.inspection_id.in_(set(inspection_ids)))
            .order_by(GeneratedDocument.created_at.desc(), GeneratedDocument.id.desc())
        )
        out: dict[uuid.UUID, GeneratedDocument] = {}
        for row in (await self.db.execute(stmt)).scalars():
            if row.inspection_id is not None:
                out.setdefault(row.inspection_id, row)
        return out


class InspectionResultRepository(BaseRepository[InspectionResult]):
    model = InspectionResult

    async def for_inspection(self, inspection_id: uuid.UUID) -> builtins.list[InspectionResult]:
        stmt = (
            select(InspectionResult)
            .where(InspectionResult.inspection_id == inspection_id)
            .order_by(InspectionResult.created_at, InspectionResult.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def for_inspections(
        self, inspection_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[InspectionResult]]:
        out: dict[uuid.UUID, builtins.list[InspectionResult]] = {i: [] for i in inspection_ids}
        if not inspection_ids:
            return out
        stmt = (
            select(InspectionResult)
            .where(InspectionResult.inspection_id.in_(set(inspection_ids)))
            .order_by(InspectionResult.created_at, InspectionResult.id)
        )
        for row in (await self.db.execute(stmt)).scalars():
            out[row.inspection_id].append(row)
        return out

    async def add_all(self, rows: Sequence[InspectionResult]) -> None:
        if rows:
            self.db.add_all(rows)
            await self.db.flush()

    async def remove(self, rows: Sequence[InspectionResult]) -> None:
        for row in rows:
            await self.db.delete(row)
        await self.db.flush()


# ---------------------------------------------------------------- lookups


class QualityLookups:
    """Records the quality module links to (parties, order and shipment lines, documents)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def parties(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, PartyRef]:
        if not ids:
            return {}
        stmt = select(
            Party.id,
            func.coalesce(Party.display_name, Party.legal_name),
            Party.roles,
            Party.archived_at,
        ).where(Party.id.in_(set(ids)))
        return {
            row[0]: PartyRef(row[0], str(row[1]), tuple(row[2] or ()), row[3] is not None)
            for row in (await self.db.execute(stmt)).all()
        }

    async def product(self, product_id: uuid.UUID) -> Product | None:
        return await self.db.get(Product, product_id)

    async def products(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Product]:
        if not ids:
            return {}
        stmt = select(Product).where(Product.id.in_(set(ids)))
        return {p.id: p for p in (await self.db.execute(stmt)).scalars()}

    async def purchase_order(self, po_id: uuid.UUID) -> PurchaseOrder | None:
        return await self.db.get(PurchaseOrder, po_id)

    async def purchase_order_line(self, line_id: uuid.UUID) -> OrderLineRef | None:
        stmt = (
            select(
                PurchaseOrderLine.purchase_order_id,
                PurchaseOrderLine.id,
                PurchaseOrderLine.product_id,
                PurchaseOrder.ref,
            )
            .join(PurchaseOrder, PurchaseOrder.id == PurchaseOrderLine.purchase_order_id)
            .where(PurchaseOrderLine.id == line_id)
        )
        row = (await self.db.execute(stmt)).one_or_none()
        return OrderLineRef(row[0], row[1], row[2], row[3]) if row else None

    async def lot_product(self, lot_id: uuid.UUID) -> uuid.UUID | None:
        return await self.db.scalar(select(Lot.product_id).where(Lot.id == lot_id))

    async def shipment(self, shipment_id: uuid.UUID) -> Shipment | None:
        return await self.db.get(Shipment, shipment_id)

    async def shipment_line(self, line_id: uuid.UUID) -> OrderLineRef | None:
        stmt = (
            select(ShipmentLine.shipment_id, ShipmentLine.id, ShipmentLine.product_id, Shipment.ref)
            .join(Shipment, Shipment.id == ShipmentLine.shipment_id)
            .where(ShipmentLine.id == line_id)
        )
        row = (await self.db.execute(stmt)).one_or_none()
        return OrderLineRef(row[0], row[1], row[2], row[3]) if row else None

    async def documents(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Document]:
        if not ids:
            return {}
        stmt = select(Document).where(Document.id.in_(set(ids)))
        return {d.id: d for d in (await self.db.execute(stmt)).scalars()}

    async def document_rows(
        self, document_id: uuid.UUID, prefix: str
    ) -> builtins.list[DocumentField]:
        """A document's row fields with keys starting `prefix` (a CoA's results table)."""
        stmt = (
            select(DocumentField)
            .where(
                DocumentField.document_id == document_id,
                DocumentField.field_key.startswith(prefix),
                DocumentField.row_index.is_not(None),
            )
            .order_by(DocumentField.row_index, DocumentField.field_key)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())


@dataclass(frozen=True)
class QualityRepositories:
    specs: ProductSpecRepository
    parameters: ProductSpecParameterRepository
    certificates: ProductCertificateRepository
    suppliers: ProductSupplierRepository
    inspections: InspectionRepository
    results: InspectionResultRepository
    lookups: QualityLookups

    @classmethod
    def on(cls, db: AsyncSession) -> QualityRepositories:
        return cls(
            specs=ProductSpecRepository(db),
            parameters=ProductSpecParameterRepository(db),
            certificates=ProductCertificateRepository(db),
            suppliers=ProductSupplierRepository(db),
            inspections=InspectionRepository(db),
            results=InspectionResultRepository(db),
            lookups=QualityLookups(db),
        )
