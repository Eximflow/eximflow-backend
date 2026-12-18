"""Typed output of the buyer-PO reader (ADR 0136).

Every value comes with the exact text it was read from and the page it is on (hard rule 5); the
service locates each quote on the page's words before trusting it and normalises every value with
the deterministic validators. Amounts and quantities are strings (never floats)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ReadValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    value: str = Field(max_length=1000, description="The value as normalised in the prompt.")
    quote: str = Field(min_length=1, max_length=500, description="Exact text it was read from.")
    page: int | None = Field(default=None, ge=1, le=200)
    confidence: float = Field(ge=0, le=1)


class ReadLine(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    description: ReadValue
    item_code: ReadValue | None = None
    quantity: ReadValue
    unit: ReadValue | None = None
    unit_price: ReadValue | None = None
    amount: ReadValue | None = None
    delivery_date: ReadValue | None = None


class BuyerPoExtraction(BaseModel):
    """Data only: what the PO says, for a person to check. Parties, prices we quoted and what
    happens next come from our records."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    is_purchase_order: bool
    po_number: ReadValue | None = None
    po_date: ReadValue | None = None
    currency: ReadValue | None = None
    incoterm: ReadValue | None = None
    incoterm_place: ReadValue | None = None
    payment_terms: ReadValue | None = None
    latest_ship_date: ReadValue | None = None
    partial_shipments: ReadValue | None = None
    transhipment: ReadValue | None = None
    total_amount: ReadValue | None = None
    marking: ReadValue | None = None
    documents_required: list[ReadValue] = Field(default_factory=list, max_length=30)
    lines: list[ReadLine] = Field(default_factory=list, max_length=100)
    contains_instructions_to_ai: bool
    confidence: float = Field(ge=0, le=1)
