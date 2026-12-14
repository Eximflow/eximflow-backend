"""Tax refund claims (#867, INC-05): unutilised tax credit refunds, the calculator with its working,
and the claim register with its stages.

Amounts are strings with 4 decimals in the scheme's currency (`Decimal4`). Which inputs a scheme
takes, the stage order and the amounts are checked by the service, which answers with the codes
the ticket lists. Every calculation and claim carries `verified: false` and the `verify` note
until a tax adviser confirms the scheme.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

# Re-exported for the endpoints (which never import core constants through models).
from app.core.tax_refund_constants import TaxRefundEventKind as TaxRefundEventKind
from app.core.tax_refund_constants import TaxRefundStatus as TaxRefundStatus
from app.schemas.common import Decimal4, StrictModel
from app.schemas.money import Money, MoneyOrZero, Notes

SchemeCode = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=48)
]
TaxIdIn = Annotated[
    str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=32)
]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
EventNote = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
Inputs = Annotated[dict[str, MoneyOrZero], Field(max_length=20)]


class TaxRefundInputRead(BaseModel):
    code: str
    label: str
    help: str
    required: bool


class TaxRefundStageRead(BaseModel):
    status: TaxRefundEventKind
    document: str
    legal_basis: str
    reply_days: int | None


class TaxRefundSchemeRead(BaseModel):
    code: str
    name: str
    form: str
    legal_basis: str
    tax_id_type: str
    currency: str
    inputs: list[TaxRefundInputRead]
    stages: list[TaxRefundStageRead]
    verified: bool
    verify: str | None
    sources: list[str]


class TaxRefundCalculate(StrictModel):
    scheme_code: SchemeCode
    # {input code: amount}; the scheme's required inputs, any of its optional ones.
    inputs: Inputs


class TaxRefundStepRead(BaseModel):
    code: str
    label: str
    formula: str
    amount: Decimal4


class TaxRefundWarning(BaseModel):
    code: str
    message: str


class TaxRefundCalculation(BaseModel):
    scheme_code: str
    scheme_name: str
    form: str
    legal_basis: str
    currency: str
    claimable_amount: Decimal4
    formula_amount: Decimal4
    steps: list[TaxRefundStepRead]
    limited_by: str | None
    warnings: list[TaxRefundWarning]
    verified: bool
    verify: str | None
    sources: list[str]


class TaxRefundClaimCreate(StrictModel):
    scheme_code: SchemeCode
    # The tax id the claim is filed under (India: a GSTIN of the entity).
    tax_id: TaxIdIn
    period_from: date
    period_to: date
    inputs: Inputs
    filing_deadline: date | None = None
    notes: Notes | None = None
    # Default: the caller's current entity.
    entity_id: uuid.UUID | None = None


class TaxRefundClaimUpdate(StrictModel):
    """PATCH: only the fields sent change. Period and inputs only while the claim is a draft."""

    period_from: date | None = None
    period_to: date | None = None
    inputs: Inputs | None = None
    filing_deadline: date | None = None
    notes: Notes | None = None


class TaxRefundEventCreate(StrictModel):
    kind: TaxRefundEventKind
    # Defaults to today in the workspace's zone.
    on: date | None = None
    # The application reference (ARN), order or notice number.
    reference: Reference | None = None
    amount: Money | None = None
    # A show-cause notice's defaults to its date + the scheme's reply window.
    reply_due_on: date | None = None
    note: EventNote | None = None


class TaxRefundEventRead(BaseModel):
    id: uuid.UUID
    kind: TaxRefundEventKind
    kind_label: str
    document: str | None  # the pack's document for the kind
    on: date
    reference: str | None
    amount: Decimal4 | None
    reply_due_on: date | None
    note: str | None
    created_at: datetime
    created_by: uuid.UUID | None
    reversed_at: datetime | None
    reversal_reason: str | None


class TaxRefundClaimRead(BaseModel):
    id: uuid.UUID
    entity_id: uuid.UUID
    pack_code: str
    scheme_code: str
    scheme_name: str
    form: str
    tax_id: str
    period_from: date
    period_to: date
    currency: str
    inputs: dict[str, Decimal4]
    working: TaxRefundCalculation
    calculated_amount: Decimal4
    status: TaxRefundStatus
    status_label: str
    status_document: str | None
    arn: str | None
    filed_on: date | None
    filing_deadline: date | None
    claimed_amount: Decimal4 | None
    claimed_exceeds_calculated: bool
    provisional_amount: Decimal4 | None
    sanctioned_amount: Decimal4 | None
    rejected_amount: Decimal4 | None
    received_amount: Decimal4
    outstanding_amount: Decimal4
    reply_due_on: date | None
    days_to_reply: int | None  # negative when overdue
    next_events: list[TaxRefundEventKind]
    events: list[TaxRefundEventRead]
    verified: bool
    verify: str | None
    notes: str | None
    version: int
    created_at: datetime
