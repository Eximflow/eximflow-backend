"""Buying and stock repositories (ADRs 0139-0141): goods receipts, lots, the stock ledger,
allocations, supplier bills, purchasing settings and the master-data reads these services need.

Every query runs in the caller's RLS transaction (`tenant_session`): another workspace's rows are
never seen. Writes that must not race (a lot's quantities, a PO's received quantities, a bill's
matching) take row locks here (`get_one(lock=True)`, `lock_lots`).
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    case,
    delete,
    func,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.buying_constants import (
    DEFAULT_EXPIRY_ALERT_DAYS,
    LIVE_BILL_STATUSES,
    AllocationStatus,
    GoodsReceiptStatus,
    LotStatus,
    MatchType,
    VendorBillStatus,
)
from app.core.ids import new_id
from app.core.pagination import CursorValue, clamp_limit, decode_cursor, encode_cursor
from app.models.buying import (
    GoodsReceipt,
    GoodsReceiptLine,
    Lot,
    LotAllocation,
    PurchasingSettings,
    StockMovement,
    VendorBill,
    VendorBillAllocation,
    VendorBillLine,
)
from app.models.entity import Location
from app.models.job_work import JobWorkReceiptLine
from app.models.master_list import MasterListEntry
from app.models.orders import PurchaseOrder, PurchaseOrderLine, SalesOrder, SalesOrderLine
from app.models.party import Party
from app.models.product import Product
from app.models.product_catalog import ProductUnit
from app.models.reference import Unit
from app.models.shipment import Container, Shipment, ShipmentLine
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.base import BaseRepository
from app.repositories.identity import TenantRepository
from app.repositories.master_list import custom_unit_entries
from app.repositories.orders import PurchaseOrderLineRepository
from app.repositories.reliability import TimerRepository


def _like(q: str) -> str:
    escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# ---------------------------------------------------------------- goods receipts


@dataclass(frozen=True)
class ReceiptFilters:
    purchase_order_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None
    statuses: tuple[str, ...] | None = None
    q: str | None = None


class GoodsReceiptRepository(BaseRepository[GoodsReceipt]):
    model = GoodsReceipt

    async def get_one(self, id: uuid.UUID, *, lock: bool = False) -> GoodsReceipt | None:
        stmt = select(GoodsReceipt).where(GoodsReceipt.id == id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self, filters: ReceiptFilters, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[GoodsReceipt], str | None]:
        stmt = select(GoodsReceipt)
        if filters.purchase_order_id is not None:
            stmt = stmt.where(GoodsReceipt.purchase_order_id == filters.purchase_order_id)
        if filters.supplier_id is not None:
            stmt = stmt.where(GoodsReceipt.supplier_id == filters.supplier_id)
        if filters.statuses:
            stmt = stmt.where(GoodsReceipt.status.in_(filters.statuses))
        if filters.q:
            pattern = _like(filters.q)
            stmt = stmt.where(
                or_(
                    GoodsReceipt.ref.ilike(pattern, escape="\\"),
                    GoodsReceipt.delivery_reference.ilike(pattern, escape="\\"),
                )
            )
        return await self.page(
            stmt,
            sort=[GoodsReceipt.created_at, GoodsReceipt.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def for_purchase_order(
        self, purchase_order_id: uuid.UUID, *, posted_only: bool = True
    ) -> builtins.list[GoodsReceipt]:
        stmt = select(GoodsReceipt).where(GoodsReceipt.purchase_order_id == purchase_order_id)
        if posted_only:
            stmt = stmt.where(GoodsReceipt.status == GoodsReceiptStatus.POSTED.value)
        return list((await self.db.execute(stmt.order_by(GoodsReceipt.created_at))).scalars())


class GoodsReceiptLineRepository(BaseRepository[GoodsReceiptLine]):
    model = GoodsReceiptLine

    async def for_receipts(
        self, receipt_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[GoodsReceiptLine]]:
        out: dict[uuid.UUID, builtins.list[GoodsReceiptLine]] = {i: [] for i in receipt_ids}
        if not receipt_ids:
            return out
        stmt = (
            select(GoodsReceiptLine)
            .where(GoodsReceiptLine.goods_receipt_id.in_(receipt_ids))
            .order_by(GoodsReceiptLine.goods_receipt_id, GoodsReceiptLine.line_no)
        )
        for ln in (await self.db.execute(stmt)).scalars():
            out[ln.goods_receipt_id].append(ln)
        return out

    async def add_all(self, lines: Sequence[GoodsReceiptLine]) -> None:
        self.db.add_all(lines)
        await self.db.flush()


# ---------------------------------------------------------------- lots


@dataclass(frozen=True)
class LotFilters:
    product_id: uuid.UUID | None = None
    place_id: uuid.UUID | None = None
    goods_receipt_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None
    statuses: tuple[str, ...] | None = None
    # Lots expiring on or before this date (expired ones included).
    expiring_by: date | None = None
    with_stock_only: bool = False
    q: str | None = None


@dataclass(frozen=True)
class StockRow:
    """One row of `GET /stock`: a product, a product in a place, or a lot."""

    product_id: uuid.UUID
    unit: str
    on_hand: Decimal
    allocated: Decimal
    available: Decimal
    lots: int
    earliest_expiry: date | None
    place_id: uuid.UUID | None = None
    destination: str | None = None
    location_id: uuid.UUID | None = None
    container_id: uuid.UUID | None = None
    lot: Lot | None = None


def _lot_where(filters: LotFilters) -> list[ColumnElement[bool]]:
    where: list[ColumnElement[bool]] = []
    if filters.statuses:
        where.append(Lot.status.in_(filters.statuses))
    if filters.product_id is not None:
        where.append(Lot.product_id == filters.product_id)
    if filters.place_id is not None:
        where.append(Lot.place_id == filters.place_id)
    if filters.goods_receipt_id is not None:
        where.append(Lot.goods_receipt_id == filters.goods_receipt_id)
    if filters.supplier_id is not None:
        where.append(Lot.supplier_id == filters.supplier_id)
    if filters.expiring_by is not None:
        where.append(Lot.expires_on <= filters.expiring_by)
    if filters.with_stock_only:
        where.append(Lot.on_hand_qty > 0)
    if filters.q:
        pattern = _like(filters.q)
        where.append(
            or_(
                Lot.ref.ilike(pattern, escape="\\"),
                Lot.batch_number.ilike(pattern, escape="\\"),
                Lot.product_id.in_(
                    select(Product.id).where(
                        or_(
                            Product.sku.ilike(pattern, escape="\\"),
                            Product.name.ilike(pattern, escape="\\"),
                        ),
                    )
                ),
            )
        )
    return where


def _available(today: date) -> ColumnElement[Decimal]:
    """Free stock of a lot that can be used today: available status and not expired."""
    return case(
        (
            and_(Lot.status == LotStatus.AVAILABLE.value, Lot.expiry_sort >= today),
            Lot.on_hand_qty - Lot.allocated_qty,
        ),
        else_=Decimal(0),
    )


class LotRepository(BaseRepository[Lot]):
    model = Lot

    async def get_one(self, id: uuid.UUID, *, lock: bool = False) -> Lot | None:
        stmt = select(Lot).where(Lot.id == id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lock_many(self, ids: Sequence[uuid.UUID]) -> builtins.list[Lot]:
        """Row locks in id order (no deadlocks between two reversals)."""
        if not ids:
            return []
        stmt = select(Lot).where(Lot.id.in_(ids)).order_by(Lot.id).with_for_update()
        return list((await self.db.execute(stmt)).scalars())

    async def search(
        self, filters: LotFilters, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[Lot], str | None]:
        stmt = select(Lot).where(*_lot_where(filters))
        return await self.page(stmt, sort=[Lot.expiry_sort, Lot.id], cursor=cursor, limit=limit)

    async def for_receipt(self, goods_receipt_id: uuid.UUID) -> builtins.list[Lot]:
        stmt = select(Lot).where(Lot.goods_receipt_id == goods_receipt_id).order_by(Lot.id)
        return list((await self.db.execute(stmt)).scalars())

    async def fefo_candidates(
        self, product_id: uuid.UUID, place_id: uuid.UUID | None
    ) -> builtins.list[Lot]:
        """Live lots of the product that still have stock (status filtered by the planner)."""
        stmt = select(Lot).where(
            Lot.product_id == product_id,
            Lot.status != LotStatus.REVERSED.value,
            Lot.on_hand_qty > 0,
        )
        if place_id is not None:
            stmt = stmt.where(Lot.place_id == place_id)
        return list((await self.db.execute(stmt.order_by(Lot.expiry_sort, Lot.id))).scalars())

    # ------------------------------------------------------------ stock views

    async def stock(
        self,
        group_by: str,
        filters: LotFilters,
        *,
        today: date,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[StockRow], str | None]:
        """Stock grouped by product, by product within a place, or per lot (keyset pages)."""
        live = [Lot.status != LotStatus.REVERSED.value, *_lot_where(filters)]
        size = clamp_limit(limit)
        if group_by == "lot":
            lots, next_cursor = await self.page(
                select(Lot).where(*live), sort=[Lot.expiry_sort, Lot.id], cursor=cursor, limit=size
            )
            rows = [
                StockRow(
                    product_id=lot.product_id,
                    unit=lot.unit,
                    on_hand=lot.on_hand_qty,
                    allocated=lot.allocated_qty,
                    available=(
                        lot.on_hand_qty - lot.allocated_qty
                        if lot.status == LotStatus.AVAILABLE.value and lot.expiry_sort >= today
                        else Decimal(0)
                    ),
                    lots=1,
                    earliest_expiry=lot.expires_on,
                    place_id=lot.place_id,
                    destination=lot.destination,
                    location_id=lot.location_id,
                    container_id=lot.container_id,
                    lot=lot,
                )
                for lot in lots
            ]
            return rows, next_cursor

        by_place = group_by == "location"
        keys: list[Any] = (
            [Lot.place_id, Lot.product_id, Lot.unit] if by_place else [Lot.product_id, Lot.unit]
        )
        # A place is a container or a location (ids never collide): one destination per group.
        extra: list[Any] = [func.min(Lot.destination).label("destination")] if by_place else []
        grouped = (
            select(
                *keys,
                func.sum(Lot.on_hand_qty).label("on_hand"),
                func.sum(Lot.allocated_qty).label("allocated"),
                func.sum(_available(today)).label("available"),
                func.count().label("lots"),
                func.min(Lot.expires_on).label("earliest_expiry"),
                *extra,
            )
            .where(*live)
            .group_by(*keys)
            .subquery("stock")
        )
        key_cols = [grouped.c[k.key] for k in keys]
        stmt: Select[Any] = select(grouped)
        if cursor is not None:
            after = decode_cursor(cursor, arity=len(key_cols))
            stmt = stmt.where(tuple_(*key_cols) > tuple_(*after))
        result = (await self.db.execute(stmt.order_by(*key_cols).limit(size + 1))).mappings()
        records = list(result)
        more = len(records) > size
        records = records[:size]
        rows = [
            StockRow(
                product_id=r["product_id"],
                unit=r["unit"],
                on_hand=r["on_hand"],
                allocated=r["allocated"],
                available=r["available"],
                lots=int(r["lots"]),
                earliest_expiry=r["earliest_expiry"],
                place_id=r.get("place_id"),
                destination=r.get("destination"),
                location_id=r.get("place_id") if r.get("destination") == "warehouse" else None,
                container_id=r.get("place_id") if r.get("destination") == "container" else None,
            )
            for r in records
        ]
        next_cursor = None
        if more:
            last = records[-1]
            values: tuple[CursorValue, ...] = tuple(last[k.key] for k in keys)
            next_cursor = encode_cursor(values)
        return rows, next_cursor


# ---------------------------------------------------------------- allocations and the ledger


@dataclass(frozen=True)
class TargetAllocation:
    """An active allocation's remaining quantity, in its lot's unit, for a target line."""

    quantity: Decimal
    unit: str


class LotAllocationRepository(BaseRepository[LotAllocation]):
    model = LotAllocation

    async def for_lot(self, lot_id: uuid.UUID) -> builtins.list[LotAllocation]:
        stmt = (
            select(LotAllocation)
            .where(LotAllocation.lot_id == lot_id)
            .order_by(LotAllocation.created_at, LotAllocation.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_on_lot(self, lot_id: uuid.UUID, allocation_id: uuid.UUID) -> LotAllocation | None:
        stmt = select(LotAllocation).where(
            LotAllocation.id == allocation_id, LotAllocation.lot_id == lot_id
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def active_for_target(
        self,
        *,
        sales_order_line_id: uuid.UUID | None = None,
        shipment_line_id: uuid.UUID | None = None,
    ) -> builtins.list[TargetAllocation]:
        stmt = select(LotAllocation.quantity - LotAllocation.issued_qty, Lot.unit).join(
            Lot, Lot.id == LotAllocation.lot_id
        )
        stmt = stmt.where(LotAllocation.status == AllocationStatus.ACTIVE.value)
        if sales_order_line_id is not None:
            stmt = stmt.where(LotAllocation.sales_order_line_id == sales_order_line_id)
        else:
            stmt = stmt.where(LotAllocation.shipment_line_id == shipment_line_id)
        return [TargetAllocation(r[0], r[1]) for r in (await self.db.execute(stmt)).all()]

    async def active_on_lots(self, lot_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        if not lot_ids:
            return set()
        stmt = select(LotAllocation.lot_id).where(
            LotAllocation.lot_id.in_(lot_ids),
            LotAllocation.status == AllocationStatus.ACTIVE.value,
        )
        return set((await self.db.execute(stmt)).scalars())


class StockMovementRepository(BaseRepository[StockMovement]):
    model = StockMovement

    async def for_lot(self, lot_id: uuid.UUID, *, limit: int) -> builtins.list[StockMovement]:
        """The newest `limit` movements, oldest first."""
        stmt = (
            select(StockMovement)
            .where(StockMovement.lot_id == lot_id)
            .order_by(StockMovement.created_at.desc(), StockMovement.id.desc())
            .limit(limit)
        )
        return list(reversed(list((await self.db.execute(stmt)).scalars())))

    async def lots_moved_since_receipt(self, lot_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Lots with any movement other than their receipt."""
        if not lot_ids:
            return set()
        stmt = select(StockMovement.lot_id).where(
            StockMovement.lot_id.in_(lot_ids), StockMovement.kind != "receipt"
        )
        return set((await self.db.execute(stmt)).scalars())


# ---------------------------------------------------------------- supplier bills


@dataclass(frozen=True)
class BillFilters:
    purchase_order_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None
    statuses: tuple[str, ...] | None = None
    match_statuses: tuple[str, ...] | None = None
    due_by: date | None = None
    q: str | None = None
    include_archived: bool = False
    # #196 service bills (ADR 0370).
    kind: str | None = None
    shipment_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    cost_category: str | None = None


def _live_bill() -> list[ColumnElement[bool]]:
    return [
        VendorBill.status.in_([s.value for s in LIVE_BILL_STATUSES]),
        VendorBill.archived_at.is_(None),
    ]


class VendorBillRepository(BaseRepository[VendorBill]):
    model = VendorBill

    async def get_one(self, id: uuid.UUID, *, lock: bool = False) -> VendorBill | None:
        stmt = select(VendorBill).where(VendorBill.id == id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self, filters: BillFilters, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[VendorBill], str | None]:
        stmt = select(VendorBill)
        if not filters.include_archived:
            stmt = stmt.where(VendorBill.archived_at.is_(None))
        if filters.purchase_order_id is not None:
            stmt = stmt.where(VendorBill.purchase_order_id == filters.purchase_order_id)
        if filters.supplier_id is not None:
            stmt = stmt.where(VendorBill.supplier_id == filters.supplier_id)
        if filters.statuses:
            stmt = stmt.where(VendorBill.status.in_(filters.statuses))
        if filters.match_statuses:
            stmt = stmt.where(VendorBill.match_status.in_(filters.match_statuses))
        if filters.due_by is not None:
            stmt = stmt.where(VendorBill.due_date <= filters.due_by)
        if filters.kind is not None:
            stmt = stmt.where(VendorBill.kind == filters.kind)
        if filters.shipment_id is not None or filters.sales_order_id is not None:
            charged = select(VendorBillAllocation.id).where(
                VendorBillAllocation.vendor_bill_id == VendorBill.id,
                VendorBillAllocation.archived_at.is_(None),
            )
            if filters.shipment_id is not None:
                charged = charged.where(VendorBillAllocation.shipment_id == filters.shipment_id)
            if filters.sales_order_id is not None:
                charged = charged.where(
                    VendorBillAllocation.sales_order_id == filters.sales_order_id
                )
            stmt = stmt.where(charged.exists())
        if filters.cost_category is not None:
            stmt = stmt.where(
                select(VendorBillLine.id)
                .where(
                    VendorBillLine.vendor_bill_id == VendorBill.id,
                    VendorBillLine.cost_category == filters.cost_category,
                )
                .exists()
            )
        if filters.q:
            pattern = _like(filters.q)
            stmt = stmt.where(
                or_(
                    VendorBill.ref.ilike(pattern, escape="\\"),
                    VendorBill.supplier_bill_number.ilike(pattern, escape="\\"),
                )
            )
        return await self.page(
            stmt,
            sort=[VendorBill.created_at, VendorBill.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def duplicate(
        self, supplier_id: uuid.UUID, key: str, *, exclude: uuid.UUID | None
    ) -> VendorBill | None:
        stmt = select(VendorBill).where(
            VendorBill.supplier_id == supplier_id,
            VendorBill.supplier_bill_key == key,
            VendorBill.status != VendorBillStatus.CANCELLED.value,
            VendorBill.archived_at.is_(None),
        )
        if exclude is not None:
            stmt = stmt.where(VendorBill.id != exclude)
        return (await self.db.execute(stmt.limit(1))).scalar_one_or_none()

    async def live_for_purchase_order(
        self, purchase_order_id: uuid.UUID, *, statuses: Sequence[str] | None = None
    ) -> builtins.list[VendorBill]:
        stmt = select(VendorBill).where(
            VendorBill.purchase_order_id == purchase_order_id, *_live_bill()
        )
        if statuses is not None:
            stmt = stmt.where(VendorBill.status.in_(statuses))
        return list((await self.db.execute(stmt.order_by(VendorBill.id))).scalars())

    async def charges_elsewhere(
        self, purchase_order_id: uuid.UUID, *, exclude: uuid.UUID | None
    ) -> Decimal:
        stmt = select(
            func.coalesce(func.sum(VendorBill.freight_amount + VendorBill.other_charges_amount), 0)
        ).where(VendorBill.purchase_order_id == purchase_order_id, *_live_bill())
        if exclude is not None:
            stmt = stmt.where(VendorBill.id != exclude)
        return Decimal((await self.db.execute(stmt)).scalar_one())


class VendorBillAllocationRepository(BaseRepository[VendorBillAllocation]):
    """Service-bill allocations (ADR 0370): live rows count; replaced rows are archived."""

    model = VendorBillAllocation

    async def live_for_bills(
        self, vendor_bill_ids: Sequence[uuid.UUID]
    ) -> builtins.list[VendorBillAllocation]:
        if not vendor_bill_ids:
            return []
        stmt = (
            select(VendorBillAllocation)
            .where(
                VendorBillAllocation.vendor_bill_id.in_(set(vendor_bill_ids)),
                VendorBillAllocation.archived_at.is_(None),
            )
            .order_by(VendorBillAllocation.created_at, VendorBillAllocation.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def totals(self, vendor_bill_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
        """Live allocated amount per bill (one query for a page of bills)."""
        if not vendor_bill_ids:
            return {}
        stmt = (
            select(VendorBillAllocation.vendor_bill_id, func.sum(VendorBillAllocation.amount))
            .where(
                VendorBillAllocation.vendor_bill_id.in_(set(vendor_bill_ids)),
                VendorBillAllocation.archived_at.is_(None),
            )
            .group_by(VendorBillAllocation.vendor_bill_id)
        )
        return {r[0]: Decimal(r[1] or 0) for r in (await self.db.execute(stmt)).all()}

    async def counted(
        self,
        *,
        shipment_id: uuid.UUID | None = None,
        sales_order_id: uuid.UUID | None = None,
    ) -> builtins.list[VendorBillAllocation]:
        """The allocations that count as a shipment's or sales order's costs (ADR 0370 §5): live
        rows of bills that are live and not cancelled. A cancelled bill or an archived draft keeps
        its allocations as history; cost read models use this, never the table alone."""
        stmt = (
            select(VendorBillAllocation)
            .join(VendorBill, VendorBill.id == VendorBillAllocation.vendor_bill_id)
            .where(VendorBillAllocation.archived_at.is_(None), *_live_bill())
            .order_by(VendorBillAllocation.created_at, VendorBillAllocation.id)
        )
        if shipment_id is not None:
            stmt = stmt.where(VendorBillAllocation.shipment_id == shipment_id)
        if sales_order_id is not None:
            stmt = stmt.where(VendorBillAllocation.sales_order_id == sales_order_id)
        return list((await self.db.execute(stmt)).scalars())

    async def archive_for_line(self, vendor_bill_line_id: uuid.UUID, *, at: datetime) -> None:
        await self.db.execute(
            update(VendorBillAllocation)
            .where(
                VendorBillAllocation.vendor_bill_line_id == vendor_bill_line_id,
                VendorBillAllocation.archived_at.is_(None),
            )
            .values(archived_at=at)
            .execution_options(synchronize_session=False)
        )

    async def add_all(self, rows: Sequence[VendorBillAllocation]) -> None:
        self.db.add_all(rows)
        await self.db.flush()


class VendorBillLineRepository(BaseRepository[VendorBillLine]):
    model = VendorBillLine

    async def for_bill(self, vendor_bill_id: uuid.UUID) -> builtins.list[VendorBillLine]:
        stmt = (
            select(VendorBillLine)
            .where(VendorBillLine.vendor_bill_id == vendor_bill_id)
            .order_by(VendorBillLine.line_no)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def replace(
        self, vendor_bill_id: uuid.UUID, lines: Sequence[VendorBillLine]
    ) -> builtins.list[VendorBillLine]:
        await self.db.execute(
            delete(VendorBillLine).where(VendorBillLine.vendor_bill_id == vendor_bill_id)
        )
        self.db.add_all(lines)
        await self.db.flush()
        return list(lines)

    async def billed_elsewhere(
        self, po_line_ids: Sequence[uuid.UUID], *, exclude: uuid.UUID | None
    ) -> dict[uuid.UUID, Decimal]:
        """Quantity (in each PO line's unit) on other live bills of these PO lines."""
        if not po_line_ids:
            return {}
        stmt = (
            select(VendorBillLine.purchase_order_line_id, func.sum(VendorBillLine.po_quantity))
            .join(VendorBill, VendorBill.id == VendorBillLine.vendor_bill_id)
            .where(
                VendorBillLine.purchase_order_line_id.in_(po_line_ids),
                VendorBillLine.po_quantity.is_not(None),
                *_live_bill(),
            )
            .group_by(VendorBillLine.purchase_order_line_id)
        )
        if exclude is not None:
            stmt = stmt.where(VendorBill.id != exclude)
        # The IN filter keeps service lines (no purchase-order line) out.
        return {
            r[0]: r[1] or Decimal(0)
            for r in (await self.db.execute(stmt)).all()
            if r[0] is not None
        }

    async def approved_three_way(
        self, po_line_ids: Sequence[uuid.UUID]
    ) -> builtins.list[tuple[uuid.UUID, Decimal, str]]:
        """(PO line, billed quantity, bill ref) on approved three-way bills."""
        if not po_line_ids:
            return []
        stmt = (
            select(
                VendorBillLine.purchase_order_line_id, VendorBillLine.po_quantity, VendorBill.ref
            )
            .join(VendorBill, VendorBill.id == VendorBillLine.vendor_bill_id)
            .where(
                VendorBillLine.purchase_order_line_id.in_(po_line_ids),
                VendorBillLine.po_quantity.is_not(None),
                VendorBill.match_type == "three_way",
                VendorBill.status.in_(
                    [
                        VendorBillStatus.APPROVED.value,
                        VendorBillStatus.PARTIALLY_PAID.value,
                        VendorBillStatus.PAID.value,
                    ]
                ),
                VendorBill.archived_at.is_(None),
            )
        )
        return [
            (r[0], r[1] or Decimal(0), str(r[2]))
            for r in (await self.db.execute(stmt)).all()
            if r[0] is not None
        ]


class PurchasingSettingsRepository(BaseRepository[PurchasingSettings]):
    model = PurchasingSettings

    async def current(self, *, lock: bool = False) -> PurchasingSettings | None:
        stmt = select(PurchasingSettings)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt.limit(1))).scalar_one_or_none()

    async def ensure(self, tenant_id: uuid.UUID, *, lock: bool = False) -> PurchasingSettings:
        """The workspace's row, created with the defaults on first use (two first uses at once
        don't collide: the insert does nothing when the row is there)."""
        found = await self.current(lock=lock)
        if found is not None:
            return found
        await self.db.execute(
            pg_insert(PurchasingSettings)
            .values(
                id=new_id(),
                tenant_id=tenant_id,
                quantity_tolerance_pct=Decimal(0),
                price_tolerance_pct=Decimal(0),
                amount_tolerance_pct=Decimal(0),
                over_receipt_pct=Decimal(0),
                default_match_type=MatchType.THREE_WAY.value,
                expiry_alert_days=DEFAULT_EXPIRY_ALERT_DAYS,
                version=1,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id"])
        )
        created = await self.current(lock=lock)
        assert created is not None
        return created


# ---------------------------------------------------------------- master data and links


@dataclass(frozen=True)
class ProductFacts:
    id: uuid.UUID
    sku: str
    name: str
    unit: str
    archived: bool


@dataclass(frozen=True)
class OrderLineRef:
    """A sales-order line with what allocation needs from its order."""

    line: SalesOrderLine
    order_id: uuid.UUID
    order_ref: str
    order_status: str
    order_archived: bool


@dataclass(frozen=True)
class ShipmentLineRef:
    line: ShipmentLine
    shipment_id: uuid.UUID
    shipment_ref: str
    shipment_status: str
    shipment_archived: bool


@dataclass(frozen=True)
class ContainerRef:
    id: uuid.UUID
    number: str | None
    shipment_id: uuid.UUID
    shipment_ref: str
    shipment_status: str
    live: bool


@dataclass(frozen=True)
class SubjectRef:
    """A shipment or sales order a service-bill line is charged to (ADR 0370)."""

    id: uuid.UUID
    ref: str
    live: bool


class BuyingLookupRepository:
    """Reads of other modules' rows the buying services need (live rows, one query per kind)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def purchase_order(self, id: uuid.UUID, *, lock: bool = False) -> PurchaseOrder | None:
        stmt = select(PurchaseOrder).where(PurchaseOrder.id == id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def location(self, id: uuid.UUID) -> Location | None:
        """A live location (masters-ext, ADR 0130)."""
        stmt = select(Location).where(Location.id == id, Location.archived_at.is_(None))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def purchase_order_lines(self, purchase_order_id: uuid.UUID) -> list[PurchaseOrderLine]:
        stmt = (
            select(PurchaseOrderLine)
            .where(PurchaseOrderLine.purchase_order_id == purchase_order_id)
            .order_by(PurchaseOrderLine.line_no)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def purchase_order_refs(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(PurchaseOrder.id, PurchaseOrder.ref).where(PurchaseOrder.id.in_(set(ids)))
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def products(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, ProductFacts]:
        if not ids:
            return {}
        stmt = select(Product).where(Product.id.in_(set(ids)))
        return {
            p.id: ProductFacts(p.id, p.sku, p.name, p.unit, p.archived_at is not None)
            for p in (await self.db.execute(stmt)).scalars()
        }

    async def product_units(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[ProductUnit]]:
        out: dict[uuid.UUID, list[ProductUnit]] = {i: [] for i in ids}
        if not ids:
            return out
        stmt = select(ProductUnit).where(ProductUnit.product_id.in_(set(ids)))
        for row in (await self.db.execute(stmt)).scalars():
            out.setdefault(row.product_id, []).append(row)
        return out

    async def reference_units(self) -> list[Unit]:
        return list((await self.db.execute(select(Unit))).scalars())

    async def custom_units(self) -> builtins.list[MasterListEntry]:
        return await custom_unit_entries(self.db)

    async def party_names(self, ids: Sequence[uuid.UUID | None]) -> dict[uuid.UUID, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        stmt = select(Party.id, func.coalesce(Party.display_name, Party.legal_name)).where(
            Party.id.in_(wanted)
        )
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def live_party(self, id: uuid.UUID) -> Party | None:
        stmt = select(Party).where(Party.id == id, Party.archived_at.is_(None))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def container(self, id: uuid.UUID) -> ContainerRef | None:
        return (await self.containers([id])).get(id)

    async def containers(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, ContainerRef]:
        """Containers with their shipment's reference and state (one query)."""
        if not ids:
            return {}
        stmt = (
            select(Container, Shipment.ref, Shipment.status, Shipment.archived_at)
            .join(Shipment, Shipment.id == Container.shipment_id)
            .where(Container.id.in_(set(ids)))
        )
        out: dict[uuid.UUID, ContainerRef] = {}
        for c, ref, status, archived_at in (await self.db.execute(stmt)).tuples():
            out[c.id] = ContainerRef(
                id=c.id,
                number=c.container_number,
                shipment_id=c.shipment_id,
                shipment_ref=ref,
                shipment_status=status,
                live=c.archived_at is None and archived_at is None,
            )
        return out

    async def sales_order_line(self, id: uuid.UUID) -> OrderLineRef | None:
        stmt = (
            select(SalesOrderLine, SalesOrder.ref, SalesOrder.status, SalesOrder.archived_at)
            .join(SalesOrder, SalesOrder.id == SalesOrderLine.sales_order_id)
            .where(SalesOrderLine.id == id)
        )
        row = (await self.db.execute(stmt)).first()
        if row is None:
            return None
        line = row[0]
        return OrderLineRef(line, line.sales_order_id, row[1], row[2], row[3] is not None)

    async def shipment_line(self, id: uuid.UUID) -> ShipmentLineRef | None:
        stmt = (
            select(ShipmentLine, Shipment.ref, Shipment.status, Shipment.archived_at)
            .join(Shipment, Shipment.id == ShipmentLine.shipment_id)
            .where(ShipmentLine.id == id)
        )
        row = (await self.db.execute(stmt)).first()
        if row is None:
            return None
        line = row[0]
        return ShipmentLineRef(line, line.shipment_id, row[1], row[2], row[3] is not None)

    async def shipments(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, SubjectRef]:
        """Shipments of this workspace (RLS) with their reference and whether they're live."""
        if not ids:
            return {}
        stmt = select(Shipment.id, Shipment.ref, Shipment.archived_at).where(
            Shipment.id.in_(set(ids))
        )
        return {
            r[0]: SubjectRef(r[0], r[1], r[2] is None) for r in (await self.db.execute(stmt)).all()
        }

    async def sales_orders(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, SubjectRef]:
        """Sales orders of this workspace (RLS) with their reference and whether they're live."""
        if not ids:
            return {}
        stmt = select(SalesOrder.id, SalesOrder.ref, SalesOrder.archived_at).where(
            SalesOrder.id.in_(set(ids))
        )
        return {
            r[0]: SubjectRef(r[0], r[1], r[2] is None) for r in (await self.db.execute(stmt)).all()
        }

    async def job_receipts(
        self, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[uuid.UUID, uuid.UUID]]:
        if not ids:
            return {}
        line = JobWorkReceiptLine
        stmt = select(line.lot_id, line.order_id, line.receipt_id).where(line.lot_id.in_(ids))
        return {
            lot: (order, receipt)
            for lot, order, receipt in (await self.db.execute(stmt)).all()
            if lot is not None
        }

    async def receipt_refs(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(GoodsReceipt.id, GoodsReceipt.ref).where(GoodsReceipt.id.in_(set(ids)))
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}


@dataclass(frozen=True)
class BuyingRepositories:
    """Everything the goods receipt, stock and supplier bill services read and write."""

    receipts: GoodsReceiptRepository
    receipt_lines: GoodsReceiptLineRepository
    lots: LotRepository
    allocations: LotAllocationRepository
    movements: StockMovementRepository
    bills: VendorBillRepository
    bill_lines: VendorBillLineRepository
    bill_allocations: VendorBillAllocationRepository
    settings: PurchasingSettingsRepository
    lookups: BuyingLookupRepository
    po_lines: PurchaseOrderLineRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    timers: TimerRepository

    @classmethod
    def on(cls, db: AsyncSession) -> BuyingRepositories:
        return cls(
            receipts=GoodsReceiptRepository(db),
            receipt_lines=GoodsReceiptLineRepository(db),
            lots=LotRepository(db),
            allocations=LotAllocationRepository(db),
            movements=StockMovementRepository(db),
            bills=VendorBillRepository(db),
            bill_lines=VendorBillLineRepository(db),
            bill_allocations=VendorBillAllocationRepository(db),
            settings=PurchasingSettingsRepository(db),
            lookups=BuyingLookupRepository(db),
            po_lines=PurchaseOrderLineRepository(db),
            tenants=TenantRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
            timers=TimerRepository(db),
        )
