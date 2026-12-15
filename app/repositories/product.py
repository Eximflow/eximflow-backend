"""Product and DG data access (tenant-scoped)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Subquery, and_, case, func, or_, select

from app.models.document import Document
from app.models.file_link import FileLink
from app.models.product import Product, ProductDGInfo
from app.repositories.base import BaseRepository

# Board key for a missing value (no HS code, no origin).
NONE_KEY = "none"


@dataclass(frozen=True)
class ProductImage:
    link_id: uuid.UUID
    document_id: uuid.UUID
    original_filename: str
    mime_type: str
    size_bytes: int
    label: str | None
    linked_at: datetime


class ProductRepository(BaseRepository[Product]):
    model = Product

    async def get_live(self, product_id: uuid.UUID, *, lock: bool = False) -> Product | None:
        stmt = select(Product).where(Product.id == product_id, Product.archived_at.is_(None))
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_by_sku(self, sku: str) -> Product | None:
        stmt = select(Product).where(Product.sku == sku, Product.archived_at.is_(None))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    @staticmethod
    def filters(
        *,
        category: str | None,
        is_dg: bool | None,
        q: str | None,
        include_archived: bool,
        hs_chapter: str | None = None,
        hs_chapter_empty: bool | None = None,
        origin_country: str | None = None,
    ) -> list[ColumnElement[bool]]:
        clauses: list[ColumnElement[bool]] = []
        if not include_archived:
            clauses.append(Product.archived_at.is_(None))
        if category:
            clauses.append(Product.category == category)
        if is_dg is not None:
            clauses.append(Product.is_dg.is_(is_dg))
        if hs_chapter == NONE_KEY or hs_chapter_empty is True:
            clauses.append(Product.hs_code.is_(None))
        elif hs_chapter_empty is False:
            clauses.append(Product.hs_code.is_not(None))
        if hs_chapter and hs_chapter != NONE_KEY:
            clauses.append(Product.hs_code.startswith(hs_chapter))
        if origin_country == NONE_KEY:
            clauses.append(Product.origin_country.is_(None))
        elif origin_country:
            clauses.append(Product.origin_country == origin_country)
        if q:
            term = q.strip()
            clauses.append(
                or_(
                    Product.name.icontains(term, autoescape=True),
                    Product.sku.icontains(term, autoescape=True),
                    Product.hs_code.startswith(term, autoescape=True),
                    func.similarity(Product.name, q) > 0.3,
                )
            )
        return clauses

    async def search(
        self,
        *,
        category: str | None,
        is_dg: bool | None,
        q: str | None,
        cursor: str | None,
        limit: int | None,
        include_archived: bool = False,
        hs_chapter: str | None = None,
        origin_country: str | None = None,
    ) -> tuple[list[Product], str | None]:
        where = self.filters(
            category=category,
            is_dg=is_dg,
            q=q,
            include_archived=include_archived,
            hs_chapter=hs_chapter,
            origin_country=origin_country,
        )
        stmt = select(Product).where(*where)
        return await self.page(stmt, sort=[Product.name, Product.id], cursor=cursor, limit=limit)

    # ------------------------------------------------------------ board (ADR 0082)

    @staticmethod
    def _keyed(group: str, where: list[ColumnElement[bool]]) -> Subquery:
        key: ColumnElement[str]
        match group:
            case "category":
                key = Product.category.expression
            case "hs_chapter":
                key = func.coalesce(func.left(Product.hs_code, 2), NONE_KEY)
            case "dg":
                key = case((Product.is_dg.is_(True), "dg"), else_="not_dg")
            case _:
                key = func.coalesce(Product.origin_country, NONE_KEY)
        return (
            select(Product.id.label("pid"), key.label("key"), Product.name.label("name"))
            .where(*where)
            .subquery()
        )

    async def group_counts(
        self, group: str, where: list[ColumnElement[bool]]
    ) -> list[tuple[str, int]]:
        keyed = self._keyed(group, where)
        stmt = select(keyed.c.key, func.count()).group_by(keyed.c.key).order_by(keyed.c.key)
        return [(str(r[0]), int(r[1])) for r in (await self.db.execute(stmt)).all()]

    async def group_heads(
        self, group: str, per_group: int, where: list[ColumnElement[bool]]
    ) -> list[tuple[str, Product]]:
        """The first `per_group + 1` products of every group, by name (one extra says "more")."""
        keyed = self._keyed(group, where)
        rn = (
            func.row_number()
            .over(partition_by=keyed.c.key, order_by=(keyed.c.name, keyed.c.pid))
            .label("rn")
        )
        ranked = select(keyed.c.pid, keyed.c.key, rn).subquery()
        stmt = (
            select(Product, ranked.c.key)
            .join(ranked, ranked.c.pid == Product.id)
            .where(ranked.c.rn <= per_group + 1)
            .order_by(ranked.c.key, ranked.c.rn)
        )
        return [(str(r[1]), r[0]) for r in (await self.db.execute(stmt)).all()]

    # ------------------------------------------------------------ images (record framework files)

    async def images(self, product_id: uuid.UUID, *, limit: int = 50) -> list[ProductImage]:
        """Image files linked to the product, oldest link first (the first is the main image)."""
        stmt = (
            select(FileLink, Document)
            .join(Document, Document.id == FileLink.document_id)
            .where(
                and_(
                    FileLink.subject_type == "product",
                    FileLink.subject_id == product_id,
                    FileLink.archived_at.is_(None),
                    Document.mime_type.startswith("image/"),
                )
            )
            .order_by(FileLink.created_at, FileLink.id)
            .limit(limit)
        )
        return [
            ProductImage(
                link.id,
                doc.id,
                doc.original_filename,
                doc.mime_type,
                doc.size_bytes,
                link.label,
                link.created_at,
            )
            for link, doc in (await self.db.execute(stmt)).all()
        ]


class ProductDGRepository(BaseRepository[ProductDGInfo]):
    model = ProductDGInfo

    async def for_product(self, product_id: uuid.UUID) -> ProductDGInfo | None:
        stmt = select(ProductDGInfo).where(ProductDGInfo.product_id == product_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()
