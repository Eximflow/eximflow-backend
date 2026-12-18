"""Request/response schemas for requirements, quotations, sales orders and purchase orders.

Amounts and quantities are strings on the wire (never JSON floats). Cost fields (supplier costs,
supplier ids, margins, purchase-order prices) are `null` with `costs_visible: false` for roles that
may not see them (ADR 0025).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.core import copy
from app.core.access_policy import FieldClass
from app.core.buying_constants import DutySource, ReceiptStatus
from app.core.constants import TradeDirection, TradeFlow
from app.core.order_constants import (
    CostSource,
    EvidenceSource,
    FieldStatus,
    IncotermCode,
    PaymentMethod,
    PriceSource,
    PricingStatus,
    PurchaseOrderStatus,
    QuotationStatus,
    RequirementField,
    RequirementSource,
    RequirementStatus,
    SalesOrderStatus,
)
from app.core.rules_constants import TransportMode
from app.schemas.common import (
    CountryCode,
    CurrencyCode,
    Decimal4,
    DecimalIn,
    ShortText,
    StrictModel,
    UnitCode,
)
from app.schemas.company import PaymentTermSnapshot
from app.schemas.credit import CreditHoldRead
from app.schemas.lead_source import LeadBlock  # --- #316 leads
from app.schemas.sales import GeneratedDocumentRef, MarginApprovalRead, QuotationResponseRead
from app.validators.iso import validate_currency

# ---------------------------------------------------------------- field types


def _upper(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


def _tradeable(code: str) -> str:
    result = validate_currency(code, tradable=True)
    if not result.ok:
        raise ValueError(result.issues[0].message)
    return code


Currency = Annotated[CurrencyCode, AfterValidator(_tradeable)]
Quantity = Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)]
Amount = Annotated[DecimalIn, Field(ge=0, max_digits=18, decimal_places=4)]
Percent = Annotated[DecimalIn, Field(ge=0, le=100, max_digits=8, decimal_places=4)]
Rate = Annotated[DecimalIn, Field(gt=0, le=100, max_digits=8, decimal_places=4)]
CoverPct = Annotated[DecimalIn, Field(ge=100, le=200, max_digits=8, decimal_places=4)]
Confidence = Annotated[DecimalIn, Field(ge=0, le=1, max_digits=5, decimal_places=4)]
Unlocode = Annotated[
    str, BeforeValidator(_upper), StringConstraints(pattern=r"^[A-Z]{2}[A-Z0-9]{3}$")
]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
]
Terms = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Notes = Annotated[str, Field(max_length=5000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
PoNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


# --- #38 trade flow (ADR 0301): a row read before its first flush has no flow yet: `direct`.
# Shared with the shipment schemas (`app/schemas/shipment.py`).
TradeFlowRead = Annotated[
    TradeFlow, BeforeValidator(lambda v: TradeFlow.DIRECT if v is None else v)
]


class _ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------- AI analysis placeholders


class Evidence(StrictModel):
    source: EvidenceSource
    ref_id: uuid.UUID | None = None
    page: Annotated[int, Field(ge=1)] | None = None
    quote: Annotated[str, Field(max_length=1000)] | None = None


class FieldAnalysis(StrictModel):
    """One field of the AI analysis: stated, not stated, inferred or confirmed by a person."""

    status: FieldStatus
    confidence: Confidence | None = None
    evidence: Annotated[list[Evidence], Field(max_length=10)] = Field(default_factory=list)


class FieldAnalysisRead(BaseModel):
    status: FieldStatus
    confidence: Decimal4 | None = None
    evidence: list[Evidence] = Field(default_factory=list)


Analysis = dict[RequirementField, FieldAnalysis]
AnalysisRead = dict[RequirementField, FieldAnalysisRead]

# ---------------------------------------------------------------- requirements


class RequirementLineIn(StrictModel):
    description: Description
    product_id: uuid.UUID | None = None
    grade: ShortText | None = None
    specs: Notes | None = None
    quantity: Quantity | None = None
    unit: UnitCode | None = None
    packing: ShortText | None = None
    target_price: Amount | None = None
    analysis: Analysis = Field(default_factory=dict)

    @model_validator(mode="after")
    def _quantity_has_unit(self) -> RequirementLineIn:
        if (self.quantity is None) != (self.unit is None):
            raise ValueError(copy.ORDERS["quantity_needs_unit"])
        return self


class _DeliveryWindow(StrictModel):
    delivery_from: date | None = None
    delivery_to: date | None = None

    @model_validator(mode="after")
    def _window(self) -> _DeliveryWindow:
        if self.delivery_from and self.delivery_to and self.delivery_from > self.delivery_to:
            raise ValueError(copy.ORDERS["delivery_window"])
        return self


class RequirementCreate(_DeliveryWindow):
    customer_id: uuid.UUID | None = None
    # The legal entity that receives the enquiry (default: the caller's entity, ADR 0130).
    entity_id: uuid.UUID | None = None
    source_channel: RequirementSource = RequirementSource.MANUAL
    source_message_id: uuid.UUID | None = None
    received_at: AwareDatetime | None = None
    trade_direction: TradeDirection = TradeDirection.EXPORT
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    payment_terms: Terms | None = None
    documents_requested: Annotated[list[ShortText], Field(max_length=30)] = Field(
        default_factory=list
    )
    destination_country: CountryCode | None = None
    destination_port: Unlocode | None = None
    currency: Currency | None = None
    notes: Notes | None = None
    analysis: Analysis = Field(default_factory=dict)
    lines: Annotated[list[RequirementLineIn], Field(max_length=100)] = Field(default_factory=list)
    # --- #653 enquiry owner: not sent = the creating member (a person); `null` = unassigned.
    owner_user_id: uuid.UUID | None = None


class RequirementUpdate(_DeliveryWindow):
    customer_id: uuid.UUID | None = None
    source_channel: RequirementSource | None = None
    received_at: AwareDatetime | None = None
    trade_direction: TradeDirection | None = None
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    payment_terms: Terms | None = None
    documents_requested: Annotated[list[ShortText], Field(max_length=30)] | None = None
    destination_country: CountryCode | None = None
    destination_port: Unlocode | None = None
    currency: Currency | None = None
    notes: Notes | None = None
    analysis: Analysis | None = None
    # When given, replaces every line.
    lines: Annotated[list[RequirementLineIn], Field(max_length=100)] | None = None
    # --- #653 enquiry owner: sent `null` clears it.
    owner_user_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> RequirementUpdate:
        for name in ("source_channel", "received_at", "trade_direction"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class RequirementLineRead(_ReadModel):
    id: uuid.UUID
    line_no: int
    description: str
    product_id: uuid.UUID | None
    grade: str | None
    specs: str | None
    quantity: Decimal4 | None
    unit: str | None
    packing: str | None
    target_price: Decimal4 | None
    analysis: AnalysisRead


class RequirementRead(_ReadModel):
    id: uuid.UUID
    ref: str
    entity_id: uuid.UUID | None = None
    status: RequirementStatus
    customer_id: uuid.UUID | None
    customer_name: str | None = None
    source_channel: RequirementSource
    source_message_id: uuid.UUID | None
    received_at: datetime
    trade_direction: TradeDirection
    incoterm: IncotermCode | None
    incoterm_place: str | None
    delivery_from: date | None
    delivery_to: date | None
    payment_terms: str | None
    documents_requested: list[str]
    destination_country: str | None
    destination_port: str | None
    currency: str | None
    notes: str | None
    analysis: AnalysisRead
    version: int
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # --- #316 leads: the source and what the lead said (untrusted: "not verified"); how many
    # times the same lead arrived again. `lead_source_name` is the name when the lead arrived.
    lead_source_id: uuid.UUID | None = None
    lead_source_name: str | None = None
    lead: LeadBlock | None = None
    lead_duplicates: int = 0
    # --- #653 enquiry owner (`owner_name` is empty once the owner left the workspace).
    owner_user_id: uuid.UUID | None = None
    owner_name: str | None = None

    @model_validator(mode="after")
    def _lead_source_name(self) -> RequirementRead:
        if self.lead_source_name is None and self.lead is not None:
            self.lead_source_name = self.lead.source_name
        return self


# ---------------------------------------------------------------- shared priced documents


class _Charges(StrictModel):
    freight_amount: Amount | None = None
    insurance_amount: Amount | None = None
    insurance_rate_pct: Rate | None = None
    discount_pct: Percent | None = None
    discount_amount: Amount | None = None


class _PricedLineIn(StrictModel):
    description: Description
    quantity: Quantity
    unit: UnitCode
    unit_price: Amount | None = None
    discount_pct: Percent = Decimal(0)
    packing: ShortText | None = None
    # Optional; when given it must equal the document's currency.
    currency: CurrencyCode | None = None


class _CostedLineIn(_PricedLineIn):
    unit_cost: Amount | None = None
    supplier_id: uuid.UUID | None = None


class CurrencyTotal(BaseModel):
    currency: str
    amount: Decimal4


class _PricedRead(_ReadModel):
    id: uuid.UUID
    ref: str
    # The legal entity the record belongs to (ADR 0130).
    entity_id: uuid.UUID | None = None
    trade_direction: TradeDirection
    currency: str
    minor_units: int
    incoterm: IncotermCode | None
    incoterm_place: str | None
    payment_terms: str | None
    notes: str | None
    freight_amount: Decimal4 | None
    insurance_amount: Decimal4 | None
    insurance_rate_pct: Decimal4 | None
    insurance_cover_pct: Decimal4
    discount_pct: Decimal4 | None
    discount_amount: Decimal4 | None
    pricing_status: PricingStatus
    pricing_missing: list[str]
    subtotal_amount: Decimal4 | None
    discount_total: Decimal4 | None
    goods_amount: Decimal4 | None
    insurance_total: Decimal4 | None
    total_amount: Decimal4 | None
    costs_visible: bool = False
    # Field classes (cost, margin, supplier) hidden from the caller on this record (ADR 0145):
    # their fields are null because they are hidden, not because they are empty.
    hidden_fields: list[FieldClass] = Field(default_factory=list)
    cost_total: Decimal4 | None = None
    margin_amount: Decimal4 | None = None
    margin_pct: Decimal4 | None = None
    version: int
    # Set when a draft was archived (ADR 0089); archived records refuse writes.
    archived_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class _PricedLineRead(_ReadModel):
    id: uuid.UUID
    line_no: int
    product_id: uuid.UUID | None
    description: str
    quantity: Decimal4
    unit: str
    packing: str | None
    unit_price: Decimal4 | None
    discount_pct: Decimal4
    line_amount: Decimal4 | None
    line_discount: Decimal4 | None
    line_total: Decimal4 | None


class _CostedLineRead(_PricedLineRead):
    unit_cost: Decimal4 | None = None
    cost_source: CostSource | None = None
    cost_source_ref: str | None = None
    supplier_id: uuid.UUID | None = None


# ---------------------------------------------------------------- quotations


class QuotationLineIn(_CostedLineIn):
    product_id: uuid.UUID | None = None
    # A price taken from a price list: `price_list` with the lookup's `match.source_ref`.
    price_source: Literal[PriceSource.MANUAL, PriceSource.PRICE_LIST] | None = None
    price_source_ref: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | (
        None
    ) = None

    @model_validator(mode="after")
    def _price_list_ref(self) -> QuotationLineIn:
        if self.price_source is PriceSource.PRICE_LIST and (
            self.unit_price is None or not self.price_source_ref
        ):
            raise ValueError(copy.ORDERS["price_list_needs_ref"])
        if self.price_source_ref and self.price_source is not PriceSource.PRICE_LIST:
            raise ValueError(copy.ORDERS["price_list_needs_ref"])
        return self


class QuotationCreate(_Charges):
    customer_id: uuid.UUID
    requirement_id: uuid.UUID | None = None
    # The selling entity (default: the enquiry's, else the caller's entity, ADR 0130).
    entity_id: uuid.UUID | None = None
    trade_direction: TradeDirection = TradeDirection.EXPORT
    currency: Currency
    incoterm: IncotermCode
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct = Decimal(110)
    valid_until: date | None = None
    payment_terms: Terms | None = None
    # From the payment terms catalogue; the document keeps a snapshot (ADR 0078).
    payment_term_id: uuid.UUID | None = None
    notes: Notes | None = None
    lines: Annotated[list[QuotationLineIn], Field(min_length=1, max_length=200)]


class QuotationUpdate(_Charges):
    customer_id: uuid.UUID | None = None
    trade_direction: TradeDirection | None = None
    currency: Currency | None = None
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct | None = None
    valid_until: date | None = None
    payment_terms: Terms | None = None
    # From the payment terms catalogue; the document keeps a snapshot (ADR 0078).
    payment_term_id: uuid.UUID | None = None
    notes: Notes | None = None
    lines: Annotated[list[QuotationLineIn], Field(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> QuotationUpdate:
        for name in (
            "customer_id",
            "trade_direction",
            "currency",
            "incoterm",
            "insurance_cover_pct",
        ):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class QuotationDraftRequest(StrictModel):
    """Options for drafting a quotation from a requirement; everything else is copied."""

    currency: Currency | None = None
    incoterm: IncotermCode | None = None
    valid_until: date | None = None
    payment_terms: Terms | None = None


class QuotationLineRead(_CostedLineRead):
    requirement_line_id: uuid.UUID | None
    price_source: PriceSource
    price_source_ref: str | None


class QuotationRead(_PricedRead):
    payment_term_id: uuid.UUID | None = None
    payment_term_snapshot: PaymentTermSnapshot | None = None
    revision: int
    status: QuotationStatus
    requirement_id: uuid.UUID | None
    customer_id: uuid.UUID
    customer_name: str | None = None
    valid_until: date | None
    supersedes_id: uuid.UUID | None
    sent_at: datetime | None
    decided_at: datetime | None
    decision_reason: str | None
    # Why this revision was made (QUO-05).
    revision_reason: str | None = None
    # Sign-off of a margin below the floor (QUO-07): requested, approved or rejected.
    margin_approval_status: str | None = None
    # The approval this quotation was created from (Purser's drafted quotation, #632).
    source_approval_id: uuid.UUID | None = None


class QuotationRevision(_ReadModel):
    id: uuid.UUID
    revision: int
    status: QuotationStatus
    total_amount: Decimal4 | None
    created_at: datetime


class QuotationDetail(QuotationRead):
    lines: list[QuotationLineRead]
    revisions: list[QuotationRevision]
    sales_order_id: uuid.UUID | None = None
    margin_approval: MarginApprovalRead | None = None
    # The buyer's responses (QUO-08), oldest first.
    responses: list[QuotationResponseRead] = []
    # The latest generated quotation document (QUO-04).
    document: GeneratedDocumentRef | None = None


class QuotationReviseRequest(StrictModel):
    """QUO-05: why the quotation is revised; optionally start the revision from the buyer's
    counter-offer (a response recorded on this quotation)."""

    reason: Reason | None = None
    response_id: uuid.UUID | None = None


class QuotationReject(StrictModel):
    reason: Reason


class QuotationAccept(StrictModel):
    customer_po_number: PoNumber | None = None
    customer_po_date: date | None = None
    payment_method: PaymentMethod | None = None
    advance_pct: Percent | None = None
    advance_amount: Amount | None = None
    latest_ship_date: date | None = None
    # Allocate the proforma invoice number now (the usual case).
    issue_pi: bool = True

    @model_validator(mode="after")
    def _one_advance(self) -> QuotationAccept:
        if self.advance_pct is not None and self.advance_amount is not None:
            raise ValueError(copy.ORDERS["advance_both"])
        return self


# ---------------------------------------------------------------- sales orders


class SalesOrderLineIn(_CostedLineIn):
    product_id: uuid.UUID
    # --- #640 line tax rate (ADR 0745): seller-country indirect-tax rate, percent; not a cost.
    tax_rate_pct: Percent | None = None


class _SalesOrderTerms(StrictModel):
    customer_po_number: PoNumber | None = None
    customer_po_date: date | None = None
    payment_method: PaymentMethod | None = None
    advance_pct: Percent | None = None
    advance_amount: Amount | None = None
    latest_ship_date: date | None = None
    partial_shipment_allowed: bool | None = None
    transhipment_allowed: bool | None = None

    @model_validator(mode="after")
    def _one_advance(self) -> _SalesOrderTerms:
        if self.advance_pct is not None and self.advance_amount is not None:
            raise ValueError(copy.ORDERS["advance_both"])
        return self


class SalesOrderCreate(_Charges, _SalesOrderTerms):
    customer_id: uuid.UUID
    # The selling entity (default: the caller's entity) and where the goods leave from and
    # which branch bills them: live locations of that entity (ADR 0130).
    entity_id: uuid.UUID | None = None
    ship_from_location_id: uuid.UUID | None = None
    bill_from_location_id: uuid.UUID | None = None
    trade_direction: TradeDirection = TradeDirection.EXPORT
    # --- #38 trade flow (ADR 0301)
    trade_flow: TradeFlow = TradeFlow.DIRECT
    currency: Currency
    incoterm: IncotermCode
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct = Decimal(110)
    payment_terms: Terms | None = None
    # From the payment terms catalogue; the document keeps a snapshot (ADR 0078).
    payment_term_id: uuid.UUID | None = None
    notes: Notes | None = None
    lines: Annotated[list[SalesOrderLineIn], Field(min_length=1, max_length=200)]
    # --- #299 salesperson: left out = the buyer's salesperson (or the creator when they are in
    # sales); an active member of the workspace (422 `salesperson_not_member`).
    salesperson_user_id: uuid.UUID | None = None


class SalesOrderUpdate(_Charges, _SalesOrderTerms):
    # --- #38 trade flow (ADR 0301): only a sent value changes it; it can't be emptied.
    trade_flow: TradeFlow | None = None
    currency: Currency | None = None
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct | None = None
    payment_terms: Terms | None = None
    # From the payment terms catalogue; the document keeps a snapshot (ADR 0078).
    payment_term_id: uuid.UUID | None = None
    notes: Notes | None = None
    lines: Annotated[list[SalesOrderLineIn], Field(min_length=1, max_length=200)] | None = None
    # Live locations of the order's entity (ADR 0130 §6).
    ship_from_location_id: uuid.UUID | None = None
    bill_from_location_id: uuid.UUID | None = None
    # --- #299 salesperson: an active member of the workspace, or null to clear it.
    salesperson_user_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> SalesOrderUpdate:
        for name in ("currency", "incoterm", "insurance_cover_pct", "trade_flow"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class SalesOrderLineRead(_CostedLineRead):
    product_id: uuid.UUID
    quotation_line_id: uuid.UUID | None
    # Cancelled or short-closed (SO-05); the ordered quantity stays as priced.
    cancelled_qty: Decimal4 = Decimal(0)
    # Shipped before the workspace started (an imported open order, ADR 0114).
    opening_shipped_qty: Decimal4 = Decimal(0)
    # --- #640 line tax rate (ADR 0745)
    tax_rate_pct: Decimal4 | None = None


OpeningQty = Annotated[DecimalIn, Field(ge=0, max_digits=18, decimal_places=4)]
OrderRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
PiNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class SalesOrderOpening(StrictModel):
    """An order agreed before the workspace started (an open-balance import, ADR 0114 §1): the
    order as on create, the number it already has, its PI, and what each line already shipped
    (aligned with `order.lines`)."""

    order: SalesOrderCreate
    ref: OrderRef
    pi_number: PiNumber | None = None
    pi_date: date | None = None
    shipped: list[OpeningQty]

    @model_validator(mode="after")
    def _aligned(self) -> SalesOrderOpening:
        if len(self.shipped) != len(self.order.lines):
            raise ValueError("Give a shipped quantity for every line.")
        return self


class SalesOrderRead(_PricedRead):
    # --- #38 trade flow (ADR 0301)
    trade_flow: TradeFlowRead = TradeFlow.DIRECT
    ship_from_location_id: uuid.UUID | None = None
    bill_from_location_id: uuid.UUID | None = None
    payment_term_id: uuid.UUID | None = None
    payment_term_snapshot: PaymentTermSnapshot | None = None
    status: SalesOrderStatus
    customer_id: uuid.UUID
    customer_name: str | None = None
    quotation_id: uuid.UUID | None
    requirement_id: uuid.UUID | None
    customer_po_number: str | None
    customer_po_date: date | None
    pi_number: str | None
    pi_date: date | None
    payment_method: PaymentMethod | None
    advance_pct: Decimal4 | None
    advance_amount: Decimal4 | None
    balance_amount: Decimal4 | None = None
    latest_ship_date: date | None
    partial_shipment_allowed: bool | None
    transhipment_allowed: bool | None
    confirmed_at: datetime | None
    status_reason: str | None
    # Amendments since the order was first agreed (SO-04).
    amendment_no: int = 0
    # --- #255 commissions: the sales representative and the agreement that applies (ADR 0411);
    # the agreement's terms are never on the order.
    agent_id: uuid.UUID | None = None
    agent_name: str | None = None
    commission_agreement_id: uuid.UUID | None = None
    # --- #299 salesperson: the member credited with the sale, and their name.
    salesperson_user_id: uuid.UUID | None = None
    salesperson_name: str | None = None


class PurchaseOrderRef(_ReadModel):
    id: uuid.UUID
    ref: str
    status: PurchaseOrderStatus
    supplier_id: uuid.UUID | None = None


class SalesOrderDetail(SalesOrderRead):
    lines: list[SalesOrderLineRead]
    purchase_orders: list[PurchaseOrderRef]
    ordered_line_ids: list[uuid.UUID] | None = None
    # The latest generated proforma invoice (PI-01/02).
    proforma_document: GeneratedDocumentRef | None = None
    # The latest credit check that held the order for a credit approval (SO-08, ADR 0132).
    credit_hold: CreditHoldRead | None = None


class SalesOrderAmendLine(_CostedLineIn):
    """A line after the amendment: `id` keeps an existing line (and its links to shipments and
    purchase orders); without `id` the line is new; existing lines left out are removed."""

    id: uuid.UUID | None = None
    product_id: uuid.UUID
    # --- #640 line tax rate (ADR 0745)
    tax_rate_pct: Percent | None = None


class SalesOrderAmendChanges(_Charges, _SalesOrderTerms):
    """What changes. The currency stays (a different currency is a different order)."""

    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct | None = None
    payment_terms: Terms | None = None
    payment_term_id: uuid.UUID | None = None
    notes: Notes | None = None
    lines: Annotated[list[SalesOrderAmendLine], Field(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> SalesOrderAmendChanges:
        for name in ("incoterm", "insurance_cover_pct"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        if not self.model_fields_set:
            raise ValueError("Say what changes.")
        return self


class SalesOrderAmend(StrictModel):
    """SO-04: change an order after it was agreed, with a reason; a new version is recorded."""

    reason: Reason
    changes: SalesOrderAmendChanges


class ProformaIssue(StrictModel):
    pi_date: date | None = None


class PurchaseOrderSplitRequest(StrictModel):
    """Create one purchase order per supplier from a sales order's lines."""

    supplier_ids: Annotated[list[uuid.UUID], Field(min_length=1, max_length=50)] | None = None
    cargo_ready_date: date | None = None
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    payment_terms: Terms | None = None


# ---------------------------------------------------------------- purchase orders


class PurchaseOrderLineIn(_PricedLineIn):
    product_id: uuid.UUID


class _ImportFields(StrictModel):
    """Import purchase orders (ADR 0139): where the goods come from and go to, and a person's
    estimate of the duty (import-core replaces it from the declaration)."""

    origin_country: CountryCode | None = None
    destination_country: CountryCode | None = None
    port_of_loading: Unlocode | None = None
    port_of_discharge: Unlocode | None = None
    transport_mode: TransportMode | None = None
    expected_duty_amount: Amount | None = None
    expected_duty_currency: Currency | None = None
    expected_duty_note: Terms | None = None

    @model_validator(mode="after")
    def _duty_pair(self) -> _ImportFields:
        if (self.expected_duty_amount is None) != (self.expected_duty_currency is None):
            raise ValueError(copy.BUYING["duty_currency"])
        return self


class PurchaseOrderCreate(_Charges, _ImportFields):
    supplier_id: uuid.UUID
    sales_order_id: uuid.UUID | None = None
    # The buying entity (default: the sales order's, else the caller's entity) and our location
    # the supplier delivers to (ADR 0130).
    entity_id: uuid.UUID | None = None
    ship_to_location_id: uuid.UUID | None = None
    trade_direction: TradeDirection = TradeDirection.EXPORT
    # --- #38 trade flow (ADR 0301)
    trade_flow: TradeFlow = TradeFlow.DIRECT
    currency: Currency
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct = Decimal(110)
    order_date: date | None = None
    cargo_ready_date: date | None = None
    payment_terms: Terms | None = None
    notes: Notes | None = None
    lines: Annotated[list[PurchaseOrderLineIn], Field(min_length=1, max_length=200)]


class PurchaseOrderUpdate(_Charges, _ImportFields):
    # --- #38 trade flow (ADR 0301): only a sent value changes it; it can't be emptied.
    trade_flow: TradeFlow | None = None
    currency: Currency | None = None
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    insurance_cover_pct: CoverPct | None = None
    order_date: date | None = None
    cargo_ready_date: date | None = None
    # PO-04: the date the supplier confirmed the order (moves an issued order to acknowledged).
    acknowledged_on: date | None = None
    ship_to_location_id: uuid.UUID | None = None
    payment_terms: Terms | None = None
    notes: Notes | None = None
    lines: Annotated[list[PurchaseOrderLineIn], Field(min_length=1, max_length=200)] | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> PurchaseOrderUpdate:
        for name in ("currency", "insurance_cover_pct", "order_date", "trade_flow"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class PurchaseOrderLineRead(_PricedLineRead):
    product_id: uuid.UUID
    sales_order_line_id: uuid.UUID | None
    # Goods receipts (ADR 0139), in the line's unit; balance = ordered - accepted.
    received_qty: Decimal4 = Decimal(0)
    accepted_qty: Decimal4 = Decimal(0)
    rejected_qty: Decimal4 = Decimal(0)
    balance_qty: Decimal4 = Decimal(0)


class PurchaseOrderRead(_PricedRead):
    # --- #38 trade flow (ADR 0301)
    trade_flow: TradeFlowRead = TradeFlow.DIRECT
    status: PurchaseOrderStatus
    ship_to_location_id: uuid.UUID | None = None
    # Null when the caller's role hides suppliers (ADR 0145).
    supplier_id: uuid.UUID | None
    supplier_name: str | None = None
    sales_order_id: uuid.UUID | None
    order_date: date
    cargo_ready_date: date | None
    acknowledged_on: date | None = None
    status_reason: str | None
    origin_country: str | None = None
    destination_country: str | None = None
    port_of_loading: str | None = None
    port_of_discharge: str | None = None
    transport_mode: TransportMode | None = None
    # A cost: null for roles that may not see costs (ADR 0025).
    expected_duty_amount: Decimal4 | None = None
    expected_duty_currency: str | None = None
    expected_duty_source: DutySource | None = None
    expected_duty_note: str | None = None


class PurchaseOrderDetail(PurchaseOrderRead):
    lines: list[PurchaseOrderLineRead]
    # The latest generated purchase order document (PO-03).
    document: GeneratedDocumentRef | None = None
    # How much has arrived (goods receipts, ADR 0139).
    receipt_status: ReceiptStatus = ReceiptStatus.NOT_RECEIVED


class SkippedLine(BaseModel):
    line_id: uuid.UUID
    line_no: int
    reason: str


class PurchaseOrderSplit(BaseModel):
    purchase_orders: list[PurchaseOrderDetail]
    skipped: list[SkippedLine]


# ---------------------------------------------------------------- transitions, results, boards


class RequirementTransition(StrictModel):
    to: RequirementStatus
    reason: Reason | None = None


class QuotationTransition(StrictModel):
    to: QuotationStatus
    reason: Reason | None = None


class SalesOrderTransition(StrictModel):
    to: SalesOrderStatus
    reason: Reason | None = None


class PurchaseOrderTransition(StrictModel):
    to: PurchaseOrderStatus
    reason: Reason | None = None


class AcceptResult(BaseModel):
    quotation: QuotationRead
    sales_order: SalesOrderDetail


class RequirementDetail(RequirementRead):
    lines: list[RequirementLineRead]
    quotations: list[QuotationRevision]


class Group[T](BaseModel):
    key: str
    label: str
    count: int
    # Value per currency (never summed across currencies). Empty for requirements, and for
    # purchase orders when costs aren't visible.
    totals: list[CurrencyTotal]
    items: list[T]
    # Load more of this group: the list endpoint with this group's filter and `cursor`.
    next_cursor: str | None = None


class Board[T](BaseModel):
    group_by: str
    groups: list[Group[T]]
