"""Request/response schemas for goods receipts, lots and stock, allocations, supplier bills and the
purchasing settings (ADRs 0139-0141).

Quantities and amounts are strings on the wire (never JSON floats), with their unit or currency.
Lot costs are `null` with `costs_visible: false` for roles that may not see costs (ADR 0025);
supplier bills are refused outright to those roles (403 `costs_hidden`).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StringConstraints,
    Tag,
    model_validator,
)

from app.core import copy
from app.core.buying_constants import (
    AllocationStatus,
    AllocationTarget,
    BillAllocationSubject,
    CostCategory,
    ExpiryState,
    GoodsReceiptStatus,
    LotSource,
    LotStatus,
    ManualMovementKind,
    MatchStatus,
    MatchType,
    MovementKind,
    ReceiptDestination,
    VendorBillKind,
    VendorBillStatus,
    VendorBillTransition,
)
from app.core.exceptions import UnprocessableError
from app.rules.requirements import RequiredDocument
from app.schemas.common import CountryCode, CurrencyCode, Decimal4, DecimalIn, StrictModel, UnitCode
from app.schemas.orders import Currency
from app.schemas.rule_pack import PackUsed
from app.schemas.sales import OrderRequirementFacts

Quantity = Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)]
NonNegative = Annotated[DecimalIn, Field(ge=0, max_digits=18, decimal_places=4)]
Signed = Annotated[DecimalIn, Field(max_digits=18, decimal_places=4)]
Amount = Annotated[DecimalIn, Field(ge=0, max_digits=18, decimal_places=4)]
Percent = Annotated[DecimalIn, Field(ge=0, le=100, max_digits=8, decimal_places=4)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Ref100 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Ref120 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Description = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
]
Notes = Annotated[str, Field(max_length=5000)]


class _ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class _Dates(StrictModel):
    manufactured_on: date | None = None
    expires_on: date | None = None

    @model_validator(mode="after")
    def _in_order(self) -> _Dates:
        if (
            self.manufactured_on is not None
            and self.expires_on is not None
            and self.manufactured_on > self.expires_on
        ):
            raise ValueError("The manufacture date can't be after the expiry date.")
        return self


class _Place(StrictModel):
    """Where goods are: a warehouse location (masters-ext), or a shipment's container."""

    destination: ReceiptDestination = ReceiptDestination.WAREHOUSE
    location_id: uuid.UUID | None = None
    location_label: Label | None = None
    container_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_place(self) -> _Place:
        if self.destination is ReceiptDestination.CONTAINER:
            if self.container_id is None:
                raise ValueError("Choose the container the goods went into.")
            if self.location_id is not None:
                raise ValueError("Goods go into a container or a location, not both.")
        else:
            if self.location_id is None:
                raise ValueError("Choose the warehouse location the goods went to.")
            if self.container_id is not None:
                raise ValueError("Goods go into a container or a location, not both.")
        return self


# ---------------------------------------------------------------- goods receipts


class ReceiptLotIn(_Dates):
    batch_number: Ref100 | None = None
    origin_country: CountryCode | None = None


class GoodsReceiptLineIn(StrictModel):
    purchase_order_line_id: uuid.UUID
    received_qty: Quantity
    accepted_qty: NonNegative
    rejected_qty: NonNegative = Decimal(0)
    # Default: the purchase-order line's unit.
    unit: UnitCode | None = None
    rejection_reason: Reason | None = None
    # The batch of the accepted goods; a lot is recorded for every line with accepted goods.
    lot: ReceiptLotIn | None = None


class GoodsReceiptCreate(_Place):
    purchase_order_id: uuid.UUID
    # Default: today.
    received_on: date | None = None
    delivery_reference: Ref100 | None = None
    notes: Notes | None = None
    lines: Annotated[list[GoodsReceiptLineIn], Field(min_length=1, max_length=200)]


class GoodsReceiptUpdate(StrictModel):
    delivery_reference: Ref100 | None = None
    location_label: Label | None = None
    notes: Notes | None = None

    @model_validator(mode="after")
    def _something(self) -> GoodsReceiptUpdate:
        if not self.model_fields_set:
            raise ValueError("Say what changes.")
        return self


class GoodsReceiptReverse(StrictModel):
    reason: Reason


class GoodsReceiptLineRead(_ReadModel):
    id: uuid.UUID
    line_no: int
    purchase_order_line_id: uuid.UUID
    product_id: uuid.UUID
    product_sku: str | None = None
    product_name: str | None = None
    unit: str
    received_qty: Decimal4
    accepted_qty: Decimal4
    rejected_qty: Decimal4
    po_unit: str
    po_received_qty: Decimal4
    po_accepted_qty: Decimal4
    po_rejected_qty: Decimal4
    rejection_reason: str | None
    lot_id: uuid.UUID | None = None
    lot_ref: str | None = None


class GoodsReceiptRead(_ReadModel):
    id: uuid.UUID
    ref: str
    status: GoodsReceiptStatus
    purchase_order_id: uuid.UUID
    purchase_order_ref: str | None = None
    # Null when the caller's role hides suppliers (ADR 0145).
    supplier_id: uuid.UUID | None
    supplier_name: str | None = None
    received_on: date
    destination: ReceiptDestination
    location_id: uuid.UUID | None
    location_label: str | None
    container_id: uuid.UUID | None
    container_number: str | None = None
    delivery_reference: str | None
    notes: str | None
    reversed_at: datetime | None
    reversed_by: uuid.UUID | None
    reversal_reason: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class GoodsReceiptDetail(GoodsReceiptRead):
    lines: list[GoodsReceiptLineRead]


# ---------------------------------------------------------------- lots


class LotCreate(_Place, _Dates):
    """Opening stock (or stock found in a count), recorded by hand with a reason."""

    product_id: uuid.UUID
    quantity: Quantity
    # Default: the product's unit; another unit must convert exactly.
    unit: UnitCode | None = None
    batch_number: Ref100 | None = None
    origin_country: CountryCode | None = None
    supplier_id: uuid.UUID | None = None
    unit_cost: Amount | None = None
    cost_currency: Currency | None = None
    reason: Reason
    notes: Notes | None = None

    @model_validator(mode="after")
    def _cost_pair(self) -> LotCreate:
        if (self.unit_cost is None) != (self.cost_currency is None):
            raise ValueError("A unit cost needs its currency (and a currency its cost).")
        return self


class LotUpdate(StrictModel):
    batch_number: Ref100 | None = None
    manufactured_on: date | None = None
    expires_on: date | None = None
    origin_country: CountryCode | None = None
    location_label: Label | None = None
    notes: Notes | None = None
    # Put on hold (with a reason) or release.
    status: Annotated[LotStatus, Field(description="available or on_hold")] | None = None
    hold_reason: Reason | None = None

    @model_validator(mode="after")
    def _check(self) -> LotUpdate:
        if not self.model_fields_set:
            raise ValueError("Say what changes.")
        if self.status is LotStatus.REVERSED:
            raise ValueError("A lot is reversed through its goods receipt.")
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status can't be empty.")
        return self


class StockMovementRead(_ReadModel):
    id: uuid.UUID
    kind: MovementKind
    kind_label: str = ""
    quantity: Decimal4
    unit: str
    balance_after: Decimal4
    occurred_on: date
    reason: str | None
    reference: str | None
    goods_receipt_id: uuid.UUID | None
    allocation_id: uuid.UUID | None
    created_at: datetime
    created_by: uuid.UUID | None


class LotAllocationRead(_ReadModel):
    id: uuid.UUID
    target: AllocationTarget
    sales_order_id: uuid.UUID | None
    sales_order_line_id: uuid.UUID | None
    shipment_id: uuid.UUID | None
    shipment_line_id: uuid.UUID | None
    target_ref: str
    # In the lot's unit.
    quantity: Decimal4
    issued_qty: Decimal4
    remaining_qty: Decimal4 = Decimal(0)
    unit: str = ""
    entered_qty: Decimal4
    entered_unit: str
    status: AllocationStatus
    note: str | None
    created_at: datetime
    created_by: uuid.UUID | None
    released_at: datetime | None
    released_by: uuid.UUID | None
    release_reason: str | None


class LotRead(_ReadModel):
    id: uuid.UUID
    ref: str
    product_id: uuid.UUID
    product_sku: str | None = None
    product_name: str | None = None
    unit: str
    status: LotStatus
    status_label: str = ""
    hold_reason: str | None
    source: LotSource
    job_work_order_id: uuid.UUID | None = None
    job_work_receipt_id: uuid.UUID | None = None
    batch_number: str | None
    manufactured_on: date | None
    expires_on: date | None
    expiry_state: ExpiryState = ExpiryState.NO_EXPIRY
    expiry_state_label: str = ""
    origin_country: str | None
    supplier_id: uuid.UUID | None
    supplier_name: str | None = None
    goods_receipt_id: uuid.UUID | None
    goods_receipt_ref: str | None = None
    purchase_order_line_id: uuid.UUID | None
    destination: ReceiptDestination
    location_id: uuid.UUID | None
    location_label: str | None
    container_id: uuid.UUID | None
    received_qty: Decimal4
    on_hand_qty: Decimal4
    allocated_qty: Decimal4
    # Free to allocate or issue today (0 when held or expired).
    available_qty: Decimal4 = Decimal(0)
    costs_visible: bool = False
    unit_cost: Decimal4 | None = None
    cost_currency: str | None = None
    notes: str | None
    version: int
    created_at: datetime
    updated_at: datetime


class LotDetail(LotRead):
    allocations: list[LotAllocationRead]
    # The newest movements (up to 100), oldest first.
    movements: list[StockMovementRead]


class LotAllocationCreate(StrictModel):
    sales_order_line_id: uuid.UUID | None = None
    shipment_line_id: uuid.UUID | None = None
    quantity: Quantity
    # Default: the target line's unit.
    unit: UnitCode | None = None
    note: Reason | None = None

    @model_validator(mode="after")
    def _one_target(self) -> LotAllocationCreate:
        if (self.sales_order_line_id is None) == (self.shipment_line_id is None):
            raise ValueError("Allocate to one sales-order line or one shipment line.")
        return self


class LotMovementCreate(StrictModel):
    kind: ManualMovementKind
    # Issues and write-offs are positive; an adjustment is signed (never zero).
    quantity: Signed
    # Default: the lot's unit.
    unit: UnitCode | None = None
    reason: Reason
    # An issue may use up (part of) an allocation.
    allocation_id: uuid.UUID | None = None
    occurred_on: date | None = None
    reference: Ref120 | None = None


# ---------------------------------------------------------------- stock and FEFO


class StockRowRead(BaseModel):
    product_id: uuid.UUID
    product_sku: str | None = None
    product_name: str | None = None
    unit: str
    destination: ReceiptDestination | None = None
    location_id: uuid.UUID | None = None
    container_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    lot_ref: str | None = None
    batch_number: str | None = None
    lot_status: LotStatus | None = None
    # The lot's expiry, or the earliest of the group's lots.
    expires_on: date | None = None
    expiry_state: ExpiryState = ExpiryState.NO_EXPIRY
    lots: int
    on_hand: Decimal4
    allocated: Decimal4
    available: Decimal4
    # On hand but neither allocated nor free: held or expired.
    blocked: Decimal4


class FefoLotRead(BaseModel):
    lot_id: uuid.UUID
    ref: str
    batch_number: str | None
    expires_on: date | None
    manufactured_on: date | None
    free: Decimal4
    take: Decimal4


class FefoSkipRead(BaseModel):
    lot_id: uuid.UUID
    ref: str
    reason: str
    reason_label: str


class FefoSuggestion(BaseModel):
    product_id: uuid.UUID
    # The lots' unit (the product's).
    unit: str
    requested_quantity: Decimal4
    requested_unit: str
    quantity: Decimal4
    covered: Decimal4
    shortfall: Decimal4
    lots: list[FefoLotRead]
    skipped: list[FefoSkipRead]


# ---------------------------------------------------------------- supplier bills

# What a goods bill and the purchasing settings take: `none` belongs to service bills (ADR 0370).
GoodsMatchType = Literal[MatchType.TWO_WAY, MatchType.THREE_WAY]
# Fields only a goods bill (header) or a goods line has, and only a service line has.
GOODS_BILL_FIELDS = frozenset(
    {
        "purchase_order_id",
        "match_type",
        "freight_amount",
        "other_charges_amount",
        "tax_amount",
        "stated_total_amount",
    }
)
GOODS_LINE_FIELDS = frozenset({"purchase_order_line_id"})
SERVICE_LINE_FIELDS = frozenset({"cost_category", "allocations"})


def _wrong_kind(kind: VendorBillKind, fields: set[str]) -> UnprocessableError:
    """422 `service_bill_fields`: fields of the other kind of bill (ADR 0370). Raised from a
    validator so the client gets the code rather than a generic `extra_forbidden`."""
    return UnprocessableError(
        copy.BUYING_SERVICE["service_bill_fields"].format(
            kind=copy.VENDOR_BILL_KIND_LABELS[kind.value].lower(), fields=", ".join(sorted(fields))
        ),
        details={"code": "service_bill_fields", "kind": kind.value, "fields": sorted(fields)},
    )


def _foreign_line_fields(raw: Any, foreign: frozenset[str]) -> set[str]:
    found: set[str] = set()
    lines = raw.get("lines") if isinstance(raw, dict) else None
    if isinstance(lines, list):
        for line in lines:
            if isinstance(line, dict):
                found |= foreign & set(line)
    return found


class VendorBillLineIn(StrictModel):
    purchase_order_line_id: uuid.UUID
    quantity: Quantity
    # Default: the purchase-order line's unit.
    unit: UnitCode | None = None
    unit_price: Amount
    # Default: the purchase-order line's description.
    description: Description | None = None


class _BillCharges(StrictModel):
    freight_amount: Amount | None = None
    other_charges_amount: Amount | None = None
    tax_amount: Amount | None = None
    # The total printed on the supplier's bill; checked against ours when given.
    stated_total_amount: Amount | None = None


class _GoodsLinesOnly(StrictModel):
    """A goods bill's lines are on purchase-order lines: service-line fields are refused with
    422 `service_bill_fields`."""

    @model_validator(mode="before")
    @classmethod
    def _no_service_fields(cls, raw: Any) -> Any:
        found = _foreign_line_fields(raw, SERVICE_LINE_FIELDS)
        if found:
            raise _wrong_kind(VendorBillKind.GOODS, found)
        return raw


class VendorBillCreate(_BillCharges, _GoodsLinesOnly):
    # A goods bill against a purchase order (ADR 0141); optional, the default.
    kind: Literal[VendorBillKind.GOODS] = VendorBillKind.GOODS
    purchase_order_id: uuid.UUID
    supplier_bill_number: Ref100
    bill_date: date
    due_date: date | None = None
    # Default: the purchase order's; when given it must be the same.
    currency: CurrencyCode | None = None
    # Default: the workspace setting (three-way).
    match_type: GoodsMatchType | None = None
    notes: Notes | None = None
    lines: Annotated[list[VendorBillLineIn], Field(min_length=1, max_length=200)]

    @model_validator(mode="after")
    def _due(self) -> VendorBillCreate:
        if self.due_date is not None and self.due_date < self.bill_date:
            raise ValueError("The due date can't be before the bill date.")
        return self


class VendorBillUpdate(_BillCharges):
    supplier_bill_number: Ref100 | None = None
    bill_date: date | None = None
    due_date: date | None = None
    match_type: GoodsMatchType | None = None
    notes: Notes | None = None
    lines: Annotated[list[VendorBillLineIn], Field(min_length=1, max_length=200)] | None = None

    @model_validator(mode="before")
    @classmethod
    def _no_service_line_fields(cls, raw: Any) -> Any:
        """Lines with service-line fields: 422 `service_bill_fields` without a kind, since a PATCH
        doesn't say which kind of bill it edits (the service refuses goods-only fields on a
        service bill with its kind)."""
        found = _foreign_line_fields(raw, SERVICE_LINE_FIELDS)
        if found:
            raise UnprocessableError(
                copy.BUYING_SERVICE["bill_line_fields"].format(fields=", ".join(sorted(found))),
                details={"code": "service_bill_fields", "fields": sorted(found)},
            )
        return raw

    @model_validator(mode="after")
    def _check(self) -> VendorBillUpdate:
        if not self.model_fields_set:
            raise ValueError("Say what changes.")
        for name in ("supplier_bill_number", "bill_date", "match_type", "lines"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


# ---------------------------------------------------------------- #196 service bills (ADR 0370)

ServiceAmount = Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)]
AllocationNote = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class AllocationIn(StrictModel):
    """Part of a line's amount charged to one shipment or one sales order, in the bill's
    currency (rounded once to its minor unit)."""

    shipment_id: uuid.UUID | None = None
    sales_order_id: uuid.UUID | None = None
    amount: ServiceAmount
    note: AllocationNote | None = None

    @model_validator(mode="after")
    def _one_subject(self) -> AllocationIn:
        if (self.shipment_id is None) == (self.sales_order_id is None):
            raise ValueError("Charge each allocation to one shipment or one sales order.")
        return self

    @property
    def subject_type(self) -> BillAllocationSubject:
        if self.shipment_id is not None:
            return BillAllocationSubject.SHIPMENT
        return BillAllocationSubject.SALES_ORDER


Allocations = Annotated[list[AllocationIn], Field(max_length=100)]


class ServiceBillLineIn(StrictModel):
    """A cost line: one `amount`, or `quantity` + `unit` + `unit_price` (amount = their product,
    rounded once)."""

    cost_category: CostCategory
    description: Description
    amount: ServiceAmount | None = None
    quantity: Quantity | None = None
    unit: UnitCode | None = None
    unit_price: Amount | None = None
    tax_amount: NonNegative = Decimal(0)
    allocations: Allocations = Field(default_factory=list)

    @model_validator(mode="after")
    def _amount_or_price(self) -> ServiceBillLineIn:
        priced = (self.quantity, self.unit, self.unit_price)
        if self.amount is not None and any(v is not None for v in priced):
            raise ValueError("Give the amount, or the quantity, unit and unit price, not both.")
        if self.amount is None and any(v is None for v in priced):
            raise ValueError("Give the amount, or the quantity, unit and unit price.")
        return self


class ServiceBillCreate(StrictModel):
    """A bill for a service: no purchase order, no match (ADR 0370)."""

    kind: Literal[VendorBillKind.SERVICE]
    supplier_id: uuid.UUID
    supplier_bill_number: Ref100
    bill_date: date
    due_date: date | None = None
    currency: CurrencyCode
    notes: Notes | None = None
    lines: Annotated[list[ServiceBillLineIn], Field(min_length=1, max_length=200)]

    @model_validator(mode="before")
    @classmethod
    def _no_goods_fields(cls, raw: Any) -> Any:
        found = set(GOODS_BILL_FIELDS & set(raw)) if isinstance(raw, dict) else set()
        found |= _foreign_line_fields(raw, GOODS_LINE_FIELDS)
        if found:
            raise _wrong_kind(VendorBillKind.SERVICE, found)
        return raw

    @model_validator(mode="after")
    def _due(self) -> ServiceBillCreate:
        if self.due_date is not None and self.due_date < self.bill_date:
            raise ValueError("The due date can't be before the bill date.")
        return self


def _bill_kind(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("kind", VendorBillKind.GOODS.value))
    return str(getattr(raw, "kind", VendorBillKind.GOODS.value))


# `POST /vendor-bills`: a goods bill (no `kind`, or `"goods"`) or a service bill.
AnyBillCreate = Annotated[
    Annotated[VendorBillCreate, Tag(VendorBillKind.GOODS.value)]
    | Annotated[ServiceBillCreate, Tag(VendorBillKind.SERVICE.value)],
    Discriminator(_bill_kind),
]


class AllocationsPut(StrictModel):
    """`PUT /vendor-bills/{id}/lines/{line_id}/allocations`: the line's allocations, replaced."""

    allocations: Allocations


class VendorBillTransitionIn(StrictModel):
    to: VendorBillTransition
    # Required to cancel, to reopen, and to approve a bill that doesn't match.
    reason: Reason | None = None


class MatchIssueRead(BaseModel):
    code: str
    label: str
    severity: str
    detail: dict[str, str]


class VendorBillAllocationRead(BaseModel):
    id: uuid.UUID
    subject_type: BillAllocationSubject
    shipment_id: uuid.UUID | None
    shipment_ref: str | None = None
    sales_order_id: uuid.UUID | None
    sales_order_ref: str | None = None
    amount: Decimal4
    note: str | None
    created_at: datetime
    created_by: uuid.UUID | None


class VendorBillLineRead(BaseModel):
    id: uuid.UUID
    line_no: int
    # Goods lines (null on a service line).
    purchase_order_line_id: uuid.UUID | None
    product_id: uuid.UUID | None
    # Service lines (null on a goods line).
    cost_category: CostCategory | None = None
    cost_category_label: str | None = None
    description: str
    quantity: Decimal4
    unit: str
    unit_price: Decimal4
    line_amount: Decimal4
    po_unit: str | None = None
    po_quantity: Decimal4 | None
    expected_amount: Decimal4 | None
    match_status: MatchStatus
    match_status_label: str
    issues: list[MatchIssueRead]
    # A service line's tax (never allocated); 0 on goods lines.
    tax_amount: Decimal4 = Decimal(0)
    allocations: list[VendorBillAllocationRead] = Field(default_factory=list)


class VendorBillRead(BaseModel):
    id: uuid.UUID
    ref: str
    kind: VendorBillKind
    status: VendorBillStatus
    status_label: str
    supplier_id: uuid.UUID
    supplier_name: str | None = None
    # Null on a service bill.
    purchase_order_id: uuid.UUID | None
    purchase_order_ref: str | None = None
    supplier_bill_number: str
    bill_date: date
    due_date: date | None
    currency: str
    minor_units: int
    match_type: MatchType
    match_status: MatchStatus
    match_status_label: str
    issues: list[MatchIssueRead]
    matched_at: datetime
    subtotal_amount: Decimal4
    freight_amount: Decimal4
    other_charges_amount: Decimal4
    tax_amount: Decimal4
    total_amount: Decimal4
    stated_total_amount: Decimal4 | None
    settled_amount: Decimal4
    outstanding_amount: Decimal4
    # Service bills: what the lines charge to shipments and orders, and the rest (tax included).
    # Null on goods bills.
    allocated_amount: Decimal4 | None = None
    unallocated_amount: Decimal4 | None = None
    status_reason: str | None
    approved_at: datetime | None
    approved_by: uuid.UUID | None
    approval_note: str | None
    notes: str | None
    version: int
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime


class VendorBillDetail(VendorBillRead):
    lines: list[VendorBillLineRead]


# ---------------------------------------------------------------- settings


class PurchasingSettingsRead(_ReadModel):
    quantity_tolerance_pct: Decimal4
    price_tolerance_pct: Decimal4
    amount_tolerance_pct: Decimal4
    over_receipt_pct: Decimal4
    default_match_type: MatchType
    expiry_alert_days: int
    version: int


class PurchasingSettingsUpdate(StrictModel):
    quantity_tolerance_pct: Percent
    price_tolerance_pct: Percent
    amount_tolerance_pct: Percent
    over_receipt_pct: Percent
    default_match_type: GoodsMatchType
    expiry_alert_days: Annotated[int, Field(ge=0, le=365)]


# ---------------------------------------------------------------- import purchase orders


class DeclarationRef(BaseModel):
    code: str
    name: str
    system: str | None = None


class PurchaseOrderRequirements(BaseModel):
    """What the destination's rule packs require for an import (ADR 0139 §1): documents,
    licences and permits, plus the pack's import declarations."""

    purchase_order_id: uuid.UUID
    source: str
    packs: list[PackUsed]
    facts: OrderRequirementFacts
    documents: list[RequiredDocument]
    declarations: list[DeclarationRef]
