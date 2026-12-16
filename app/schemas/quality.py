"""Product quality API schemas (ADRs 0133-0135): specifications (PRD-03e, PRD-06), certificates
and SDS (PRD-03f), approved suppliers (PRD-03g), inspections and certificates of analysis (QC-01,
QC-02)."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    model_validator,
)

from app.core.quality_constants import (
    CertificateStatus,
    CertificateType,
    Disposition,
    InspectionOutcome,
    InspectionStatus,
    InspectionType,
    ParameterKind,
    ResultOutcome,
    ResultSource,
    ResultsSource,
    SpecStatus,
    SupplierApproval,
)
from app.schemas.common import (
    CurrencyCode,
    Decimal4,
    DecimalIn,
    PositiveMoney,
    StrictModel,
    UnitCode,
)
from app.schemas.pagination import Page


def _measure_out(value: Decimal) -> str:
    if value == value.to_integral_value():
        return format(value.quantize(Decimal(1)), "f")
    return format(value.normalize(), "f")


# Analytical values: exact, as strings, without trailing zeros ("99.5", "0.0005").
MeasureIn = Annotated[DecimalIn, Field(max_digits=24, decimal_places=10)]
MeasureOut = Annotated[Decimal, PlainSerializer(_measure_out, return_type=str, when_used="json")]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=4000)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
AnalysisUnit = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
_MARKET = re.compile(r"^[A-Z]{2,6}$")


def _market(value: object) -> object:
    if isinstance(value, str):
        value = value.strip().upper()
        if not _MARKET.match(value):
            raise ValueError("Use a country code (AE) or a region (EU, GCC, ASEAN, USMCA).")
    return value


Market = Annotated[str, BeforeValidator(_market)]
Language = Annotated[
    str,
    BeforeValidator(lambda v: v.strip().lower() if isinstance(v, str) else v),
    StringConstraints(pattern=r"^[a-z]{2}$"),
]

# ---------------------------------------------------------------- specifications


class SpecParameterIn(StrictModel):
    """One specification line (PRD-06)."""

    name: Label
    method: Label | None = None
    kind: ParameterKind = ParameterKind.NUMERIC
    unit: AnalysisUnit | None = None
    min_value: MeasureIn | None = None
    max_value: MeasureIn | None = None
    min_inclusive: bool = True
    max_inclusive: bool = True
    target_value: MeasureIn | None = None
    typical_value: MeasureIn | None = None
    # Round a result half up to this many decimals before comparing (pharmacopoeia rule).
    round_to: Annotated[int, Field(ge=0, le=8)] | None = None
    # Text parameters: the answers that pass.
    accepted_values: Annotated[list[Label], Field(max_length=20)] = Field(default_factory=list)
    required: bool = True
    notes: Note | None = None

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.kind is ParameterKind.TEXT:
            if any(
                v is not None
                for v in (
                    self.min_value,
                    self.max_value,
                    self.target_value,
                    self.typical_value,
                    self.round_to,
                )
            ):
                raise ValueError("A text parameter has accepted answers, not limits.")
        elif self.accepted_values:
            raise ValueError("A numeric parameter has limits, not accepted answers.")
        if (
            self.min_value is not None
            and self.max_value is not None
            and self.min_value > self.max_value
        ):
            raise ValueError(f"{self.name}: the minimum is above the maximum.")
        return self


Parameters = Annotated[list[SpecParameterIn], Field(max_length=100)]


class SpecCreate(StrictModel):
    """A new draft version. Without `grade` the product's grade (or "Standard") is used; with
    `based_on_spec_id` and no parameters, the parameters of that version are copied."""

    grade: Label | None = None
    title: Label | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    notes: Note | None = None
    parameters: Parameters = Field(default_factory=list)
    based_on_spec_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _dates(self) -> Self:
        if self.effective_from and self.effective_to and self.effective_from > self.effective_to:
            raise ValueError("The specification can't end before it starts.")
        return self


class SpecUpdate(StrictModel):
    """Change a draft (anything) or a frozen version (title and notes only). `status: active`
    puts a draft in force: it needs parameters and `effective_from`, and supersedes the version
    in force for the grade (which then ends the day before)."""

    title: Label | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    notes: Note | None = None
    parameters: Parameters | None = None
    status: Literal[SpecStatus.ACTIVE] | None = None


class SpecParameterRead(BaseModel):
    id: uuid.UUID
    position: int
    name: str
    method: str | None
    kind: ParameterKind
    unit: str | None
    min_value: MeasureOut | None
    max_value: MeasureOut | None
    min_inclusive: bool
    max_inclusive: bool
    target_value: MeasureOut | None
    typical_value: MeasureOut | None
    round_to: int | None
    accepted_values: list[str]
    required: bool
    notes: str | None
    # The limits as printed on a certificate of analysis ("99.5 to 100.5 %", "Complies").
    specification: str


class SpecRead(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    grade: str
    revision: int
    title: str | None
    status: SpecStatus
    status_label: str
    effective_from: date | None
    effective_to: date | None
    based_on_id: uuid.UUID | None
    notes: str | None
    parameters: list[SpecParameterRead]
    activated_at: datetime | None
    activated_by: uuid.UUID | None
    version: int
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SpecPage(Page[SpecRead]):
    pass


# ---------------------------------------------------------------- certificates and SDS


class CertificateCreate(StrictModel):
    certificate_type: CertificateType
    # Defaults to the type's name ("Halal certificate").
    name: Label | None = None
    number: Label | None = None
    issuer_party_id: uuid.UUID | None = None
    issuer_name: Label | None = None
    scope: Note | None = None
    issued_on: date | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    markets: Annotated[list[Market], Field(max_length=50)] = Field(default_factory=list)
    revision: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    language: Language | None = None
    # The certificate's file: a document already uploaded to this workspace.
    document_id: uuid.UUID | None = None
    notes: Note | None = None

    @model_validator(mode="after")
    def _dates(self) -> Self:
        if self.valid_from and self.valid_to and self.valid_from > self.valid_to:
            raise ValueError("A certificate can't expire before it becomes valid.")
        return self


class CertificateUpdate(StrictModel):
    name: Label | None = None
    number: Label | None = None
    issuer_party_id: uuid.UUID | None = None
    issuer_name: Label | None = None
    scope: Note | None = None
    issued_on: date | None = None
    valid_from: date | None = None
    valid_to: date | None = None
    markets: Annotated[list[Market], Field(max_length=50)] | None = None
    revision: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] | None = None
    language: Language | None = None
    document_id: uuid.UUID | None = None
    notes: Note | None = None


class CertificateRead(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    certificate_type: CertificateType
    type_label: str
    name: str
    number: str | None
    issuer_party_id: uuid.UUID | None
    issuer_name: str | None
    scope: str | None
    issued_on: date | None
    valid_from: date | None
    valid_to: date | None
    status: CertificateStatus
    status_label: str
    days_to_expiry: int | None
    markets: list[str]
    revision: str | None
    language: str | None
    document_id: uuid.UUID | None
    document_filename: str | None
    # Document codes rule packs ask for that this certificate stands for on a shipment.
    requirement_codes: list[str]
    notes: str | None
    version: int
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class CertificateTypeStatus(BaseModel):
    """Where the product stands for one certificate type (the best live certificate)."""

    certificate_type: CertificateType
    type_label: str
    status: CertificateStatus
    status_label: str
    certificate_id: uuid.UUID
    valid_to: date | None
    days_to_expiry: int | None


class CertificatePage(Page[CertificateRead]):
    # Status per certificate type, from every live certificate of the product (not only this
    # page): the PRD-03f header.
    summary: list[CertificateTypeStatus] = Field(default_factory=list)


# ---------------------------------------------------------------- approved suppliers


class SupplierCreate(StrictModel):
    supplier_id: uuid.UUID
    supplier_product_code: Label | None = None
    supplier_product_name: Label | None = None
    last_price: PositiveMoney | None = None
    last_price_currency: CurrencyCode | None = None
    # Per this unit (UN/ECE Rec 20); defaults to the product's unit.
    last_price_unit: UnitCode | None = None
    last_price_on: date | None = None
    lead_time_days: Annotated[int, Field(ge=0, le=3650)] | None = None
    moq: Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)] | None = None
    moq_unit: UnitCode | None = None
    approval_status: SupplierApproval = SupplierApproval.PENDING
    # When approved; defaults to today when the status becomes approved or conditional.
    approved_on: date | None = None
    preferred: bool = False
    notes: Note | None = None


class SupplierUpdate(StrictModel):
    supplier_product_code: Label | None = None
    supplier_product_name: Label | None = None
    last_price: PositiveMoney | None = None
    last_price_currency: CurrencyCode | None = None
    last_price_unit: UnitCode | None = None
    last_price_on: date | None = None
    lead_time_days: Annotated[int, Field(ge=0, le=3650)] | None = None
    moq: Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)] | None = None
    moq_unit: UnitCode | None = None
    approval_status: SupplierApproval | None = None
    approved_on: date | None = None
    preferred: bool | None = None
    notes: Note | None = None


class SupplierRead(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    supplier_id: uuid.UUID
    supplier_name: str
    supplier_archived: bool
    supplier_product_code: str | None
    supplier_product_name: str | None
    # What we last paid (ADR 0025): null with `costs_visible: false` for roles that may not see
    # costs. A purchase order newer than the stored price wins (`last_price_source`).
    costs_visible: bool
    last_price: Decimal4 | None
    last_price_currency: str | None
    last_price_unit: str | None
    last_price_on: date | None
    last_price_source: Literal["manual", "purchase_order"] | None
    last_purchase_order_id: uuid.UUID | None
    last_purchase_order_ref: str | None
    lead_time_days: int | None
    moq: Decimal4 | None
    moq_unit: str | None
    approval_status: SupplierApproval
    approval_label: str
    approved_on: date | None
    approved_by: uuid.UUID | None
    preferred: bool
    notes: str | None
    version: int
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SupplierPage(Page[SupplierRead]):
    pass


# ---------------------------------------------------------------- inspections


class ResultIn(StrictModel):
    """The result for one parameter. `result: null` removes it (while in progress)."""

    spec_parameter_id: uuid.UUID
    result: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
        | None
    )
    # The unit of the value when it isn't the parameter's (converted before judging).
    unit: AnalysisUnit | None = None
    remarks: Note | None = None
    # A person checked a value read by AI and keeps it as it is.
    confirmed: bool = False

    @model_validator(mode="after")
    def _remarks_require_result(self) -> Self:
        if self.result is None and self.remarks:
            raise ValueError("Enter a result or clear the remarks.")
        return self


Results = Annotated[list[ResultIn], Field(max_length=200)]


class InspectionCreate(StrictModel):
    product_id: uuid.UUID
    # The spec version to judge against; default: the version that applies on `inspected_on`.
    spec_id: uuid.UUID | None = None
    inspection_type: InspectionType
    results_source: ResultsSource = ResultsSource.INTERNAL_LAB
    # Defaults to today.
    inspected_on: date | None = None
    agency_party_id: uuid.UUID | None = None
    inspector_name: Label | None = None
    batch_number: Label | None = None
    manufactured_on: date | None = None
    expires_on: date | None = None
    quantity: Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)] | None = None
    quantity_unit: UnitCode | None = None
    sample_reference: Label | None = None
    purchase_order_id: uuid.UUID | None = None
    purchase_order_line_id: uuid.UUID | None = None
    shipment_id: uuid.UUID | None = None
    shipment_line_id: uuid.UUID | None = None
    # References to the stock module's lot and goods receipt (kept as given until it exists).
    lot_id: uuid.UUID | None = None
    goods_receipt_id: uuid.UUID | None = None
    # A certificate of analysis received for this batch (an uploaded document).
    supplier_coa_document_id: uuid.UUID | None = None
    notes: Note | None = None
    results: Results = Field(default_factory=list)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if (self.quantity is None) != (self.quantity_unit is None):
            raise ValueError("Give the quantity with its unit.")
        if self.manufactured_on and self.expires_on and self.manufactured_on > self.expires_on:
            raise ValueError("The batch can't expire before it was made.")
        return self


class InspectionUpdate(StrictModel):
    """Header fields and results while in progress; `status: completed` locks the results and the
    outcome, `status: cancelled` needs `cancel_reason`. A completed check still takes a
    disposition and notes."""

    spec_id: uuid.UUID | None = None
    inspection_type: InspectionType | None = None
    results_source: ResultsSource | None = None
    inspected_on: date | None = None
    agency_party_id: uuid.UUID | None = None
    inspector_name: Label | None = None
    batch_number: Label | None = None
    manufactured_on: date | None = None
    expires_on: date | None = None
    quantity: Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)] | None = None
    quantity_unit: UnitCode | None = None
    sample_reference: Label | None = None
    purchase_order_id: uuid.UUID | None = None
    purchase_order_line_id: uuid.UUID | None = None
    shipment_id: uuid.UUID | None = None
    shipment_line_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    goods_receipt_id: uuid.UUID | None = None
    supplier_coa_document_id: uuid.UUID | None = None
    notes: Note | None = None
    results: Results | None = None
    status: Literal[InspectionStatus.COMPLETED, InspectionStatus.CANCELLED] | None = None
    cancel_reason: Reason | None = None
    disposition: Disposition | None = None
    disposition_reason: Reason | None = None


class ResultRead(BaseModel):
    """One parameter of the spec version with its result (none yet: `result` is null)."""

    spec_parameter_id: uuid.UUID
    parameter: str
    method: str | None
    unit: str | None
    specification: str
    required: bool
    result_id: uuid.UUID | None
    result: str | None
    result_unit: str | None
    # The value in the parameter's unit (after conversion and rounding), when it is a number.
    value: MeasureOut | None
    outcome: ResultOutcome | None
    outcome_label: str | None
    reason: str | None
    reason_label: str | None
    source: ResultSource | None
    document_id: uuid.UUID | None
    document_field_id: uuid.UUID | None
    needs_review: bool
    reviewed_at: datetime | None
    reviewed_by: uuid.UUID | None
    remarks: str | None


class ResultCounts(BaseModel):
    parameters: int
    passed: int
    failed: int
    reported: int
    not_evaluated: int
    missing: int
    needs_review: int


class CoaRef(BaseModel):
    """The certificate of analysis generated from the inspection (its newest version)."""

    document_id: uuid.UUID
    generated_document_id: uuid.UUID
    doc_number: str
    status: str
    locked: bool


class InspectionSummary(BaseModel):
    id: uuid.UUID
    ref: str
    product_id: uuid.UUID
    product_sku: str
    product_name: str
    spec_id: uuid.UUID
    spec_grade: str
    spec_revision: int
    inspection_type: InspectionType
    results_source: ResultsSource
    status: InspectionStatus
    status_label: str
    outcome: InspectionOutcome
    outcome_label: str
    disposition: Disposition | None
    inspected_on: date
    batch_number: str | None
    purchase_order_id: uuid.UUID | None
    shipment_id: uuid.UUID | None
    lot_id: uuid.UUID | None
    goods_receipt_id: uuid.UUID | None
    counts: ResultCounts
    version: int
    created_at: datetime


class InspectionRead(InspectionSummary):
    disposition_reason: str | None
    agency_party_id: uuid.UUID | None
    agency_name: str | None
    inspector_name: str | None
    manufactured_on: date | None
    expires_on: date | None
    quantity: Decimal4 | None
    quantity_unit: str | None
    sample_reference: str | None
    purchase_order_line_id: uuid.UUID | None
    shipment_line_id: uuid.UUID | None
    supplier_coa_document_id: uuid.UUID | None
    notes: str | None
    results: list[ResultRead]
    coa: CoaRef | None
    completed_at: datetime | None
    completed_by: uuid.UUID | None
    cancelled_at: datetime | None
    cancel_reason: str | None
    updated_at: datetime


class InspectionPage(Page[InspectionSummary]):
    pass


@dataclass(frozen=True)
class InspectionFilters:
    """What the inspections list (QC-01) filters on."""

    status: str | None = None
    outcome: str | None = None
    product_id: uuid.UUID | None = None
    spec_id: uuid.UUID | None = None
    purchase_order_id: uuid.UUID | None = None
    shipment_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    goods_receipt_id: uuid.UUID | None = None
    inspected_from: date | None = None
    inspected_to: date | None = None
    q: str | None = None


class CoaReadResult(BaseModel):
    """What AI read from the supplier's certificate of analysis (results wait for a person)."""

    model_config = ConfigDict(from_attributes=True)

    inspection: InspectionRead
    rows_read: int
    results_filled: int
    # Rows whose parameter isn't in the specification version (shown, not used).
    unmatched_parameters: list[str]
    # Parameters a person already entered or checked: AI left them alone.
    kept_parameters: list[str]
    fields_written: int
    evidence_unboxed: int
    instructions_detected: bool
