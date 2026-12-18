"""A product's past prices from quotations and sales orders (PRD-03h, ADR 0082): one union over
both line tables, keyset-paged newest first, and a per-buyer summary over the same filter."""

from __future__ import annotations

import builtins
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Integer,
    Select,
    String,
    func,
    literal,
    select,
    tuple_,
    union_all,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestError
from app.core.order_constants import QuotationStatus, SalesOrderStatus
from app.core.pagination import clamp_limit, decode_cursor, encode_cursor
from app.core.pricing_constants import PriceHistoryKind
from app.models.orders import Quotation, QuotationLine, SalesOrder, SalesOrderLine
from app.models.party import Party
from app.models.tenant import Tenant
from app.models.user import User


@dataclass(frozen=True)
class PriceHistoryFilter:
    product_id: uuid.UUID
    buyer_id: uuid.UUID | None = None
    currency: str | None = None
    kind: PriceHistoryKind | None = None
    priced_from: date | None = None
    priced_to: date | None = None
    include_drafts: bool = False


@dataclass(frozen=True)
class PriceHistoryRow:
    kind: str
    document_id: uuid.UUID
    line_id: uuid.UUID
    ref: str
    revision: int | None
    status: str
    buyer_id: uuid.UUID
    buyer_name: str
    priced_at: datetime
    currency: str
    incoterm: str | None
    incoterm_place: str | None
    quantity: Decimal
    unit: str
    unit_price: Decimal | None
    discount_pct: Decimal


@dataclass(frozen=True)
class BuyerSummaryRow:
    buyer_id: uuid.UUID
    buyer_name: str
    currency: str
    unit: str
    count: int
    last_price: Decimal | None
    last_ref: str
    last_priced_at: datetime
    min_price: Decimal | None
    max_price: Decimal | None


def _quotations(f: PriceHistoryFilter) -> Select[*tuple[Any, ...]]:
    """Quotation lines: offered prices (drafts only on request; superseded revisions were sent,
    so they stay)."""
    stmt = select(
        literal(PriceHistoryKind.QUOTATION.value, String).label("kind"),
        Quotation.id.label("document_id"),
        QuotationLine.id.label("line_id"),
        Quotation.ref.label("ref"),
        sa_cast(Quotation.revision, Integer).label("revision"),
        Quotation.status.label("status"),
        Quotation.customer_id.label("buyer_id"),
        func.coalesce(Quotation.sent_at, Quotation.created_at).label("priced_at"),
        Quotation.currency.label("currency"),
        Quotation.incoterm.label("incoterm"),
        Quotation.incoterm_place.label("incoterm_place"),
        QuotationLine.quantity.label("quantity"),
        QuotationLine.unit.label("unit"),
        QuotationLine.unit_price.label("unit_price"),
        QuotationLine.discount_pct.label("discount_pct"),
    ).join(Quotation, Quotation.id == QuotationLine.quotation_id)
    stmt = stmt.where(QuotationLine.product_id == f.product_id)
    if not f.include_drafts:
        stmt = stmt.where(Quotation.status != QuotationStatus.DRAFT.value)
    return stmt


def _sales_orders(f: PriceHistoryFilter) -> Select[*tuple[Any, ...]]:
    """Sales order lines: agreed prices (cancelled orders left out)."""
    return (
        select(
            literal(PriceHistoryKind.SALES_ORDER.value, String).label("kind"),
            SalesOrder.id.label("document_id"),
            SalesOrderLine.id.label("line_id"),
            SalesOrder.ref.label("ref"),
            sa_cast(literal(None), Integer).label("revision"),
            SalesOrder.status.label("status"),
            SalesOrder.customer_id.label("buyer_id"),
            func.coalesce(SalesOrder.confirmed_at, SalesOrder.created_at).label("priced_at"),
            SalesOrder.currency.label("currency"),
            SalesOrder.incoterm.label("incoterm"),
            SalesOrder.incoterm_place.label("incoterm_place"),
            SalesOrderLine.quantity.label("quantity"),
            SalesOrderLine.unit.label("unit"),
            SalesOrderLine.unit_price.label("unit_price"),
            SalesOrderLine.discount_pct.label("discount_pct"),
        )
        .join(SalesOrder, SalesOrder.id == SalesOrderLine.sales_order_id)
        .where(
            SalesOrderLine.product_id == f.product_id,
            SalesOrder.status != SalesOrderStatus.CANCELLED.value,
        )
    )


class PriceHistoryRepository:
    def __init__(self, db: AsyncSession, user_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        self.db = db
        self.user_id = user_id
        self.tenant_id = tenant_id

    def _union(self, f: PriceHistoryFilter) -> Any:
        parts = []
        if f.kind in (None, PriceHistoryKind.QUOTATION):
            parts.append(_quotations(f))
        if f.kind in (None, PriceHistoryKind.SALES_ORDER):
            parts.append(_sales_orders(f))
        u = union_all(*parts).subquery("history")
        where = []
        if f.buyer_id is not None:
            where.append(u.c.buyer_id == f.buyer_id)
        if f.currency is not None:
            where.append(u.c.currency == f.currency)
        if f.priced_from is not None or f.priced_to is not None:
            # Match the calendar day displayed by DateText, including profile overrides.
            profile = select(User.timezone).where(User.id == self.user_id).scalar_subquery()
            company = select(Tenant.timezone).where(Tenant.id == self.tenant_id).scalar_subquery()
            zone = func.coalesce(func.nullif(profile, ""), company, "UTC")
            day = func.date(func.timezone(zone, u.c.priced_at))
            if f.priced_from is not None:
                where.append(day >= f.priced_from)
            if f.priced_to is not None:
                where.append(day <= f.priced_to)
        return u, where

    async def page(
        self, f: PriceHistoryFilter, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[PriceHistoryRow], str | None]:
        u, where = self._union(f)
        stmt = select(u, Party.legal_name.label("buyer_name")).join(Party, Party.id == u.c.buyer_id)
        stmt = stmt.where(*where)
        if cursor is not None:
            after = decode_cursor(cursor, arity=2)
            if not isinstance(after[0], datetime) or not isinstance(after[1], uuid.UUID):
                raise BadRequestError("This page link is no longer valid. Reload the list.")
            stmt = stmt.where(tuple_(u.c.priced_at, u.c.line_id) < tuple_(*after))
        size = clamp_limit(limit)
        stmt = stmt.order_by(u.c.priced_at.desc(), u.c.line_id.desc()).limit(size + 1)
        rows = [_row(r) for r in (await self.db.execute(stmt)).mappings().all()]
        if len(rows) <= size:
            return rows, None
        rows = rows[:size]
        return rows, encode_cursor((rows[-1].priced_at, rows[-1].line_id))

    async def buyers(self, f: PriceHistoryFilter) -> builtins.list[BuyerSummaryRow]:
        """Per buyer, currency and unit: count, min/max and the latest price."""
        u, where = self._union(f)
        key = (u.c.buyer_id, u.c.currency, u.c.unit)
        totals = (
            select(
                *key,
                func.count().label("count"),
                func.min(u.c.unit_price).label("min_price"),
                func.max(u.c.unit_price).label("max_price"),
            )
            .where(*where)
            .group_by(*key)
            .subquery("totals")
        )
        latest = (
            select(*key, u.c.unit_price, u.c.ref, u.c.priced_at)
            .where(*where)
            .distinct(*key)
            .order_by(*key, u.c.priced_at.desc(), u.c.line_id.desc())
            .subquery("latest")
        )
        stmt = (
            select(
                totals,
                latest.c.unit_price.label("last_price"),
                latest.c.ref.label("last_ref"),
                latest.c.priced_at.label("last_priced_at"),
                Party.legal_name.label("buyer_name"),
            )
            .join(
                latest,
                (latest.c.buyer_id == totals.c.buyer_id)
                & (latest.c.currency == totals.c.currency)
                & (latest.c.unit == totals.c.unit),
            )
            .join(Party, Party.id == totals.c.buyer_id)
            .order_by(
                latest.c.priced_at.desc(), totals.c.buyer_id, totals.c.currency, totals.c.unit
            )
        )
        return [
            BuyerSummaryRow(
                buyer_id=r["buyer_id"],
                buyer_name=r["buyer_name"],
                currency=r["currency"],
                unit=r["unit"],
                count=int(r["count"]),
                last_price=r["last_price"],
                last_ref=r["last_ref"],
                last_priced_at=r["last_priced_at"],
                min_price=r["min_price"],
                max_price=r["max_price"],
            )
            for r in (await self.db.execute(stmt)).mappings().all()
        ]


def _row(r: Any) -> PriceHistoryRow:
    return PriceHistoryRow(
        kind=r["kind"],
        document_id=r["document_id"],
        line_id=r["line_id"],
        ref=r["ref"],
        revision=r["revision"],
        status=r["status"],
        buyer_id=r["buyer_id"],
        buyer_name=r["buyer_name"],
        priced_at=r["priced_at"],
        currency=r["currency"],
        incoterm=r["incoterm"],
        incoterm_place=r["incoterm_place"],
        quantity=r["quantity"],
        unit=r["unit"],
        unit_price=r["unit_price"],
        discount_pct=r["discount_pct"],
    )
