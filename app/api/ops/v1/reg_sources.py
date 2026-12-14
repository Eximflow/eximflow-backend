"""Regulatory watch for platform operators (#169, ADR 0269): the regulators' pages watched per
country pack, and the "source changed" items detected on them. Behind the router-level operator
guard; any operator reads, writes need role `operator` (the default for writes). Writes to a
source take `If-Match` (its ETag)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status

from app.api.deps.regwatch import get_reg_source_service
from app.core.http import etag_for, parse_if_match
from app.schemas.regwatch import RegChangeRead, RegSourceCreate, RegSourceRead, RegSourceUpdate
from app.services.regwatch.sources import LIST_DEFAULT, LIST_MAX, RegSourceService

router = APIRouter()

Service = Annotated[RegSourceService, Depends(get_reg_source_service)]
Pack = Annotated[str | None, Query(min_length=2, max_length=8, description="Pack code.")]
Limit = Annotated[int, Query(ge=1, le=LIST_MAX)]


@router.get(
    "/reg-sources", response_model=list[RegSourceRead], summary="List watched regulator pages"
)
async def list_reg_sources(
    service: Service, pack: Pack = None, limit: Limit = LIST_DEFAULT
) -> list[RegSourceRead]:
    """By pack, then oldest first. `schedule` is the fetch interval for display."""
    return await service.list_sources(pack=pack, limit=limit)


@router.post(
    "/reg-sources",
    response_model=RegSourceRead,
    status_code=status.HTTP_201_CREATED,
    summary="Watch a regulator page",
)
async def create_reg_source(
    body: RegSourceCreate, response: Response, service: Service
) -> RegSourceRead:
    """The URL must be a public https address (422 `reg_source_url_unsafe`) and the pack a known
    one (422 `unknown_pack`); a pack watches a URL once (409 `reg_source_duplicate`). An active
    source is checked at once, then every `fetch_interval_hours`."""
    source = await service.create(body)
    response.headers["ETag"] = etag_for(source.version)
    return source


@router.get("/reg-sources/{source_id}", response_model=RegSourceRead, summary="Read a watched page")
async def get_reg_source(
    source_id: uuid.UUID, response: Response, service: Service
) -> RegSourceRead:
    source = await service.get(source_id)
    response.headers["ETag"] = etag_for(source.version)
    return source


@router.patch(
    "/reg-sources/{source_id}",
    response_model=RegSourceRead,
    summary="Change a watched page (address, regulator, pack, kind, schedule, active)",
)
async def update_reg_source(
    source_id: uuid.UUID,
    body: RegSourceUpdate,
    response: Response,
    service: Service,
    if_match: Annotated[str | None, Header()] = None,
) -> RegSourceRead:
    """Send the ETag of your last read as `If-Match` (428 without it, 412 when stale). A changed
    address, interval or `active` re-arms the next check."""
    source = await service.update(source_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(source.version)
    return source


@router.get(
    "/reg-changes",
    response_model=list[RegChangeRead],
    summary="List detected changes on watched pages",
)
async def list_reg_changes(
    service: Service,
    pack: Pack = None,
    source_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Limit = LIST_DEFAULT,
) -> list[RegChangeRead]:
    """ "Source changed" items, newest first: a fetched copy that differs from the previous one.
    Raised by deterministic detection, with AI on or off; `proposal_count` counts the AI's
    proposals from it."""
    return await service.list_changes(pack=pack, source_id=source_id, limit=limit)
