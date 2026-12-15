"""Deadlines calendar (CAL-01): `GET /calendar` lists every dated deadline in a time range."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_deadline_calendar_service, require
from app.api.screens import screens
from app.core.permissions import Permission
from app.schemas.deadline_calendar import MAX_RANGE_DAYS, CalendarEventKind, CalendarRange
from app.services.deadline_calendar_service import DeadlineCalendarService

router = APIRouter(prefix="/calendar", tags=["calendar"])

READ = [Depends(require(Permission.TRADE_READ))]
Service = Annotated[DeadlineCalendarService, Depends(get_deadline_calendar_service)]


@router.get(
    "",
    response_model=CalendarRange,
    operation_id="list_calendar_events",
    summary="Deadlines in a time range",
    description=(
        "Every dated deadline of the workspace in `[from, to)`: cut-offs, ETD/ETA, LC expiry and "
        "last presentation day, guarantee expiry, bank submission maturity, realisation due, "
        "invoice due, certificate expiry and task due "
        f"dates, sorted by time then kind. At most {MAX_RANGE_DAYS} days per request "
        "(`calendar_range_too_long`). Payment, guarantee, maturity and realisation deadlines "
        "need `finance:read`. "
        "`licence_expiry` is accepted but has no source yet, so it returns no items. `done` is "
        "always false in v1: finished items are not listed. Each source is cut at 2000 rows "
        "(soonest first) per request."
    ),
    dependencies=READ,
    openapi_extra=screens("CAL-01"),
)
async def list_calendar_events(
    service: Service,
    start: Annotated[datetime, Query(alias="from", description="Inclusive, ISO date-time.")],
    end: Annotated[datetime, Query(alias="to", description="Exclusive, ISO date-time.")],
    kind: Annotated[
        list[CalendarEventKind] | None, Query(description="Repeatable; default all kinds.")
    ] = None,
) -> CalendarRange:
    return await service.list(start, end, kind)


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 1190
