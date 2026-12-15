"""Shipment data access: the shipment, its lines, bookings, containers, milestones and tasks, plus
the list/board, Gantt, calendar and map queries (tenant-scoped through RLS)."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy import (
    ColumnElement,
    Select,
    SQLColumnExpression,
    String,
    and_,
    cast,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.shipment_constants import (
    ACTIVE_STATUSES,
    OPEN_TASK_STATUSES,
    ShipmentGroupBy,
    ShipmentStatus,
)
from app.models.letter_of_credit import LetterOfCredit
from app.models.orders import SalesOrder, SalesOrderLine
from app.models.party import Party
from app.models.product import Product
from app.models.reference import Port
from app.models.shipment import (
    Booking,
    Container,
    ContainerContent,
    Milestone,
    Shipment,
    ShipmentLine,
)
from app.models.task import Task
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.base import BaseRepository
from app.repositories.identity import TenantRepository, UserRepository
from app.repositories.membership import MembershipRepository
from app.repositories.party import PartyRepository
from app.repositories.party_document_requirement import PartyDocumentRequirementRepository
from app.repositories.product import ProductRepository
from app.repositories.reliability import TimerRepository
from app.repositories.rule_pack import (
    DocRequirementRuleRepository,
    DocumentDependencyRepository,
    RulePackRepository,
    RulePackVersionRepository,
    RuleSuggestionRepository,
)
from app.repositories.shipment_execution import (
    BookingRolloverRepository,
    MilestoneRevisionRepository,
    PackingListPackageRepository,
    PackingListRepository,
    TransportDocumentRepository,
    VgmDeclarationRepository,
)
from app.repositories.shipment_requirement import ShipmentDocRequirementRepository
from app.repositories.shipment_tracks import ShipmentTrackChangeRepository, TrackFactsRepository
from app.schemas.shipment import ShipmentFilters

CUTOFF_COLUMNS = ("si_cutoff", "vgm_cutoff", "dg_cutoff", "cy_cutoff", "doc_cutoff")


@dataclass(frozen=True)
class GroupAggregate:
    key: str | None
    count: int
    currency: str | None
    amount: Decimal | None


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def destination_and_departure(
    countries: Sequence[str], start: date | None, end: date | None
) -> list[ColumnElement[bool]]:
    """Register and workbook share inclusive UTC departure dates."""
    conditions: list[ColumnElement[bool]] = []
    if countries:
        conditions.append(Shipment.destination_country.in_(countries))
    if start is not None:
        conditions.append(Shipment.etd >= datetime.combine(start, time.min, UTC))
    if end is not None:
        conditions.append(Shipment.etd <= datetime.combine(end, time.max, UTC))
    return conditions


class ShipmentRepository(BaseRepository[Shipment]):
    model = Shipment

    async def ref_taken(self, ref: str) -> bool:
        """A live shipment of this workspace has this number (case-insensitive)."""
        stmt = (
            select(Shipment.id)
            .where(Shipment.archived_at.is_(None), func.upper(Shipment.ref) == ref.upper())
            .limit(1)
        )
        return (await self.db.execute(stmt)).first() is not None

    async def get_live(self, shipment_id: uuid.UUID, *, lock: bool = False) -> Shipment | None:
        stmt = select(Shipment).where(Shipment.id == shipment_id, Shipment.archived_at.is_(None))
        if lock:
            # Reload the row as locked: an earlier read in this session must not leave stale
            # attributes (version!) in the identity map.
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    def _filtered(self, filters: ShipmentFilters) -> Select[Shipment]:
        stmt = select(Shipment).where(Shipment.archived_at.is_(None))
        for cond in self._conditions(filters):
            stmt = stmt.where(cond)
        return stmt

    def _conditions(self, f: ShipmentFilters) -> builtins.list[ColumnElement[bool]]:
        conds = destination_and_departure(f.destination_country, f.etd_from, f.etd_to)
        if f.phase:
            conds.append(Shipment.phase.in_([v.value for v in f.phase]))
        if f.ops:
            conds.append(Shipment.ops_state.in_([v.value for v in f.ops]))
        if f.documents:
            conds.append(Shipment.documents_state.in_([v.value for v in f.documents]))
        if f.money:
            conds.append(Shipment.money_state.in_([v.value for v in f.money]))
        if f.regulatory:
            conds.append(Shipment.regulatory_state.in_([v.value for v in f.regulatory]))
        if f.risk:
            conds.append(Shipment.risk_level.in_([r.value for r in f.risk]))
        if f.customer_id is not None:
            conds.append(Shipment.customer_id == f.customer_id)
        if f.trade_direction is not None:
            conds.append(Shipment.trade_direction == f.trade_direction.value)
        if f.cargo is not None:
            conds.append(
                exists(
                    select(ShipmentLine.id)
                    .join(Product, Product.id == ShipmentLine.product_id)
                    .where(
                        ShipmentLine.shipment_id == Shipment.id,
                        Product.category == f.cargo.value,
                    )
                )
            )
        if f.q:
            pattern = f"%{_escape_like(f.q)}%"
            conds.append(
                or_(
                    Shipment.ref.ilike(pattern, escape="\\"),
                    Shipment.pol.ilike(pattern, escape="\\"),
                    Shipment.pod.ilike(pattern, escape="\\"),
                    exists(
                        select(Port.unlocode).where(
                            or_(Port.unlocode == Shipment.pol, Port.unlocode == Shipment.pod),
                            or_(
                                Port.name.ilike(pattern, escape="\\"),
                                Port.name_ascii.ilike(pattern, escape="\\"),
                            ),
                        )
                    ),
                    exists(
                        select(Party.id).where(
                            Party.id == Shipment.customer_id,
                            or_(
                                Party.legal_name.ilike(pattern, escape="\\"),
                                Party.display_name.ilike(pattern, escape="\\"),
                            ),
                        )
                    ),
                    exists(
                        select(Booking.id).where(
                            Booking.shipment_id == Shipment.id,
                            or_(
                                Booking.vessel_name.ilike(pattern, escape="\\"),
                                Booking.booking_number.ilike(pattern, escape="\\"),
                                Booking.booking_request_ref.ilike(pattern, escape="\\"),
                            ),
                        )
                    ),
                    exists(
                        select(Container.id).where(
                            Container.shipment_id == Shipment.id,
                            Container.container_number.ilike(pattern, escape="\\"),
                        )
                    ),
                )
            )
        return conds

    async def search(
        self, filters: ShipmentFilters, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[Shipment], str | None]:
        """Newest first (UUIDv7 ids are time-ordered)."""
        return await self.page(
            self._filtered(filters), sort=[Shipment.id], cursor=cursor, limit=limit, descending=True
        )

    async def group_aggregates(
        self, filters: ShipmentFilters, group_by: ShipmentGroupBy
    ) -> builtins.list[GroupAggregate]:
        """Count and value per group and currency over the whole filtered set."""
        column: SQLColumnExpression[str] = {
            ShipmentGroupBy.PHASE: Shipment.phase,
            ShipmentGroupBy.OPS: Shipment.ops_state,
            ShipmentGroupBy.DOCUMENTS: Shipment.documents_state,
            ShipmentGroupBy.MONEY: Shipment.money_state,
            ShipmentGroupBy.REGULATORY: Shipment.regulatory_state,
            ShipmentGroupBy.RISK: Shipment.risk_level,
            ShipmentGroupBy.CUSTOMER: cast(Shipment.customer_id, String),
        }[group_by]
        stmt: Select[str, int, str | None, Decimal | None] = (
            select(
                column.label("key"),
                func.count(Shipment.id),
                Shipment.value_currency,
                func.sum(Shipment.value_amount),
            )
            .where(Shipment.archived_at.is_(None), *self._conditions(filters))
            .group_by(column, Shipment.value_currency)
        )
        rows = (await self.db.execute(stmt)).all()
        return [GroupAggregate(r[0], int(r[1]), r[2], r[3]) for r in rows]

    async def active_with_dates(self, *, start: datetime, end: datetime) -> builtins.list[Shipment]:
        """Shipments with an ETD or ETA, or a current booking cut-off, inside [start, end)."""
        in_window = or_(
            and_(Shipment.etd >= start, Shipment.etd < end),
            and_(Shipment.eta >= start, Shipment.eta < end),
            and_(Shipment.etd < start, Shipment.eta >= end),
            exists(
                select(Booking.id).where(
                    Booking.shipment_id == Shipment.id,
                    Booking.is_current.is_(True),
                    or_(
                        *[
                            and_(getattr(Booking, c) >= start, getattr(Booking, c) < end)
                            for c in CUTOFF_COLUMNS
                        ]
                    ),
                )
            ),
        )
        stmt = (
            select(Shipment)
            .where(Shipment.archived_at.is_(None), in_window)
            .order_by(Shipment.etd.asc().nulls_last(), Shipment.id)
            .limit(2000)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def active(self) -> builtins.list[Shipment]:
        """Open and on-hold shipments (not closed or cancelled)."""
        stmt = (
            select(Shipment)
            .where(
                Shipment.archived_at.is_(None),
                Shipment.status.in_([st.value for st in ACTIVE_STATUSES]),
            )
            .order_by(Shipment.id)
            .limit(5000)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def by_ids(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Shipment]:
        if not ids:
            return {}
        stmt = select(Shipment).where(Shipment.id.in_(list(ids)))
        return {s.id: s for s in (await self.db.execute(stmt)).scalars()}

    async def party_names(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stmt = select(Party.id, Party.display_name, Party.legal_name).where(
            Party.id.in_(list(set(ids)))
        )
        return {r[0]: (r[1] or r[2]) for r in (await self.db.execute(stmt)).all()}

    async def ports(self, codes: Sequence[str]) -> dict[str, Port]:
        """Reference ports by UN/LOCODE (global table; may be empty if not seeded)."""
        if not codes:
            return {}
        stmt = select(Port).where(Port.unlocode.in_(list(set(codes))))
        return {p.unlocode: p for p in (await self.db.execute(stmt)).scalars()}

    async def sales_order_entity(self, sales_order_id: uuid.UUID) -> uuid.UUID | None:
        """The legal entity of a sales order (a shipment from it belongs there, ADR 0130)."""
        stmt = select(SalesOrder.entity_id).where(SalesOrder.id == sales_order_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def sales_order_exists(self, sales_order_id: uuid.UUID) -> bool:
        stmt = select(SalesOrder.id).where(SalesOrder.id == sales_order_id)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def lc_exists(self, lc_id: uuid.UUID) -> bool:
        stmt = select(LetterOfCredit.id).where(LetterOfCredit.id == lc_id)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None


class ShipmentLineRepository(BaseRepository[ShipmentLine]):
    model = ShipmentLine

    async def lock_order_line(self, line_id: uuid.UUID) -> SalesOrderLine | None:
        """Serialize against amendments, cancellations and allocations on sibling shipments."""
        parent = (
            select(SalesOrderLine.sales_order_id)
            .where(SalesOrderLine.id == line_id)
            .scalar_subquery()
        )
        stmt = select(SalesOrder.id).where(SalesOrder.id == parent).with_for_update()
        if (await self.db.execute(stmt)).scalar_one_or_none() is None:
            return None
        return await self.db.get(SalesOrderLine, line_id, populate_existing=True)

    async def allocations(
        self, line_id: uuid.UUID, exclude: uuid.UUID | None
    ) -> builtins.list[tuple[Decimal, str]]:
        stmt = (
            select(ShipmentLine.quantity, ShipmentLine.quantity_unit)
            .join(Shipment, Shipment.id == ShipmentLine.shipment_id)
            .where(
                ShipmentLine.sales_order_line_id == line_id,
                Shipment.archived_at.is_(None),
                Shipment.status != ShipmentStatus.CANCELLED.value,
            )
        )
        if exclude is not None:
            stmt = stmt.where(ShipmentLine.id != exclude)
        return [(row[0], row[1]) for row in (await self.db.execute(stmt)).all()]

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[ShipmentLine]:
        stmt = (
            select(ShipmentLine)
            .where(ShipmentLine.shipment_id == shipment_id)
            .order_by(ShipmentLine.line_no)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_shipment(
        self, shipment_id: uuid.UUID, line_id: uuid.UUID
    ) -> ShipmentLine | None:
        stmt = select(ShipmentLine).where(
            ShipmentLine.id == line_id, ShipmentLine.shipment_id == shipment_id
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def next_line_no(self, shipment_id: uuid.UUID) -> int:
        stmt = select(func.coalesce(func.max(ShipmentLine.line_no), 0)).where(
            ShipmentLine.shipment_id == shipment_id
        )
        return int((await self.db.execute(stmt)).scalar_one()) + 1

    async def count_for_shipment(self, shipment_id: uuid.UUID) -> int:
        stmt = select(func.count(ShipmentLine.id)).where(ShipmentLine.shipment_id == shipment_id)
        return int((await self.db.execute(stmt)).scalar_one())

    async def value_totals(self, shipment_id: uuid.UUID) -> builtins.list[tuple[str, Decimal]]:
        stmt = (
            select(ShipmentLine.value_currency, func.sum(ShipmentLine.value_amount))
            .where(ShipmentLine.shipment_id == shipment_id, ShipmentLine.value_amount.is_not(None))
            .group_by(ShipmentLine.value_currency)
        )
        return [
            (r[0], r[1])
            for r in (await self.db.execute(stmt)).all()
            if r[0] is not None and r[1] is not None
        ]


class BookingRepository(BaseRepository[Booking]):
    model = Booking

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[Booking]:
        stmt = (
            select(Booking)
            .where(Booking.shipment_id == shipment_id)
            .order_by(Booking.is_current.desc(), Booking.created_at.desc(), Booking.id.desc())
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_shipment(
        self, shipment_id: uuid.UUID, booking_id: uuid.UUID
    ) -> Booking | None:
        stmt = select(Booking).where(Booking.id == booking_id, Booking.shipment_id == shipment_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def current_for(self, shipment_id: uuid.UUID) -> Booking | None:
        stmt = select(Booking).where(
            Booking.shipment_id == shipment_id, Booking.is_current.is_(True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def clear_current(self, shipment_id: uuid.UUID) -> None:
        await self.db.execute(
            update(Booking)
            .where(Booking.shipment_id == shipment_id, Booking.is_current.is_(True))
            .values(is_current=False)
        )

    async def current_for_shipments(
        self, shipment_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, Booking]:
        if not shipment_ids:
            return {}
        stmt = select(Booking).where(
            Booking.shipment_id.in_(list(shipment_ids)), Booking.is_current.is_(True)
        )
        return {b.shipment_id: b for b in (await self.db.execute(stmt)).scalars()}


class ContainerRepository(BaseRepository[Container]):
    model = Container

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[Container]:
        """The shipment's live containers (archived ones are removed from it, ADR 0090)."""
        stmt = (
            select(Container)
            .where(Container.shipment_id == shipment_id, Container.archived_at.is_(None))
            .order_by(Container.created_at, Container.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_shipment(
        self, shipment_id: uuid.UUID, container_id: uuid.UUID
    ) -> Container | None:
        stmt = select(Container).where(
            Container.id == container_id, Container.shipment_id == shipment_id
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def number_taken(
        self, shipment_id: uuid.UUID, number: str, *, except_id: uuid.UUID | None = None
    ) -> bool:
        stmt = select(Container.id).where(
            Container.shipment_id == shipment_id,
            Container.container_number == number,
            Container.archived_at.is_(None),
        )
        if except_id is not None:
            stmt = stmt.where(Container.id != except_id)
        return (await self.db.execute(stmt)).first() is not None


class ContainerContentRepository(BaseRepository[ContainerContent]):
    model = ContainerContent

    async def for_containers(
        self, container_ids: Sequence[uuid.UUID]
    ) -> builtins.list[ContainerContent]:
        if not container_ids:
            return []
        stmt = (
            select(ContainerContent)
            .where(ContainerContent.container_id.in_(list(container_ids)))
            .order_by(ContainerContent.created_at, ContainerContent.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def exists_for_line(self, line_id: uuid.UUID) -> bool:
        stmt = select(ContainerContent.id).where(ContainerContent.shipment_line_id == line_id)
        return (await self.db.execute(stmt)).first() is not None

    async def get_for_shipment(
        self, shipment_id: uuid.UUID, content_id: uuid.UUID
    ) -> ContainerContent | None:
        stmt = (
            select(ContainerContent)
            .join(Container, Container.id == ContainerContent.container_id)
            .where(ContainerContent.id == content_id, Container.shipment_id == shipment_id)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_line(self, line_id: uuid.UUID) -> builtins.list[ContainerContent]:
        """Everything of one cargo line packed into the shipment's live containers."""
        stmt = (
            select(ContainerContent)
            .join(Container, Container.id == ContainerContent.container_id)
            .where(ContainerContent.shipment_line_id == line_id, Container.archived_at.is_(None))
        )
        return list((await self.db.execute(stmt)).scalars())

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[ContainerContent]:
        stmt = (
            select(ContainerContent)
            .join(Container, Container.id == ContainerContent.container_id)
            .where(Container.shipment_id == shipment_id, Container.archived_at.is_(None))
            .order_by(ContainerContent.created_at, ContainerContent.id)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def count_for_container(self, container_id: uuid.UUID) -> int:
        stmt = select(func.count(ContainerContent.id)).where(
            ContainerContent.container_id == container_id
        )
        return int((await self.db.execute(stmt)).scalar_one())


class MilestoneRepository(BaseRepository[Milestone]):
    model = Milestone

    async def for_shipment(self, shipment_id: uuid.UUID) -> builtins.list[Milestone]:
        stmt = (
            select(Milestone)
            .where(Milestone.shipment_id == shipment_id)
            .order_by(
                func.coalesce(Milestone.actual_at, Milestone.planned_at).asc(), Milestone.code
            )
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_by_code(self, shipment_id: uuid.UUID, code: str) -> Milestone | None:
        stmt = select(Milestone).where(Milestone.shipment_id == shipment_id, Milestone.code == code)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_for_shipment(
        self, shipment_id: uuid.UUID, milestone_id: uuid.UUID
    ) -> Milestone | None:
        stmt = select(Milestone).where(
            Milestone.id == milestone_id, Milestone.shipment_id == shipment_id
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()


class TaskRepository(BaseRepository[Task]):
    model = Task

    async def for_shipment(
        self, shipment_id: uuid.UUID, *, open_only: bool = False
    ) -> builtins.list[Task]:
        stmt = select(Task).where(Task.shipment_id == shipment_id, Task.archived_at.is_(None))
        if open_only:
            stmt = stmt.where(Task.status.in_([s.value for s in OPEN_TASK_STATUSES]))
        stmt = stmt.order_by(Task.due_at.asc().nulls_last(), Task.created_at, Task.id)
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_shipment(self, shipment_id: uuid.UUID, task_id: uuid.UUID) -> Task | None:
        stmt = select(Task).where(
            Task.id == task_id, Task.shipment_id == shipment_id, Task.archived_at.is_(None)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_by_dedupe_key(self, key: str) -> Task | None:
        stmt = select(Task).where(Task.dedupe_key == key)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def count_overdue(self, shipment_id: uuid.UUID, *, now: datetime) -> int:
        stmt = select(func.count(Task.id)).where(
            Task.shipment_id == shipment_id,
            Task.archived_at.is_(None),
            Task.status.in_([s.value for s in OPEN_TASK_STATUSES]),
            Task.due_at < now,
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def open_due_between(self, *, start: datetime, end: datetime) -> builtins.list[Task]:
        stmt = (
            select(Task)
            .join(Shipment, Shipment.id == Task.shipment_id)
            .where(
                Shipment.archived_at.is_(None),
                Task.archived_at.is_(None),
                Task.status.in_([s.value for s in OPEN_TASK_STATUSES]),
                Task.due_at >= start,
                Task.due_at < end,
            )
            .order_by(Task.due_at, Task.id)
            .limit(2000)
        )
        return list((await self.db.execute(stmt)).scalars())


@dataclass(frozen=True)
class ShipmentRepositories:
    """Everything `ShipmentCoordinator` and `ShipmentService` touch, on one session."""

    shipments: ShipmentRepository
    lines: ShipmentLineRepository
    bookings: BookingRepository
    containers: ContainerRepository
    contents: ContainerContentRepository
    milestones: MilestoneRepository
    tasks: TaskRepository
    parties: PartyRepository
    products: ProductRepository
    memberships: MembershipRepository
    users: UserRepository
    timers: TimerRepository
    audit: AuditRepository
    events: EventRepository
    # Required documents (ADR 0041): the rule packs they come from and the tenant's country.
    requirements: ShipmentDocRequirementRepository
    rule_packs: RulePackRepository
    rule_pack_versions: RulePackVersionRepository
    requirement_rules: DocRequirementRuleRepository
    document_dependencies: DocumentDependencyRepository
    rule_suggestions: RuleSuggestionRepository
    tenants: TenantRepository
    # Status tracks (ADR 0071): their history and the facts other modules record.
    track_changes: ShipmentTrackChangeRepository
    track_facts: TrackFactsRepository
    # Shipment execution (C2, ADRs 0090-0093).
    rollovers: BookingRolloverRepository
    milestone_revisions: MilestoneRevisionRepository
    vgm: VgmDeclarationRepository
    packing_lists: PackingListRepository
    packages: PackingListPackageRepository
    transport_documents: TransportDocumentRepository
    buyer_rules: PartyDocumentRequirementRepository

    @classmethod
    def from_session(cls, db: AsyncSession) -> ShipmentRepositories:
        return cls(
            shipments=ShipmentRepository(db),
            lines=ShipmentLineRepository(db),
            bookings=BookingRepository(db),
            containers=ContainerRepository(db),
            contents=ContainerContentRepository(db),
            milestones=MilestoneRepository(db),
            tasks=TaskRepository(db),
            parties=PartyRepository(db),
            products=ProductRepository(db),
            memberships=MembershipRepository(db),
            users=UserRepository(db),
            timers=TimerRepository(db),
            audit=AuditRepository(db),
            events=EventRepository(db),
            requirements=ShipmentDocRequirementRepository(db),
            rule_packs=RulePackRepository(db),
            rule_pack_versions=RulePackVersionRepository(db),
            requirement_rules=DocRequirementRuleRepository(db),
            document_dependencies=DocumentDependencyRepository(db),
            rule_suggestions=RuleSuggestionRepository(db),
            tenants=TenantRepository(db),
            track_changes=ShipmentTrackChangeRepository(db),
            track_facts=TrackFactsRepository(db),
            rollovers=BookingRolloverRepository(db),
            milestone_revisions=MilestoneRevisionRepository(db),
            vgm=VgmDeclarationRepository(db),
            packing_lists=PackingListRepository(db),
            packages=PackingListPackageRepository(db),
            transport_documents=TransportDocumentRepository(db),
            buyer_rules=PartyDocumentRequirementRepository(db),
        )
