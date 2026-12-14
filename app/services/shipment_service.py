"""Shipments for the API: reads (list/board, detail, Gantt, calendar, map, timeline) and writes,
which are always proposals handed to `ShipmentCoordinator` (ADR 0002)."""

from __future__ import annotations

import builtins
import re
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core import clock, copy
from app.core.copy import base as base_copy
from app.core.exceptions import BadRequestError, NotFoundError
from app.core.rules_constants import STAGE_ORDER as REQUIREMENT_STAGES
from app.core.rules_constants import (
    FactStatus,
    Provider,
    RequirementKind,
    RequirementLevel,
    RequirementStage,
)
from app.core.shipment_constants import (
    PHASE_ORDER,
    RISK_ORDER,
    TRACK_STATES,
    CalendarItemKind,
    CutoffKind,
    MilestoneCode,
    RequiredDocStatus,
    RiskLevel,
    ShipmentGroupBy,
    ShipmentStatus,
    TimelineItemKind,
    Track,
)
from app.core.tenancy import TenantContext
from app.models.shipment import Booking, Container, Milestone, Shipment
from app.models.shipment_requirement import ShipmentDocRequirement
from app.repositories.identity import TenantRepository
from app.repositories.shipment import GroupAggregate, ShipmentRepositories
from app.schemas.shipment import (
    BookingCancel,
    BookingConfirm,
    BookingCreate,
    BookingRead,
    BookingRolloverRead,
    BookingRolloverRequest,
    BookingUpdate,
    CalendarDay,
    CalendarItem,
    ContainerContentCreate,
    ContainerContentRead,
    ContainerContentUpdate,
    ContainerCreate,
    ContainerRead,
    ContainerUpdate,
    CutoffRead,
    GanttBar,
    MapLane,
    MapPort,
    MapShipment,
    MilestoneRead,
    MilestoneRecord,
    MilestoneRevisionRead,
    MilestoneUpdate,
    MoneyTotal,
    ShipmentCalendar,
    ShipmentCreate,
    ShipmentDetail,
    ShipmentFilters,
    ShipmentGantt,
    ShipmentGroup,
    ShipmentLineCreate,
    ShipmentLineRead,
    ShipmentLineUpdate,
    ShipmentList,
    ShipmentMap,
    ShipmentRead,
    ShipmentRow,
    ShipmentTimeline,
    ShipmentUpdate,
    TaskRead,
    TimelineItem,
    TrackChangePage,
    TrackChangeRead,
    TransitionOptionRead,
    TransitionRequest,
    VgmDeclarationRead,
    tracks_of,
)
from app.schemas.shipment_execution import RequirementCreate, RequirementUpdate
from app.schemas.shipment_requirement import (
    ReferenceRequest,
    RequiredDocumentRead,
    ShipmentRequirements,
    WaiveRequest,
)
from app.schemas.tracking import TrackingMapEvent, TrackingMapPosition
from app.services.shipments import tracks
from app.services.shipments.coordinator import ApplyResult, ShipmentCoordinator
from app.services.shipments.proposals import (
    BookingCancelled,
    BookingConfirmed,
    BookingRecorded,
    BookingRolledOver,
    BookingUpdated,
    ContainerAdded,
    ContainerArchived,
    ContainerContentAdded,
    ContainerContentRemoved,
    ContainerContentUpdated,
    ContainerUpdated,
    CutoffChanged,
    DetailsUpdated,
    LineAdded,
    LineRemoved,
    LineUpdated,
    MilestoneRecorded,
    MilestoneRemoved,
    MilestoneUpdated,
    ReferenceRecorded,
    RequirementAdded,
    RequirementsRefreshRequested,
    RequirementUnwaived,
    RequirementUpdated,
    RequirementWaived,
    ShipmentProposal,
    TransitionRequested,
)
from app.services.shipments.requirements import is_open, live_status

MAX_WINDOW = timedelta(days=180)
TIMELINE_EVENT_LIMIT = 200
_WEEK = re.compile(r"^(\d{4})-W(\d{2})$")

type Versioned[T] = tuple[T, int]

# Board groupings by one status track: its states are the columns, in order.
_GROUP_TRACKS: dict[ShipmentGroupBy, Track] = {
    ShipmentGroupBy.OPS: Track.OPS,
    ShipmentGroupBy.DOCUMENTS: Track.DOCUMENTS,
    ShipmentGroupBy.MONEY: Track.MONEY,
    ShipmentGroupBy.REGULATORY: Track.REGULATORY,
}
# Domain events already shown in the timeline as status-track items.
_TRACK_EVENTS = frozenset({"shipment.track_changed", "shipment.status_changed"})


class MapOverlay(Protocol):
    """Latest vessel position and tracking event per shipment (live tracking, ADR 0056)."""

    async def map_overlay(
        self, shipment_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[TrackingMapPosition | None, TrackingMapEvent | None]]: ...


class ShipmentService:
    def __init__(
        self,
        ctx: TenantContext,
        repos: ShipmentRepositories,
        coordinator: ShipmentCoordinator,
        tenants: TenantRepository,
        *,
        map_overlay: MapOverlay | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._coordinator = coordinator
        self._tenants = tenants
        self._overlay = map_overlay

    # ---------------------------------------------------------------- list and board

    async def list(
        self,
        filters: ShipmentFilters,
        *,
        group_by: ShipmentGroupBy = ShipmentGroupBy.NONE,
        show_empty: bool = False,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ShipmentList:
        shipments, next_cursor = await self._r.shipments.search(filters, cursor=cursor, limit=limit)
        rows = await self._rows(shipments)
        if group_by is ShipmentGroupBy.NONE:
            return ShipmentList(items=rows, next_cursor=next_cursor)
        aggregates = await self._r.shipments.group_aggregates(filters, group_by)
        groups = await self._groups(group_by, aggregates, rows, show_empty=show_empty)
        return ShipmentList(items=rows, next_cursor=next_cursor, group_by=group_by, groups=groups)

    async def _groups(
        self,
        group_by: ShipmentGroupBy,
        aggregates: builtins.list[GroupAggregate],
        rows: builtins.list[ShipmentRow],
        *,
        show_empty: bool,
    ) -> builtins.list[ShipmentGroup]:
        counts: dict[str | None, int] = defaultdict(int)
        totals: dict[str | None, dict[str, object]] = defaultdict(dict)
        for agg in aggregates:
            counts[agg.key] += agg.count
            if agg.currency is not None and agg.amount is not None:
                totals[agg.key][agg.currency] = agg.amount

        def row_key(row: ShipmentRow) -> str:
            match group_by:
                case ShipmentGroupBy.PHASE:
                    return row.phase.value
                case ShipmentGroupBy.OPS:
                    return row.tracks.ops.state.value
                case ShipmentGroupBy.DOCUMENTS:
                    return row.tracks.documents.state.value
                case ShipmentGroupBy.MONEY:
                    return row.tracks.money.state.value
                case ShipmentGroupBy.REGULATORY:
                    return row.tracks.regulatory.state.value
                case ShipmentGroupBy.RISK:
                    return row.risk_level.value
                case _:
                    return str(row.customer_id)

        track = _GROUP_TRACKS.get(group_by)
        if group_by is ShipmentGroupBy.PHASE:
            keys = [(ph.value, copy.PHASE_LABELS[ph.value]) for ph in PHASE_ORDER]
        elif track is not None:
            keys = [(st, copy.track_state_label(track.value, st)) for st in TRACK_STATES[track]]
        elif group_by is ShipmentGroupBy.RISK:
            keys = [(r.value, copy.RISK_LABELS[r.value]) for r in RISK_ORDER]
        else:
            ids = [uuid.UUID(k) for k in counts if k is not None]
            names = await self._r.shipments.party_names(ids)
            keys = sorted(
                ((str(i), names.get(i, copy.SHIPMENT["group_customer_unknown"])) for i in ids),
                key=lambda kv: (kv[1].casefold(), kv[0]),
            )
        groups: builtins.list[ShipmentGroup] = []
        for key, label in keys:
            count = counts.get(key, 0)
            if count == 0 and not show_empty:
                continue
            groups.append(
                ShipmentGroup(
                    key=key,
                    label=label,
                    count=count,
                    totals=[
                        MoneyTotal.model_validate({"currency": c, "amount": a})
                        for c, a in sorted(totals.get(key, {}).items())
                    ],
                    items=[r for r in rows if row_key(r) == key],
                )
            )
        return groups

    async def _rows(self, shipments: builtins.list[Shipment]) -> builtins.list[ShipmentRow]:
        names = await self._r.shipments.party_names([s.customer_id for s in shipments])
        bookings = await self._r.bookings.current_for_shipments([s.id for s in shipments])
        rows: builtins.list[ShipmentRow] = []
        for s in shipments:
            booking = bookings.get(s.id)
            rows.append(
                ShipmentRow.model_validate(
                    {
                        **ShipmentRead.model_validate(s).model_dump(),
                        "customer_name": names.get(s.customer_id),
                        "vessel_name": booking.vessel_name if booking else None,
                        "voyage_no": booking.voyage_no if booking else None,
                        "booking_number": booking.booking_number if booking else None,
                    }
                )
            )
        return rows

    # ---------------------------------------------------------------- one shipment

    async def get(self, shipment_id: uuid.UUID) -> ShipmentDetail:
        s = await self._require(shipment_id)
        lines = await self._r.lines.for_shipment(s.id)
        bookings = await self._r.bookings.for_shipment(s.id)
        current = next((b for b in bookings if b.is_current), None)
        milestones = await self._r.milestones.for_shipment(s.id)
        facts = await self._coordinator.track_facts(s)
        names = await self._r.shipments.party_names([s.customer_id])
        return ShipmentDetail.model_validate(
            {
                **ShipmentRead.model_validate(s).model_dump(),
                "customer_name": names.get(s.customer_id),
                "phase_label": copy.PHASE_LABELS[s.phase],
                "transitions": [_option(o) for o in tracks.options(facts)],
                "lines": [ShipmentLineRead.model_validate(x) for x in lines],
                "bookings": await self._bookings_read(bookings),
                "current_booking": (await self._bookings_read([current]))[0] if current else None,
                "cutoffs": self._cutoffs(current, facts.milestones_done),
                "containers": await self._containers(s.id),
                "milestones": await self._milestones_read(milestones),
                "open_tasks": [
                    TaskRead.model_validate(t)
                    for t in await self._r.tasks.for_shipment(s.id, open_only=True)
                ],
            }
        )

    async def create(self, data: ShipmentCreate) -> ShipmentRead:
        return await self._coordinator.create(data)

    async def update(
        self, shipment_id: uuid.UUID, data: ShipmentUpdate, *, expected_version: int
    ) -> ShipmentRead:
        result = await self._apply(
            shipment_id, DetailsUpdated(changes=data), expected_version=expected_version
        )
        return result.shipment

    async def transition(
        self, shipment_id: uuid.UUID, body: TransitionRequest, *, expected_version: int | None
    ) -> ShipmentRead:
        result = await self._apply(
            shipment_id,
            TransitionRequested(track=body.track, to=body.to, reason=body.reason),
            expected_version=expected_version,
        )
        return result.shipment

    async def track_changes(
        self,
        shipment_id: uuid.UUID,
        *,
        track: builtins.list[Track],
        cursor: str | None,
        limit: int | None,
    ) -> TrackChangePage:
        """The shipment's status history (who moved which track, when and why)."""
        s = await self._require(shipment_id)
        rows, next_cursor = await self._r.track_changes.page_for_shipment(
            s.id, tracks=[t.value for t in track], cursor=cursor, limit=limit
        )
        return TrackChangePage(
            items=[TrackChangeRead.model_validate(r) for r in rows], next_cursor=next_cursor
        )

    # ---------------------------------------------------------------- required documents

    async def requirements(self, shipment_id: uuid.UUID) -> ShipmentRequirements:
        """Required documents with live statuses from the documents (no write on read)."""
        s = await self._require(shipment_id)
        rows = await self._r.requirements.for_shipment(s.id, only_required=True)
        documents = await self._coordinator.requirements.documents(s.id)
        outstanding = set(await self._coordinator.requirements.outstanding(s.id))
        now = clock.now()
        items: builtins.list[RequiredDocumentRead] = []
        for row in rows:
            status, document_id = live_status(row, documents)
            stage = RequirementStage(row.needed_by_stage)
            items.append(
                RequiredDocumentRead(
                    document_type_code=row.document_type_code,
                    name=row.name,
                    provider=Provider(row.provider),
                    needed_by_stage=stage,
                    level=RequirementLevel(row.level),
                    lead_time_days=row.lead_time_days,
                    status=status,
                    status_label=copy.REQUIRED_DOC_STATUS_LABELS[status.value],
                    current_document_id=document_id,
                    blocks_customs=row.document_type_code in outstanding,
                    waived_reason=row.waived_reason,
                    waived_by=row.waived_by,
                    waived_at=row.waived_at,
                    reasons=list(row.reasons),
                    notes=list(row.notes),
                    sources=list(row.sources),
                    depends_on=list(row.depends_on),
                    added_manually=row.added_manually,
                    owner_user_id=row.owner_user_id,
                    due_at=row.due_at,
                    overdue=row.due_at is not None and row.due_at < now and is_open(row, status),
                    note=row.note,
                    buyer_instructions=row.buyer_instructions,
                    **_kind_fields(row, status),  # --- #128
                )
            )
        items.sort(
            key=lambda d: (REQUIREMENT_STAGES.index(d.needed_by_stage), d.document_type_code)
        )
        counts = {st: 0 for st in RequiredDocStatus}
        for item in items:
            counts[item.status] += 1
        return ShipmentRequirements(
            shipment_id=s.id,
            rules_source=rows[0].rules_source if rows else None,
            computed_at=max((r.computed_at for r in rows), default=None),
            documents=items,
            counts=counts,
            outstanding_for_customs=sorted(outstanding),
        )

    async def waive_requirement(
        self,
        shipment_id: uuid.UUID,
        document_type_code: str,
        body: WaiveRequest,
        *,
        expected_version: int | None,
    ) -> ShipmentRequirements:
        await self._apply(
            shipment_id,
            RequirementWaived(document_type_code=document_type_code, reason=body.reason),
            expected_version=expected_version,
        )
        return await self.requirements(shipment_id)

    async def unwaive_requirement(
        self, shipment_id: uuid.UUID, document_type_code: str, *, expected_version: int | None
    ) -> ShipmentRequirements:
        await self._apply(
            shipment_id,
            RequirementUnwaived(document_type_code=document_type_code),
            expected_version=expected_version,
        )
        return await self.requirements(shipment_id)

    async def add_requirement(
        self, shipment_id: uuid.UUID, body: RequirementCreate, *, expected_version: int | None
    ) -> Versioned[ShipmentRequirements]:
        result = await self._apply(
            shipment_id, RequirementAdded(requirement=body), expected_version=expected_version
        )
        return await self.requirements(shipment_id), result.shipment.version

    async def update_requirement(
        self,
        shipment_id: uuid.UUID,
        document_type_code: str,
        body: RequirementUpdate,
        *,
        expected_version: int | None,
    ) -> Versioned[ShipmentRequirements]:
        result = await self._apply(
            shipment_id,
            RequirementUpdated(document_type_code=document_type_code, changes=body),
            expected_version=expected_version,
        )
        return await self.requirements(shipment_id), result.shipment.version

    # --- #128 destination requirements (ADR 0285)
    async def record_reference(
        self,
        shipment_id: uuid.UUID,
        document_type_code: str,
        body: ReferenceRequest,
        *,
        expected_version: int | None,
    ) -> Versioned[ShipmentRequirements]:
        result = await self._apply(
            shipment_id,
            ReferenceRecorded(document_type_code=document_type_code, value=body.value),
            expected_version=expected_version,
        )
        return await self.requirements(shipment_id), result.shipment.version

    async def refresh_requirements(
        self, shipment_id: uuid.UUID, *, expected_version: int | None
    ) -> ShipmentRequirements:
        await self._apply(
            shipment_id, RequirementsRefreshRequested(), expected_version=expected_version
        )
        return await self.requirements(shipment_id)

    async def timeline(self, shipment_id: uuid.UUID) -> ShipmentTimeline:
        s = await self._require(shipment_id)
        events, _ = await self._r.events.feed(
            subject_type="shipment",
            subject_id=s.id,
            cursor=None,
            limit=TIMELINE_EVENT_LIMIT,
            shipment_document_types=tuple(base_copy.SHIPMENT_DOCUMENT_EVENTS),
        )
        items = [
            TimelineItem(
                kind=TimelineItemKind.EVENT,
                at=e.created_at,
                type=e.type,
                label=base_copy.SHIPMENT_DOCUMENT_EVENTS.get(e.type)
                or copy.SHIPMENT_EVENTS.get(e.type, e.type),
                actor_type=e.actor_type,
                # Do not expose private document details to shipment viewers.
                payload={"document_type_code": e.payload.get("document_type_code")}
                if e.subject_type == "document"
                else e.payload,
            )
            for e in events
            if e.type not in _TRACK_EVENTS
        ]
        for change in await self._r.track_changes.for_shipment(s.id, limit=TIMELINE_EVENT_LIMIT):
            read = TrackChangeRead.model_validate(change)
            items.append(
                TimelineItem(
                    kind=TimelineItemKind.TRACK,
                    at=read.at,
                    type=f"track.{read.track.value}",
                    label=(
                        f"{copy.TRACK_LABELS[read.track.value]}: {read.from_label}"
                        f" → {read.to_label}"
                    ),
                    actor_type=read.actor_type,
                    payload={
                        "track": read.track.value,
                        "from": read.from_state,
                        "to": read.to_state,
                        "source": read.source.value,
                        "reason": read.reason,
                        "evidence": read.evidence,
                        "actor_id": str(read.actor_id) if read.actor_id else None,
                    },
                )
            )
        for m in await self._r.milestones.for_shipment(s.id):
            at = m.actual_at or m.planned_at
            if at is None:  # pragma: no cover - the table forbids it
                continue
            items.append(
                TimelineItem(
                    kind=TimelineItemKind.MILESTONE,
                    at=at,
                    type=m.code,
                    label=copy.MILESTONE_LABELS.get(m.code, m.code),
                    payload={
                        "status": "done" if m.actual_at else "planned",
                        "planned_at": m.planned_at.isoformat() if m.planned_at else None,
                        "actual_at": m.actual_at.isoformat() if m.actual_at else None,
                        "location": m.location,
                    },
                )
            )
        items.sort(key=lambda i: i.at, reverse=True)
        return ShipmentTimeline(shipment_id=s.id, items=items)

    # ---------------------------------------------------------------- lines

    async def list_lines(self, shipment_id: uuid.UUID) -> builtins.list[ShipmentLineRead]:
        await self._require(shipment_id)
        return [
            ShipmentLineRead.model_validate(x)
            for x in await self._r.lines.for_shipment(shipment_id)
        ]

    async def get_line(self, shipment_id: uuid.UUID, line_id: uuid.UUID) -> ShipmentLineRead:
        await self._require(shipment_id)
        row = await self._r.lines.get_for_shipment(shipment_id, line_id)
        if row is None:
            raise NotFoundError(copy.SHIPMENT["line_not_found"])
        return ShipmentLineRead.model_validate(row)

    async def add_line(
        self, shipment_id: uuid.UUID, data: ShipmentLineCreate, *, expected_version: int | None
    ) -> Versioned[ShipmentLineRead]:
        result = await self._apply(
            shipment_id, LineAdded(line=data), expected_version=expected_version
        )
        return await self._line(result), result.shipment.version

    async def update_line(
        self,
        shipment_id: uuid.UUID,
        line_id: uuid.UUID,
        data: ShipmentLineUpdate,
        *,
        expected_version: int | None,
    ) -> Versioned[ShipmentLineRead]:
        result = await self._apply(
            shipment_id,
            LineUpdated(line_id=line_id, changes=data),
            expected_version=expected_version,
        )
        return await self._line(result), result.shipment.version

    async def remove_line(
        self, shipment_id: uuid.UUID, line_id: uuid.UUID, *, expected_version: int | None
    ) -> int:
        result = await self._apply(
            shipment_id, LineRemoved(line_id=line_id), expected_version=expected_version
        )
        return result.shipment.version

    async def _line(self, result: ApplyResult) -> ShipmentLineRead:
        assert result.subject_id is not None
        row = await self._r.lines.get_for_shipment(result.shipment.id, result.subject_id)
        assert row is not None
        return ShipmentLineRead.model_validate(row)

    # ---------------------------------------------------------------- bookings

    async def list_bookings(self, shipment_id: uuid.UUID) -> builtins.list[BookingRead]:
        await self._require(shipment_id)
        return await self._bookings_read(await self._r.bookings.for_shipment(shipment_id))

    async def _bookings_read(self, rows: Sequence[Booking]) -> builtins.list[BookingRead]:
        """Bookings with their roll-over history (one query for all of them)."""
        rolls = await self._r.rollovers.for_bookings([b.id for b in rows])
        return [
            BookingRead.model_validate(b).model_copy(
                update={
                    "rollovers": [
                        BookingRolloverRead.model_validate(r) for r in rolls.get(b.id, [])
                    ]
                }
            )
            for b in rows
        ]

    async def roll_over(
        self,
        shipment_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: BookingRolloverRequest,
        *,
        expected_version: int | None,
    ) -> Versioned[BookingRead]:
        result = await self._apply(
            shipment_id,
            BookingRolledOver(booking_id=booking_id, rollover=data),
            expected_version=expected_version,
        )
        return await self._booking(result), result.shipment.version

    async def cancel_booking(
        self,
        shipment_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: BookingCancel,
        *,
        expected_version: int | None,
    ) -> Versioned[BookingRead]:
        result = await self._apply(
            shipment_id,
            BookingCancelled(booking_id=booking_id, reason=data.reason),
            expected_version=expected_version,
        )
        return await self._booking(result), result.shipment.version

    async def add_booking(
        self, shipment_id: uuid.UUID, data: BookingCreate, *, expected_version: int | None
    ) -> Versioned[BookingRead]:
        result = await self._apply(
            shipment_id, BookingRecorded(booking=data), expected_version=expected_version
        )
        return await self._booking(result), result.shipment.version

    async def update_booking(
        self,
        shipment_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: BookingUpdate,
        *,
        expected_version: int | None,
    ) -> Versioned[BookingRead]:
        result = await self._apply(
            shipment_id,
            BookingUpdated(booking_id=booking_id, changes=data),
            expected_version=expected_version,
        )
        return await self._booking(result), result.shipment.version

    async def confirm_booking(
        self,
        shipment_id: uuid.UUID,
        booking_id: uuid.UUID,
        data: BookingConfirm,
        *,
        expected_version: int | None,
    ) -> Versioned[BookingRead]:
        result = await self._apply(
            shipment_id,
            BookingConfirmed(booking_id=booking_id, confirmation=data),
            expected_version=expected_version,
        )
        return await self._booking(result), result.shipment.version

    async def set_cutoff(
        self,
        shipment_id: uuid.UUID,
        booking_id: uuid.UUID,
        kind: CutoffKind,
        at: datetime | None,
        *,
        expected_version: int | None,
    ) -> Versioned[BookingRead]:
        result = await self._apply(
            shipment_id,
            CutoffChanged(booking_id=booking_id, cutoff=kind, at=at),
            expected_version=expected_version,
        )
        return await self._booking(result), result.shipment.version

    async def _booking(self, result: ApplyResult) -> BookingRead:
        assert result.subject_id is not None
        row = await self._r.bookings.get_for_shipment(result.shipment.id, result.subject_id)
        assert row is not None
        return (await self._bookings_read([row]))[0]

    # ---------------------------------------------------------------- containers

    async def list_containers(self, shipment_id: uuid.UUID) -> builtins.list[ContainerRead]:
        await self._require(shipment_id)
        return await self._containers(shipment_id)

    async def add_container(
        self, shipment_id: uuid.UUID, data: ContainerCreate, *, expected_version: int | None
    ) -> Versioned[ContainerRead]:
        result = await self._apply(
            shipment_id, ContainerAdded(container=data), expected_version=expected_version
        )
        return await self._container(result.shipment.id, result.subject_id), result.shipment.version

    async def update_container(
        self,
        shipment_id: uuid.UUID,
        container_id: uuid.UUID,
        data: ContainerUpdate,
        *,
        expected_version: int | None,
    ) -> Versioned[ContainerRead]:
        result = await self._apply(
            shipment_id,
            ContainerUpdated(container_id=container_id, changes=data),
            expected_version=expected_version,
        )
        return await self._container(result.shipment.id, result.subject_id), result.shipment.version

    async def add_container_content(
        self,
        shipment_id: uuid.UUID,
        container_id: uuid.UUID,
        data: ContainerContentCreate,
        *,
        expected_version: int | None,
    ) -> Versioned[ContainerRead]:
        result = await self._apply(
            shipment_id,
            ContainerContentAdded(container_id=container_id, content=data),
            expected_version=expected_version,
        )
        return await self._container(result.shipment.id, container_id), result.shipment.version

    async def archive_container(
        self, shipment_id: uuid.UUID, container_id: uuid.UUID, *, expected_version: int | None
    ) -> int:
        result = await self._apply(
            shipment_id,
            ContainerArchived(container_id=container_id),
            expected_version=expected_version,
        )
        return result.shipment.version

    async def update_content(
        self,
        shipment_id: uuid.UUID,
        content_id: uuid.UUID,
        data: ContainerContentUpdate,
        *,
        expected_version: int | None,
    ) -> Versioned[ContainerRead]:
        result = await self._apply(
            shipment_id,
            ContainerContentUpdated(content_id=content_id, changes=data),
            expected_version=expected_version,
        )
        return await self._container(result.shipment.id, result.subject_id), result.shipment.version

    async def remove_content(
        self, shipment_id: uuid.UUID, content_id: uuid.UUID, *, expected_version: int | None
    ) -> int:
        result = await self._apply(
            shipment_id,
            ContainerContentRemoved(content_id=content_id),
            expected_version=expected_version,
        )
        return result.shipment.version

    async def _containers(self, shipment_id: uuid.UUID) -> builtins.list[ContainerRead]:
        containers = await self._r.containers.for_shipment(shipment_id)
        return await self._with_contents(containers)

    async def _container(
        self, shipment_id: uuid.UUID, container_id: uuid.UUID | None
    ) -> ContainerRead:
        assert container_id is not None
        row = await self._r.containers.get_for_shipment(shipment_id, container_id)
        assert row is not None
        return (await self._with_contents([row]))[0]

    async def _with_contents(
        self, containers: builtins.list[Container]
    ) -> builtins.list[ContainerRead]:
        contents = await self._r.contents.for_containers([c.id for c in containers])
        declared = await self._r.vgm.current_for_containers([c.id for c in containers])
        by_container: dict[uuid.UUID, builtins.list[ContainerContentRead]] = defaultdict(list)
        for item in contents:
            by_container[item.container_id].append(ContainerContentRead.model_validate(item))
        return [
            ContainerRead.model_validate(c).model_copy(
                update={
                    "contents": by_container[c.id],
                    "vgm_declaration": (
                        VgmDeclarationRead.model_validate(declared[c.id])
                        if c.id in declared
                        else None
                    ),
                }
            )
            for c in containers
        ]

    # ---------------------------------------------------------------- milestones

    async def list_milestones(self, shipment_id: uuid.UUID) -> builtins.list[MilestoneRead]:
        await self._require(shipment_id)
        return await self._milestones_read(await self._r.milestones.for_shipment(shipment_id))

    async def _milestones_read(self, rows: Sequence[Milestone]) -> builtins.list[MilestoneRead]:
        """Milestones with their revision history (ETA revisions), one query for all."""
        revisions = await self._r.milestone_revisions.for_milestones([m.id for m in rows])
        return [
            MilestoneRead.model_validate(m).model_copy(
                update={
                    "revisions": [
                        MilestoneRevisionRead.model_validate(r) for r in revisions.get(m.id, [])
                    ]
                }
            )
            for m in rows
        ]

    async def record_milestone(
        self, shipment_id: uuid.UUID, data: MilestoneRecord, *, expected_version: int | None
    ) -> Versioned[MilestoneRead]:
        result = await self._apply(
            shipment_id, MilestoneRecorded(milestone=data), expected_version=expected_version
        )
        row = await self._r.milestones.get_by_code(shipment_id, data.code.value)
        assert row is not None
        return (await self._milestones_read([row]))[0], result.shipment.version

    async def update_milestone(
        self,
        shipment_id: uuid.UUID,
        milestone_id: uuid.UUID,
        data: MilestoneUpdate,
        *,
        expected_version: int | None,
    ) -> Versioned[MilestoneRead]:
        result = await self._apply(
            shipment_id,
            MilestoneUpdated(milestone_id=milestone_id, changes=data),
            expected_version=expected_version,
        )
        row = await self._r.milestones.get_for_shipment(shipment_id, milestone_id)
        assert row is not None
        return (await self._milestones_read([row]))[0], result.shipment.version

    async def remove_milestone(
        self, shipment_id: uuid.UUID, milestone_id: uuid.UUID, *, expected_version: int | None
    ) -> int:
        result = await self._apply(
            shipment_id,
            MilestoneRemoved(milestone_id=milestone_id),
            expected_version=expected_version,
        )
        return result.shipment.version

    # ---------------------------------------------------------------- Gantt

    async def gantt(self, start: datetime, end: datetime) -> ShipmentGantt:
        if end <= start:
            raise BadRequestError(copy.SHIPMENT["window_order"])
        if end - start > MAX_WINDOW:
            raise BadRequestError(copy.SHIPMENT["window_too_long"])
        shipments = [
            s
            for s in await self._r.shipments.active_with_dates(start=start, end=end)
            if s.status != ShipmentStatus.CANCELLED.value
        ]
        bookings = await self._r.bookings.current_for_shipments([s.id for s in shipments])
        names = await self._r.shipments.party_names([s.customer_id for s in shipments])
        bars: builtins.list[GanttBar] = []
        for s in shipments:
            booking = bookings.get(s.id)
            cutoffs = self._cutoffs(booking, frozenset())
            points = [p for p in (s.etd, s.eta, *(c.at for c in cutoffs)) if p is not None]
            if not points:  # pragma: no cover - the query only returns dated shipments
                continue
            bars.append(
                GanttBar.model_validate(
                    {
                        **tracks_of(s),
                        "shipment_id": s.id,
                        "ref": s.ref,
                        "phase": s.phase,
                        "risk_level": RiskLevel(s.risk_level),
                        "customer_name": names.get(s.customer_id),
                        "start": min(points),
                        "end": max(points),
                        "etd": s.etd,
                        "eta": s.eta,
                        "cutoffs": cutoffs,
                    }
                )
            )
        bars.sort(key=lambda b: (b.start, b.ref))
        return ShipmentGantt(window_start=start, window_end=end, bars=bars)

    # ---------------------------------------------------------------- calendar

    async def calendar(self, week: str | None) -> ShipmentCalendar:
        tz_name, tz = await self._timezone()
        monday = self._monday(week, tz)
        start = datetime.combine(monday, time(0), tzinfo=tz)
        end = datetime.combine(monday + timedelta(days=7), time(0), tzinfo=tz)
        start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)

        shipments = {
            s.id: s
            for s in await self._r.shipments.active_with_dates(start=start_utc, end=end_utc)
            if s.status != ShipmentStatus.CANCELLED.value
        }
        bookings = await self._r.bookings.current_for_shipments(list(shipments))
        items: builtins.list[CalendarItem] = []

        def inside(at: datetime | None) -> bool:
            return at is not None and start_utc <= at < end_utc

        for s in shipments.values():
            if inside(s.etd):
                assert s.etd is not None
                items.append(
                    CalendarItem(
                        kind=CalendarItemKind.SAILING,
                        at=s.etd,
                        shipment_id=s.id,
                        ref=s.ref,
                        label=copy.CALENDAR_LABELS["sailing"],
                    )
                )
            if inside(s.eta):
                assert s.eta is not None
                items.append(
                    CalendarItem(
                        kind=CalendarItemKind.ARRIVAL,
                        at=s.eta,
                        shipment_id=s.id,
                        ref=s.ref,
                        label=copy.CALENDAR_LABELS["arrival"],
                    )
                )
            for cutoff in self._cutoffs(bookings.get(s.id), frozenset()):
                if inside(cutoff.at):
                    items.append(
                        CalendarItem(
                            kind=CalendarItemKind.CUTOFF,
                            at=cutoff.at,
                            shipment_id=s.id,
                            ref=s.ref,
                            label=cutoff.label,
                            cutoff_kind=cutoff.kind,
                        )
                    )
        tasks = await self._r.tasks.open_due_between(start=start_utc, end=end_utc)
        task_shipments = await self._r.shipments.by_ids(
            [t.shipment_id for t in tasks if t.shipment_id is not None]
        )
        for t in tasks:
            owner = task_shipments.get(t.shipment_id) if t.shipment_id else None
            if owner is None or t.due_at is None:  # pragma: no cover - query filters these
                continue
            items.append(
                CalendarItem(
                    kind=CalendarItemKind.TASK_DUE,
                    at=t.due_at,
                    shipment_id=owner.id,
                    ref=owner.ref,
                    label=t.title,
                    task_id=t.id,
                )
            )
        by_day: dict[date, builtins.list[CalendarItem]] = defaultdict(list)
        for item in items:
            by_day[item.at.astimezone(tz).date()].append(item)
        days = [
            CalendarDay(
                date=monday + timedelta(days=i),
                items=sorted(
                    by_day.get(monday + timedelta(days=i), []), key=lambda x: (x.at, x.ref)
                ),
            )
            for i in range(7)
        ]
        iso = monday.isocalendar()
        return ShipmentCalendar(
            week=f"{iso.year}-W{iso.week:02d}",
            timezone=tz_name,
            start=start,
            end=end,
            days=days,
        )

    async def _timezone(self) -> tuple[str, ZoneInfo]:
        tenant = await self._tenants.get(self._ctx.tenant_id)
        name = tenant.timezone if tenant is not None else "UTC"
        try:
            return name, ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            return "UTC", ZoneInfo("UTC")

    @staticmethod
    def _monday(week: str | None, tz: ZoneInfo) -> date:
        if week is None:
            today = clock.now().astimezone(tz).date()
            return today - timedelta(days=today.weekday())
        match = _WEEK.match(week.strip())
        if match is None:
            raise BadRequestError(copy.SHIPMENT["bad_week"])
        try:
            return date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
        except ValueError as exc:
            raise BadRequestError(copy.SHIPMENT["bad_week"]) from exc

    # ---------------------------------------------------------------- map

    async def map(self) -> ShipmentMap:
        shipments = await self._r.shipments.active()
        lanes: dict[tuple[str, str], builtins.list[Shipment]] = defaultdict(list)
        unplaced = 0
        for s in shipments:
            if s.pol and s.pod:
                lanes[(s.pol, s.pod)].append(s)
            else:
                unplaced += 1
        ports = await self._r.shipments.ports([code for pair in lanes for code in pair])
        overlay = (
            await self._overlay.map_overlay([s.id for items in lanes.values() for s in items])
            if self._overlay is not None
            else {}
        )

        def port(code: str) -> MapPort:
            p = ports.get(code)
            return MapPort(
                unlocode=code,
                name=p.name if p else None,
                latitude=float(p.latitude) if p and p.latitude is not None else None,
                longitude=float(p.longitude) if p and p.longitude is not None else None,
            )

        result = [
            MapLane(
                pol=port(pol),
                pod=port(pod),
                shipment_count=len(items),
                shipments=[
                    MapShipment.model_validate(
                        {
                            **tracks_of(s),
                            "id": s.id,
                            "ref": s.ref,
                            "phase": s.phase,
                            "risk_level": s.risk_level,
                            "etd": s.etd,
                            "eta": s.eta,
                            "vessel_position": overlay.get(s.id, (None, None))[0],
                            "latest_event": overlay.get(s.id, (None, None))[1],
                        }
                    )
                    for s in items
                ],
            )
            for (pol, pod), items in lanes.items()
        ]
        result.sort(key=lambda lane: (-lane.shipment_count, lane.pol.unlocode, lane.pod.unlocode))
        return ShipmentMap(lanes=result, unplaced_count=unplaced)

    # ---------------------------------------------------------------- helpers

    async def _apply(
        self,
        shipment_id: uuid.UUID,
        proposal: ShipmentProposal,
        *,
        expected_version: int | None,
    ) -> ApplyResult:
        return await self._coordinator.apply(
            shipment_id, proposal, expected_version=expected_version
        )

    async def version(self, shipment_id: uuid.UUID) -> int:
        """The shipment's current version (the ETag of its sub-resources)."""
        return (await self._require(shipment_id)).version

    async def _require(self, shipment_id: uuid.UUID) -> Shipment:
        s = await self._r.shipments.get_live(shipment_id)
        if s is None:
            raise NotFoundError(
                copy.SHIPMENT["not_found"], context={"shipment_id": str(shipment_id)}
            )
        return s

    @staticmethod
    def _cutoffs(
        booking: Booking | None, done: frozenset[MilestoneCode]
    ) -> builtins.list[CutoffRead]:
        return sorted(
            (
                CutoffRead(
                    kind=c.kind,
                    label=copy.CUTOFF_LABELS[c.kind.value],
                    at=c.at,
                    done=c.done,
                )
                for c in ShipmentCoordinator.cutoffs_of(booking, done)
            ),
            key=lambda c: c.at,
        )


def _option(option: tracks.TransitionOption) -> TransitionOptionRead:
    return TransitionOptionRead(
        track=option.track,
        to=option.to,
        label=copy.track_state_label(option.track.value, option.to),
        backward=option.backward,
        needs_reason=option.needs_reason,
        allowed=option.allowed,
        missing=[m for m in option.missing if m != tracks.Requirement.REASON],
        missing_labels=[
            copy.requirement_label(m) for m in option.missing if m != tracks.Requirement.REASON
        ],
    )


# --- #128 destination requirements (ADR 0285)
def _kind_fields(row: ShipmentDocRequirement, status: RequiredDocStatus) -> dict[str, Any]:
    """The kind fields of a requirement row as the read model shows them."""
    return {
        "requirement_kind": RequirementKind(row.requirement_kind),
        "reference_label": row.reference_label,
        "reference_pattern": row.reference_pattern,
        "reference_value": row.reference_value,
        "reference_recorded_at": row.reference_recorded_at,
        "registration_type": row.registration_type,
        "statement_text": row.statement_text,
        "statement_documents": list(row.statement_documents or []),
        "blocks_stage": RequirementStage(row.blocks_stage) if row.blocks_stage else None,
        "holds_shipment": row.blocks_stage is not None and is_open(row, status),
        "fact_status": FactStatus(row.fact_status) if row.fact_status else None,
        "fact_verify": row.fact_verify,
    }


# --- end #128
