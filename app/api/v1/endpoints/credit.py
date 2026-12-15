"""Credit limits, exposure and the credit approval of a held sales order (PTY-03e, PTY-11,
SO-08; ADR 0132). Thin: the service decides.

Limits are written by finance (`finance:write`); limits and exposure are read by finance and
approvers. A credit approval needs `approvals:decide` and an approval limit (owners always may).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status

from app.api.deps import (
    get_credit_service,
    get_idempotency_service,
    get_sales_order_service,
    require,
    require_any,
)
from app.api.screens import screens
from app.core.http import etag_for, parse_if_match
from app.core.permissions import Permission
from app.schemas.credit import (
    CreditApprovalRequest,
    CreditLimitCreate,
    CreditLimitRead,
    CreditLimitUpdate,
    ExposureRead,
)
from app.schemas.orders import SalesOrderDetail
from app.services.credit_service import CreditService
from app.services.idempotency_service import IdempotencyService
from app.services.sales_order_service import SalesOrderService

router = APIRouter(tags=["credit"])

READ = [Depends(require_any(Permission.FINANCE_READ, Permission.APPROVALS_DECIDE))]
WRITE = [Depends(require(Permission.FINANCE_WRITE))]
SCREENS = screens("PTY-03e", "PTY-11", "SO-08")
LIMITS = "/parties/{party_id}/credit-limits"


@router.get(
    LIMITS,
    response_model=list[CreditLimitRead],
    dependencies=READ,
    summary="A party's credit limits (internal and credit insurer)",
    openapi_extra=SCREENS,
)
async def list_credit_limits(
    party_id: uuid.UUID,
    include_archived: Annotated[
        bool, Query(description="Also list archived limits (workspace admins).")
    ] = False,
    service: CreditService = Depends(get_credit_service),
) -> list[CreditLimitRead]:
    return await service.list_limits(party_id, include_archived=include_archived)


@router.post(
    LIMITS,
    response_model=CreditLimitRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    summary="Add a credit limit",
    openapi_extra=SCREENS,
)
async def create_credit_limit(
    party_id: uuid.UUID,
    body: CreditLimitCreate,
    request: Request,
    response: Response,
    idempotency_key: Annotated[str | None, Header()] = None,
    service: CreditService = Depends(get_credit_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> CreditLimitRead:
    """Limits of the same party and source can't overlap in time (409)."""
    limit = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create_limit(party_id, body),
        model=CreditLimitRead,
    )
    response.headers["ETag"] = etag_for(limit.version)
    return limit


@router.get(
    LIMITS + "/{credit_limit_id}",
    response_model=CreditLimitRead,
    dependencies=READ,
    summary="Get a credit limit",
    openapi_extra=SCREENS,
)
async def get_credit_limit(
    party_id: uuid.UUID,
    credit_limit_id: uuid.UUID,
    response: Response,
    service: CreditService = Depends(get_credit_service),
) -> CreditLimitRead:
    limit = await service.get_limit(party_id, credit_limit_id)
    response.headers["ETag"] = etag_for(limit.version)
    return limit


@router.patch(
    LIMITS + "/{credit_limit_id}",
    response_model=CreditLimitRead,
    dependencies=WRITE,
    summary="Edit a credit limit",
    openapi_extra=SCREENS,
)
async def update_credit_limit(
    party_id: uuid.UUID,
    credit_limit_id: uuid.UUID,
    body: CreditLimitUpdate,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
    service: CreditService = Depends(get_credit_service),
) -> CreditLimitRead:
    limit = await service.update_limit(
        party_id, credit_limit_id, body, expected_version=parse_if_match(if_match)
    )
    response.headers["ETag"] = etag_for(limit.version)
    return limit


@router.delete(
    LIMITS + "/{credit_limit_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Archive a credit limit",
    openapi_extra=SCREENS,
)
async def delete_credit_limit(
    party_id: uuid.UUID,
    credit_limit_id: uuid.UUID,
    if_match: Annotated[str | None, Header()] = None,
    service: CreditService = Depends(get_credit_service),
) -> None:
    await service.archive_limit(
        party_id, credit_limit_id, expected_version=parse_if_match(if_match)
    )


@router.get(
    "/parties/{party_id}/exposure",
    response_model=ExposureRead,
    dependencies=READ,
    summary="What the customer owes or has committed to, against its limits",
    openapi_extra=SCREENS,
)
async def get_exposure(
    party_id: uuid.UUID,
    order_id: uuid.UUID | None = None,
    service: CreditService = Depends(get_credit_service),
) -> ExposureRead:
    """Open orders + shipped, not invoiced + unpaid invoices, across every entity, in the
    workspace base currency; amounts without a rate within 30 days are listed apart. Supply order_id
    for a read-only confirmation preview including one visible draft or PI-issued order for
    this party. Unknown conversions cannot establish the projected total."""
    return await service.exposure(party_id, order_id=order_id)


@router.post(
    "/orders/sales-orders/{sales_order_id}/credit-approval",
    response_model=SalesOrderDetail,
    dependencies=[Depends(require(Permission.APPROVALS_DECIDE))],
    summary="Approve (and confirm) or refuse the credit of a held sales order",
    openapi_extra=screens("SO-08"),
)
async def decide_credit(
    sales_order_id: uuid.UUID,
    body: CreditApprovalRequest,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> SalesOrderDetail:
    """Not the person who prepared the order or asked to confirm it; within your approval limit
    (owners always may). Approving confirms the order."""
    expected = parse_if_match(if_match) if if_match is not None else None
    result = await service.decide_credit(sales_order_id, body, expected_version=expected)
    response.headers["ETag"] = etag_for(result.version)
    return result


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 120
