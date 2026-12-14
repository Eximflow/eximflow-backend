"""Documents, pages, the type catalogue, the canonical field registry and the Document review
screen's fields, evidence and corrections."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core.document_constants import (
    UPLOAD_SOURCES,
    DocumentCategory,
    DocumentSource,
    DocumentStatus,
    EvidenceSource,
    FieldDataType,
    FieldGroup,
    FieldStatus,
    RenderStatus,
)
from app.schemas.common import StrictModel


def _upper(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


TypeCode = Annotated[
    str, BeforeValidator(_upper), StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")
]
FieldKey = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$", max_length=80)
]
Confidence = Annotated[Decimal, Field(ge=0, le=1, max_digits=5, decimal_places=4)]

# ---------------------------------------------------------------- catalogue and registry


class DocumentTypeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    category: DocumentCategory
    default_issuer_role: str | None
    we_generate: bool
    directions: list[str]
    expected_fields: list[str]
    pack_code: str
    description: str | None


class CanonicalFieldRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    label: str
    data_type: FieldDataType
    normalizer: str | None
    master_source: str | None
    field_group: FieldGroup
    is_row_field: bool
    is_high_stakes: bool
    is_sensitive: bool


class FieldRef(BaseModel):
    key: str
    label: str


# ---------------------------------------------------------------- upload


class DocumentUploadMeta(StrictModel):
    """The form fields sent with an upload."""

    document_type_code: TypeCode | None = None  # None: OTHER, or the replaced document's type
    source: DocumentSource = DocumentSource.RECEIVED
    shipment_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    purchase_order_id: uuid.UUID | None = None
    # Upload a new version of this document (it keeps its shipment/order and type).
    replaces_document_id: uuid.UUID | None = None
    doc_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = (
        None
    )
    issued_on: date | None = None
    received_via_message_id: uuid.UUID | None = None

    @field_validator("source")
    @classmethod
    def _uploadable(cls, v: DocumentSource) -> DocumentSource:
        if v not in UPLOAD_SOURCES:
            raise ValueError("Uploads are either received or manual.")
        return v


@dataclass(frozen=True, slots=True)
class GeneratedFile:
    """A file EximFlow drafted (ADR 0052): exactly one of shipment / sales order is the subject."""

    document_type_code: str
    data: bytes
    mime_type: str
    filename: str
    doc_number: str
    shipment_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    # One subject can hold several documents of a type (a VGM declaration per container, ADR
    # 0091): `own_lineage` keeps this one apart from the subject's other documents of the type. It
    # becomes a new version of `lineage_document_id`'s lineage, or starts a new lineage.
    own_lineage: bool = False
    lineage_document_id: uuid.UUID | None = None
    # A quotation or a supplier purchase order (ADR 0089).
    quotation_id: uuid.UUID | None = None
    purchase_order_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class UploadedFile:
    filename: str | None
    content_type: str | None
    data: bytes


# ---------------------------------------------------------------- documents


class DocumentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    lineage_id: uuid.UUID
    version: int
    is_current: bool
    supersedes_id: uuid.UUID | None
    document_type_code: str
    source: DocumentSource
    status: DocumentStatus
    shipment_id: uuid.UUID | None
    sales_order_id: uuid.UUID | None
    purchase_order_id: uuid.UUID | None
    quotation_id: uuid.UUID | None = None
    doc_number: str | None
    issued_on: date | None
    received_at: datetime | None
    received_via_message_id: uuid.UUID | None
    sha256: str
    mime_type: str
    size_bytes: int
    original_filename: str
    page_count: int | None
    has_text_layer: bool | None
    render_status: RenderStatus
    render_error: str | None
    rendered_at: datetime | None
    created_at: datetime
    updated_at: datetime
    created_by: uuid.UUID | None
    # Documents as records (ADR 0094/0095).
    issuer_party_id: uuid.UUID | None = None
    issuer_name: str | None = None
    # ETag of `PATCH /documents/{id}` (the lineage's `version` numbers the versions).
    row_version: int = 1
    archived_at: datetime | None = None
    # Finalised: read-only; `POST /documents/{id}/revise` makes the next version.
    locked_at: datetime | None = None
    locked_by: uuid.UUID | None = None
    revision_reason: str | None = None
    # --- #331 signing (ADR 0362): this version's file carries a digital signature.
    signed: bool = False


class DocumentUpdate(StrictModel):
    """Metadata a person may change on a document (DOC-02, DOC-05). Only the fields sent change;
    send `null` to clear one. Type and links belong to the whole document (every version)."""

    document_type_code: Annotated[
        str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=32)
    ] = "OTHER"
    doc_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] | None = (
        None
    )
    issued_on: date | None = None
    issuer_party_id: uuid.UUID | None = None
    issuer_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] | None = (
        None
    )
    shipment_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    purchase_order_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _something(self) -> DocumentUpdate:
        if not self.model_fields_set:
            raise ValueError("Send at least one field to change.")
        return self


class DocumentUploadResult(BaseModel):
    document: DocumentRead
    created: bool  # False: the same file was already here, nothing new was stored


class DocumentPageRead(BaseModel):
    page_number: int
    width_px: int
    height_px: int
    has_text_layer: bool
    image_url: str  # Authenticated API path or opt-in short-lived signed URL.


class DocumentVersionRef(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version: int
    is_current: bool
    original_filename: str
    sha256: str
    created_at: datetime
    created_by: uuid.UUID | None
    locked_at: datetime | None = None
    revision_reason: str | None = None


class DocumentDetail(DocumentRead):
    current_version_id: uuid.UUID | None
    versions: list[DocumentVersionRef]
    pages: list[DocumentPageRead]


class SignedUrlRead(BaseModel):
    url: str
    expires_at: datetime


# ---------------------------------------------------------------- fields and evidence


class BoxRead(BaseModel):
    """Normalised to the page image: 0..1, origin top-left."""

    x0: float
    y0: float
    x1: float
    y1: float


class EvidenceRead(BaseModel):
    page_number: int
    bbox: BoxRead | None  # None: the quote wasn't found on the page, so nothing is boxed
    boxes: list[BoxRead]
    quote: str
    source: EvidenceSource
    reader_model: str | None


class FieldRead(BaseModel):
    id: uuid.UUID
    key: str
    label: str
    data_type: FieldDataType
    field_group: FieldGroup
    row_index: int | None
    value: str | None
    normalized: JsonValue
    status: FieldStatus
    confidence: float | None
    is_high_stakes: bool
    model: str | None
    prompt_version: str | None
    ai_run_id: uuid.UUID | None
    version: int
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    evidence: list[EvidenceRead]


class FieldGroupRead(BaseModel):
    group: FieldGroup
    label: str
    lowest_confidence: float | None
    fields: list[FieldRead]


class FieldSummary(BaseModel):
    total: int
    auto_accepted: int
    needs_review: int
    confirmed: int
    corrected: int
    lowest_confidence: float | None
    lowest_confidence_field: str | None


class DocumentFieldsRead(BaseModel):
    document_id: uuid.UUID
    document_type_code: str
    summary: FieldSummary
    groups: list[FieldGroupRead]
    # Fields this document type usually carries that nothing was read for ("Not stated").
    missing: list[FieldRef]


class FieldCorrectionIn(StrictModel):
    value: Annotated[str, StringConstraints(max_length=5000)] | None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None


# ---------------------------------------------------------------- extraction (internal)


class ExtractedEvidenceIn(StrictModel):
    page_number: Annotated[int, Field(ge=1)]
    quote: Annotated[str, StringConstraints(min_length=1, max_length=5000)]
    source: EvidenceSource
    reader_model: Annotated[str, StringConstraints(max_length=100)] | None = None


class ExtractedFieldIn(StrictModel):
    """One value an AI reader produced. Hard rule 5: confidence, model, prompt version and at
    least one quoted span are required; boxes are computed here, never taken from the model."""

    field_key: FieldKey
    row_index: Annotated[int, Field(ge=0)] | None = None
    value: Annotated[str, StringConstraints(min_length=1, max_length=5000)]
    normalized: JsonValue = None  # computed from the registry's normaliser when not given
    confidence: Confidence
    model: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    prompt_version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    ai_run_id: uuid.UUID | None = None
    evidence: Annotated[list[ExtractedEvidenceIn], Field(min_length=1, max_length=20)]
    validators_passed: bool | None = None
    # From calibration (app.ai.confidence.ThresholdTable). None: never auto-accept.
    auto_accept_threshold: Confidence | None = None


class ExtractionWriteResult(BaseModel):
    written: int
    auto_accepted: int
    needs_review: int
    # Keys a person already confirmed or corrected; AI never overwrites them.
    skipped: list[str]
    unboxed_evidence: int  # quotes not found on their page


class DocumentReview(StrictModel):
    """A person's review of a document's paperwork status (ADR 0041). Approving marks it ready
    for the shipment's required documents; rejecting sends it back (a new version is needed)."""

    decision: Literal["approve", "reject"]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] | None = None
