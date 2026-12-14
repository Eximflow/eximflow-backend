"""Document endpoints — thin: validate input, call the service, return the schema.

Uploads are multipart and content-addressed (the same file is stored once); field reviews take
`If-Match` with the field's ETag. Reads need `trade:read`, writes `documents:write`.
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
    Path,
    Query,
    Response,
    UploadFile,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from app.api.deps import (
    get_document_field_service,
    get_document_record_service,
    get_document_service,
    require,
)
from app.api.screens import screens
from app.api.uploads import read_capped
from app.core.config import get_settings
from app.core.document_constants import DocumentSource, DocumentStatus
from app.core.http import etag_for, parse_if_match
from app.core.permissions import Permission
from app.core.subjects import SubjectType
from app.schemas.document import (
    CanonicalFieldRead,
    DocumentDetail,
    DocumentFieldsRead,
    DocumentRead,
    DocumentReview,
    DocumentTypeRead,
    DocumentUpdate,
    DocumentUploadMeta,
    FieldCorrectionIn,
    FieldRead,
    SignedUrlRead,
    UploadedFile,
)
from app.schemas.pagination import Page
from app.services.document_field_service import DocumentFieldService
from app.services.document_record_service import DocumentRecordService
from app.services.document_service import DocumentService

router = APIRouter(prefix="/documents", tags=["documents"])
registry_router = APIRouter(tags=["documents"])

READ = [Depends(require(Permission.TRADE_READ))]
WRITE = [Depends(require(Permission.DOCUMENTS_WRITE))]

FieldKeyPath = Annotated[str, Path(max_length=80, pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")]
RowIndex = Annotated[int | None, Query(ge=0, le=10_000, description="Table row, for row fields")]

# ---------------------------------------------------------------- registry


@registry_router.get(
    "/document-types",
    response_model=list[DocumentTypeRead],
    dependencies=READ,
    openapi_extra=screens("DOC-02", "DOC-03"),
)
async def list_document_types(
    service: DocumentService = Depends(get_document_service),
) -> list[DocumentTypeRead]:
    return await service.list_types()


@registry_router.get(
    "/canonical-fields",
    response_model=list[CanonicalFieldRead],
    dependencies=READ,
    openapi_extra=screens("DOC-02", "DOC-03"),
)
async def list_canonical_fields(
    service: DocumentService = Depends(get_document_service),
) -> list[CanonicalFieldRead]:
    return await service.list_canonical_fields()


# ---------------------------------------------------------------- documents


@router.post(
    "",
    response_model=DocumentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=WRITE,
    responses={200: {"model": DocumentRead, "description": "The same file was already here"}},
    openapi_extra=screens("DOC-01", "DOC-02", "DOC-05", "PTY-03i", "W-07"),
)
async def upload_document(
    response: Response,
    file: Annotated[
        UploadFile, File(description="PDF, PNG, JPEG, TIFF, HEIC, DOCX, XLSX, MSG or EML")
    ],
    document_type_code: Annotated[str | None, Form(max_length=32)] = None,
    source: Annotated[DocumentSource, Form()] = DocumentSource.RECEIVED,
    shipment_id: Annotated[uuid.UUID | None, Form()] = None,
    sales_order_id: Annotated[uuid.UUID | None, Form()] = None,
    purchase_order_id: Annotated[uuid.UUID | None, Form()] = None,
    replaces_document_id: Annotated[uuid.UUID | None, Form()] = None,
    doc_number: Annotated[str | None, Form(max_length=100)] = None,
    issued_on: Annotated[date | None, Form()] = None,
    received_via_message_id: Annotated[uuid.UUID | None, Form()] = None,
    subject_type: Annotated[
        SubjectType | None,
        Form(description="Attach to any record (party, product, LC, invoice...) with subject_id"),
    ] = None,
    subject_id: Annotated[uuid.UUID | None, Form()] = None,
    service: DocumentRecordService = Depends(get_document_record_service),
) -> DocumentRead:
    try:
        meta = DocumentUploadMeta(
            document_type_code=document_type_code or None,
            source=source,
            shipment_id=shipment_id,
            sales_order_id=sales_order_id,
            purchase_order_id=purchase_order_id,
            replaces_document_id=replaces_document_id,
            doc_number=doc_number or None,
            issued_on=issued_on,
            received_via_message_id=received_via_message_id,
        )
    except ValidationError as exc:
        raise RequestValidationError(
            [{**e, "loc": ("body", *e["loc"])} for e in exc.errors(include_url=False)]
        ) from None
    data = await read_capped(file, get_settings().document_max_bytes)
    result = await service.upload(
        meta,
        UploadedFile(file.filename, file.content_type, data),
        subject_type=subject_type,
        subject_id=subject_id,
    )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return result.document


@router.get(
    "",
    response_model=Page[DocumentRead],
    dependencies=READ,
    openapi_extra=screens("DOC-01", "DOC-02", "DOC-05"),
)
async def list_documents(
    shipment_id: uuid.UUID | None = None,
    sales_order_id: uuid.UUID | None = None,
    purchase_order_id: uuid.UUID | None = None,
    document_type_code: Annotated[str | None, Query(max_length=32)] = None,
    status_: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    include_superseded: bool = False,
    include_archived: Annotated[
        bool, Query(description="Archived documents too (owners and admins)")
    ] = False,
    cursor: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
    service: DocumentRecordService = Depends(get_document_record_service),
) -> Page[DocumentRead]:
    return await service.list(
        shipment_id=shipment_id,
        sales_order_id=sales_order_id,
        purchase_order_id=purchase_order_id,
        document_type_code=document_type_code.upper() if document_type_code else None,
        status=status_,
        include_superseded=include_superseded,
        include_archived=include_archived,
        cursor=cursor,
        limit=limit,
    )


@router.get(
    "/{document_id}",
    response_model=DocumentDetail,
    dependencies=READ,
    openapi_extra=screens("DOC-01", "DOC-02", "DOC-05"),
)
async def get_document(
    document_id: uuid.UUID,
    response: Response,
    signed_pages: Annotated[
        bool,
        Query(description="Return short-lived signed page image URLs instead of API paths."),
    ] = False,
    service: DocumentService = Depends(get_document_service),
) -> DocumentDetail:
    document = await service.get(document_id, signed_pages=signed_pages)
    if signed_pages:
        response.headers["Cache-Control"] = "no-store"
    response.headers["ETag"] = etag_for(document.row_version)
    return document


@router.patch(
    "/{document_id}",
    response_model=DocumentRead,
    dependencies=WRITE,
    openapi_extra=screens("DOC-02", "DOC-05"),
)
async def update_document(
    document_id: uuid.UUID,
    body: DocumentUpdate,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
    service: DocumentRecordService = Depends(get_document_record_service),
) -> DocumentRead:
    """Change a document's type, number, date, issuer or the shipment / order it belongs to.
    Type and links apply to every version; finalised documents are read-only (409)."""
    document = await service.update(document_id, body, expected_version=parse_if_match(if_match))
    response.headers["ETag"] = etag_for(document.row_version)
    return document


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    dependencies=WRITE,
    openapi_extra=screens("DOC-02", "DOC-05"),
)
async def archive_document(
    document_id: uuid.UUID,
    service: DocumentRecordService = Depends(get_document_record_service),
) -> Response:
    """Archive the document (every version). Refused while a waiting message sends it, or once
    it is finalised (revise it instead)."""
    await service.archive(document_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{document_id}/download",
    response_model=SignedUrlRead,
    dependencies=READ,
    openapi_extra=screens("DOC-01", "DOC-02", "DOC-05"),
)
async def download_document(
    document_id: uuid.UUID,
    response: Response,
    service: DocumentService = Depends(get_document_service),
) -> SignedUrlRead:
    response.headers["Cache-Control"] = "no-store"
    return await service.download_url(document_id)


@router.get(
    "/{document_id}/pages/{page_number}.png",
    response_class=RedirectResponse,
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    dependencies=READ,
    responses={307: {"description": "Redirect to a short-lived signed URL of the page image"}},
    openapi_extra=screens("DOC-01", "DOC-02", "DOC-05"),
)
async def get_page_image(
    document_id: uuid.UUID,
    page_number: Annotated[int, Path(ge=1, le=100_000)],
    service: DocumentService = Depends(get_document_service),
) -> RedirectResponse:
    signed = await service.page_image_url(document_id, page_number)
    return RedirectResponse(
        signed.url,
        status_code=status.HTTP_307_TEMPORARY_REDIRECT,
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/{document_id}/render",
    response_model=DocumentRead,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=WRITE,
    openapi_extra=screens("DOC-01", "DOC-02", "DOC-05"),
)
async def render_document(
    document_id: uuid.UUID, service: DocumentService = Depends(get_document_service)
) -> DocumentRead:
    return await service.request_render(document_id)


@router.post(
    "/{document_id}/review",
    response_model=DocumentRead,
    dependencies=WRITE,
    openapi_extra=screens("DOC-05"),
)
async def review_document(
    document_id: uuid.UUID,
    body: DocumentReview,
    service: DocumentService = Depends(get_document_service),
) -> DocumentRead:
    """Approve the document or send it back; a shipment's required documents follow."""
    return await service.review(document_id, body)


# ---------------------------------------------------------------- fields (Document review)


@router.get(
    "/{document_id}/fields",
    response_model=DocumentFieldsRead,
    dependencies=READ,
    openapi_extra=screens("DOC-05"),
)
async def get_document_fields(
    document_id: uuid.UUID, service: DocumentFieldService = Depends(get_document_field_service)
) -> DocumentFieldsRead:
    return await service.get_fields(document_id)


@router.patch(
    "/{document_id}/fields/{field_key}",
    response_model=FieldRead,
    dependencies=WRITE,
    openapi_extra=screens("DOC-05"),
)
async def correct_document_field(
    document_id: uuid.UUID,
    field_key: FieldKeyPath,
    body: FieldCorrectionIn,
    response: Response,
    row_index: RowIndex = None,
    if_match: Annotated[str | None, Header()] = None,
    service: DocumentFieldService = Depends(get_document_field_service),
) -> FieldRead:
    """Correct a value. `If-Match` is required when the field already has a value; a value the
    AI didn't find can be added without it."""
    expected = parse_if_match(if_match) if if_match is not None else None
    field = await service.correct(
        document_id, field_key, row_index, body, expected_version=expected
    )
    response.headers["ETag"] = etag_for(field.version)
    return field


@router.post(
    "/{document_id}/fields/{field_key}/confirm",
    response_model=FieldRead,
    dependencies=WRITE,
    openapi_extra=screens("DOC-05"),
)
async def confirm_document_field(
    document_id: uuid.UUID,
    field_key: FieldKeyPath,
    response: Response,
    row_index: RowIndex = None,
    if_match: Annotated[str | None, Header()] = None,
    service: DocumentFieldService = Depends(get_document_field_service),
) -> FieldRead:
    field = await service.confirm(
        document_id, field_key, row_index, expected_version=parse_if_match(if_match)
    )
    response.headers["ETag"] = etag_for(field.version)
    return field


# Where app/api/v1/router.py includes this module's routers (#799).
ROUTER_ORDER: Final[int] = 290
EXTRA_ROUTERS: Final[tuple[tuple[int, APIRouter], ...]] = ((260, registry_router),)
