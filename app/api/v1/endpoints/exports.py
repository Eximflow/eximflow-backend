"""List exports (IMX-01, IMX-03): CSV or XLSX of a list's current filter, built in the
background; poll `GET /exports/{id}` for its status and a short-lived download link."""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import get_current_user, get_export_service
from app.api.screens import screens
from app.schemas.export import ExportCreate, ExportRead, ExportResourceRead
from app.schemas.pagination import Page
from app.services.export_service import ExportService

router = APIRouter(prefix="/exports", tags=["exports"], dependencies=[Depends(get_current_user)])

Service = Annotated[ExportService, Depends(get_export_service)]


@router.get(
    "/resources",
    response_model=list[ExportResourceRead],
    summary="Lists I can export, with their columns and filters",
    openapi_extra=screens("IMX-01", "IMX-03"),
)
async def list_export_resources(service: Service) -> list[ExportResourceRead]:
    return service.resources()


@router.post(
    "",
    response_model=ExportRead,
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=screens("IMX-03", "RPT-02"),
)
async def create_export(body: ExportCreate, service: Service) -> ExportRead:
    return await service.create(body)


@router.get(
    "",
    response_model=Page[ExportRead],
    summary="My past exports, newest first",
    openapi_extra=screens("IMX-01"),
)
async def list_exports(
    service: Service,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
) -> Page[ExportRead]:
    return await service.list(cursor=cursor, limit=limit)


@router.get(
    "/{export_id}",
    response_model=ExportRead,
    summary="Export status and download link",
    openapi_extra=screens("IMX-01", "IMX-03"),
)
async def get_export(export_id: uuid.UUID, response: Response, service: Service) -> ExportRead:
    response.headers["Cache-Control"] = "no-store"
    return await service.get(export_id)


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 740


@router.get("/{export_id}/download", response_class=Response)
async def download_export(export_id: uuid.UUID, service: Service) -> Response:
    return Response(
        content=await service.download(export_id),
        media_type="application/octet-stream",
        headers={"Cache-Control": "private, no-store", "Content-Disposition": "attachment"},
    )
