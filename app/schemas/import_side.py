"""Import side schemas (ADR 0283): pre-alerts, advance filings, duty lines, the duty computation
result and landed cost.

The contract the wave-1 tickets (pre-alerts, advance filings, duty computation, landed cost) build
on; field names are fixed. Money is a Decimal sent and returned as a string with 4 decimals
(`Decimal4`); a levy rate is a percentage with 4 decimals (`"7.5000"` = 7.5 %), like the packs'
`ImportLevy.rate`. `LevyRate` refuses floats (`DecimalIn`), so an input that reuses it gets an
exact value; an amount a wave-1 input takes uses `Money`/`MoneyOrZero` (`app/schemas/money.py`),
not the read-only `Decimal4`. Every read carries an example that validates against it
(`tests/schemas/test_import_side.py`).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StringConstraints,
    model_validator,
)

from app.core.constants import AdvanceFilingStatus, DutySource
from app.packs.facts import FactStatus, FilingParty
from app.schemas.common import CurrencyCode, Decimal4, DecimalIn, StrictModel
from app.schemas.money import Notes, Reason

_RATE_SCALE = Decimal("0.0001")


def _rate4(value: Decimal) -> str:
    return format(value.quantize(_RATE_SCALE), "f")


# A levy rate: percentage of the base with 4 decimals (NUMERIC(9,4)); "7.5000" is 7.5 %. A float
# is refused, so the type is safe to reuse on input.
LevyRate = Annotated[DecimalIn, PlainSerializer(_rate4, return_type=str, when_used="json")]
Ref64 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Text100 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
# A document type code (CI, PL, BL, AWB, COO ...), as the document type registry spells them.
DocumentTypeCode = Annotated[
    str,
    BeforeValidator(lambda v: v.strip().upper() if isinstance(v, str) else v),
    StringConstraints(pattern=r"^[A-Z][A-Z0-9_]{0,47}$"),
]


def _examples(*examples: dict[str, Any]) -> ConfigDict:
    return ConfigDict(from_attributes=True, json_schema_extra={"examples": list(examples)})


# ---------------------------------------------------------------- pre-alerts

_SHIPMENT = "0193a7c2-6f00-7000-8000-000000000001"
_PARTY = "0193a7c2-6f00-7000-8000-000000000002"
_DOCUMENT = "0193a7c2-6f00-7000-8000-000000000003"
_USER = "0193a7c2-6f00-7000-8000-000000000004"


class PreAlertDocument(StrictModel):
    """A document the pre-alert announced, and whether we have it (linked when uploaded)."""

    document_type: DocumentTypeCode
    document_id: uuid.UUID | None = None
    received: bool = False


class PreAlertCreate(StrictModel):
    """A pre-alert entered by hand (or confirmed from one read out of an email)."""

    shipment_id: uuid.UUID
    received_at: AwareDatetime
    from_party_id: uuid.UUID | None = None
    transport_doc_no: Ref64 | None = None
    etd: AwareDatetime | None = None
    eta: AwareDatetime | None = None
    vessel_or_flight: Text100 | None = None
    documents: list[PreAlertDocument] = Field(default_factory=list, max_length=50)
    notes: Notes | None = None

    @model_validator(mode="after")
    def _dates_and_documents(self) -> Self:
        if self.etd is not None and self.eta is not None and self.eta < self.etd:
            raise ValueError("The arrival date can't be before the departure date.")
        types = [d.document_type for d in self.documents]
        if len(set(types)) != len(types):
            raise ValueError("List each document type once.")
        return self


class PreAlertRead(BaseModel):
    model_config = _examples(
        {
            "id": "0193a7c2-6f00-7000-8000-0000000000a1",
            "shipment_id": _SHIPMENT,
            "received_at": "2026-12-01T09:30:00Z",
            "from_party_id": _PARTY,
            "transport_doc_no": "SYNU1234567",
            "etd": "2026-12-02T00:00:00Z",
            "eta": "2026-12-20T00:00:00Z",
            "vessel_or_flight": "SYNTHETIC STAR 612W",
            "documents": [
                {"document_type": "CI", "document_id": _DOCUMENT, "received": True},
                {"document_type": "PL", "document_id": None, "received": False},
            ],
            "notes": None,
            "archived_at": None,
            "created_at": "2026-12-01T09:31:00Z",
            "updated_at": "2026-12-01T09:31:00Z",
            "created_by": _USER,
            "updated_by": _USER,
        }
    )

    id: uuid.UUID
    shipment_id: uuid.UUID
    received_at: datetime
    from_party_id: uuid.UUID | None
    transport_doc_no: str | None
    etd: datetime | None
    eta: datetime | None
    vessel_or_flight: str | None
    documents: list[PreAlertDocument]
    notes: str | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
    created_by: uuid.UUID | None
    updated_by: uuid.UUID | None


# ---------------------------------------------------------------- advance filings


class AdvanceFilingRead(BaseModel):
    """A filing the destination pack requires before a transport event. EximFlow tracks it; the
    named filer files it (hard rule 9)."""

    model_config = _examples(
        {
            "id": "0193a7c2-6f00-7000-8000-0000000000b1",
            "shipment_id": _SHIPMENT,
            "pack": "IN",
            "code": "BILL_OF_ENTRY",
            "name": "Bill of entry, before arrival",
            "mode": "sea",
            "variant": "default",
            "event": "arrival",
            "filer": "importer",
            "filer_party_id": None,
            "due_at": "2026-12-19T18:29:59Z",
            "due_rule": "Before the end of the day (including holidays) preceding the day of "
            "arrival",
            "time_zone": "Asia/Kolkata",
            "status": "pending",
            "reference": None,
            "filed_at": None,
            "reason": None,
            "version": 1,
            "fact_status": "verified",
            "fact_verify": None,
            "archived_at": None,
            "created_at": "2026-12-01T09:31:00Z",
            "updated_at": "2026-12-01T09:31:00Z",
            "created_by": None,
            "updated_by": _USER,
        }
    )

    id: uuid.UUID
    shipment_id: uuid.UUID
    pack: str
    code: str
    name: str
    mode: str
    variant: str
    event: str
    filer: FilingParty | None
    filer_party_id: uuid.UUID | None
    due_at: datetime | None
    due_rule: str
    time_zone: str | None
    status: AdvanceFilingStatus
    reference: str | None
    filed_at: datetime | None
    reason: str | None
    version: int
    fact_status: FactStatus
    fact_verify: str | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
    # Who made / last changed the row (null for system writes); always filled from the row.
    created_by: uuid.UUID | None = None
    updated_by: uuid.UUID | None = None


class AdvanceFilingUpdate(StrictModel):
    """What a person records on a filing: who files it, the deadline when the pack's can't be
    computed, and what the filer reported. Only the fields sent change (`If-Match` required).
    `status` can be left out but not sent as null (the column is NOT NULL); the other fields
    accept null to clear them."""

    status: AdvanceFilingStatus | None = None
    filer: FilingParty | None = None
    filer_party_id: uuid.UUID | None = None
    due_at: AwareDatetime | None = None
    reference: Ref64 | None = None
    filed_at: AwareDatetime | None = None
    reason: Reason | None = None

    @model_validator(mode="after")
    def _something_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Send at least one field to change.")
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("Send a status, or leave it out to keep the current one.")
        return self


# ---------------------------------------------------------------- duty lines

_DUTY_LINE_EXAMPLE: dict[str, Any] = {
    "id": "0193a7c2-6f00-7000-8000-0000000000c1",
    "declaration_line_id": "0193a7c2-6f00-7000-8000-0000000000c0",
    "levy_code": "BCD",
    "levy_name": "Basic customs duty",
    "position": 1,
    "base_amount": "1000000.0000",
    "rate": "7.5000",
    "amount": "75000.0000",
    "currency": "INR",
    "recoverable": False,
    "source": "pack",
    "fact_status": "verified",
    "created_at": "2026-12-01T09:31:00Z",
    "updated_at": "2026-12-01T09:31:00Z",
    "created_by": None,
    "updated_by": None,
}


class DutyLineRead(BaseModel):
    """One levy on one declaration line, in the declaration's base currency. `rate` is a
    percentage of `base_amount`; null when the levy was entered as an amount."""

    model_config = _examples(_DUTY_LINE_EXAMPLE)

    id: uuid.UUID
    declaration_line_id: uuid.UUID
    levy_code: str
    levy_name: str
    position: int
    base_amount: Decimal4
    rate: LevyRate | None
    amount: Decimal4
    currency: CurrencyCode
    recoverable: bool | None
    source: DutySource
    fact_status: FactStatus | None
    created_at: datetime
    updated_at: datetime
    # Who made / last changed the row (null for system writes); always filled from the row.
    created_by: uuid.UUID | None = None
    updated_by: uuid.UUID | None = None


class DeclarationLineDuties(BaseModel):
    """The levies on one declaration line, in order, and their sum."""

    declaration_line_id: uuid.UUID
    line_no: int
    description: str
    customs_value: Decimal4 | None
    duties: list[DutyLineRead]
    total: Decimal4


class MissingLevyRate(BaseModel):
    """A levy whose rate neither the pack nor the tariff line gives: enter it to complete."""

    declaration_line_id: uuid.UUID
    levy_code: str
    levy_name: str


class DutyComputeResult(BaseModel):
    """Duties and taxes on an import declaration, per line and in total, in the declaration's
    base currency. `recoverable_amount` sums levies the pack marks creditable as input tax;
    `non_recoverable_amount` the rest (levies the pack doesn't say about count here, so cost is
    never understated)."""

    model_config = _examples(
        {
            "declaration_id": "0193a7c2-6f00-7000-8000-0000000000d1",
            "currency": "INR",
            "value_basis": "CIF",
            "lines": [
                {
                    "declaration_line_id": "0193a7c2-6f00-7000-8000-0000000000c0",
                    "line_no": 1,
                    "description": "Synthetic resin, 25 kg bags",
                    "customs_value": "1000000.0000",
                    "duties": [_DUTY_LINE_EXAMPLE],
                    "total": "75000.0000",
                }
            ],
            "total_amount": "75000.0000",
            "recoverable_amount": "0.0000",
            "non_recoverable_amount": "75000.0000",
            "missing_rates": [],
            "fact_status": "verified",
        }
    )

    declaration_id: uuid.UUID
    currency: CurrencyCode
    value_basis: str | None
    lines: list[DeclarationLineDuties]
    total_amount: Decimal4
    recoverable_amount: Decimal4
    non_recoverable_amount: Decimal4
    missing_rates: list[MissingLevyRate]
    # The weakest provenance among the pack facts used: `to_verify` if any is.
    fact_status: FactStatus | None


# ---------------------------------------------------------------- landed cost

LandedCostBasis = Literal["value", "weight", "quantity"]
LandedCostSourceKind = Literal[
    "customs_job_charge",
    "freight_quote",
    "vendor_bill",
    "outgoing_payment",
    # --- #103 landed cost: goods value, duty lines and the declaration's insurance
    "shipment_line",
    "customs_duty_line",
    "customs_declaration",
]
# --- #103 landed cost: which part of the landed cost a source or an unconverted amount feeds.
LandedCostComponent = Literal[
    "goods_value",
    "duty",
    "non_recoverable_tax",
    "recoverable_tax",
    "freight",
    "insurance",
    "broker",
    "port",
    "bank",
    "other",
]
# What has no record yet, so it counts as zero.
LandedCostMissing = Literal["goods_value", "duty", "freight", "insurance", "bank"]
LandedCostFlag = Literal["recoverability_unknown"]
# Possible double counting, flagged and never excluded.
LandedCostWarning = Literal[
    "freight_in_goods_value", "insurance_in_goods_value", "destination_charges_overlap"
]


def _rate_str(value: Decimal) -> str:
    return format(value.normalize(), "f")


# An exchange rate as recorded (1 unit of the amount's currency in the landed-cost currency).
FxRateOut = Annotated[Decimal, PlainSerializer(_rate_str, return_type=str, when_used="json")]


class LandedCostAmounts(BaseModel):
    """The cost components of a line or of the whole shipment, in the landed-cost currency."""

    goods_value: Decimal4
    duty: Decimal4
    non_recoverable_tax: Decimal4
    freight: Decimal4
    insurance: Decimal4
    broker: Decimal4
    port: Decimal4
    bank: Decimal4
    other: Decimal4
    landed_total: Decimal4


class LandedCostLine(LandedCostAmounts):
    line_id: uuid.UUID
    description: str
    # `landed_total` per `unit`; null when the line has no quantity.
    landed_unit_cost: Decimal4 | None
    unit: str | None


class LandedCostSource(BaseModel):
    """A record a cost came from, so a person can open it."""

    kind: LandedCostSourceKind
    id: uuid.UUID
    amount: Decimal4
    # --- #103: the part of the landed cost it feeds (`amount` is in the landed-cost currency),
    # and the rate that converted it with its date (1 and no date: already in that currency; the
    # declaration's exchange rate is dated the declaration's day).
    component: LandedCostComponent | None = None
    rate: FxRateOut | None = None
    rate_date: date | None = None


class LandedCostUnconverted(BaseModel):
    """#103: an amount with no recorded rate to the landed-cost currency: listed, left out of
    every total, never guessed."""

    kind: LandedCostSourceKind
    id: uuid.UUID
    component: LandedCostComponent
    amount: Decimal4
    currency: CurrencyCode


class LandedCostRead(BaseModel):
    """What the goods of an import shipment cost landed: computed on read, never stored. Shipment
    costs are spread over the lines by `basis`. Recoverable tax is shown apart: it is not a
    cost."""

    model_config = _examples(
        {
            "shipment_id": _SHIPMENT,
            "currency": "INR",
            "basis": "value",
            "lines": [
                {
                    "line_id": "0193a7c2-6f00-7000-8000-0000000000e1",
                    "description": "Synthetic resin, 25 kg bags",
                    "goods_value": "1000000.0000",
                    "duty": "75000.0000",
                    "non_recoverable_tax": "7500.0000",
                    "freight": "42000.0000",
                    "insurance": "1500.0000",
                    "broker": "8000.0000",
                    "port": "6000.0000",
                    "bank": "2500.0000",
                    "other": "0.0000",
                    "landed_total": "1142500.0000",
                    "landed_unit_cost": "57.1250",
                    "unit": "KGM",
                }
            ],
            "totals": {
                "goods_value": "1000000.0000",
                "duty": "75000.0000",
                "non_recoverable_tax": "7500.0000",
                "freight": "42000.0000",
                "insurance": "1500.0000",
                "broker": "8000.0000",
                "port": "6000.0000",
                "bank": "2500.0000",
                "other": "0.0000",
                "landed_total": "1142500.0000",
            },
            "recoverable_tax": "194850.0000",
            "sources": [
                {
                    "kind": "customs_job_charge",
                    "id": "0193a7c2-6f00-7000-8000-0000000000f1",
                    "amount": "8000.0000",
                    "component": "broker",
                    "rate": "1",
                    "rate_date": None,
                },
                {
                    "kind": "vendor_bill",
                    "id": "0193a7c2-6f00-7000-8000-0000000000f2",
                    "amount": "42000.0000",
                    "component": "freight",
                    "rate": "83.25",
                    "rate_date": "2026-11-28",
                },
            ],
            "missing": [],
            "unconverted": [
                {
                    "kind": "customs_job_charge",
                    "id": "0193a7c2-6f00-7000-8000-0000000000f3",
                    "component": "port",
                    "amount": "150.0000",
                    "currency": "AED",
                }
            ],
            "flags": [],
            "warnings": ["freight_in_goods_value"],
        }
    )

    shipment_id: uuid.UUID
    currency: CurrencyCode
    basis: LandedCostBasis
    lines: list[LandedCostLine]
    totals: LandedCostAmounts
    recoverable_tax: Decimal4
    sources: list[LandedCostSource]
    # --- #103: costs with no record yet (counted as zero), amounts without a rate (left out of
    # the totals) and warnings (`recoverability_unknown`: a levy the pack doesn't say is
    # creditable, counted as non-recoverable tax).
    missing: list[LandedCostMissing] = Field(default_factory=list)
    unconverted: list[LandedCostUnconverted] = Field(default_factory=list)
    flags: list[LandedCostFlag] = Field(default_factory=list)
    warnings: list[LandedCostWarning] = Field(default_factory=list)
