"""Purser: conversations, messages, and the read queries behind its tools (ADR 0058).

Every query runs on the caller's tenant session, so RLS scopes it; none takes a tenant id. The
analytics queries are a closed set of fixed statements with bound parameters (`metric`): the model
picks a metric name from an enum, never SQL.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from app.core.purser_constants import ConversationStatus
from app.core.shipment_constants import TERMINAL_STATUSES
from app.core.tenancy import TenantContext
from app.db.entities import entity_scope, linked_in_scope
from app.db.session import tenant_session
from app.models.approval import Approval
from app.models.check import Discrepancy
from app.models.document import Document, DocumentField
from app.models.message import MessageThread
from app.models.orders import PurchaseOrder, Quotation, QuotationLine, SalesOrder
from app.models.party import Contact, Party
from app.models.product import Product
from app.models.purser import PurserConversation, PurserMessage
from app.models.shipment import Booking, Shipment
from app.models.user import User
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.ai_workspace_settings import AIWorkspaceSettingsRepository
from app.repositories.approval import ApprovalRepositories
from app.repositories.base import BaseRepository
from app.repositories.cost_documents import cost_bearing
from app.repositories.identity import TenantRepository
from app.repositories.memory import MemoryItemRepository
from app.repositories.numbering import NumberingRepository
from app.repositories.party import PartyRepository
from app.repositories.product import ProductRepository
from app.repositories.reports import ReportRepository
from app.repositories.rule_pack import (
    DocRequirementRuleRepository,
    DocumentDependencyRepository,
    RulePackRepository,
    RulePackVersionRepository,
    RuleSuggestionRepository,
)
from app.repositories.shipment import ShipmentRepositories
from app.repositories.skill import SkillRepository, SkillVersionRepository

_CUTOFF_COLUMNS = (
    Booking.si_cutoff,
    Booking.vgm_cutoff,
    Booking.dg_cutoff,
    Booking.cy_cutoff,
    Booking.doc_cutoff,
)


def _like(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class PurserConversationRepository(BaseRepository[PurserConversation]):
    model = PurserConversation

    def _visible(self, user_id: uuid.UUID, access_key: str) -> Select[PurserConversation]:
        scope = entity_scope(self.db.sync_session)
        snapshot = None if scope is None else sorted(scope)
        return select(PurserConversation).where(
            PurserConversation.user_id == user_id,
            PurserConversation.entity_access == snapshot,
            PurserConversation.access_key == access_key,
        )

    async def get_for_user(
        self, conversation_id: uuid.UUID, user_id: uuid.UUID, *, access_key: str, lock: bool = False
    ) -> PurserConversation | None:
        stmt = self._visible(user_id, access_key).where(PurserConversation.id == conversation_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalars().first()

    async def for_user(
        self,
        user_id: uuid.UUID,
        *,
        access_key: str,
        cursor: str | None,
        limit: int | None,
        include_archived: bool = False,
    ) -> tuple[builtins.list[PurserConversation], str | None]:
        stmt = self._visible(user_id, access_key)
        if not include_archived:
            stmt = stmt.where(PurserConversation.status == ConversationStatus.ACTIVE.value)
        return await self.page(
            stmt,
            sort=[PurserConversation.created_at, PurserConversation.id],
            cursor=cursor,
            limit=limit,
            descending=True,
        )


class PurserMessageRepository(BaseRepository[PurserMessage]):
    model = PurserMessage

    async def for_conversation(
        self, conversation_id: uuid.UUID, *, last: int | None = None
    ) -> builtins.list[PurserMessage]:
        stmt = select(PurserMessage).where(PurserMessage.conversation_id == conversation_id)
        if last is None:
            stmt = stmt.order_by(PurserMessage.seq)
            return list((await self.db.execute(stmt)).scalars())
        stmt = stmt.order_by(PurserMessage.seq.desc()).limit(last)
        return list(reversed(list((await self.db.execute(stmt)).scalars())))

    async def page_for_conversation(
        self, conversation_id: uuid.UUID, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[PurserMessage], str | None]:
        stmt = select(PurserMessage).where(PurserMessage.conversation_id == conversation_id)
        return await self.page(
            stmt, sort=[PurserMessage.seq, PurserMessage.id], cursor=cursor, limit=limit
        )


@dataclass(frozen=True)
class CountRow:
    key: str | None
    count: int


@dataclass(frozen=True)
class AmountRow:
    key: str | None
    label: str | None
    currency: str
    amount: Decimal
    count: int


@dataclass(frozen=True)
class QuotedPrice:
    product_id: uuid.UUID
    unit_price: Decimal
    currency: str
    unit: str
    quotation_ref: str
    quotation_id: uuid.UUID
    quoted_at: datetime


type _EntityModel = type[Shipment] | type[SalesOrder] | type[PurchaseOrder] | type[Quotation]


class PurserLookupRepository:
    """Read-only queries for Purser's tools."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def _linked_in_scope(
        self, *links: tuple[InstrumentedAttribute[uuid.UUID | None], _EntityModel]
    ) -> builtins.list[ColumnElement[bool]]:
        """For a member limited to some legal entities (ADR 0130 §3): a row of a table without an
        entity is kept only when every record it links to is in scope (an unset link is fine).
        Unrestricted readers get no extra predicate."""
        scope = entity_scope(self.db.sync_session)
        if scope is None:
            return []
        return linked_in_scope(sorted(scope), *links)

    # ---------------------------------------------------------------- shipments

    async def shipment_by_ref(self, ref: str) -> Shipment | None:
        stmt = select(Shipment).where(
            func.upper(Shipment.ref) == ref.strip().upper(), Shipment.archived_at.is_(None)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def cutoff_candidates(
        self, *, start: datetime, end: datetime
    ) -> builtins.list[tuple[Shipment, Booking]]:
        """Active shipments whose current booking has any cut-off in [start, end]."""
        in_window = or_(*(and_(c >= start, c <= end) for c in _CUTOFF_COLUMNS))
        stmt = (
            select(Shipment, Booking)
            .join(Booking, and_(Booking.shipment_id == Shipment.id, Booking.is_current.is_(True)))
            .where(
                Shipment.archived_at.is_(None),
                Shipment.status.not_in([s.value for s in TERMINAL_STATUSES]),
                in_window,
            )
            .order_by(Shipment.ref)
            .limit(200)
        )
        return [(s, b) for s, b in (await self.db.execute(stmt)).all()]

    # ---------------------------------------------------------------- parties

    async def party_by_name(self, name: str) -> Party | None:
        pattern = _like(name.strip())
        stmt = (
            select(Party)
            .where(
                Party.archived_at.is_(None),
                or_(Party.legal_name.ilike(pattern), Party.display_name.ilike(pattern)),
            )
            .order_by(func.length(Party.legal_name), Party.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def contacts(self, party_id: uuid.UUID) -> builtins.list[Contact]:
        stmt = (
            select(Contact)
            .where(Contact.party_id == party_id, Contact.archived_at.is_(None))
            .order_by(Contact.is_primary.desc(), Contact.name, Contact.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def party_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(Party.id, Party.display_name, Party.legal_name).where(Party.id.in_(ids))
        return {i: (d or legal) for i, d, legal in (await self.db.execute(stmt)).all()}

    async def user_name(self, user_id: uuid.UUID) -> str | None:
        stmt = select(User.full_name).where(User.id == user_id)
        return (await self.db.execute(stmt)).scalars().first()

    async def user_locale(self, user_id: uuid.UUID) -> str | None:
        stmt = select(User.locale).where(User.id == user_id)
        return (await self.db.execute(stmt)).scalars().first()

    # ---------------------------------------------------------------- documents and messages

    async def documents(
        self,
        *,
        shipment_id: uuid.UUID | None,
        document_type: str | None,
        q: str | None,
        limit: int,
        exclude_cost_bearing: bool = False,
    ) -> builtins.list[Document]:
        stmt = select(Document).where(
            Document.is_current.is_(True),
            *self._linked_in_scope(
                (Document.shipment_id, Shipment),
                (Document.sales_order_id, SalesOrder),
                (Document.purchase_order_id, PurchaseOrder),
                (Document.quotation_id, Quotation),
            ),
        )
        if exclude_cost_bearing:
            # Supplier-cost documents stay out for roles that can't see them (ADR 0025, 0145).
            stmt = stmt.where(~cost_bearing())
        if shipment_id is not None:
            stmt = stmt.where(Document.shipment_id == shipment_id)
        if document_type is not None:
            stmt = stmt.where(Document.document_type_code == document_type)
        if q is not None:
            stmt = stmt.where(Document.doc_number.ilike(_like(q)))
        stmt = stmt.order_by(Document.created_at.desc(), Document.id).limit(limit)
        return list((await self.db.execute(stmt)).scalars())

    async def document_fields(
        self, document_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[DocumentField]]:
        if not document_ids:
            return {}
        stmt = (
            select(DocumentField)
            .where(DocumentField.document_id.in_(document_ids))
            .order_by(DocumentField.field_key, DocumentField.row_index)
        )
        out: dict[uuid.UUID, builtins.list[DocumentField]] = {}
        for f in (await self.db.execute(stmt)).scalars():
            out.setdefault(f.document_id, []).append(f)
        return out

    async def threads(
        self,
        *,
        q: str | None,
        shipment_id: uuid.UUID | None,
        party_id: uuid.UUID | None,
        limit: int,
    ) -> builtins.list[MessageThread]:
        stmt = select(MessageThread).where(
            *self._linked_in_scope(
                (MessageThread.shipment_id, Shipment), (MessageThread.order_id, SalesOrder)
            )
        )
        if shipment_id is not None:
            stmt = stmt.where(MessageThread.shipment_id == shipment_id)
        if party_id is not None:
            stmt = stmt.where(MessageThread.party_id == party_id)
        if q is not None:
            pattern = _like(q)
            stmt = stmt.where(
                or_(
                    MessageThread.subject.ilike(pattern),
                    MessageThread.summary.ilike(pattern),
                    MessageThread.last_message_preview.ilike(pattern),
                )
            )
        stmt = stmt.order_by(
            MessageThread.last_message_at.desc().nulls_last(), MessageThread.id
        ).limit(limit)
        return list((await self.db.execute(stmt)).scalars())

    # ---------------------------------------------------------------- prices (drafts)

    async def products(self, ids: Sequence[uuid.UUID]) -> builtins.list[Product]:
        if not ids:
            return []
        stmt = (
            select(Product)
            .where(Product.id.in_(ids), Product.archived_at.is_(None))
            .order_by(Product.name, Product.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def active_products(self, *, limit: int) -> builtins.list[Product]:
        stmt = (
            select(Product)
            .where(Product.archived_at.is_(None))
            .order_by(Product.name, Product.id)
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def latest_quoted_prices(
        self,
        product_ids: Sequence[uuid.UUID],
        *,
        currency: str | None,
        customer_id: uuid.UUID | None = None,
    ) -> dict[uuid.UUID, QuotedPrice]:
        """The most recent priced quotation line per product (sent or accepted quotations)."""
        if not product_ids:
            return {}
        stmt = (
            select(QuotationLine, Quotation)
            .join(Quotation, Quotation.id == QuotationLine.quotation_id)
            .where(
                QuotationLine.product_id.in_(product_ids),
                QuotationLine.unit_price.is_not(None),
                Quotation.status.in_(["sent", "accepted"]),
            )
            .order_by(Quotation.created_at.desc(), QuotationLine.id)
        )
        if currency is not None:
            stmt = stmt.where(Quotation.currency == currency)
        if customer_id is not None:
            stmt = stmt.where(Quotation.customer_id == customer_id)
        out: dict[uuid.UUID, QuotedPrice] = {}
        for line, quotation in (await self.db.execute(stmt)).all():
            if line.product_id is None or line.product_id in out or line.unit_price is None:
                continue
            out[line.product_id] = QuotedPrice(
                product_id=line.product_id,
                unit_price=line.unit_price,
                currency=quotation.currency,
                unit=line.unit,
                quotation_ref=quotation.ref,
                quotation_id=quotation.id,
                quoted_at=quotation.created_at,
            )
        return out

    # ---------------------------------------------------------------- metrics (closed set)

    def _period(
        self,
        column: InstrumentedAttribute[datetime],
        start: datetime | None,
        end: datetime | None,
    ) -> builtins.list[ColumnElement[bool]]:
        out: builtins.list[ColumnElement[bool]] = []
        if start is not None:
            out.append(column >= start)
        if end is not None:
            out.append(column < end)
        return out

    async def shipments_by(
        self,
        dimension: str,
        *,
        start: datetime | None,
        end: datetime | None,
        customer_id: uuid.UUID | None,
    ) -> builtins.list[CountRow]:
        column = {
            "phase": Shipment.phase,
            "risk": Shipment.risk_level,
            "destination": Shipment.destination_country,
        }[dimension]
        conditions = [
            Shipment.archived_at.is_(None),
            *self._period(Shipment.created_at, start, end),
        ]
        if customer_id is not None:
            conditions.append(Shipment.customer_id == customer_id)
        stmt = (
            select(column, func.count())
            .where(*conditions)
            .group_by(column)
            .order_by(func.count().desc(), column)
        )
        return [CountRow(k, n) for k, n in (await self.db.execute(stmt)).all()]

    async def open_discrepancies_by_severity(
        self, *, customer_id: uuid.UUID | None
    ) -> builtins.list[CountRow]:
        stmt = select(Discrepancy.severity, func.count()).where(Discrepancy.status == "open")
        scope = entity_scope(self.db.sync_session)
        if scope is not None:
            # A discrepancy always belongs to a shipment: count only the member's entities'.
            stmt = stmt.where(
                Discrepancy.shipment_id.in_(
                    select(Shipment.id).where(Shipment.entity_id.in_(sorted(scope)))
                )
            )
        if customer_id is not None:
            stmt = stmt.join(Shipment, Shipment.id == Discrepancy.shipment_id).where(
                Shipment.customer_id == customer_id
            )
        stmt = stmt.group_by(Discrepancy.severity).order_by(Discrepancy.severity)
        return [CountRow(k, n) for k, n in (await self.db.execute(stmt)).all()]

    async def quotations_by_status(
        self, *, start: datetime | None, end: datetime | None, customer_id: uuid.UUID | None
    ) -> builtins.list[CountRow]:
        conditions = self._period(Quotation.created_at, start, end)
        if customer_id is not None:
            conditions.append(Quotation.customer_id == customer_id)
        stmt = (
            select(Quotation.status, func.count())
            .where(*conditions)
            .group_by(Quotation.status)
            .order_by(Quotation.status)
        )
        return [CountRow(k, n) for k, n in (await self.db.execute(stmt)).all()]

    async def shipment_value_by_customer(
        self, *, start: datetime | None, end: datetime | None, customer_id: uuid.UUID | None
    ) -> builtins.list[AmountRow]:
        conditions = [
            Shipment.archived_at.is_(None),
            Shipment.value_amount.is_not(None),
            Shipment.value_currency.is_not(None),
            *self._period(Shipment.created_at, start, end),
        ]
        if customer_id is not None:
            conditions.append(Shipment.customer_id == customer_id)
        label = func.coalesce(Party.display_name, Party.legal_name)
        stmt = (
            select(
                Shipment.customer_id,
                label,
                Shipment.value_currency,
                func.sum(Shipment.value_amount),
                func.count(),
            )
            .join(Party, Party.id == Shipment.customer_id)
            .where(*conditions)
            .group_by(Shipment.customer_id, label, Shipment.value_currency)
            .order_by(func.sum(Shipment.value_amount).desc(), Shipment.customer_id)
            .limit(50)
        )
        return [
            AmountRow(str(cid), name, cur, amount, n)
            for cid, name, cur, amount, n in (await self.db.execute(stmt)).all()
            if cur is not None and amount is not None
        ]

    async def pending_approvals_by_automation(self) -> builtins.list[CountRow]:
        stmt = (
            select(Approval.automation, func.count())
            .where(Approval.status == "pending")
            .group_by(Approval.automation)
            .order_by(Approval.automation)
        )
        return [CountRow(k, n) for k, n in (await self.db.execute(stmt)).all()]


@dataclass(frozen=True)
class PurserToolRepositories:
    """Everything Purser's tools touch, on one tenant session (one short transaction per call)."""

    lookups: PurserLookupRepository
    shipments: ShipmentRepositories
    approvals: ApprovalRepositories
    memory: MemoryItemRepository
    parties: PartyRepository
    products: ProductRepository
    rule_packs: RulePackRepository
    rule_pack_versions: RulePackVersionRepository
    doc_rules: DocRequirementRuleRepository
    doc_dependencies: DocumentDependencyRepository
    rule_suggestions: RuleSuggestionRepository
    numbering: NumberingRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    reports: ReportRepository

    @classmethod
    def on(cls, session: AsyncSession) -> PurserToolRepositories:
        return cls(
            lookups=PurserLookupRepository(session),
            shipments=ShipmentRepositories.from_session(session),
            approvals=ApprovalRepositories.on(session),
            memory=MemoryItemRepository(session),
            parties=PartyRepository(session),
            products=ProductRepository(session),
            rule_packs=RulePackRepository(session),
            rule_pack_versions=RulePackVersionRepository(session),
            doc_rules=DocRequirementRuleRepository(session),
            doc_dependencies=DocumentDependencyRepository(session),
            rule_suggestions=RuleSuggestionRepository(session),
            numbering=NumberingRepository(session),
            tenants=TenantRepository(session),
            audit=AuditRepository(session),
            events=EventRepository(session),
            reports=ReportRepository(session),
        )


@dataclass(frozen=True)
class PurserStoreRepositories:
    conversations: PurserConversationRepository
    messages: PurserMessageRepository
    lookups: PurserLookupRepository
    memory: MemoryItemRepository
    parties: PartyRepository
    products: ProductRepository
    skills: SkillRepository
    skill_versions: SkillVersionRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository
    ai_settings: AIWorkspaceSettingsRepository

    @classmethod
    def on(cls, session: AsyncSession) -> PurserStoreRepositories:
        return cls(
            conversations=PurserConversationRepository(session),
            messages=PurserMessageRepository(session),
            lookups=PurserLookupRepository(session),
            memory=MemoryItemRepository(session),
            parties=PartyRepository(session),
            products=ProductRepository(session),
            skills=SkillRepository(session),
            skill_versions=SkillVersionRepository(session),
            tenants=TenantRepository(session),
            audit=AuditRepository(session),
            events=EventRepository(session),
            ai_settings=AIWorkspaceSettingsRepository(session),
        )


@asynccontextmanager
async def purser_tool_repositories(
    ctx: TenantContext, factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[PurserToolRepositories]:
    async with tenant_session(ctx, factory) as session:
        yield PurserToolRepositories.on(session)


@asynccontextmanager
async def purser_store_repositories(
    ctx: TenantContext, factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[PurserStoreRepositories]:
    async with tenant_session(ctx, factory) as session:
        yield PurserStoreRepositories.on(session)
