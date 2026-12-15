"""Tax returns read back for the refund pre-check (#864): uploads, their export lines and the
check of the open refund claims against them (screen INC-04)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from app.packs.tax_returns import TaxReturnField


class TaxReturnUploadRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    entity_id: uuid.UUID
    pack_code: str
    kind_code: str
    tax_id: str
    period: str
    version: int
    superseded_at: datetime | None
    filename: str
    sha256: str
    line_count: int
    created_at: datetime
    created_by: uuid.UUID | None


# --- #882 offline-tool workbook: what the upload noticed but didn't refuse
class TaxReturnUploadResult(TaxReturnUploadRead):
    """The upload's answer: the upload, and warnings about the file (for a workbook, a column
    that isn't read). Warnings aren't stored; a list of uploads doesn't carry them."""

    warnings: list[str] = Field(default_factory=list)


class TaxReturnLineRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_no: int
    tax_paid: bool
    invoice_number: str
    invoice_date: date | None
    currency: str
    invoice_value: Decimal | None
    taxable_value: Decimal | None
    tax_amount: Decimal | None
    cess_amount: Decimal | None
    port_code: str | None
    declaration_number: str | None
    declaration_date: date | None


class TaxReturnMatchStatus(StrEnum):
    MATCHED = "matched"
    MISMATCH = "mismatch"
    MISSING_FROM_RETURN = "missing_from_return"
    NOT_IN_RECORDS = "not_in_records"
    # #919: the claim's GSTIN has no upload for the period.
    NO_RETURN_UPLOADED = "no_return_uploaded"


class GstinSource(StrEnum):
    """Where a claim's exporter GSTIN came from (#919), in order of preference."""

    SHIPPING_BILL = "shipping_bill"
    INVOICE_LOCATION = "invoice_location"
    ONLY_REGISTRATION = "only_registration"
    POOLED = "pooled"  # unknown: matched against every upload of the entity


class TaxReturnFieldDiff(BaseModel):
    field: TaxReturnField
    return_value: str | None
    our_value: str | None
    refund_error: str | None
    fix: str


class TaxReturnCheckRow(BaseModel):
    status: TaxReturnMatchStatus
    claim_id: uuid.UUID | None
    declaration_id: uuid.UUID | None
    shipment_id: uuid.UUID | None
    invoice_id: uuid.UUID | None
    # Ours, else the return line's.
    declaration_number: str | None
    declaration_date: date | None
    invoice_number: str | None
    line: TaxReturnLineRead | None
    diffs: list[TaxReturnFieldDiff]  # empty unless status is mismatch
    # #919: the GSTIN the row was checked under and where it came from (None for a return line
    # not in our records).
    gstin: str | None = None
    gstin_source: GstinSource | None = None


class TaxReturnCheckCounts(BaseModel):
    # `no_return_uploaded` rows (#919) are not counted here: the counts keep their #864 shape.
    matched: int
    mismatch: int
    missing_from_return: int
    not_in_records: int


class TaxReturnCheckRead(BaseModel):
    kind_code: str
    period: str
    entity_id: uuid.UUID
    tax_id: str | None  # the GSTIN asked for, else the one upload's; None with several
    # #919: as `tax_id`; `gstin_source` is the one source every claim shares, else None.
    gstin: str | None = None
    gstin_source: GstinSource | None = None
    upload: TaxReturnUploadRead | None  # the newest current version; None: nothing uploaded
    uploads: list[TaxReturnUploadRead] = []  # every current upload checked (one per GSTIN)
    counts: TaxReturnCheckCounts
    # Order: mismatch, missing_from_return, no_return_uploaded, not_in_records, matched; then declaration number.
    rows: list[TaxReturnCheckRow]
