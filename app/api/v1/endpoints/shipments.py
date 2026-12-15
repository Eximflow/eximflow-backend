"""Shipment endpoints — thin: validate input, call the service, return the schema.

Every write is a proposal applied by `ShipmentCoordinator` (ADR 0002). Responses carry the
shipment's `ETag`. `PATCH /shipments/{id}` requires `If-Match`; transitions and sub-resource writes
check it when sent (ADR 0021). `POST /shipments` accepts an `Idempotency-Key`.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status

from app.api.deps import (
    get_idempotency_service,
    get_shipment_service,
    get_shipment_summary_service,
    require,
)
from app.api.screens import screens
from app.core.constants import ProductCategory, TradeDirection
from app.core.http import etag_for, parse_if_match
from app.core.permissions import Permission
from app.core.shipment_constants import (
    CutoffKind,
    DocumentsState,
    MoneyState,
    OpsState,
    RegulatoryState,
    RiskLevel,
    ShipmentGroupBy,
    ShipmentPhase,
    Track,
)
from app.schemas.common import CountryCode
from app.schemas.shipment import (
    BookingCancel,
    BookingConfirm,
    BookingCreate,
    BookingRead,
    BookingRolloverRequest,
    BookingUpdate,
    ContainerContentCreate,
    ContainerContentUpdate,
    ContainerCreate,
    ContainerRead,
    ContainerUpdate,
    CutoffWrite,
    MilestoneRead,
    MilestoneRecord,
    MilestoneUpdate,
    ShipmentCalendar,
    ShipmentCreate,
    ShipmentDetail,
    ShipmentFilters,
    ShipmentGantt,
    ShipmentLineCreate,
    ShipmentLineRead,
    ShipmentLineUpdate,
    ShipmentList,
    ShipmentMap,
    ShipmentRead,
    ShipmentTimeline,
    ShipmentUpdate,
    TrackChangePage,
    TransitionRequest,
)
from app.schemas.shipment_execution import RequirementCreate, RequirementUpdate, ShipmentSummary
from app.schemas.shipment_requirement import ReferenceRequest, ShipmentRequirements, WaiveRequest
from app.services.idempotency_service import IdempotencyService
from app.services.shipment_service import ShipmentService
from app.services.shipment_summary_service import ShipmentSummaryService

router = APIRouter(prefix="/shipments", tags=["shipments"])

READ = [Depends(require(Permission.TRADE_READ))]
WRITE = [Depends(require(Permission.TRADE_WRITE))]

IfMatch = Annotated[str | None, Header()]
Service = Annotated[ShipmentService, Depends(get_shipment_service)]


def _optional_version(if_match: str | None) -> int | None:
    return parse_if_match(if_match) if if_match is not None else None


# ---------------------------------------------------------------- collection views


@router.get(
    "",
    response_model=ShipmentList,
    dependencies=READ,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def list_shipments(
    service: Service,
    destination_country: Annotated[list[CountryCode] | None, Query()] = None,
    etd_from: date | None = None,
    etd_to: date | None = None,
    phase: Annotated[list[ShipmentPhase] | None, Query()] = None,
    ops: Annotated[list[OpsState] | None, Query()] = None,
    documents: Annotated[list[DocumentsState] | None, Query()] = None,
    money: Annotated[list[MoneyState] | None, Query()] = None,
    regulatory: Annotated[list[RegulatoryState] | None, Query()] = None,
    risk: Annotated[list[RiskLevel] | None, Query()] = None,
    customer: uuid.UUID | None = None,
    cargo: ProductCategory | None = None,
    trade_direction: TradeDirection | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    group_by: ShipmentGroupBy = ShipmentGroupBy.NONE,
    show_empty: bool = False,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
) -> ShipmentList:
    filters = ShipmentFilters(
        destination_country=destination_country or [],
        etd_from=etd_from,
        etd_to=etd_to,
        phase=phase or [],
        ops=ops or [],
        documents=documents or [],
        money=money or [],
        regulatory=regulatory or [],
        risk=risk or [],
        customer_id=customer,
        cargo=cargo,
        trade_direction=trade_direction,
        q=q,
    )
    return await service.list(
        filters, group_by=group_by, show_empty=show_empty, cursor=cursor, limit=limit
    )


@router.get(
    "/timeline",
    response_model=ShipmentGantt,
    dependencies=READ,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def shipments_gantt(
    service: Service,
    start: Annotated[datetime, Query(alias="from")],
    end: Annotated[datetime, Query(alias="to")],
) -> ShipmentGantt:
    return await service.gantt(start, end)


@router.get(
    "/calendar",
    response_model=ShipmentCalendar,
    dependencies=READ,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def shipments_calendar(
    service: Service,
    week: Annotated[str | None, Query(max_length=10, description="ISO week, e.g. 2026-W49")] = None,
) -> ShipmentCalendar:
    return await service.calendar(week)


@router.get(
    "/map",
    response_model=ShipmentMap,
    dependencies=READ,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def shipments_map(service: Service) -> ShipmentMap:
    return await service.map()


# ---------------------------------------------------------------- the shipment


@router.post(
    "",
    response_model=ShipmentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def create_shipment(
    body: ShipmentCreate,
    request: Request,
    response: Response,
    service: Service,
    idempotency: Annotated[IdempotencyService, Depends(get_idempotency_service)],
    idempotency_key: Annotated[str | None, Header()] = None,
) -> ShipmentRead:
    shipment = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=ShipmentRead,
    )
    response.headers["ETag"] = etag_for(shipment.version)
    return shipment


@router.get(
    "/{shipment_id}",
    response_model=ShipmentDetail,
    dependencies=READ,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def get_shipment(
    shipment_id: uuid.UUID, response: Response, service: Service
) -> ShipmentDetail:
    shipment = await service.get(shipment_id)
    response.headers["ETag"] = etag_for(shipment.version)
    return shipment


@router.patch(
    "/{shipment_id}",
    response_model=ShipmentRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-01", "SHP-02", "SHP-03"),
)
async def update_shipment(
    shipment_id: uuid.UUID,
    body: ShipmentUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentRead:
    shipment = await service.update(shipment_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(shipment.version)
    return shipment


@router.post(
    "/{shipment_id}/transitions",
    response_model=ShipmentRead,
    dependencies=WRITE,
    summary="Move a status track",
    description=(
        "Move one status track (`ops`, `documents`, `money`, `regulatory`) or the shipment"
        " itself (`track: shipment`: `on_hold`, `open` to resume, `closed`, `cancelled`)."
        " Refused moves are 409 with `details = {code, track, from, to, missing[]}`; going back,"
        " holding, cancelling and `not_applicable` need a reason (ADR 0071)."
    ),
    openapi_extra=screens("SHP-03m", "SHP-16"),
)
async def transition_shipment(
    shipment_id: uuid.UUID,
    body: TransitionRequest,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentRead:
    shipment = await service.transition(
        shipment_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(shipment.version)
    return shipment


@router.get(
    "/{shipment_id}/track-changes",
    response_model=TrackChangePage,
    dependencies=READ,
    summary="Status history",
    openapi_extra=screens("SHP-03m", "SHP-16"),
)
async def list_track_changes(
    shipment_id: uuid.UUID,
    service: Service,
    track: Annotated[list[Track] | None, Query()] = None,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
) -> TrackChangePage:
    return await service.track_changes(shipment_id, track=track or [], cursor=cursor, limit=limit)


@router.get(
    "/{shipment_id}/timeline",
    response_model=ShipmentTimeline,
    dependencies=READ,
    openapi_extra=screens("SHP-01", "SHP-03"),
)
async def shipment_timeline(shipment_id: uuid.UUID, service: Service) -> ShipmentTimeline:
    return await service.timeline(shipment_id)


@router.get(
    "/{shipment_id}/summary",
    response_model=ShipmentSummary,
    dependencies=READ,
    summary="Shipment at a glance",
    description=(
        "The four tracks, documents progress (% approved or waived), money (amounts for"
        " finance:read only), regulatory obligations and the next deadlines across tracks."
    ),
    openapi_extra=screens("SHP-03", "SHP-03a"),
)
async def shipment_summary(
    shipment_id: uuid.UUID,
    response: Response,
    summaries: Annotated[ShipmentSummaryService, Depends(get_shipment_summary_service)],
) -> ShipmentSummary:
    summary = await summaries.summary(shipment_id)
    response.headers["ETag"] = etag_for(summary.version)
    return summary


# ---------------------------------------------------------------- cargo lines


@router.get(
    "/{shipment_id}/lines",
    response_model=list[ShipmentLineRead],
    dependencies=READ,
    openapi_extra=screens("SHP-03c", "SHP-05"),
)
async def list_lines(shipment_id: uuid.UUID, service: Service) -> list[ShipmentLineRead]:
    return await service.list_lines(shipment_id)


@router.post(
    "/{shipment_id}/lines",
    response_model=ShipmentLineRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03c", "SHP-05"),
)
async def add_line(
    shipment_id: uuid.UUID,
    body: ShipmentLineCreate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentLineRead:
    line, version = await service.add_line(
        shipment_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return line


@router.get(
    "/{shipment_id}/lines/{line_id}",
    response_model=ShipmentLineRead,
    dependencies=READ,
    openapi_extra=screens("SHP-03c", "SHP-05"),
)
async def get_line(
    shipment_id: uuid.UUID, line_id: uuid.UUID, service: Service
) -> ShipmentLineRead:
    return await service.get_line(shipment_id, line_id)


@router.patch(
    "/{shipment_id}/lines/{line_id}",
    response_model=ShipmentLineRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03c", "SHP-05"),
)
async def update_line(
    shipment_id: uuid.UUID,
    line_id: uuid.UUID,
    body: ShipmentLineUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentLineRead:
    line, version = await service.update_line(
        shipment_id, line_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return line


@router.delete(
    "/{shipment_id}/lines/{line_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03c", "SHP-05"),
)
async def remove_line(
    shipment_id: uuid.UUID,
    line_id: uuid.UUID,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> None:
    version = await service.remove_line(
        shipment_id, line_id, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)


# ---------------------------------------------------------------- bookings and cut-offs


@router.get(
    "/{shipment_id}/bookings",
    response_model=list[BookingRead],
    dependencies=READ,
    openapi_extra=screens("SHP-03d", "SHP-06", "SHP-07"),
)
async def list_bookings(shipment_id: uuid.UUID, service: Service) -> list[BookingRead]:
    return await service.list_bookings(shipment_id)


@router.post(
    "/{shipment_id}/bookings",
    response_model=BookingRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03d", "SHP-06", "SHP-07"),
)
async def add_booking(
    shipment_id: uuid.UUID,
    body: BookingCreate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> BookingRead:
    booking, version = await service.add_booking(
        shipment_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return booking


@router.patch(
    "/{shipment_id}/bookings/{booking_id}",
    response_model=BookingRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03d", "SHP-06", "SHP-07"),
)
async def update_booking(
    shipment_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: BookingUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> BookingRead:
    booking, version = await service.update_booking(
        shipment_id, booking_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return booking


@router.post(
    "/{shipment_id}/bookings/{booking_id}/confirm",
    response_model=BookingRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03d", "SHP-06", "SHP-07"),
)
async def confirm_booking(
    shipment_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: BookingConfirm,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> BookingRead:
    booking, version = await service.confirm_booking(
        shipment_id, booking_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return booking


@router.post(
    "/{shipment_id}/bookings/{booking_id}/rollover",
    response_model=BookingRead,
    dependencies=WRITE,
    summary="Roll a booking over to another sailing",
    description=(
        "The carrier moved the cargo to another vessel or voyage. The booking keeps its number;"
        " the roll-over is kept in `rollovers`. Cut-offs not given move with the ETD and their"
        " reminders are re-planned; planned sailing and arrival milestones follow (ADR 0090)."
    ),
    openapi_extra=screens("SHP-08"),
)
async def rollover_booking(
    shipment_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: BookingRolloverRequest,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> BookingRead:
    booking, version = await service.roll_over(
        shipment_id, booking_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return booking


@router.post(
    "/{shipment_id}/bookings/{booking_id}/cancel",
    response_model=BookingRead,
    dependencies=WRITE,
    summary="Cancel a booking",
    openapi_extra=screens("SHP-06"),
)
async def cancel_booking(
    shipment_id: uuid.UUID,
    booking_id: uuid.UUID,
    body: BookingCancel,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> BookingRead:
    booking, version = await service.cancel_booking(
        shipment_id, booking_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return booking


@router.put(
    "/{shipment_id}/bookings/{booking_id}/cutoffs/{kind}",
    response_model=BookingRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03d", "SHP-06", "SHP-07"),
)
async def set_cutoff(
    shipment_id: uuid.UUID,
    booking_id: uuid.UUID,
    kind: CutoffKind,
    body: CutoffWrite,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> BookingRead:
    booking, version = await service.set_cutoff(
        shipment_id, booking_id, kind, body.at, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return booking


# ---------------------------------------------------------------- containers


@router.get(
    "/{shipment_id}/containers",
    response_model=list[ContainerRead],
    dependencies=READ,
    openapi_extra=screens("SHP-03e", "SHP-09", "SHP-10"),
)
async def list_containers(shipment_id: uuid.UUID, service: Service) -> list[ContainerRead]:
    return await service.list_containers(shipment_id)


@router.post(
    "/{shipment_id}/containers",
    response_model=ContainerRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03e", "SHP-09", "SHP-10"),
)
async def add_container(
    shipment_id: uuid.UUID,
    body: ContainerCreate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ContainerRead:
    container, version = await service.add_container(
        shipment_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return container


@router.patch(
    "/{shipment_id}/containers/{container_id}",
    response_model=ContainerRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03e", "SHP-09", "SHP-10"),
)
async def update_container(
    shipment_id: uuid.UUID,
    container_id: uuid.UUID,
    body: ContainerUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ContainerRead:
    container, version = await service.update_container(
        shipment_id, container_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return container


@router.delete(
    "/{shipment_id}/containers/{container_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Remove (archive) a container",
    description=(
        "Archives the container. Refused (409 `has_dependents`) while cargo, packing-list"
        " packages or a submitted VGM point at it; an archived container is 409"
        " `subject_archived` (ADR 0074)."
    ),
    openapi_extra=screens("SHP-09", "SHP-10"),
)
async def archive_container(
    shipment_id: uuid.UUID,
    container_id: uuid.UUID,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> None:
    version = await service.archive_container(
        shipment_id, container_id, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)


@router.post(
    "/{shipment_id}/containers/{container_id}/contents",
    response_model=ContainerRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03e", "SHP-09", "SHP-10"),
)
async def add_container_content(
    shipment_id: uuid.UUID,
    container_id: uuid.UUID,
    body: ContainerContentCreate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ContainerRead:
    container, version = await service.add_container_content(
        shipment_id, container_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return container


@router.patch(
    "/{shipment_id}/containers/{container_id}/contents/{content_id}",
    response_model=ContainerRead,
    dependencies=WRITE,
    summary="Re-allocate cargo in a container",
    openapi_extra=screens("SHP-09", "SHP-10"),
)
async def update_container_content(
    shipment_id: uuid.UUID,
    container_id: uuid.UUID,
    content_id: uuid.UUID,
    body: ContainerContentUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ContainerRead:
    container, version = await service.update_content(
        shipment_id, content_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return container


@router.delete(
    "/{shipment_id}/containers/{container_id}/contents/{content_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Take cargo out of a container",
    openapi_extra=screens("SHP-09", "SHP-10"),
)
async def remove_container_content(
    shipment_id: uuid.UUID,
    container_id: uuid.UUID,
    content_id: uuid.UUID,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> None:
    version = await service.remove_content(
        shipment_id, content_id, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)


# ---------------------------------------------------------------- milestones


@router.get(
    "/{shipment_id}/milestones",
    response_model=list[MilestoneRead],
    dependencies=READ,
    openapi_extra=screens("SHP-03h", "SHP-15"),
)
async def list_milestones(shipment_id: uuid.UUID, service: Service) -> list[MilestoneRead]:
    return await service.list_milestones(shipment_id)


@router.post(
    "/{shipment_id}/milestones",
    response_model=MilestoneRead,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03h", "SHP-15"),
)
async def record_milestone(
    shipment_id: uuid.UUID,
    body: MilestoneRecord,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> MilestoneRead:
    milestone, version = await service.record_milestone(
        shipment_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return milestone


@router.patch(
    "/{shipment_id}/milestones/{milestone_id}",
    response_model=MilestoneRead,
    dependencies=WRITE,
    summary="Change a milestone (revised ETA, corrected time)",
    description="Each change of a planned or actual time is kept in `revisions` (ADR 0090).",
    openapi_extra=screens("SHP-03h", "SHP-15"),
)
async def update_milestone(
    shipment_id: uuid.UUID,
    milestone_id: uuid.UUID,
    body: MilestoneUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> MilestoneRead:
    milestone, version = await service.update_milestone(
        shipment_id, milestone_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)
    return milestone


@router.delete(
    "/{shipment_id}/milestones/{milestone_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Remove a milestone recorded by mistake",
    openapi_extra=screens("SHP-03h", "SHP-15"),
)
async def remove_milestone(
    shipment_id: uuid.UUID,
    milestone_id: uuid.UUID,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> None:
    version = await service.remove_milestone(
        shipment_id, milestone_id, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(version)


# ---------------------------------------------------------------- required documents (ADR 0041)


@router.get(
    "/{shipment_id}/requirements",
    response_model=ShipmentRequirements,
    dependencies=READ,
    openapi_extra=screens("SHP-03f"),
)
async def shipment_requirements(shipment_id: uuid.UUID, service: Service) -> ShipmentRequirements:
    return await service.requirements(shipment_id)


@router.post(
    "/{shipment_id}/requirements",
    response_model=ShipmentRequirements,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    summary="Add a required document by hand",
    description=(
        "A document the rules don't ask for but this shipment needs (DOC-12, ADR 0093). It"
        " stays required whatever the rules say; mark it not needed with a waiver."
    ),
    openapi_extra=screens("DOC-12"),
)
async def add_shipment_requirement(
    shipment_id: uuid.UUID,
    body: RequirementCreate,
    request: Request,
    response: Response,
    service: Service,
    idempotency: Annotated[IdempotencyService, Depends(get_idempotency_service)],
    idempotency_key: Annotated[str | None, Header()] = None,
    if_match: IfMatch = None,
) -> ShipmentRequirements:
    version: list[int] = []

    async def call() -> ShipmentRequirements:
        result, v = await service.add_requirement(
            shipment_id, body, expected_version=_optional_version(if_match)
        )
        version.append(v)
        return result

    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=call,
        model=ShipmentRequirements,
    )
    response.headers["ETag"] = etag_for(
        version[0] if version else await service.version(shipment_id)
    )
    return result


@router.patch(
    "/{shipment_id}/requirements/{document_type_code}",
    response_model=ShipmentRequirements,
    dependencies=WRITE,
    summary="Set a required document's owner, due date or note",
    openapi_extra=screens("DOC-12"),
)
async def update_shipment_requirement(
    shipment_id: uuid.UUID,
    document_type_code: str,
    body: RequirementUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentRequirements:
    result, version = await service.update_requirement(
        shipment_id,
        document_type_code.upper(),
        body,
        expected_version=_optional_version(if_match),
    )
    response.headers["ETag"] = etag_for(version)
    return result


@router.post(
    "/{shipment_id}/requirements/refresh",
    response_model=ShipmentRequirements,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03f"),
)
async def refresh_shipment_requirements(
    shipment_id: uuid.UUID, service: Service, if_match: IfMatch = None
) -> ShipmentRequirements:
    return await service.refresh_requirements(
        shipment_id, expected_version=_optional_version(if_match)
    )


@router.post(
    "/{shipment_id}/requirements/{document_type_code}/waive",
    response_model=ShipmentRequirements,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03f"),
)
async def waive_shipment_requirement(
    shipment_id: uuid.UUID,
    document_type_code: str,
    body: WaiveRequest,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentRequirements:
    return await service.waive_requirement(
        shipment_id,
        document_type_code.upper(),
        body,
        expected_version=_optional_version(if_match),
    )


@router.delete(
    "/{shipment_id}/requirements/{document_type_code}/waive",
    response_model=ShipmentRequirements,
    dependencies=WRITE,
    openapi_extra=screens("SHP-03f"),
)
async def unwaive_shipment_requirement(
    shipment_id: uuid.UUID,
    document_type_code: str,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentRequirements:
    return await service.unwaive_requirement(
        shipment_id, document_type_code.upper(), expected_version=_optional_version(if_match)
    )


# --- #128 destination requirements (ADR 0285)
@router.post(
    "/{shipment_id}/requirements/{document_type_code}/reference",
    response_model=ShipmentRequirements,
    dependencies=WRITE,
    summary="Record the reference a destination requirement asks for",
    description=(
        "Records the reference (EG ACID number, EUDR due-diligence statement number...) of a"
        " `reference` requirement, keyed by its code (`REF_<LABEL>`). The value must match the"
        " rule's pattern (422 `reference_invalid`); a requirement of another kind is 409"
        " `requirement_not_reference`. The requirement is then `received` and stops holding the"
        " shipment back (ADR 0285). `If-Match` takes the shipment's version."
    ),
    openapi_extra=screens("SHP-03f"),
)
async def record_shipment_reference(
    shipment_id: uuid.UUID,
    document_type_code: str,
    body: ReferenceRequest,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> ShipmentRequirements:
    result, version = await service.record_reference(
        shipment_id,
        document_type_code.upper(),
        body,
        expected_version=_optional_version(if_match),
    )
    response.headers["ETag"] = etag_for(version)
    return result


# --- end #128


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 320
