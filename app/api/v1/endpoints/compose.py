"""Document drafting endpoints — thin (ADRs 0052, 0053).

Generating needs `documents:write`; reading generated documents and previews need `trade:read`.
HTML responses carry a strict Content-Security-Policy: rendered documents hold customer data and
must never run script or load anything.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import HTMLResponse

from app.api.deps import (
    get_compose_service,
    get_document_reissue_service,
    get_idempotency_service,
    require,
)
from app.api.screens import screens
from app.core import copy
from app.core.compose_constants import ComposeDocType, ExportFormat
from app.core.exceptions import UnprocessableError
from app.core.http import etag_for
from app.core.permissions import Permission
from app.schemas.compose import (
    GeneratedDocumentPage,
    GeneratedDocumentRead,
    GenerateRequest,
    ReissueRead,
    ReissueRequest,
)
from app.services.compose_service import ComposeService
from app.services.document_reissue_service import DocumentReissueService
from app.services.idempotency_service import IdempotencyService

router = APIRouter(tags=["document drafting"])

READ = [Depends(require(Permission.TRADE_READ))]
WRITE = [Depends(require(Permission.DOCUMENTS_WRITE))]
HTML_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def html_response(body: str) -> HTMLResponse:
    return HTMLResponse(body, headers=HTML_HEADERS)


@router.post(
    "/documents/generate",
    response_model=GeneratedDocumentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    openapi_extra=screens("DOC-03"),
)
async def generate_document(
    data: GenerateRequest, service: ComposeService = Depends(get_compose_service)
) -> GeneratedDocumentRead:
    """Draft a document from master data, check it, and propose it for finalizing."""
    _not_the_letter(data)  # --- #291
    return await service.generate(data)


@router.post(
    "/documents/generate/preview",
    response_class=HTMLResponse,
    dependencies=READ,
    responses={200: {"content": {"text/html": {}, "application/pdf": {}}}},
    openapi_extra=screens("DOC-04", "PI-02", "PO-03", "QUO-04"),
)
async def preview_document(
    request: Request, data: GenerateRequest, service: ComposeService = Depends(get_compose_service)
) -> Response:
    """Preview HTML, or PDF when explicitly requested, without numbering or storing a draft."""
    _not_the_letter(data)  # --- #291
    if request.headers.get("accept", "").strip().lower() == "application/pdf":
        return Response(
            content=await service.preview_pdf(data),
            media_type="application/pdf",
            headers={
                "Content-Disposition": 'attachment; filename="preview.pdf"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return html_response(await service.preview(data))


@router.get(
    "/generated-documents",
    response_model=GeneratedDocumentPage,
    dependencies=READ,
    openapi_extra=screens("DOC-03"),
)
async def list_generated_documents(
    shipment_id: uuid.UUID | None = None,
    sales_order_id: uuid.UUID | None = None,
    quotation_id: uuid.UUID | None = None,
    purchase_order_id: uuid.UUID | None = None,
    inspection_id: Annotated[
        uuid.UUID | None, Query(description="Certificates of analysis of one quality check.")
    ] = None,
    type: ComposeDocType | None = None,
    out_of_date: Annotated[
        bool | None,
        Query(description="Only documents whose source data changed since (true) or not (false)."),
    ] = None,  # --- #649
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: ComposeService = Depends(get_compose_service),
) -> GeneratedDocumentPage:
    return await service.search(
        shipment_id=shipment_id,
        sales_order_id=sales_order_id,
        quotation_id=quotation_id,
        purchase_order_id=purchase_order_id,
        inspection_id=inspection_id,
        document_type_code=type,
        out_of_date=out_of_date,  # --- #649
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/generated-documents/{generated_document_id}",
    response_model=GeneratedDocumentRead,
    dependencies=READ,
    openapi_extra=screens("DOC-03"),
)
async def get_generated_document(
    generated_document_id: uuid.UUID,
    response: Response,  # --- #681 reissue
    service: ComposeService = Depends(get_compose_service),
) -> GeneratedDocumentRead:
    found = await service.get(generated_document_id)
    response.headers["ETag"] = etag_for(found.version)  # --- #681 reissue
    return found


@router.get(
    "/generated-documents/{generated_document_id}/html",
    response_class=HTMLResponse,
    dependencies=READ,
    responses={200: {"content": {"text/html": {}}}},
    openapi_extra=screens("DOC-04", "PI-02", "PO-03", "QUO-04"),
)
async def generated_document_html(
    generated_document_id: uuid.UUID, service: ComposeService = Depends(get_compose_service)
) -> HTMLResponse:
    return html_response(await service.html(generated_document_id))


@router.get(
    "/generated-documents/{generated_document_id}/export",
    dependencies=READ,
    response_class=Response,
    responses={200: {"content": {"application/octet-stream": {}}}},
    openapi_extra=screens("DOC-03"),
)
async def export_generated_document(
    generated_document_id: uuid.UUID,
    format: ExportFormat,
    service: ComposeService = Depends(get_compose_service),
) -> Response:
    """Word or Excel copy of an invoice or packing list, from the same data as the PDF."""
    export = await service.export(generated_document_id, format)
    return Response(
        content=export.data,
        media_type=export.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{export.filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- #291 rrq letter: drafted only through its own route, which checks the request and keeps
# `letter_document_id` (`finance:write`, a draft request).
def _not_the_letter(data: GenerateRequest) -> None:
    if data.type is ComposeDocType.REALISATION_REQUEST:
        raise UnprocessableError(
            copy.REALISATION_REQUESTS["letter_use_letter_route"],
            details={"code": "use_letter_endpoint"},
        )


# --- end #291 rrq letter


# --- #681 reissue (ADR 0711)
@router.post(
    "/generated-documents/{generated_document_id}/reissue",
    response_model=ReissueRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    operation_id="reissue_generated_document",
    summary="Reissue an out-of-date document from today's master data",
    description=(
        "Drafts the document again in the same lineage (a `proposed` new version that goes through"
        " the normal check and finalise). Overrides are not carried over; `dropped_overrides`"
        " lists their paths. Needs `If-Match` with the document's `version`. 409"
        " `document_not_issued` or `document_superseded`; 422 `reissue_not_supported`."
    ),
    openapi_extra=screens("DOC-03"),
)
async def reissue_generated_document(
    generated_document_id: uuid.UUID,
    request: Request,
    response: Response,
    service: DocumentReissueService = Depends(get_document_reissue_service),
    idempotency: IdempotencyService = Depends(get_idempotency_service),
    body: ReissueRequest | None = None,
    if_match: Annotated[str | None, Header()] = None,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> ReissueRead:
    data = body or ReissueRequest()
    result = await idempotency.run(
        idempotency_key,
        method="POST",
        path=request.url.path,
        body=data,
        status=status.HTTP_201_CREATED,
        call=lambda: service.reissue_one(
            generated_document_id, if_match=if_match, doc_date=data.doc_date
        ),
        model=ReissueRead,
    )
    response.headers["ETag"] = etag_for(result.generated_document.version)
    return result


# --- end #681 reissue


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 270
