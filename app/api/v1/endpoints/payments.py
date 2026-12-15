"""Payments endpoints — thin: receivables (invoices), incoming payments and matching, FX rates,
realisation and incentives (BUILD_PROMPT §1.4 Payments, §5; ADR 0043-0045).

Reading invoices, realisation and incentives needs `finance:read` or `trade:read`; without
`finance:read` amounts are null (`amounts_visible: false`). Payments, suggestions, FX rates and
settings need `finance:read`; every write needs `finance:write`.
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
    get_ageing_report_service,
    get_collections_service,
    get_current_user,
    get_idempotency_service,
    get_incentive_service,
    get_invoice_lifecycle_service,
    get_payment_service,
    get_realisation_service,
    get_realised_fx_service,
    get_receivables_service,
    require,
    require_any,
)
from app.api.screens import screens
from app.api.uploads import read_capped
from app.core.config import get_settings
from app.core.exceptions import BadRequestError
from app.core.http import etag_for, parse_if_match
from app.core.money_constants import RealisedFxGroupBy
from app.core.payment_constants import (
    AgeingBucket,
    AgeingGroupBy,
    FxRateSource,
    IncentiveStatus,
    InvoiceGroupBy,
    InvoiceStatus,
    PaymentStatus,
    RealisationStatus,
    ReminderState,
)
from app.core.permissions import Permission
from app.schemas.auth import CurrentUser
from app.schemas.common import CurrencyCode
from app.schemas.money import RealisedFxReport
from app.schemas.pagination import Page
from app.schemas.payments import (
    AgeingReport,
    AllocateRequest,
    AllocateResult,
    FxRateCreate,
    FxRateRead,
    FxRateUpdate,
    IncentiveCreate,
    IncentiveRead,
    IncentiveUpdate,
    InvoiceBoard,
    InvoiceCreate,
    InvoiceDetail,
    InvoiceFinalize,
    InvoiceNoteCreate,
    InvoiceNoteRead,
    InvoiceNoteUpdate,
    InvoiceRead,
    InvoiceTransitionRequest,
    InvoiceUpdate,
    PaymentCreate,
    PaymentDetail,
    PaymentRead,
    PaymentSettingsRead,
    PaymentSettingsUpdate,
    PaymentsSummary,
    RealisationRead,
    ReminderListItem,
    ReminderOutcome,
    StageRecord,
    StatementImportResult,
    SuggestionList,
)
from app.services.ageing_report_service import AgeingReportService
from app.services.collections_service import CollectionsService
from app.services.idempotency_service import IdempotencyService
from app.services.incentive_service import IncentiveService
from app.services.invoice_lifecycle_service import InvoiceLifecycleService
from app.services.payment_service import PaymentService
from app.services.realisation_service import RealisationService
from app.services.realised_fx_service import RealisedFxService
from app.services.receivables_service import BOARD_PER_GROUP, ReceivablesService
from app.services.record_support import ensure_can_see_archived

STATUS_READ = [Depends(require_any(Permission.FINANCE_READ, Permission.TRADE_READ))]
FINANCE_READ = [Depends(require(Permission.FINANCE_READ))]
FINANCE_WRITE = [Depends(require(Permission.FINANCE_WRITE))]

Limit = Annotated[int | None, Query(ge=1, le=200)]
IfMatch = Annotated[str | None, Header()]
IdemKey = Annotated[str | None, Header()]

payments_router = APIRouter(prefix="/payments", tags=["payments"])
invoices_router = APIRouter(prefix="/invoices", tags=["payments"])
realisation_router = APIRouter(prefix="/realisations", tags=["payments"])
incentives_router = APIRouter(prefix="/incentives", tags=["payments"])
fx_router = APIRouter(prefix="/fx-rates", tags=["payments"])
reminders_router = APIRouter(prefix="/reminders", tags=["payments"])
Reason = Annotated[str | None, Query(min_length=1, max_length=500)]


def _optional_version(if_match: str | None) -> int | None:
    return parse_if_match(if_match) if if_match is not None else None


# ---------------------------------------------------------------- summary and settings


@payments_router.get(
    "/summary",
    response_model=PaymentsSummary,
    dependencies=STATUS_READ,
    openapi_extra=screens("PAY-01", "RCP-01", "RCP-02"),
)
async def payments_summary(
    service: ReceivablesService = Depends(get_receivables_service),
) -> PaymentsSummary:
    return await service.summary()


@payments_router.get(
    "/settings",
    response_model=PaymentSettingsRead,
    dependencies=FINANCE_READ,
    openapi_extra=screens("RCP-01", "RCP-02"),
)
async def get_payment_settings(
    response: Response, service: PaymentService = Depends(get_payment_service)
) -> PaymentSettingsRead:
    result = await service.get_settings()
    response.headers["ETag"] = etag_for(result.version)
    return result


@payments_router.put("/settings", response_model=PaymentSettingsRead, dependencies=FINANCE_WRITE)
async def update_payment_settings(
    body: PaymentSettingsUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: PaymentService = Depends(get_payment_service),
) -> PaymentSettingsRead:
    result = await service.update_settings(body, expected_version=_optional_version(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@payments_router.get(
    "/ageing",
    response_model=AgeingReport,
    dependencies=STATUS_READ,
    # RCP-01/02 too: the plan's `GET /payments/{id}` row matches this path (as with /summary).
    openapi_extra=screens("AGE-01", "RCP-01", "RCP-02", "RPT-06"),
)
async def payments_ageing(
    group_by: AgeingGroupBy | None = None,
    currency: CurrencyCode | None = None,
    rate_source: FxRateSource | None = None,
    cursor: str | None = None,
    limit: Limit = None,
    service: AgeingReportService = Depends(get_ageing_report_service),
) -> AgeingReport:
    """Open receivables by ageing bucket, per currency and in the base currency at the rates
    listed (ADR 0103); `group_by=buyer` pages the buyers."""
    if cursor is not None and group_by is None:
        raise BadRequestError("Use cursor with group_by=buyer.")
    return await service.report(
        group_by=group_by, currency=currency, rate_source=rate_source, cursor=cursor, limit=limit
    )


@payments_router.get(
    "/realised-fx",
    response_model=RealisedFxReport,
    dependencies=FINANCE_READ,
    # RCP-01/02 too: the plan's `GET /payments/{id}` row matches this path (as with /summary).
    openapi_extra=screens("FX-01", "INV-02", "PAY-01", "RCP-01", "RCP-02"),
)
async def payments_realised_fx(
    date_from: date | None = None,
    date_to: date | None = None,
    group_by: RealisedFxGroupBy | None = None,
    customer_id: uuid.UUID | None = None,
    shipment_id: uuid.UUID | None = None,
    currency: CurrencyCode | None = None,
    lines: bool = False,
    service: RealisedFxService = Depends(get_realised_fx_service),
) -> RealisedFxReport:
    """Realised FX gain or loss by the receipts' value dates, in the base currency, with every
    rate used (ADR 0123). `currency` is the invoices' currency; `lines=true` adds each line."""
    return await service.report(
        date_from=date_from,
        date_to=date_to,
        group_by=group_by,
        customer_id=customer_id,
        shipment_id=shipment_id,
        currency=currency,
        lines=lines,
    )


# ---------------------------------------------------------------- invoices


@invoices_router.get(
    "",
    response_model=Page[InvoiceRead] | InvoiceBoard,
    dependencies=STATUS_READ,
    openapi_extra=screens("INV-01", "INV-02"),
)
async def list_invoices(
    status_: Annotated[list[InvoiceStatus] | None, Query(alias="status")] = None,
    bucket: AgeingBucket | None = None,
    customer_id: uuid.UUID | None = None,
    shipment_id: uuid.UUID | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    group_by: InvoiceGroupBy | None = None,
    show_empty: bool = False,
    cursor: str | None = None,
    limit: Limit = None,
    service: ReceivablesService = Depends(get_receivables_service),
) -> Page[InvoiceRead] | InvoiceBoard:
    if group_by is not None:
        if cursor is not None:
            raise BadRequestError("Use cursor without group_by, with the group's filter.")
        return await service.board(
            group_by=group_by,
            statuses=status_,
            bucket=bucket,
            customer_id=customer_id,
            q=q,
            show_empty=show_empty,
            per_group=limit or BOARD_PER_GROUP,
        )
    return await service.list(
        statuses=status_,
        bucket=bucket,
        customer_id=customer_id,
        shipment_id=shipment_id,
        q=q,
        cursor=cursor,
        limit=limit,
    )


@invoices_router.post(
    "",
    response_model=InvoiceDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INV-01", "INV-02"),
)
async def create_invoice(
    body: InvoiceCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: ReceivablesService = Depends(get_receivables_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> InvoiceDetail:
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create(body),
        model=InvoiceDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.get(
    "/{invoice_id}",
    response_model=InvoiceDetail,
    dependencies=STATUS_READ,
    openapi_extra=screens("INV-01", "INV-02"),
)
async def get_invoice(
    invoice_id: uuid.UUID,
    response: Response,
    service: ReceivablesService = Depends(get_receivables_service),
) -> InvoiceDetail:
    result = await service.get(invoice_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.patch(
    "/{invoice_id}",
    response_model=InvoiceDetail,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INV-02"),
)
async def update_invoice(
    invoice_id: uuid.UUID,
    body: InvoiceUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: InvoiceLifecycleService = Depends(get_invoice_lifecycle_service),
) -> InvoiceDetail:
    """Edit a draft invoice. Issued invoices are locked; correct them with a note."""
    result = await service.update(invoice_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.post(
    "/{invoice_id}/finalize",
    response_model=InvoiceDetail,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INV-02"),
)
async def finalize_invoice(
    invoice_id: uuid.UUID,
    response: Response,
    body: InvoiceFinalize | None = None,
    if_match: IfMatch = None,
    service: InvoiceLifecycleService = Depends(get_invoice_lifecycle_service),
) -> InvoiceDetail:
    """Number and lock a draft; it becomes a receivable and collections start."""
    result = await service.finalize(
        invoice_id, body or InvoiceFinalize(), expected_version=parse_if_match(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.post(
    "/{invoice_id}/transitions",
    response_model=InvoiceDetail,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INV-02"),
)
async def transition_invoice(
    invoice_id: uuid.UUID,
    body: InvoiceTransitionRequest,
    response: Response,
    if_match: IfMatch = None,
    service: InvoiceLifecycleService = Depends(get_invoice_lifecycle_service),
) -> InvoiceDetail:
    """Cancel an invoice with a reason (nothing matched to it, no live notes)."""
    result = await service.transition(invoice_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.get(
    "/{invoice_id}/notes",
    response_model=Page[InvoiceNoteRead],
    dependencies=FINANCE_READ,
    openapi_extra=screens("INV-03"),
)
async def list_invoice_notes(
    invoice_id: uuid.UUID,
    cursor: str | None = None,
    limit: Limit = None,
    service: InvoiceLifecycleService = Depends(get_invoice_lifecycle_service),
) -> Page[InvoiceNoteRead]:
    return await service.list_notes(invoice_id, cursor=cursor, limit=limit)


@invoices_router.post(
    "/{invoice_id}/notes",
    response_model=InvoiceNoteRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INV-03"),
)
async def create_invoice_note(
    invoice_id: uuid.UUID,
    body: InvoiceNoteCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: InvoiceLifecycleService = Depends(get_invoice_lifecycle_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> InvoiceNoteRead:
    """Issue a credit or debit note; the invoice's balance moves by exactly its amount."""
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.create_note(invoice_id, body),
        model=InvoiceNoteRead,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.patch(
    "/{invoice_id}/notes/{note_id}",
    response_model=InvoiceNoteRead,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INV-03"),
)
async def update_invoice_note(
    invoice_id: uuid.UUID,
    note_id: uuid.UUID,
    body: InvoiceNoteUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: InvoiceLifecycleService = Depends(get_invoice_lifecycle_service),
) -> InvoiceNoteRead:
    """Change a note's amount, tax part, reason or date, or cancel it with a reason."""
    result = await service.update_note(
        invoice_id, note_id, body, expected_version=parse_if_match(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@invoices_router.post(
    "/{invoice_id}/reminders",
    response_model=ReminderOutcome,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("REM-01"),
)
async def draft_reminder(
    invoice_id: uuid.UUID, service: CollectionsService = Depends(get_collections_service)
) -> ReminderOutcome:
    """Draft the next payment reminder now; it lands in Approvals like every message."""
    return await service.draft_reminder(invoice_id)


# ---------------------------------------------------------------- payments


@payments_router.get(
    "",
    response_model=Page[PaymentRead],
    dependencies=FINANCE_READ,
    openapi_extra=screens("RCP-01", "RCP-02"),
)
async def list_payments(
    status_: Annotated[list[PaymentStatus] | None, Query(alias="status")] = None,
    payer_party_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Limit = None,
    service: PaymentService = Depends(get_payment_service),
) -> Page[PaymentRead]:
    return await service.list(
        statuses=status_, payer_party_id=payer_party_id, cursor=cursor, limit=limit
    )


@payments_router.post(
    "",
    response_model=PaymentDetail,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("RCP-01", "RCP-02"),
)
async def record_payment(
    body: PaymentCreate,
    request: Request,
    response: Response,
    idempotency_key: IdemKey = None,
    service: PaymentService = Depends(get_payment_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
) -> PaymentDetail:
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=body,
        status=status.HTTP_201_CREATED,
        call=lambda: service.record(body),
        model=PaymentDetail,
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


@payments_router.post(
    "/statements",
    response_model=StatementImportResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("RCP-02"),
)
async def import_statement(
    file: Annotated[UploadFile, File()],
    currency: Annotated[CurrencyCode | None, Form()] = None,
    # --- #266 statement column rules
    bank_account_id: Annotated[uuid.UUID | None, Form()] = None,
    # --- end #266
    service: PaymentService = Depends(get_payment_service),
) -> StatementImportResult:
    """A bank statement (CSV, MT940 or CAMT.053): each credit becomes a payment to match; lines
    already recorded are skipped. `currency` is used when a CSV has no currency column. The file
    and every line are also kept as a bank statement (`statement_id`); the same file again
    returns its statement with `already_imported`. With `bank_account_id` (or when the statement
    names one of our accounts) a CSV is read by that account's saved column rule (#266): 422
    `statement_rule_columns` lists the columns the file lacks; without a rule the header is
    guessed as before."""
    data = await read_capped(file, get_settings().statement_max_bytes)
    return await service.import_statement(
        data,
        default_currency=currency,
        filename=file.filename,
        bank_account_id=bank_account_id,  # --- #266 statement column rules
    )


@payments_router.get(
    "/{payment_id}",
    response_model=PaymentDetail,
    dependencies=FINANCE_READ,
    openapi_extra=screens("RCP-01", "RCP-02"),
)
async def get_payment(
    payment_id: uuid.UUID,
    response: Response,
    service: PaymentService = Depends(get_payment_service),
) -> PaymentDetail:
    result = await service.get(payment_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@payments_router.get(
    "/{payment_id}/suggestions",
    response_model=SuggestionList,
    dependencies=FINANCE_READ,
    openapi_extra=screens("RCP-03"),
)
async def payment_suggestions(
    payment_id: uuid.UUID, service: PaymentService = Depends(get_payment_service)
) -> SuggestionList:
    return await service.suggestions(payment_id)


@payments_router.post(
    "/{payment_id}/allocate",
    response_model=AllocateResult,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("RCP-03"),
)
async def allocate_payment(
    payment_id: uuid.UUID,
    body: AllocateRequest,
    response: Response,
    if_match: IfMatch = None,
    service: PaymentService = Depends(get_payment_service),
) -> AllocateResult:
    """A person confirms which invoices this payment settles (usually a suggestion's lines)."""
    result = await service.allocate(payment_id, body, expected_version=_optional_version(if_match))
    response.headers["ETag"] = etag_for(result.payment.version)
    return result


@payments_router.delete(
    "/{payment_id}/allocations/{allocation_id}",
    response_model=PaymentDetail,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("RCP-03"),
)
async def undo_allocation(
    payment_id: uuid.UUID,
    allocation_id: uuid.UUID,
    response: Response,
    reason: Reason = None,
    if_match: IfMatch = None,
    service: PaymentService = Depends(get_payment_service),
) -> PaymentDetail:
    """Undo a match (If-Match: the payment's ETag). It stays in the history as reversed."""
    result = await service.undo_allocation(
        payment_id, allocation_id, expected_version=parse_if_match(if_match), reason=reason
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


# ---------------------------------------------------------------- FX rates


@fx_router.get(
    "", response_model=Page[FxRateRead], dependencies=FINANCE_READ, openapi_extra=screens("FX-01")
)
async def list_fx_rates(
    base: CurrencyCode | None = None,
    quote: CurrencyCode | None = None,
    include_archived: bool = False,
    cursor: str | None = None,
    limit: Limit = None,
    current: CurrentUser = Depends(get_current_user),
    service: PaymentService = Depends(get_payment_service),
) -> Page[FxRateRead]:
    ensure_can_see_archived(current.permissions, include_archived)
    return await service.list_rates(
        base=base, quote=quote, cursor=cursor, limit=limit, include_archived=include_archived
    )


@fx_router.post(
    "",
    response_model=FxRateRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("FX-01"),
)
async def record_fx_rate(
    body: FxRateCreate, service: PaymentService = Depends(get_payment_service)
) -> FxRateRead:
    """Record (or correct) the rate for a currency pair, day and source."""
    return await service.create_rate(body)


@fx_router.patch(
    "/{fx_rate_id}",
    response_model=FxRateRead,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("FX-01"),
)
async def update_fx_rate(
    fx_rate_id: uuid.UUID,
    body: FxRateUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: PaymentService = Depends(get_payment_service),
) -> FxRateRead:
    """Correct a rate. Refused while a payment match used it (undo the match first)."""
    result = await service.update_rate(fx_rate_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


@fx_router.delete(
    "/{fx_rate_id}",
    response_model=FxRateRead,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("FX-01"),
)
async def archive_fx_rate(
    fx_rate_id: uuid.UUID,
    response: Response,
    if_match: IfMatch = None,
    service: PaymentService = Depends(get_payment_service),
) -> FxRateRead:
    """Archive a rate (records are never deleted). Refused while a payment match used it."""
    result = await service.archive_rate(fx_rate_id, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


# ---------------------------------------------------------------- reminders (REM-01)


@reminders_router.get(
    "",
    response_model=Page[ReminderListItem],
    dependencies=STATUS_READ,
    openapi_extra=screens("REM-01"),
)
async def list_reminders(
    state: ReminderState | None = None,
    customer_id: uuid.UUID | None = None,
    due_within_days: Annotated[int, Query(ge=0, le=60)] = 7,
    cursor: str | None = None,
    limit: Limit = None,
    service: CollectionsService = Depends(get_collections_service),
) -> Page[ReminderListItem]:
    """Overdue invoices and those due within `due_within_days`, most overdue first, with the
    reminders drafted so far and the next one's tone."""
    return await service.due_list(
        state=state,
        customer_id=customer_id,
        due_within_days=due_within_days,
        cursor=cursor,
        limit=limit,
    )


# ---------------------------------------------------------------- realisation


@realisation_router.get(
    "",
    response_model=Page[RealisationRead],
    dependencies=STATUS_READ,
    openapi_extra=screens("RLS-01", "RLS-04"),
)
async def list_realisations(
    status_: Annotated[list[RealisationStatus] | None, Query(alias="status")] = None,
    stage: Annotated[str | None, Query(pattern=r"^[a-z][a-z0-9_]{1,47}$")] = None,
    invoice_id: uuid.UUID | None = None,
    shipment_id: uuid.UUID | None = None,
    realisation_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Limit = None,
    service: RealisationService = Depends(get_realisation_service),
) -> Page[RealisationRead]:
    return await service.list(
        statuses=status_,
        stage=stage,
        invoice_id=invoice_id,
        shipment_id=shipment_id,
        realisation_id=realisation_id,
        cursor=cursor,
        limit=limit,
    )


@realisation_router.post(
    "/{realisation_id}/stages",
    response_model=RealisationRead,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("RLS-01", "RLS-04"),
)
async def record_realisation_stage(
    realisation_id: uuid.UUID,
    body: StageRecord,
    response: Response,
    if_match: IfMatch = None,
    service: RealisationService = Depends(get_realisation_service),
) -> RealisationRead:
    """Record the next step (e.g. FIRA received, e-BRC filed). EximFlow never files anything."""
    result = await service.record_stage(
        realisation_id, body, expected_version=_optional_version(if_match)
    )
    response.headers["ETag"] = etag_for(result.version)
    return result


# ---------------------------------------------------------------- incentives


@incentives_router.get(
    "",
    response_model=Page[IncentiveRead],
    dependencies=STATUS_READ,
    openapi_extra=screens("INC-01", "INC-02"),
)
async def list_incentives(
    status_: Annotated[list[IncentiveStatus] | None, Query(alias="status")] = None,
    programme: Annotated[str | None, Query(max_length=48)] = None,
    shipment_id: uuid.UUID | None = None,
    due_before: Annotated[
        date | None, Query(description="Claims whose deadline is on or before this date.")
    ] = None,
    cursor: str | None = None,
    limit: Limit = None,
    service: IncentiveService = Depends(get_incentive_service),
) -> Page[IncentiveRead]:
    return await service.list(
        statuses=status_,
        programme=programme,
        shipment_id=shipment_id,
        due_before=due_before,
        cursor=cursor,
        limit=limit,
    )


@incentives_router.post(
    "",
    response_model=IncentiveRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INC-01", "INC-02"),
)
async def create_incentive(
    body: IncentiveCreate,
    response: Response,
    service: IncentiveService = Depends(get_incentive_service),
) -> IncentiveRead:
    result = await service.create(body)
    response.headers["ETag"] = etag_for(result.version)
    return result


@incentives_router.get(
    "/{incentive_id}",
    response_model=IncentiveRead,
    dependencies=STATUS_READ,
    openapi_extra=screens("INC-01", "INC-02"),
)
async def get_incentive(
    incentive_id: uuid.UUID,
    response: Response,
    service: IncentiveService = Depends(get_incentive_service),
) -> IncentiveRead:
    result = await service.get(incentive_id)
    response.headers["ETag"] = etag_for(result.version)
    return result


@incentives_router.patch(
    "/{incentive_id}",
    response_model=IncentiveRead,
    dependencies=FINANCE_WRITE,
    openapi_extra=screens("INC-01", "INC-02"),
)
async def update_incentive(
    incentive_id: uuid.UUID,
    body: IncentiveUpdate,
    response: Response,
    if_match: IfMatch = None,
    service: IncentiveService = Depends(get_incentive_service),
) -> IncentiveRead:
    result = await service.update(incentive_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(result.version)
    return result


routers = (
    payments_router,
    invoices_router,
    realisation_router,
    incentives_router,
    fx_router,
    reminders_router,
)


# Where app/api/v1/router.py includes this module's routers (#799).
EXTRA_ROUTERS: Final[tuple[tuple[int, APIRouter], ...]] = (
    (770, payments_router),
    (780, invoices_router),
    (790, realisation_router),
    (800, incentives_router),
    (810, fx_router),
    (820, reminders_router),
)
