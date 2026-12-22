"""Data access for a product's classifications, unit conversions and packings (ADR 0082), plus the
reference lookups they validate against (units, package and container types, tariff lines).
Tenant tables are read through the caller's RLS session; reference tables are global."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.subjects import SubjectType
from app.models.master_list import MasterListEntry
from app.models.price_list import PriceList, PriceListLine
from app.models.product_catalog import ProductClassification, ProductPacking, ProductUnit
from app.models.reference import ContainerType, PackageType, TariffLine, Unit
from app.repositories.archive import SAMPLE, Dependents
from app.repositories.base import BaseRepository
from app.repositories.master_list import custom_package_type_entries, custom_unit_entries


class ProductClassificationRepository(BaseRepository[ProductClassification]):
    model = ProductClassification

    async def for_product(self, product_id: uuid.UUID) -> builtins.list[ProductClassification]:
        stmt = (
            select(ProductClassification)
            .where(ProductClassification.product_id == product_id)
            .order_by(ProductClassification.country)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def get_for_country(
        self, product_id: uuid.UUID, country: str, *, lock: bool = False
    ) -> ProductClassification | None:
        stmt = select(ProductClassification).where(
            ProductClassification.product_id == product_id,
            ProductClassification.country == country,
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()


class ProductUnitRepository(BaseRepository[ProductUnit]):
    model = ProductUnit

    async def for_product(self, product_id: uuid.UUID) -> builtins.list[ProductUnit]:
        stmt = (
            select(ProductUnit)
            .where(ProductUnit.product_id == product_id)
            .order_by(ProductUnit.position, ProductUnit.unit)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def for_products(
        self, product_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[ProductUnit]]:
        out: dict[uuid.UUID, builtins.list[ProductUnit]] = {p: [] for p in product_ids}
        if not product_ids:
            return out
        stmt = select(ProductUnit).where(ProductUnit.product_id.in_(product_ids))
        for row in (await self.db.execute(stmt)).scalars():
            out[row.product_id].append(row)
        return out

    async def replace(self, product_id: uuid.UUID, rows: Sequence[ProductUnit]) -> None:
        await self.db.execute(delete(ProductUnit).where(ProductUnit.product_id == product_id))
        self.db.add_all(rows)
        await self.db.flush()


class ProductPackingRepository(BaseRepository[ProductPacking]):
    model = ProductPacking

    async def for_product(
        self, product_id: uuid.UUID, *, include_archived: bool = False
    ) -> builtins.list[ProductPacking]:
        stmt = select(ProductPacking).where(ProductPacking.product_id == product_id)
        if not include_archived:
            stmt = stmt.where(ProductPacking.archived_at.is_(None))
        stmt = stmt.order_by(
            ProductPacking.is_default.desc(), ProductPacking.name, ProductPacking.id
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def get_for_product(
        self, product_id: uuid.UUID, packing_id: uuid.UUID, *, lock: bool = False
    ) -> ProductPacking | None:
        stmt = select(ProductPacking).where(
            ProductPacking.id == packing_id, ProductPacking.product_id == product_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def by_ids(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, ProductPacking]:
        if not ids:
            return {}
        stmt = select(ProductPacking).where(ProductPacking.id.in_(ids))
        return {p.id: p for p in (await self.db.execute(stmt)).scalars()}

    async def clear_default(self, product_id: uuid.UUID, *, keep: uuid.UUID | None) -> None:
        """Unset the default flag of the product's other packings (one default per product)."""
        stmt = update(ProductPacking).where(
            ProductPacking.product_id == product_id,
            ProductPacking.is_default.is_(True),
        )
        if keep is not None:
            stmt = stmt.where(ProductPacking.id != keep)
        await self.db.execute(stmt.values(is_default=False))

    async def price_lists_using(self, packing_id: uuid.UUID) -> Dependents | None:
        """Live price lists with a line for this packing (they block archiving it)."""
        inner = (
            select(PriceList.id.label("id"), PriceList.ref.label("ref"))
            .join(PriceListLine, PriceListLine.price_list_id == PriceList.id)
            .where(PriceListLine.packing_id == packing_id, PriceList.archived_at.is_(None))
            .distinct()
            .subquery()
        )
        count = int((await self.db.execute(select(func.count()).select_from(inner))).scalar_one())
        if count == 0:
            return None
        refs = select(inner.c.ref).order_by(inner.c.ref).limit(SAMPLE)
        return Dependents(
            SubjectType.PRICE_LIST,
            count,
            [str(r) for r in (await self.db.execute(refs)).scalars()],
        )


class CatalogReferenceRepository:
    """The global reference rows the catalogue validates against (small tables, read whole)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def units(self) -> builtins.list[Unit]:
        return builtins.list((await self.db.execute(select(Unit))).scalars())

    async def custom_units(self) -> builtins.list[MasterListEntry]:
        return await custom_unit_entries(self.db)

    async def package_types(self, codes: Sequence[str]) -> dict[str, PackageType]:
        if not codes:
            return {}
        stmt = select(PackageType).where(PackageType.code.in_(codes))
        return {p.code: p for p in (await self.db.execute(stmt)).scalars()}

    async def custom_package_types(self, codes: Sequence[str]) -> builtins.list[MasterListEntry]:
        """The workspace's own package types with these codes, live and archived (#894)."""
        return await custom_package_type_entries(self.db, codes)

    async def container_types(self, codes: Sequence[str]) -> set[str]:
        if not codes:
            return set()
        stmt = select(ContainerType.code).where(ContainerType.code.in_(codes))
        return {str(c) for c in (await self.db.execute(stmt)).scalars()}

    async def tariff_lines(self, country: str, codes: Sequence[str]) -> dict[str, TariffLine]:
        if not codes:
            return {}
        # A code with several periods: the latest one wins the dict.
        stmt = (
            select(TariffLine)
            .where(TariffLine.country == country, TariffLine.code.in_(codes))
            .order_by(TariffLine.valid_from)
        )
        return {t.code: t for t in (await self.db.execute(stmt)).scalars()}
