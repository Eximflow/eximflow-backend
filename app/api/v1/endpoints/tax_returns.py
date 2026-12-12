"""Tax returns and the IGST refund pre-check — thin (#864; screen INC-04).

A finance person uploads the return downloaded from the tax portal (India: the GSTR-1 JSON); its
export lines are stored per tax id and period, versioned. The check matches the open refund
claims of an entity and period to the current upload's lines, recomputed on every read. Nothing
is filed or sent: reads need `finance:read`, the upload `finance:write`.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status

from app.api.deps.base import require
from app.api.deps.tax_returns import get_tax_return_service
from app.api.screens import screens
from app.core.permissions import Permission
from app.schemas.pagination import Page
from app.schemas.tax_returns import (
    TaxReturnCheckRead,
    TaxReturnLineRead,
    TaxReturnUploadRead,
    TaxReturnUploadResult,
)
from app.services.tax_returns.service import WORKBOOK_MAX_BYTES, TaxReturnService

READ = [Depends(require(Permission.FINANCE_READ))]
WRITE = [Depends(require(Permission.FINANCE_WRITE))]
SCREENS = screens("INC-04")
PERIOD = r"^[0-9]{4}-(0[1-9]|1[0-2])$"

router = APIRouter(prefix="/tax-returns", tags=["tax-returns"])


@router.post(
    "/uploads",
    response_model=TaxReturnUploadResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=SCREENS,
    summary="Upload a tax return",
    responses={200: {"model": TaxReturnUploadResult, "description": "Same file as the current"}},
)
async def upload_tax_return(
    response: Response,
    kind_code: Annotated[str, Form(min_length=1, max_length=48)],
    file: Annotated[UploadFile, File()],
    # --- #882: the GSTIN and period of an offline-tool workbook (a JSON carries its own)
    tax_id: Annotated[str | None, Form(min_length=1, max_length=32)] = None,
    period: Annotated[str | None, Form(pattern=PERIOD)] = None,
    service: TaxReturnService = Depends(get_tax_return_service),
) -> TaxReturnUploadResult:
    """Store the return's export lines as the new version for its tax id and period (the
    previous version is kept, superseded). The same file as the current version: 200 with it,
    nothing stored. Nothing is filed anywhere. An offline-tool Excel workbook needs `tax_id` and
    `period` (it has neither); a JSON sent with them must agree with its own. A JSON is at most
    5 MB, a workbook 25 MB (the service checks which); `warnings` name what was not read."""
    data = await file.read(WORKBOOK_MAX_BYTES + 1)
    upload, created = await service.upload(
        kind_code, file.filename or "upload", data, tax_id=tax_id, period=period
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return upload


@router.get(
    "/uploads",
    response_model=Page[TaxReturnUploadRead],
    dependencies=READ,
    openapi_extra=SCREENS,
    summary="List tax return uploads",
)
async def list_tax_return_uploads(
    kind_code: Annotated[str | None, Query(max_length=48)] = None,
    period: Annotated[str | None, Query(pattern=PERIOD)] = None,
    entity_id: uuid.UUID | None = None,
    tax_id: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    include_superseded: bool = False,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: TaxReturnService = Depends(get_tax_return_service),
) -> Page[TaxReturnUploadRead]:
    """Uploads, newest first; only current versions unless `include_superseded`; `tax_id` limits
    them to one GSTIN."""
    return await service.uploads(
        kind_code=kind_code,
        period=period,
        entity_id=entity_id,
        tax_id=tax_id,
        include_superseded=include_superseded,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/uploads/{upload_id}/lines",
    response_model=Page[TaxReturnLineRead],
    dependencies=READ,
    openapi_extra=SCREENS,
    summary="List a tax return upload's export lines",
)
async def list_tax_return_lines(
    upload_id: uuid.UUID,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: TaxReturnService = Depends(get_tax_return_service),
) -> Page[TaxReturnLineRead]:
    """The upload's export lines in file order."""
    return await service.lines(upload_id, cursor=cursor, limit=limit)


@router.get(
    "/checks",
    response_model=TaxReturnCheckRead,
    dependencies=READ,
    openapi_extra=SCREENS,
    summary="Check the open refund claims against the tax return",
)
async def get_tax_return_check(
    kind_code: Annotated[str, Query(min_length=1, max_length=48)],
    period: Annotated[str, Query(pattern=PERIOD)],
    entity_id: uuid.UUID | None = None,
    tax_id: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    service: TaxReturnService = Depends(get_tax_return_service),
) -> TaxReturnCheckRead:
    """Each open refund claim of the entity (default: your current entity) and period matched to
    the current upload's line: matched, mismatch (both values, the likely refund error, the fix)
    or missing from the return; and return lines with tax paid that match no claim. Nothing
    uploaded for the period: no rows.

    An entity with several tax ids (a GSTIN per state): each claim is checked against the upload
    of its own exporter tax id (`gstin`, `gstin_source` on each row); a claim whose tax id has no
    upload is `no_return_uploaded`; `tax_id` limits the check to one and leaves out pooled claims
    (claims whose GSTIN is unknown)."""
    return await service.check(kind_code, period, entity_id, tax_id)
