"""Unutilised tax credit refunds (#867, INC-05) — thin.

The calculator works out the claimable amount under a scheme of the workspace's country pack
(India: GST RFD-01, CGST Rules r.89(4) and r.89(5)) with every step of the working; the register
keeps each claim with its stages, amounts and reply deadlines. Record only: nothing is filed and
no tax portal is called. Reads and the calculator need `finance:read`, writes `finance:write`.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status

from app.api.deps.base import get_idempotency_service, require
from app.api.deps.tax_refunds import get_tax_refund_service
from app.api.screens import screens
from app.core.http import etag_for, parse_if_match
from app.core.permissions import Permission
from app.schemas.pagination import Page
from app.schemas.tax_refund import (
    TaxRefundCalculate,
    TaxRefundCalculation,
    TaxRefundClaimCreate,
    TaxRefundClaimRead,
    TaxRefundClaimUpdate,
    TaxRefundEventCreate,
    TaxRefundSchemeRead,
    TaxRefundStatus,
)
from app.services.idempotency_service import IdempotencyService
from app.services.tax_refund_service import TaxRefundService

READ = [Depends(require(Permission.FINANCE_READ))]
WRITE = [Depends(require(Permission.FINANCE_WRITE))]
SCREENS = screens("INC-05")
CLAIMS = "/claims"
ITEM = "/claims/{claim_id}"

Limit = Annotated[int | None, Query(ge=1, le=200)]
IfMatch = Annotated[str | None, Header()]
IdemKey = Annotated[str | None, Header()]
Service = Annotated[TaxRefundService, Depends(get_tax_refund_service)]

router = APIRouter(prefix="/tax-refunds", tags=["tax-refunds"])


@router.get(
    "/schemes",
    response_model=list[TaxRefundSchemeRead],
    dependencies=READ,
    summary="Refund schemes for unutilised tax credit in your country pack",
    openapi_extra=SCREENS,
)
async def list_tax_refund_schemes(service: Service) -> list[TaxRefundSchemeRead]:
    """The schemes in force today, with their inputs and the document of each stage; empty for a
    pack that declares none."""
    return await service.schemes()


@router.post(
    "/calculate",
    response_model=TaxRefundCalculation,
    dependencies=READ,
    summary="Work out a refund of unutilised tax credit, step by step",
    openapi_extra=SCREENS,
)
async def calculate_tax_refund(body: TaxRefundCalculate, service: Service) -> TaxRefundCalculation:
    """Nothing is stored. The working cites the scheme's rule; `verified: false` until a tax
    adviser confirms it."""
    return await service.calculate(body)


@router.get(
    CLAIMS,
    response_model=Page[TaxRefundClaimRead],
    dependencies=READ,
    summary="Refund claims, reply due soonest first",
    openapi_extra=SCREENS,
)
async def list_tax_refund_claims(
    service: Service,
    status_: Annotated[list[TaxRefundStatus] | None, Query(alias="status")] = None,
    scheme_code: Annotated[str | None, Query(min_length=1, max_length=48)] = None,
    tax_id: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    reply_due_before: Annotated[
        date | None, Query(description="Only claims with a reply due before this date")
    ] = None,
    open_only: Annotated[
        bool, Query(description="Leave out paid, rejected and withdrawn claims")
    ] = False,
    cursor: str | None = None,
    limit: Limit = None,
) -> Page[TaxRefundClaimRead]:
    return await service.list(
        statuses=status_,
        scheme_code=scheme_code,
        tax_id=tax_id,
        reply_due_before=reply_due_before,
        open_only=open_only,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    CLAIMS,
    response_model=TaxRefundClaimRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    summary="Record a refund claim with its calculated amount",
    openapi_extra=SCREENS,
)
async def create_tax_refund_claim(
    body: TaxRefundClaimCreate,
    request: Request,
    response: Response,
    service: Service,
    idempotency: IdempotencyService = Depends(get_idempotency_service),
    idempotency_key: IdemKey = None,
) -> TaxRefundClaimRead:
    """A draft with the working; the tax id must be a registration of the claim's entity."""
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=TaxRefundClaimRead,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.get(
    ITEM,
    response_model=TaxRefundClaimRead,
    dependencies=READ,
    summary="A refund claim with its working and stages",
    openapi_extra=SCREENS,
)
async def get_tax_refund_claim(
    claim_id: uuid.UUID, response: Response, service: Service
) -> TaxRefundClaimRead:
    result = await service.get(claim_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.patch(
    ITEM,
    response_model=TaxRefundClaimRead,
    dependencies=WRITE,
    summary="Edit a refund claim (period and figures only while a draft)",
    openapi_extra=SCREENS,
)
async def update_tax_refund_claim(
    claim_id: uuid.UUID,
    body: TaxRefundClaimUpdate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> TaxRefundClaimRead:
    """New figures or period recompute the working; once filed they are kept as filed (409
    `tax_refund_filed`)."""
    result = await service.update(claim_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    f"{ITEM}/events",
    response_model=TaxRefundClaimRead,
    dependencies=WRITE,
    summary="Record a stage of a refund claim",
    openapi_extra=SCREENS,
)
async def record_tax_refund_event(
    claim_id: uuid.UUID,
    body: TaxRefundEventCreate,
    response: Response,
    service: Service,
    if_match: IfMatch = None,
) -> TaxRefundClaimRead:
    """Filed, acknowledged, deficiency memo, show-cause notice, reply, sanction, rejection,
    payment or withdrawal; the status and amounts follow from the stages."""
    result = await service.record(claim_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.delete(
    f"{ITEM}/events/{{event_id}}",
    response_model=TaxRefundClaimRead,
    dependencies=WRITE,
    summary="Reverse the latest stage of a refund claim entered by mistake, with a reason",
    openapi_extra=SCREENS,
)
async def reverse_tax_refund_event(
    claim_id: uuid.UUID,
    event_id: uuid.UUID,
    response: Response,
    service: Service,
    reason: Annotated[
        str, Query(min_length=1, max_length=500, description="Why the stage is reversed")
    ],
    if_match: IfMatch = None,
) -> TaxRefundClaimRead:
    """The stage stays in the history with the reason; the claim comes back exactly as before
    it."""
    result = await service.reverse(
        claim_id, event_id, reason=reason.strip(), expected_version=parse_if_match(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result
