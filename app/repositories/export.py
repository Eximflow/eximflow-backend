"""List exports: the job rows, and the per-resource queries a job streams (ADR 0076).

Rows are streamed from a server-side cursor in batches (`yield_per`), so an export never holds a
whole list in memory. Every query runs in the requesting tenant's RLS transaction.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.record_constants import ExportResource
from app.core.tenancy import TenantContext
from app.db.after_commit import after_commit
from app.db.session import SessionMaker, tenant_session
from app.models.export import ExportJob
from app.models.membership import Membership
from app.models.orders import Quotation, SalesOrder
from app.models.party import Party
from app.models.payments import Invoice
from app.models.price_list import PriceList
from app.models.product import Product
from app.models.shipment import Shipment
from app.models.user import User
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.base import BaseRepository
from app.repositories.identity import TenantRepository
from app.repositories.membership import MembershipRepository
from app.repositories.platform_access import CustomRoleRepository
from app.repositories.reliability import TimerRepository
from app.repositories.reports import ReportRepository
from app.repositories.shipment import destination_and_departure


@dataclass(frozen=True)
class ExportQuery:
    """Filters a list screen can pass; each resource applies the ones it understands."""

    q: str | None = None
    statuses: tuple[str, ...] = ()
    customer_id: uuid.UUID | None = None
    role: str | None = None
    country: str | None = None
    destination_country: tuple[str, ...] = ()
    etd_from: date | None = None
    etd_to: date | None = None
    category: str | None = None
    is_dg: bool | None = None
    trade_direction: str | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None
    include_inactive: bool = False


@dataclass(frozen=True)
class ExportRecord:
    row: Any
    extra: dict[str, Any] = field(default_factory=dict)


_Customer = aliased(Party, name="customer")


def _like(q: str) -> str:
    escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _statement(resource: ExportResource, f: ExportQuery) -> Select[*tuple[Any, ...]]:
    match resource:
        case ExportResource.PARTIES:
            stmt: Select[*tuple[Any, ...]] = select(Party).where(Party.archived_at.is_(None))
            if f.role:
                stmt = stmt.where(Party.roles.contains([f.role]))
            if f.country:
                stmt = stmt.where(Party.country == f.country)
            if not f.include_inactive:
                stmt = stmt.where(Party.is_active.is_(True))
            if f.q:
                stmt = stmt.where(
                    or_(
                        Party.legal_name.ilike(_like(f.q), escape="\\"),
                        Party.display_name.ilike(_like(f.q), escape="\\"),
                    )
                )
            return _created(stmt, Party, f).order_by(Party.legal_name, Party.id)
        case ExportResource.PRODUCTS:
            stmt = select(Product).where(Product.archived_at.is_(None))
            if f.category:
                stmt = stmt.where(Product.category == f.category)
            if f.is_dg is not None:
                stmt = stmt.where(Product.is_dg.is_(f.is_dg))
            if f.q:
                stmt = stmt.where(
                    or_(
                        Product.name.ilike(_like(f.q), escape="\\"),
                        Product.sku.ilike(_like(f.q), escape="\\"),
                    )
                )
            return _created(stmt, Product, f).order_by(Product.name, Product.id)
        case ExportResource.SHIPMENTS:
            stmt = (
                select(Shipment, _Customer.legal_name, User.full_name)
                .outerjoin(
                    Membership,
                    (Membership.tenant_id == Shipment.tenant_id)
                    & (Membership.user_id == Shipment.owner_user_id),
                )
                .outerjoin(User, User.id == Membership.user_id)
                .join(_Customer, _Customer.id == Shipment.customer_id)
                .where(
                    Shipment.archived_at.is_(None),
                    *destination_and_departure(f.destination_country, f.etd_from, f.etd_to),
                )
            )
            if f.customer_id:
                stmt = stmt.where(Shipment.customer_id == f.customer_id)
            if f.trade_direction:
                stmt = stmt.where(Shipment.trade_direction == f.trade_direction)
            if f.q:
                stmt = stmt.where(Shipment.ref.ilike(_like(f.q), escape="\\"))
            return _created(stmt, Shipment, f).order_by(Shipment.created_at.desc(), Shipment.id)
        case ExportResource.QUOTATIONS | ExportResource.SALES_ORDERS:
            model = Quotation if resource is ExportResource.QUOTATIONS else SalesOrder
            # Archived drafts stay out, as on the lists (ADR 0089).
            stmt = (
                select(model, _Customer.legal_name)
                .join(_Customer, _Customer.id == model.customer_id)
                .where(model.archived_at.is_(None))
            )
            if f.statuses:
                stmt = stmt.where(model.status.in_(f.statuses))
            if f.customer_id:
                stmt = stmt.where(model.customer_id == f.customer_id)
            if f.q:
                stmt = stmt.where(model.ref.ilike(_like(f.q), escape="\\"))
            return _created(stmt, model, f).order_by(model.created_at.desc(), model.id)
        case ExportResource.INVOICES:
            stmt = select(Invoice, _Customer.legal_name).join(
                _Customer, _Customer.id == Invoice.customer_id
            )
            if f.statuses:
                stmt = stmt.where(Invoice.status.in_(f.statuses))
            if f.customer_id:
                stmt = stmt.where(Invoice.customer_id == f.customer_id)
            if f.q:
                stmt = stmt.where(Invoice.ref.ilike(_like(f.q), escape="\\"))
            return _created(stmt, Invoice, f).order_by(Invoice.issue_date.desc(), Invoice.id)
        case ExportResource.PRICE_LISTS:
            stmt = select(PriceList).where(PriceList.archived_at.is_(None))
            if f.statuses:
                stmt = stmt.where(PriceList.status.in_(f.statuses))
            if f.q:
                stmt = stmt.where(
                    or_(
                        PriceList.name.ilike(_like(f.q), escape="\\"),
                        PriceList.ref.ilike(_like(f.q), escape="\\"),
                    )
                )
            return _created(stmt, PriceList, f).order_by(PriceList.name, PriceList.id)
        case ExportResource.REPORT:  # pragma: no cover - reports stream through the report engine
            raise ValueError("reports are exported through ReportRepository")


def _created(
    stmt: Select[*tuple[Any, ...]], model: Any, f: ExportQuery
) -> Select[*tuple[Any, ...]]:
    if f.created_from is not None:
        stmt = stmt.where(model.created_at >= f.created_from)
    if f.created_to is not None:
        stmt = stmt.where(model.created_at < f.created_to)
    return stmt


class ExportRepository(BaseRepository[ExportJob]):
    model = ExportJob

    def after_commit(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Run once this transaction has committed (start the job only for a stored row)."""
        after_commit(self.db, callback)

    async def get_for_update(self, id: uuid.UUID) -> ExportJob | None:
        return await self.db.get(ExportJob, id, with_for_update=True, populate_existing=True)

    async def all_recent(
        self, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[ExportJob], str | None]:
        return await self.page(
            select(ExportJob),
            sort=[ExportJob.created_at, ExportJob.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def mine(
        self, user_id: uuid.UUID, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[ExportJob], str | None]:
        stmt = select(ExportJob).where(ExportJob.created_by == user_id)
        return await self.page(
            stmt,
            sort=[ExportJob.created_at, ExportJob.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )

    async def count(self, resource: ExportResource, query: ExportQuery) -> int:
        inner = _statement(resource, query).order_by(None).subquery()
        return int((await self.db.execute(select(func.count()).select_from(inner))).scalar_one())

    async def stream(
        self, resource: ExportResource, query: ExportQuery, *, max_rows: int, batch: int = 500
    ) -> AsyncIterator[builtins.list[ExportRecord]]:
        """Batches of records, at most `max_rows` in all, from a server-side cursor."""
        stmt = _statement(resource, query).limit(max_rows).execution_options(yield_per=batch)
        result = await self.db.stream(stmt)
        async for partition in result.partitions(batch):
            out: list[ExportRecord] = []
            for row in partition:
                if resource == ExportResource.SHIPMENTS:
                    out.append(
                        ExportRecord(row[0], {"customer_name": row[1], "owner_name": row[2]})
                    )
                elif len(row) == 1:
                    out.append(ExportRecord(row[0]))
                else:
                    out.append(ExportRecord(row[0], {"customer_name": row[1]}))
            yield out


class ExportUnit:
    """The repositories an export job uses, on one short tenant transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self.exports = ExportRepository(session)
        self.audit = AuditRepository(session)
        self.events = EventRepository(session)
        self.timers = TimerRepository(session)
        # Report exports (ADR 0111): the report engine, the workspace, the requester's role.
        self.reports = ReportRepository(session)
        self.tenants = TenantRepository(session)
        self.memberships = MembershipRepository(session)
        # Custom roles: the requester's field policy (ADR 0145).
        self.custom_roles = CustomRoleRepository(session)


type ExportScope = Callable[[TenantContext], AbstractAsyncContextManager[ExportUnit]]


def export_scope(sessions: SessionMaker) -> ExportScope:
    @asynccontextmanager
    async def scope(ctx: TenantContext) -> AsyncIterator[ExportUnit]:
        async with tenant_session(ctx, sessions) as session:
            yield ExportUnit(session)

    return scope
