"""LC terms sheets (ADR 0137; LC-07) and their comparison with a received LC (LC-03c)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints

from app.core.sell_constants import DeviationSeverity, TermSource, TermsSheetStatus
from app.rules.lc.terms_sheet import LcTermsSheetTerms
from app.schemas.common import StrictModel
from app.schemas.sales import GeneratedDocumentRef

Port = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Notes = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]


class LcTermsSheetCreate(StrictModel):
    """Prepare (or prepare again) the order's terms sheet; everything else comes from the order,
    the rule packs and UCP 600 defaults."""

    expected_revision: int | None = Field(
        default=None, ge=0, description="Last revision seen, or zero for the first draft."
    )
    port_of_loading: Port | None = None
    port_of_discharge: Port | None = None
    notes: Notes | None = None


class LcTermsSheetUpdate(StrictModel):
    """Edit a draft: the full terms as the person wants them (changed clauses are marked as a
    person's), and notes."""

    terms: LcTermsSheetTerms | None = None
    notes: Notes | None = None


class LcTermsSheetSent(StrictModel):
    sent_at: AwareDatetime | None = None


class TermsClauseRead(BaseModel):
    tag: str
    label: str
    text: str
    source: TermSource | None


class LcTermsSheetRead(BaseModel):
    id: uuid.UUID
    sales_order_id: uuid.UUID
    sales_order_ref: str | None
    ref: str
    revision_no: int
    status: TermsSheetStatus
    terms: LcTermsSheetTerms
    clauses: list[TermsClauseRead]
    sources: dict[str, TermSource]
    notes: str | None
    document: GeneratedDocumentRef | None
    document_id: uuid.UUID | None
    sent_at: datetime | None
    sent_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    version: int


class DeviationRead(BaseModel):
    clause_key: str
    field: str
    severity: DeviationSeverity
    expected: str | None
    found: str | None
    message: str


class TermsSheetRef(BaseModel):
    id: uuid.UUID
    ref: str
    revision_no: int
    status: TermsSheetStatus
    sales_order_id: uuid.UUID
    sales_order_ref: str | None


class TermsSheetComparison(BaseModel):
    """How a received LC compares with the terms sheet we sent the buyer."""

    lc_id: uuid.UUID
    terms_sheet: TermsSheetRef | None
    deviations: list[DeviationRead]
