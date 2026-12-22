"""`GET /reference/tariff/{country}/lines`: national tariff lines in force on a date (ADR 0084
amendment; PRD-05) — thin. Public reference data, like the rest of `/reference`."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from app.api.deps.tariff_lookup import get_tariff_lookup_service
from app.api.screens import screens
from app.core.pagination import DEFAULT_LIMIT, MAX_LIMIT
from app.schemas.pagination import Page
from app.schemas.tariff_lookup import DatedTariffLineRead
from app.services.tariff_lookup_service import TariffLookupService

router = APIRouter(prefix="/reference", tags=["reference"])


@router.get(
    "/tariff/{country}/lines",
    response_model=Page[DatedTariffLineRead],
    summary="National tariff lines in force on a date, under a code prefix",
    openapi_extra=screens("PRD-05"),
)
async def list_tariff_lines_on(
    service: Annotated[TariffLookupService, Depends(get_tariff_lookup_service)],
    country: Annotated[str, Path(pattern=r"^[A-Za-z]{2}$", description="ISO 3166-1 alpha-2")],
    prefix: Annotated[
        str, Query(max_length=20, description="First digits of the code; dots and spaces are fine.")
    ],
    on: Annotated[date, Query(description="The classification date.")],
    cursor: Annotated[
        str | None, Query(max_length=512, description="Opaque cursor from `next_cursor`.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> Page[DatedTariffLineRead]:
    """Full national codes only: a partial code answers the lines under it, never itself. Only
    lines we have loaded are listed, so an empty page means "not confirmed", not "does not exist".
    404 while HS suggestions are switched off."""
    return await service.lines_on(country, prefix=prefix, on=on, cursor=cursor, limit=limit)
