"""Orders endpoints — thin: requirements (RFQs), quotations, sales orders / proforma invoices and
purchase orders, under /orders.

Lists take `status` (repeatable), the counterparty, `q` and a cursor. With `group_by` they return a
board instead: groups with counts, value sums per currency, and the first rows of each group
(`limit` is then per group). Writes to an existing record take `If-Match`; PATCH requires it.
Creating actions accept an `Idempotency-Key`.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Final

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)

from app.api.deps import (
    get_file_service,
    get_idempotency_service,
    get_purchase_order_service,
    get_quotation_service,
    get_requirement_service,
    get_sales_order_service,
    require,
)
from app.api.screens import screens
from app.api.uploads import read_capped
from app.core.config import get_settings
from app.core.exceptions import BadRequestError
from app.core.http import etag_for, parse_if_match
from app.core.masters_constants import CreditHoldStatus
from app.core.order_constants import (
    OrderGroupBy,
    PurchaseOrderGroupBy,
    PurchaseOrderStatus,
    QuotationStatus,
    RequirementStatus,
    SalesOrderStatus,
)
from app.core.permissions import Permission
from app.core.rules_constants import TransportMode
from app.core.subjects import SubjectType
from app.schemas.buying import PurchaseOrderRequirements
from app.schemas.document import DocumentUploadMeta, UploadedFile
from app.schemas.orders import (
    AcceptResult,
    Board,
    PoNumber,
    ProformaIssue,
    PurchaseOrderCreate,
    PurchaseOrderDetail,
    PurchaseOrderRead,
    PurchaseOrderSplit,
    PurchaseOrderSplitRequest,
    PurchaseOrderTransition,
    PurchaseOrderUpdate,
    QuotationAccept,
    QuotationCreate,
    QuotationDetail,
    QuotationDraftRequest,
    QuotationRead,
    QuotationReject,
    QuotationReviseRequest,
    QuotationTransition,
    QuotationUpdate,
    RequirementCreate,
    RequirementDetail,
    RequirementRead,
    RequirementTransition,
    RequirementUpdate,
    SalesOrderCreate,
    SalesOrderDetail,
    SalesOrderRead,
    SalesOrderTransition,
    SalesOrderUpdate,
)
from app.schemas.pagination import Page
from app.services.file_service import FileService
from app.services.idempotency_service import IdempotencyService
from app.services.order_support import BOARD_PER_GROUP
from app.services.purchase_order_service import PurchaseOrderService
from app.services.quotation_service import QuotationService
from app.services.requirement_service import RequirementService
from app.services.sales_order_service import SalesOrderService

router = APIRouter(prefix="/orders", tags=["orders"])

READ = [Depends(require(Permission.TRADE_READ))]
WRITE = [Depends(require(Permission.TRADE_WRITE))]
# Restoring an archived draft: owners and admins, like `?include_archived=true` (ADR 0074).
RESTORE = [Depends(require(Permission.TRADE_WRITE)), Depends(require(Permission.RECORDS_ARCHIVED))]

Q = Annotated[str | None, Query(max_length=100)]
Limit = Annotated[int | None, Query(ge=1, le=200)]
IfMatch = Annotated[str | None, Header()]
IdemKey = Annotated[str | None, Header()]


def _optional_version(if_match: str | None) -> int | None:
    """Actions accept `If-Match` (checked when sent); the row lock serialises them either way."""
    return parse_if_match(if_match) if if_match is not None else None


def _board_args(cursor: str | None, limit: int | None) -> int:
    if cursor is not None:
        raise BadRequestError("Use cursor without group_by, with the group's filter.")
    return limit or BOARD_PER_GROUP


# ---------------------------------------------------------------- requirements


@router.get(
    "/requirements",
    response_model=Page[RequirementRead] | Board[RequirementRead],
    dependencies=READ,
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def list_requirements(
    status_: Annotated[list[RequirementStatus] | None, Query(alias="status")] = None,
    customer_id: uuid.UUID | None = None,
    q: Q = None,
    group_by: OrderGroupBy | None = None,
    show_empty: bool = False,
    cursor: str | None = None,
    limit: Limit = None,
    # --- #653 enquiry owner: me | none | a member's id.
    owner: Annotated[str | None, Query(pattern=r"^(me|none|[0-9a-fA-F-]{36})$")] = None,
    service: RequirementService = Depends(get_requirement_service),
) -> Page[RequirementRead] | Board[RequirementRead]:
    if group_by is not None:
        return await service.board(
            group_by=group_by,
            statuses=status_,
            customer_id=customer_id,
            q=q,
            owner=owner,
            show_empty=show_empty,
            per_group=_board_args(cursor, limit),
        )
    return await service.list(
        statuses=status_, customer_id=customer_id, q=q, cursor=cursor, limit=limit, owner=owner
    )


@router.post(
    "/requirements",
    response_model=RequirementDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def create_requirement(
    body: RequirementCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: RequirementService = Depends(get_requirement_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> RequirementDetail:
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=RequirementDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.get(
    "/requirements/{requirement_id}",
    response_model=RequirementDetail,
    dependencies=READ,
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def get_requirement(
    requirement_id: uuid.UUID,
    response: Response,
    service: RequirementService = Depends(get_requirement_service),
) -> RequirementDetail:
    result = await service.get(requirement_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.patch(
    "/requirements/{requirement_id}",
    response_model=RequirementDetail,
    dependencies=WRITE,
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def update_requirement(
    requirement_id: uuid.UUID,
    body: RequirementUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: RequirementService = Depends(get_requirement_service),
) -> RequirementDetail:
    result = await service.update(requirement_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.delete(
    "/requirements/{requirement_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Archive a new enquiry",
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def delete_requirement(
    requirement_id: uuid.UUID,
    if_match: IfMatch = None,
    service: RequirementService = Depends(get_requirement_service),
) -> None:
    """Archive a draft (ADR 0089). 409 `not_a_draft` once it moved on (cancel it with a reason
    instead), 409 `has_dependents` while other records use it, 409 `subject_archived` when it is
    archived already; `If-Match` is required."""
    await service.archive(requirement_id, expected_version=_optional_version(if_match))


@router.post(
    "/requirements/{requirement_id}/restore",
    response_model=RequirementDetail,
    dependencies=RESTORE,
    summary="Restore an archived enquiry",
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def restore_requirement(
    requirement_id: uuid.UUID,
    response: Response,
    service: RequirementService = Depends(get_requirement_service),
) -> RequirementDetail:
    """Owners and admins (`records:archived`), ADR 0089."""
    result = await service.restore(requirement_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/requirements/{requirement_id}/transitions",
    response_model=RequirementDetail,
    dependencies=WRITE,
    openapi_extra=screens("ENQ-01", "ENQ-02", "ENQ-03", "ENQ-04"),
)
async def transition_requirement(
    requirement_id: uuid.UUID,
    body: RequirementTransition,
    response: Response,
    if_match: IfMatch = None,
    service: RequirementService = Depends(get_requirement_service),
) -> RequirementDetail:
    result = await service.transition(
        requirement_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/requirements/{requirement_id}/draft-quotation",
    response_model=QuotationDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("ENQ-06"),
)
async def draft_quotation(
    requirement_id: uuid.UUID,
    request: Request,
    response: Response,
    body: QuotationDraftRequest | None = None,
    idempotency_key: IdemKey = None,
    service: RequirementService = Depends(get_requirement_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> QuotationDetail:
    options = body or QuotationDraftRequest()
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=options,
        status=status.HTTP_201_CREATED,
        call=lambda: service.draft_quotation(requirement_id, options),
        model=QuotationDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


# ---------------------------------------------------------------- quotations


@router.get(
    "/quotations",
    response_model=Page[QuotationRead] | Board[QuotationRead],
    dependencies=READ,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def list_quotations(
    status_: Annotated[list[QuotationStatus] | None, Query(alias="status")] = None,
    customer_id: uuid.UUID | None = None,
    requirement_id: uuid.UUID | None = None,
    q: Q = None,
    group_by: OrderGroupBy | None = None,
    show_empty: bool = False,
    cursor: str | None = None,
    limit: Limit = None,
    service: QuotationService = Depends(get_quotation_service),
) -> Page[QuotationRead] | Board[QuotationRead]:
    if group_by is not None:
        return await service.board(
            group_by=group_by,
            statuses=status_,
            customer_id=customer_id,
            requirement_id=requirement_id,
            q=q,
            show_empty=show_empty,
            per_group=_board_args(cursor, limit),
        )
    return await service.list(
        statuses=status_,
        customer_id=customer_id,
        requirement_id=requirement_id,
        q=q,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/quotations",
    response_model=QuotationDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def create_quotation(
    body: QuotationCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: QuotationService = Depends(get_quotation_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> QuotationDetail:
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=QuotationDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.get(
    "/quotations/{quotation_id}",
    response_model=QuotationDetail,
    dependencies=READ,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def get_quotation(
    quotation_id: uuid.UUID,
    response: Response,
    service: QuotationService = Depends(get_quotation_service),
) -> QuotationDetail:
    result = await service.get(quotation_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.patch(
    "/quotations/{quotation_id}",
    response_model=QuotationDetail,
    dependencies=WRITE,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def update_quotation(
    quotation_id: uuid.UUID,
    body: QuotationUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: QuotationService = Depends(get_quotation_service),
) -> QuotationDetail:
    result = await service.update(quotation_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.delete(
    "/quotations/{quotation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Archive a draft quotation",
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def delete_quotation(
    quotation_id: uuid.UUID,
    if_match: IfMatch = None,
    service: QuotationService = Depends(get_quotation_service),
) -> None:
    """Archive a draft (ADR 0089). 409 `not_a_draft` once it moved on (cancel it with a reason
    instead), 409 `has_dependents` while other records use it, 409 `subject_archived` when it is
    archived already; `If-Match` is required."""
    await service.archive(quotation_id, expected_version=_optional_version(if_match))


@router.post(
    "/quotations/{quotation_id}/restore",
    response_model=QuotationDetail,
    dependencies=RESTORE,
    summary="Restore an archived quotation draft",
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def restore_quotation(
    quotation_id: uuid.UUID,
    response: Response,
    service: QuotationService = Depends(get_quotation_service),
) -> QuotationDetail:
    """Owners and admins (`records:archived`), ADR 0089."""
    result = await service.restore(quotation_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/quotations/{quotation_id}/transitions",
    response_model=QuotationDetail,
    dependencies=WRITE,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def transition_quotation(
    quotation_id: uuid.UUID,
    body: QuotationTransition,
    response: Response,
    if_match: IfMatch = None,
    service: QuotationService = Depends(get_quotation_service),
) -> QuotationDetail:
    result = await service.transition(
        quotation_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/quotations/{quotation_id}/revise",
    response_model=QuotationDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def revise_quotation(
    quotation_id: uuid.UUID,
    request: Request,
    response: Response,
    body: QuotationReviseRequest | None = None,
    if_match: IfMatch = None,
    idempotency_key: IdemKey = None,
    service: QuotationService = Depends(get_quotation_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> QuotationDetail:
    """A new revision (QUO-05) with an optional reason; `response_id` starts it from the buyer's
    counter-offer."""
    expected = _optional_version(if_match)
    options = body or QuotationReviseRequest()
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=options,
        status=status.HTTP_201_CREATED,
        call=lambda: service.revise(quotation_id, options, expected_version=expected),
        model=QuotationDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/quotations/{quotation_id}/accept",
    response_model=AcceptResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def accept_quotation(
    quotation_id: uuid.UUID,
    request: Request,
    body: QuotationAccept | None = None,
    if_match: IfMatch = None,
    idempotency_key: IdemKey = None,
    service: QuotationService = Depends(get_quotation_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> AcceptResult:
    options = body or QuotationAccept()
    expected = _optional_version(if_match)
    return await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=options,
        status=status.HTTP_201_CREATED,
        call=lambda: service.accept(quotation_id, options, expected_version=expected),
        model=AcceptResult,
    )


@router.post(
    "/quotations/{quotation_id}/reject",
    response_model=QuotationDetail,
    dependencies=WRITE,
    openapi_extra=screens("QUO-01", "QUO-02", "QUO-05", "QUO-09"),
)
async def reject_quotation(
    quotation_id: uuid.UUID,
    body: QuotationReject,
    response: Response,
    if_match: IfMatch = None,
    service: QuotationService = Depends(get_quotation_service),
) -> QuotationDetail:
    result = await service.reject(quotation_id, body, expected_version=_optional_version(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


# ---------------------------------------------------------------- sales orders


@router.get(
    "/sales-orders",
    response_model=Page[SalesOrderRead] | Board[SalesOrderRead],
    dependencies=READ,
    openapi_extra=screens("SO-01", "SO-02"),
)
async def list_sales_orders(
    status_: Annotated[list[SalesOrderStatus] | None, Query(alias="status")] = None,
    customer_id: uuid.UUID | None = None,
    q: Q = None,
    group_by: OrderGroupBy | None = None,
    show_empty: bool = False,
    cursor: str | None = None,
    limit: Limit = None,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> Page[SalesOrderRead] | Board[SalesOrderRead]:
    if group_by is not None:
        return await service.board(
            group_by=group_by,
            statuses=status_,
            customer_id=customer_id,
            q=q,
            show_empty=show_empty,
            per_group=_board_args(cursor, limit),
        )
    return await service.list(
        statuses=status_, customer_id=customer_id, q=q, cursor=cursor, limit=limit
    )


@router.post(
    "/sales-orders",
    response_model=SalesOrderDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SO-01", "SO-02"),
)
async def create_sales_order(
    body: SalesOrderCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: SalesOrderService = Depends(get_sales_order_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> SalesOrderDetail:
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=SalesOrderDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.get(
    "/sales-orders/{sales_order_id}",
    response_model=SalesOrderDetail,
    dependencies=READ,
    openapi_extra=screens("SO-01", "SO-02"),
)
async def get_sales_order(
    sales_order_id: uuid.UUID,
    response: Response,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> SalesOrderDetail:
    result = await service.get(sales_order_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/sales-orders/{sales_order_id}/buyer-po",
    response_model=SalesOrderDetail,
    dependencies=WRITE,
    openapi_extra=screens("SO-03"),
)
async def attach_buyer_po(
    sales_order_id: uuid.UUID,
    response: Response,
    file: Annotated[UploadFile, File()],
    customer_po_number: Annotated[PoNumber, Form()],
    customer_po_date: Annotated[date | None, Form()] = None,
    label: Annotated[str | None, Form(max_length=120)] = None,
    if_match: IfMatch = None,
    orders: SalesOrderService = Depends(get_sales_order_service),
    files: FileService = Depends(get_file_service),
) -> SalesOrderDetail:
    data = await read_capped(file, get_settings().document_max_bytes)
    change = SalesOrderUpdate(
        customer_po_number=customer_po_number, customer_po_date=customer_po_date
    )
    result = await orders.update(sales_order_id, change, expected_version=parse_if_match(if_match))
    await files.upload(
        SubjectType.SALES_ORDER,
        sales_order_id,
        label=label,
        meta=DocumentUploadMeta(),
        file=UploadedFile(file.filename, file.content_type, data),
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.patch(
    "/sales-orders/{sales_order_id}",
    response_model=SalesOrderDetail,
    dependencies=WRITE,
    openapi_extra=screens("SO-01", "SO-02"),
)
async def update_sales_order(
    sales_order_id: uuid.UUID,
    body: SalesOrderUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> SalesOrderDetail:
    result = await service.update(sales_order_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.delete(
    "/sales-orders/{sales_order_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Archive a draft sales order",
    openapi_extra=screens("SO-01", "SO-02"),
)
async def delete_sales_order(
    sales_order_id: uuid.UUID,
    if_match: IfMatch = None,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> None:
    """Archive a draft (ADR 0089). 409 `not_a_draft` once it moved on (cancel it with a reason
    instead), 409 `has_dependents` while other records use it, 409 `subject_archived` when it is
    archived already; `If-Match` is required."""
    await service.archive(sales_order_id, expected_version=_optional_version(if_match))


@router.post(
    "/sales-orders/{sales_order_id}/restore",
    response_model=SalesOrderDetail,
    dependencies=RESTORE,
    summary="Restore an archived sales order draft",
    openapi_extra=screens("SO-01", "SO-02"),
)
async def restore_sales_order(
    sales_order_id: uuid.UUID,
    response: Response,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> SalesOrderDetail:
    """Owners and admins (`records:archived`), ADR 0089."""
    result = await service.restore(sales_order_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/sales-orders/{sales_order_id}/transitions",
    response_model=SalesOrderDetail,
    dependencies=WRITE,
    openapi_extra=screens("SO-01", "SO-02"),
    responses={
        202: {
            "model": SalesOrderDetail,
            "description": "Over the customer's credit limit: waiting for a credit approval",
        }
    },
)
async def transition_sales_order(
    sales_order_id: uuid.UUID,
    body: SalesOrderTransition,
    response: Response,
    if_match: IfMatch = None,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> SalesOrderDetail:
    """Confirming an order over the customer's credit limit doesn't confirm it: it answers 202
    with the order unchanged and its pending `credit_hold`; a credit approval confirms it
    (SO-08, ADR 0132)."""
    result = await service.transition(
        sales_order_id, body, expected_version=_optional_version(if_match)
    )
    held = (
        body.to is SalesOrderStatus.CONFIRMED
        and result.status is not SalesOrderStatus.CONFIRMED
        and result.credit_hold is not None
        and result.credit_hold.status is CreditHoldStatus.PENDING
    )
    if held:
        response.status_code = status.HTTP_202_ACCEPTED
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/sales-orders/{sales_order_id}/issue-proforma",
    response_model=SalesOrderDetail,
    dependencies=WRITE,
    openapi_extra=screens("PI-01"),
)
async def issue_proforma(
    sales_order_id: uuid.UUID,
    response: Response,
    body: ProformaIssue | None = None,
    if_match: IfMatch = None,
    service: SalesOrderService = Depends(get_sales_order_service),
) -> SalesOrderDetail:
    """Allocate the PI number and draft the proforma invoice through the document engine; the
    order's `proforma_document` points at it (PI-01, ADR 0089)."""
    result = await service.issue_pi(
        sales_order_id, body or ProformaIssue(), expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.post(
    "/sales-orders/{sales_order_id}/purchase-orders",
    response_model=PurchaseOrderSplit,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("SO-07"),
)
async def create_purchase_orders(
    sales_order_id: uuid.UUID,
    request: Request,
    body: PurchaseOrderSplitRequest | None = None,
    idempotency_key: IdemKey = None,
    service: SalesOrderService = Depends(get_sales_order_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> PurchaseOrderSplit:
    options = body or PurchaseOrderSplitRequest()
    return await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=options,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create_purchase_orders(sales_order_id, options),
        model=PurchaseOrderSplit,
    )


# ---------------------------------------------------------------- purchase orders


@router.get(
    "/purchase-orders",
    response_model=Page[PurchaseOrderRead] | Board[PurchaseOrderRead],
    dependencies=READ,
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def list_purchase_orders(
    status_: Annotated[list[PurchaseOrderStatus] | None, Query(alias="status")] = None,
    supplier_id: uuid.UUID | None = None,
    sales_order_id: uuid.UUID | None = None,
    q: Q = None,
    group_by: PurchaseOrderGroupBy | None = None,
    show_empty: bool = False,
    cursor: str | None = None,
    limit: Limit = None,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> Page[PurchaseOrderRead] | Board[PurchaseOrderRead]:
    if group_by is not None:
        return await service.board(
            group_by=group_by,
            statuses=status_,
            supplier_id=supplier_id,
            sales_order_id=sales_order_id,
            q=q,
            show_empty=show_empty,
            per_group=_board_args(cursor, limit),
        )
    return await service.list(
        statuses=status_,
        supplier_id=supplier_id,
        sales_order_id=sales_order_id,
        q=q,
        cursor=cursor,
        limit=limit,
    )


@router.post(
    "/purchase-orders",
    response_model=PurchaseOrderDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def create_purchase_order(
    body: PurchaseOrderCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> PurchaseOrderDetail:
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=PurchaseOrderDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.get(
    "/purchase-orders/{purchase_order_id}",
    response_model=PurchaseOrderDetail,
    dependencies=READ,
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def get_purchase_order(
    purchase_order_id: uuid.UUID,
    response: Response,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> PurchaseOrderDetail:
    result = await service.get(purchase_order_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.patch(
    "/purchase-orders/{purchase_order_id}",
    response_model=PurchaseOrderDetail,
    dependencies=WRITE,
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def update_purchase_order(
    purchase_order_id: uuid.UUID,
    body: PurchaseOrderUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> PurchaseOrderDetail:
    result = await service.update(
        purchase_order_id, body, expected_version=parse_if_match(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.delete(
    "/purchase-orders/{purchase_order_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=WRITE,
    summary="Archive a draft purchase order",
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def delete_purchase_order(
    purchase_order_id: uuid.UUID,
    if_match: IfMatch = None,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> None:
    """Archive a draft (ADR 0089). 409 `not_a_draft` once it moved on (cancel it with a reason
    instead), 409 `has_dependents` while other records use it, 409 `subject_archived` when it is
    archived already; `If-Match` is required."""
    await service.archive(purchase_order_id, expected_version=_optional_version(if_match))


@router.post(
    "/purchase-orders/{purchase_order_id}/restore",
    response_model=PurchaseOrderDetail,
    dependencies=RESTORE,
    summary="Restore an archived purchase order draft",
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def restore_purchase_order(
    purchase_order_id: uuid.UUID,
    response: Response,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> PurchaseOrderDetail:
    """Owners and admins (`records:archived`), ADR 0089."""
    result = await service.restore(purchase_order_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@router.get(
    "/purchase-orders/{purchase_order_id}/requirements",
    response_model=PurchaseOrderRequirements,
    dependencies=READ,
    summary="Documents, licences and permits an import purchase order needs",
    openapi_extra=screens("PO-02"),
)
async def get_purchase_order_requirements(
    purchase_order_id: uuid.UUID,
    mode: TransportMode | None = None,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> PurchaseOrderRequirements:
    """What the destination's rule packs require for this import (ADR 0139), and the
    destination's import declarations. 409 `not_an_import` for other purchase orders."""
    return await service.requirements(purchase_order_id, mode=mode)


@router.post(
    "/purchase-orders/{purchase_order_id}/transitions",
    response_model=PurchaseOrderDetail,
    dependencies=WRITE,
    openapi_extra=screens("PO-01", "PO-02", "PO-04"),
)
async def transition_purchase_order(
    purchase_order_id: uuid.UUID,
    body: PurchaseOrderTransition,
    response: Response,
    if_match: IfMatch = None,
    service: PurchaseOrderService = Depends(get_purchase_order_service),
) -> PurchaseOrderDetail:
    result = await service.transition(
        purchase_order_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


# --- #255 commissions: the sales representative on a sales order (ADR 0411)
from app.api.deps import get_commission_agreement_service  # noqa: E402
from app.schemas.commission import SalesOrderAgentRead, SalesOrderAgentSet  # noqa: E402
from app.services.commission_agreement_service import CommissionAgreementService  # noqa: E402


@router.put(
    "/sales-orders/{sales_order_id}/agent",
    response_model=SalesOrderAgentRead,
    dependencies=WRITE,
    summary="Set or remove the sales representative who brought the order",
    openapi_extra=screens("SO-02a"),
)
async def set_sales_order_agent(
    sales_order_id: uuid.UUID,
    body: SalesOrderAgentSet,
    response: Response,
    if_match: IfMatch = None,
    service: SalesOrderService = Depends(get_sales_order_service),
    commissions: CommissionAgreementService = Depends(get_commission_agreement_service),
) -> SalesOrderAgentRead:
    """Without `commission_agreement_id`, the one active agreement covering the order's buyer,
    destination and date applies: several are 409 `agreement_ambiguous` with `candidates`; none
    sets no agreement and says so in `warnings`. An explicit agreement that doesn't cover the
    order is 422 `agreement_not_applicable`; a party that isn't a sales representative 422
    `party_role_mismatch`."""
    result = await service.set_agent(
        sales_order_id, body, expected_version=parse_if_match(if_match), picker=commissions
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 370
