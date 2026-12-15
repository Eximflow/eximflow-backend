"""Shipment request/response schemas: the shipment, its cargo lines, bookings, containers,
milestones and tasks, plus the list/board, Gantt, calendar and map views."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.core import copy
from app.core.constants import ActorType, ProductCategory, TradeDirection, TradeFlow
from app.core.copy import MILESTONE_LABELS
from app.core.execution_constants import FreightTerms, InsuranceResponsibility, VgmMassUnit
from app.core.shipment_constants import (
    PARALLEL_TRACKS,
    TRACK_STATES,
    BookingStatus,
    CalendarItemKind,
    CutoffKind,
    DocumentsState,
    IncotermCode,
    MilestoneCode,
    MilestoneSource,
    MoneyState,
    OpsState,
    PackingMaterial,
    PaymentMethod,
    RegulatoryState,
    RiskLevel,
    ShipmentGroupBy,
    ShipmentPhase,
    ShipmentStage,
    ShipmentStatus,
    TaskAssigneeType,
    TaskSource,
    TaskStatus,
    TimelineItemKind,
    Track,
    TrackChangeSource,
    TransportMode,
    VgmMethod,
)
from app.core.shipment_status import is_complete, legacy_stage, snapshot_of
from app.schemas.common import (
    CountryCode,
    CurrencyCode,
    Decimal4,
    DecimalIn,
    Name,
    PositiveMoney,
    ShortText,
    StrictModel,
    UnitCode,
)
from app.schemas.orders import (
    Percent,  # --- #640 line tax rate
    TradeFlowRead,  # --- #38 trade flow
)
from app.schemas.tracking import TrackingMapEvent, TrackingMapPosition
from app.schemas.trade_return import ReimportOfRead  # --- #294 returns
from app.validators.container import validate_container_number, validate_container_type
from app.validators.incoterms import TransportMode as IncotermMode
from app.validators.incoterms import validate_incoterm
from app.validators.locode import validate_locode
from app.validators.result import Result


def _upper(value: object) -> object:
    return value.strip().upper() if isinstance(value, str) else value


def _check[T](result: Result[T]) -> T:
    """Turn a deterministic validator's result into a pydantic error (422) or its value."""
    if not result.ok or result.value is None:
        raise ValueError(result.message or "Not valid.")
    return result.value


def _locode(value: str) -> str:
    return _check(validate_locode(value))


def _container_number(value: str) -> str:
    return _check(validate_container_number(value))


def _size_type(value: str) -> str:
    """ISO 6346 size/type, accepting unambiguous trade shorthand (40HC -> 45G1)."""
    return _check(validate_container_type(value)).code


# UN/LOCODE, ISO 6346 numbers and size/type codes are checked by `app.validators`.
Unlocode = Annotated[str, AfterValidator(_locode)]
HsCode = Annotated[
    str,
    BeforeValidator(lambda v: v.replace(".", "").strip() if isinstance(v, str) else v),
    StringConstraints(pattern=r"^[0-9]{4,12}$"),
]
PackageCode = Annotated[
    str, BeforeValidator(_upper), StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9_-]{1,7}$")
]
ContainerNumber = Annotated[str, AfterValidator(_container_number)]
SizeType = Annotated[str, AfterValidator(_size_type)]
Reference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
LongText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Quantity = Annotated[DecimalIn, Field(gt=0, max_digits=18, decimal_places=4)]
Measure = Annotated[DecimalIn, Field(ge=0, max_digits=18, decimal_places=4)]
FreeDays = Annotated[int, Field(ge=0, le=365)]
Count = Annotated[int, Field(ge=0, le=1_000_000)]


def check_incoterm(incoterm: str, place: str | None, mode: str) -> str | None:
    """Incoterms 2020 rule against the transport mode (FOB/FAS/CFR/CIF are sea only).
    Returns the problem, or None. The named place is recommended but not required yet."""
    result = validate_incoterm(incoterm, place, mode=IncotermMode(mode), require_place=False)
    return None if result.ok else result.message


def _eta_after_etd(etd: datetime | None, eta: datetime | None) -> None:
    if etd is not None and eta is not None and eta < etd:
        raise ValueError("ETA can't be before ETD.")


# ---------------------------------------------------------------- shipment


class ShipmentCreate(StrictModel):
    trade_direction: TradeDirection = TradeDirection.EXPORT
    # --- #38 trade flow (ADR 0301)
    trade_flow: TradeFlow = TradeFlow.DIRECT
    customer_id: uuid.UUID
    shipper_id: uuid.UUID | None = None
    consignee_id: uuid.UUID | None = None
    consignee_text: LongText | None = None
    notify_party_id: uuid.UUID | None = None
    notify_text: LongText | None = None
    # The parties block (SHP-03b): freight terms and insurance default from the Incoterm.
    forwarder_id: uuid.UUID | None = None
    cha_id: uuid.UUID | None = None
    freight_terms: FreightTerms | None = None
    insurance_responsibility: InsuranceResponsibility | None = None
    mode: TransportMode = TransportMode.SEA
    origin_country: CountryCode | None = None
    destination_country: CountryCode
    place_of_receipt: ShortText | None = None
    pol: Unlocode | None = None
    pod: Unlocode | None = None
    place_of_delivery: ShortText | None = None
    incoterm: IncotermCode
    incoterm_place: ShortText | None = None
    payment_method: PaymentMethod
    payment_terms_days: Annotated[int, Field(ge=0, le=720)] | None = None
    sales_order_id: uuid.UUID | None = None
    lc_id: uuid.UUID | None = None
    packing_material: PackingMaterial | None = None
    is_fcl: bool = True
    owner_user_id: uuid.UUID | None = None
    etd: AwareDatetime | None = None
    eta: AwareDatetime | None = None
    notes: Annotated[str, Field(max_length=5000)] | None = None

    @model_validator(mode="after")
    def _dates(self) -> ShipmentCreate:
        _eta_after_etd(self.etd, self.eta)
        problem = check_incoterm(self.incoterm, self.incoterm_place, self.mode)
        if problem:
            raise ValueError(problem)
        return self


_REQUIRED_ON_UPDATE = ("customer_id", "destination_country", "incoterm", "payment_method", "mode")


class ShipmentUpdate(StrictModel):
    """Everything but the status tracks (use transitions), the reference and the direction."""

    # --- #38 trade flow (ADR 0301): only a sent value changes it; it can't be emptied; locked
    # once a customs declaration exists (409 trade_flow_locked).
    trade_flow: TradeFlow | None = None
    customer_id: uuid.UUID | None = None
    shipper_id: uuid.UUID | None = None
    consignee_id: uuid.UUID | None = None
    consignee_text: LongText | None = None
    notify_party_id: uuid.UUID | None = None
    notify_text: LongText | None = None
    forwarder_id: uuid.UUID | None = None
    cha_id: uuid.UUID | None = None
    freight_terms: FreightTerms | None = None
    insurance_responsibility: InsuranceResponsibility | None = None
    mode: TransportMode | None = None
    origin_country: CountryCode | None = None
    destination_country: CountryCode | None = None
    place_of_receipt: ShortText | None = None
    pol: Unlocode | None = None
    pod: Unlocode | None = None
    place_of_delivery: ShortText | None = None
    incoterm: IncotermCode | None = None
    incoterm_place: ShortText | None = None
    payment_method: PaymentMethod | None = None
    payment_terms_days: Annotated[int, Field(ge=0, le=720)] | None = None
    sales_order_id: uuid.UUID | None = None
    lc_id: uuid.UUID | None = None
    packing_material: PackingMaterial | None = None
    is_fcl: bool | None = None
    owner_user_id: uuid.UUID | None = None
    etd: AwareDatetime | None = None
    eta: AwareDatetime | None = None
    notes: Annotated[str, Field(max_length=5000)] | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> ShipmentUpdate:
        for name in (*_REQUIRED_ON_UPDATE, "is_fcl", "trade_flow"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        _eta_after_etd(self.etd, self.eta)
        return self


class RiskReasonRead(BaseModel):
    code: str
    severity: RiskLevel
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------- status tracks (ADR 0071)


class TrackRead(BaseModel):
    """One status track: where it is, since when, and whether nothing more is expected."""

    state: str
    label: str
    since: datetime
    complete: bool


class OpsTrackRead(TrackRead):
    state: OpsState


class DocumentsTrackRead(TrackRead):
    state: DocumentsState


class MoneyTrackRead(TrackRead):
    state: MoneyState


class RegulatoryTrackRead(TrackRead):
    state: RegulatoryState


class ShipmentTracks(BaseModel):
    ops: OpsTrackRead
    documents: DocumentsTrackRead
    money: MoneyTrackRead
    regulatory: RegulatoryTrackRead


def tracks_of(row: Any) -> dict[str, Any]:
    """`tracks`, `phase` inputs and the deprecated `stage` of a shipment row (ORM or similar)."""
    snapshot = snapshot_of(row)
    tracks: dict[str, Any] = {}
    for track in PARALLEL_TRACKS:
        state = snapshot.state(track)
        tracks[track.value] = {
            "state": state,
            "label": copy.track_state_label(track.value, state),
            "since": getattr(row, f"{track.value}_since"),
            "complete": is_complete(
                track,
                state,
                trade_direction=snapshot.trade_direction,
                realisation_required=snapshot.realisation_required,
            ),
        }
    return {"tracks": tracks, "stage": legacy_stage(snapshot)}


def _from_row(cls: type[BaseModel], data: Any) -> Any:
    """Build from a shipment ORM row: its columns plus `tracks` and the `stage` alias."""
    if isinstance(data, dict) or not hasattr(data, "ops_state"):
        return data
    values = {name: getattr(data, name) for name in cls.model_fields if hasattr(data, name)}
    return {**values, **tracks_of(data)}


_STAGE_DEPRECATED = (
    "Deprecated (ADR 0071): the single stage computed from the tracks, kept for one release."
    " Use `phase` and `tracks`."
)


class ShipmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ref: str
    trade_direction: TradeDirection
    # --- #38 trade flow (ADR 0301)
    trade_flow: TradeFlowRead = TradeFlow.DIRECT
    customer_id: uuid.UUID
    # Read-only (#1009): the legal entity the shipment belongs to; set by the database, never by PATCH.
    entity_id: uuid.UUID | None = None
    shipper_id: uuid.UUID | None
    consignee_id: uuid.UUID | None
    consignee_text: str | None
    notify_party_id: uuid.UUID | None
    notify_text: str | None
    forwarder_id: uuid.UUID | None = None
    cha_id: uuid.UUID | None = None
    freight_terms: FreightTerms | None = None
    insurance_responsibility: InsuranceResponsibility | None = None
    mode: TransportMode
    origin_country: str | None
    destination_country: str
    place_of_receipt: str | None
    pol: str | None
    pod: str | None
    place_of_delivery: str | None
    incoterm: IncotermCode
    incoterm_place: str | None
    payment_method: PaymentMethod
    payment_terms_days: int | None
    sales_order_id: uuid.UUID | None
    lc_id: uuid.UUID | None
    packing_material: PackingMaterial | None
    is_fcl: bool
    status: ShipmentStatus
    status_since: datetime
    phase: ShipmentPhase
    tracks: ShipmentTracks
    stage: ShipmentStage = Field(deprecated=_STAGE_DEPRECATED)
    hold_reason: str | None
    cancel_reason: str | None
    owner_user_id: uuid.UUID | None
    etd: datetime | None
    eta: datetime | None
    value_amount: Decimal4 | None
    value_currency: str | None
    risk_level: RiskLevel
    risk_reasons: list[RiskReasonRead]
    risk_computed_at: datetime | None
    open_blocking_discrepancies: int
    payment_overdue: bool
    notes: str | None
    version: int
    created_at: datetime
    updated_at: datetime
    # --- #294 returns: what a re-import shipment brings back (ADR 0413); null on others.
    reimport_of: ReimportOfRead | None = None
    # --- end #294

    # --- #199 split merge (ADR 0351): lineage.
    split_from_shipment_id: uuid.UUID | None = None
    merged_into_shipment_id: uuid.UUID | None = None
    # --- end #199

    @model_validator(mode="before")
    @classmethod
    def _row(cls, data: Any) -> Any:
        return _from_row(cls, data)


class TransitionRequest(StrictModel):
    """Move one status track, or the shipment (`track: shipment`: hold, resume, close, cancel)."""

    track: Track
    to: Annotated[str, StringConstraints(min_length=2, max_length=16)]
    reason: Reason | None = None

    @model_validator(mode="after")
    def _known_state(self) -> TransitionRequest:
        if self.to not in TRACK_STATES[self.track]:
            allowed = ", ".join(TRACK_STATES[self.track])
            raise ValueError(f"{self.track.value} can be: {allowed}.")
        return self


class TransitionOptionRead(BaseModel):
    """A move the change-status dialog can offer, with what it still needs (SHP-16)."""

    track: Track
    to: str
    label: str
    backward: bool
    needs_reason: bool
    allowed: bool
    # Stable requirement codes (`milestone:SAILED`, `track:regulatory:cleared` ...) and their copy.
    missing: list[str]
    missing_labels: list[str]


class TrackChangeRead(BaseModel):
    """One entry of a shipment's status history."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    track: Track
    from_state: str
    to_state: str
    from_label: str
    to_label: str
    source: TrackChangeSource
    reason: str | None
    evidence: list[str]
    proposal: str
    actor_type: ActorType
    actor_id: uuid.UUID | None
    at: datetime

    @model_validator(mode="before")
    @classmethod
    def _labels(cls, data: Any) -> Any:
        if isinstance(data, dict) or not hasattr(data, "to_state"):
            return data
        values = {name: getattr(data, name) for name in cls.model_fields if hasattr(data, name)}
        values["from_label"] = copy.track_state_label(data.track, data.from_state)
        values["to_label"] = copy.track_state_label(data.track, data.to_state)
        return values


class TrackChangePage(BaseModel):
    items: list[TrackChangeRead]
    next_cursor: str | None = None


# ---------------------------------------------------------------- cargo lines


def _weights_have_unit(
    net: Decimal | None, gross: Decimal | None, unit: str | None, *, partial: bool
) -> None:
    if (net is not None or gross is not None) and unit is None and not partial:
        raise ValueError("Give the weight unit (for example KGM) with the weights.")
    if net is not None and gross is not None and gross < net:
        raise ValueError("Gross weight can't be less than net weight.")


class ShipmentLineCreate(StrictModel):
    product_id: uuid.UUID | None = None
    sales_order_line_id: uuid.UUID | None = None
    description: LongText
    hs_code: HsCode | None = None
    quantity: Quantity
    quantity_unit: UnitCode
    packages_count: Count | None = None
    package_type: PackageCode | None = None
    net_weight: Measure | None = None
    gross_weight: Measure | None = None
    weight_unit: UnitCode | None = None
    volume: Measure | None = None
    volume_unit: UnitCode | None = None
    value_amount: PositiveMoney | None = None
    value_currency: CurrencyCode | None = None
    origin_country: CountryCode | None = None
    marks_and_numbers: LongText | None = None
    tax_rate_pct: Percent | None = None  # --- #640 line tax rate (ADR 0745)

    @model_validator(mode="after")
    def _units(self) -> ShipmentLineCreate:
        _weights_have_unit(self.net_weight, self.gross_weight, self.weight_unit, partial=False)
        if self.volume is not None and self.volume_unit is None:
            raise ValueError("Give the volume unit (for example MTQ) with the volume.")
        if (self.value_amount is None) != (self.value_currency is None):
            raise ValueError("Set the value and its currency together.")
        return self


class ShipmentLineUpdate(StrictModel):
    product_id: uuid.UUID | None = None
    sales_order_line_id: uuid.UUID | None = None
    description: LongText | None = None
    hs_code: HsCode | None = None
    quantity: Quantity | None = None
    quantity_unit: UnitCode | None = None
    packages_count: Count | None = None
    package_type: PackageCode | None = None
    net_weight: Measure | None = None
    gross_weight: Measure | None = None
    weight_unit: UnitCode | None = None
    volume: Measure | None = None
    volume_unit: UnitCode | None = None
    value_amount: PositiveMoney | None = None
    value_currency: CurrencyCode | None = None
    origin_country: CountryCode | None = None
    marks_and_numbers: LongText | None = None
    tax_rate_pct: Percent | None = None  # --- #640 line tax rate (ADR 0745)

    @model_validator(mode="after")
    def _required_stay_set(self) -> ShipmentLineUpdate:
        for name in ("description", "quantity", "quantity_unit"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        _weights_have_unit(self.net_weight, self.gross_weight, self.weight_unit, partial=True)
        return self


class ShipmentLineRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_id: uuid.UUID
    line_no: int
    product_id: uuid.UUID | None
    sales_order_line_id: uuid.UUID | None
    description: str
    hs_code: str | None
    quantity: Decimal4
    quantity_unit: str
    packages_count: int | None
    package_type: str | None
    net_weight: Decimal4 | None
    gross_weight: Decimal4 | None
    weight_unit: str | None
    volume: Decimal4 | None
    volume_unit: str | None
    value_amount: Decimal4 | None
    value_currency: str | None
    origin_country: str | None
    marks_and_numbers: str | None
    tax_rate_pct: Decimal4 | None = None  # --- #640 line tax rate (ADR 0745)


# ---------------------------------------------------------------- bookings and cut-offs


class _BookingFields(StrictModel):
    carrier_id: uuid.UUID | None = None
    forwarder_id: uuid.UUID | None = None
    booking_request_ref: Reference | None = None
    booking_number: Reference | None = None
    service_contract_ref: Reference | None = None
    vessel_name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=120)] | None = (
        None
    )
    vessel_imo: Annotated[str, StringConstraints(pattern=r"^[0-9]{7}$")] | None = None
    voyage_no: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)] | None = None
    service_code: Annotated[str, StringConstraints(strip_whitespace=True, max_length=32)] | None = (
        None
    )
    etd: AwareDatetime | None = None
    eta: AwareDatetime | None = None
    si_cutoff: AwareDatetime | None = None
    vgm_cutoff: AwareDatetime | None = None
    dg_cutoff: AwareDatetime | None = None
    cy_cutoff: AwareDatetime | None = None
    doc_cutoff: AwareDatetime | None = None
    empty_pickup_depot: ShortText | None = None
    free_days_origin: FreeDays | None = None
    free_days_destination: FreeDays | None = None


class BookingCreate(_BookingFields):
    """A new booking becomes the shipment's current one; earlier bookings are kept as history."""

    status: Literal[BookingStatus.REQUESTED, BookingStatus.RECEIVED, BookingStatus.CONFIRMED] = (
        BookingStatus.REQUESTED
    )

    @model_validator(mode="after")
    def _valid(self) -> BookingCreate:
        if self.carrier_id is None and self.forwarder_id is None:
            raise ValueError("Choose the carrier or the forwarder.")
        _eta_after_etd(self.etd, self.eta)
        return self


class BookingUpdate(_BookingFields):
    """Confirm with `POST .../confirm`; other status changes go here."""

    status: (
        Literal[
            BookingStatus.RECEIVED,
            BookingStatus.PENDING_AMENDMENT,
            BookingStatus.REJECTED,
            BookingStatus.CANCELLED,
            BookingStatus.COMPLETED,
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _valid(self) -> BookingUpdate:
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("status can't be empty.")
        _eta_after_etd(self.etd, self.eta)
        return self


class BookingConfirm(_BookingFields):
    """The carrier's confirmation: its booking number, and usually vessel, dates and cut-offs."""

    booking_number: Reference

    @model_validator(mode="after")
    def _valid(self) -> BookingConfirm:
        _eta_after_etd(self.etd, self.eta)
        return self


_CUTOFF_FIELDS = ("si_cutoff", "vgm_cutoff", "dg_cutoff", "cy_cutoff", "doc_cutoff")


class BookingRolloverRequest(StrictModel):
    """The carrier rolled the cargo to another vessel or sailing (SHP-08). Cut-offs not given
    move with the ETD; the booking keeps its number and the roll-over is kept as history."""

    vessel_name: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
    ]
    vessel_imo: Annotated[str, StringConstraints(pattern=r"^[0-9]{7}$")] | None = None
    voyage_no: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
    etd: AwareDatetime
    eta: AwareDatetime | None = None
    reason: Reason
    si_cutoff: AwareDatetime | None = None
    vgm_cutoff: AwareDatetime | None = None
    dg_cutoff: AwareDatetime | None = None
    cy_cutoff: AwareDatetime | None = None
    doc_cutoff: AwareDatetime | None = None
    # Move the cut-offs not given by the change of ETD (they are set relative to the sailing).
    shift_cutoffs: bool = True

    @model_validator(mode="after")
    def _valid(self) -> BookingRolloverRequest:
        _eta_after_etd(self.etd, self.eta)
        for name in _CUTOFF_FIELDS:
            at = getattr(self, name)
            if at is not None and at > self.etd:
                raise ValueError(f"{name} can't be after the new ETD.")
        return self

    def cutoffs(self) -> dict[str, datetime]:
        """The cut-offs the carrier gave for the new sailing."""
        return {n: getattr(self, n) for n in _CUTOFF_FIELDS if getattr(self, n) is not None}


class BookingCancel(StrictModel):
    """Cancel a booking with the reason (SHP-06). It stops being the current booking."""

    reason: Reason


class CutoffWrite(StrictModel):
    """Set or clear (null) one cut-off of a booking."""

    at: AwareDatetime | None


class CutoffRead(BaseModel):
    kind: CutoffKind
    label: str
    at: datetime
    done: bool


class BookingRolloverRead(BaseModel):
    """One roll-over: the sailing the booking was on, the one it moved to, and why."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    booking_id: uuid.UUID
    from_vessel_name: str | None
    from_voyage_no: str | None
    from_etd: datetime | None
    from_eta: datetime | None
    to_vessel_name: str | None
    to_voyage_no: str | None
    to_etd: datetime | None
    to_eta: datetime | None
    cutoffs_before: dict[str, Any]
    cutoffs_after: dict[str, Any]
    reason: str
    rolled_at: datetime
    created_by: uuid.UUID | None


class BookingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_id: uuid.UUID
    carrier_id: uuid.UUID | None
    forwarder_id: uuid.UUID | None
    booking_request_ref: str | None
    booking_number: str | None
    service_contract_ref: str | None
    status: BookingStatus
    vessel_name: str | None
    vessel_imo: str | None
    voyage_no: str | None
    service_code: str | None
    etd: datetime | None
    eta: datetime | None
    si_cutoff: datetime | None
    vgm_cutoff: datetime | None
    dg_cutoff: datetime | None
    cy_cutoff: datetime | None
    doc_cutoff: datetime | None
    empty_pickup_depot: str | None
    free_days_origin: int | None
    free_days_destination: int | None
    confirmed_at: datetime | None
    is_current: bool
    cancel_reason: str | None = None
    cancelled_at: datetime | None = None
    created_at: datetime
    # Roll-overs of this booking, newest first (SHP-03d, ADR 0090).
    rollovers: list[BookingRolloverRead] = Field(default_factory=list)


# ---------------------------------------------------------------- containers


class ContainerCreate(StrictModel):
    booking_id: uuid.UUID | None = None
    container_number: ContainerNumber | None = None
    size_type: SizeType | None = None
    seal_numbers: Annotated[
        list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]],
        Field(max_length=10),
    ] = Field(default_factory=list)
    tare_weight: Measure | None = None
    cargo_weight: Measure | None = None
    vgm_weight: Measure | None = None
    weight_unit: UnitCode | None = None
    vgm_method: VgmMethod | None = None
    vgm_submitted_at: AwareDatetime | None = None
    is_reefer: bool = False
    reefer_temp_c: (
        Annotated[DecimalIn, Field(ge=-70, le=40, max_digits=5, decimal_places=2)] | None
    ) = None

    @model_validator(mode="after")
    def _units(self) -> ContainerCreate:
        weights = (self.tare_weight, self.cargo_weight, self.vgm_weight)
        if any(w is not None for w in weights) and self.weight_unit is None:
            raise ValueError("Give the weight unit (for example KGM) with the weights.")
        return self


class ContainerUpdate(StrictModel):
    booking_id: uuid.UUID | None = None
    container_number: ContainerNumber | None = None
    size_type: SizeType | None = None
    seal_numbers: (
        Annotated[
            list[
                Annotated[
                    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)
                ]
            ],
            Field(max_length=10),
        ]
        | None
    ) = None
    tare_weight: Measure | None = None
    cargo_weight: Measure | None = None
    vgm_weight: Measure | None = None
    weight_unit: UnitCode | None = None
    vgm_method: VgmMethod | None = None
    vgm_submitted_at: AwareDatetime | None = None
    is_reefer: bool | None = None
    reefer_temp_c: (
        Annotated[DecimalIn, Field(ge=-70, le=40, max_digits=5, decimal_places=2)] | None
    ) = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> ContainerUpdate:
        for name in ("seal_numbers", "is_reefer"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class ContainerContentCreate(StrictModel):
    shipment_line_id: uuid.UUID
    packages_count: Count
    net_weight: Measure | None = None
    gross_weight: Measure | None = None
    weight_unit: UnitCode | None = None
    volume: Measure | None = None
    volume_unit: UnitCode | None = None

    @model_validator(mode="after")
    def _units(self) -> ContainerContentCreate:
        _weights_have_unit(self.net_weight, self.gross_weight, self.weight_unit, partial=False)
        if self.volume is not None and self.volume_unit is None:
            raise ValueError("Give the volume unit (for example MTQ) with the volume.")
        return self


class ContainerContentUpdate(StrictModel):
    """Re-allocate cargo (SHP-10): change the packages or weights, or move it to another container
    of the shipment. The cargo line stays; remove the content and add another for that."""

    container_id: uuid.UUID | None = None
    packages_count: Count | None = None
    net_weight: Measure | None = None
    gross_weight: Measure | None = None
    weight_unit: UnitCode | None = None
    volume: Measure | None = None
    volume_unit: UnitCode | None = None

    @model_validator(mode="after")
    def _units(self) -> ContainerContentUpdate:
        for name in ("container_id", "packages_count"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        _weights_have_unit(self.net_weight, self.gross_weight, self.weight_unit, partial=True)
        return self


class ContainerContentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    container_id: uuid.UUID
    shipment_line_id: uuid.UUID
    packages_count: int
    net_weight: Decimal4 | None
    gross_weight: Decimal4 | None
    weight_unit: str | None
    volume: Decimal4 | None
    volume_unit: str | None


class VgmDeclarationRead(BaseModel):
    """A container's verified gross mass as the shipper declared it (SHP-12, ADR 0091)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_id: uuid.UUID
    container_id: uuid.UUID
    container_number: str
    method: VgmMethod
    verified_gross_mass: Decimal4
    mass_unit: VgmMassUnit
    tare_mass: Decimal4 | None
    cargo_mass: Decimal4 | None
    packing_mass: Decimal4 | None
    max_gross_mass: Decimal4 | None
    weighed_at: datetime | None
    weighing_place: str | None
    weighing_reference: str | None
    method_approval_reference: str | None
    signatory_name: str
    signatory_position: str | None
    signed_at: datetime
    submitted_at: datetime | None
    is_current: bool
    superseded_at: datetime | None
    doc_number: str | None
    document_id: uuid.UUID | None
    generated_document_id: uuid.UUID | None
    created_at: datetime


class ContainerRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_id: uuid.UUID
    booking_id: uuid.UUID | None
    container_number: str | None
    size_type: str | None
    seal_numbers: list[str]
    tare_weight: Decimal4 | None
    cargo_weight: Decimal4 | None
    vgm_weight: Decimal4 | None
    weight_unit: str | None
    vgm_method: VgmMethod | None
    vgm_submitted_at: datetime | None
    is_reefer: bool
    reefer_temp_c: Decimal | None
    contents: list[ContainerContentRead] = Field(default_factory=list)
    # The current VGM declaration (method, signatory, document), when one was made.
    vgm_declaration: VgmDeclarationRead | None = None


# ---------------------------------------------------------------- milestones


class MilestoneRecord(StrictModel):
    code: MilestoneCode
    planned_at: AwareDatetime | None = None
    actual_at: AwareDatetime | None = None
    location: Unlocode | None = None
    source: MilestoneSource = MilestoneSource.MANUAL
    note: LongText | None = None

    @model_validator(mode="after")
    def _has_time(self) -> MilestoneRecord:
        if self.planned_at is None and self.actual_at is None:
            raise ValueError("Give the planned or the actual time.")
        return self


class MilestoneUpdate(StrictModel):
    """Change a recorded milestone: a revised ETA, a corrected time (SHP-15). Each change of a time
    is kept as a revision with its remark."""

    planned_at: AwareDatetime | None = None
    actual_at: AwareDatetime | None = None
    location: Unlocode | None = None
    note: LongText | None = None
    # Why the time changed ("carrier advised new ETA"): kept on the revision.
    remark: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
        | None
    ) = None
    source: MilestoneSource = MilestoneSource.MANUAL


class MilestoneRevisionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    planned_before: datetime | None
    planned_after: datetime | None
    actual_before: datetime | None
    actual_after: datetime | None
    remark: str | None
    source: MilestoneSource
    actor_type: ActorType
    actor_id: uuid.UUID | None
    revised_at: datetime


class MilestoneRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_id: uuid.UUID
    code: MilestoneCode
    label: str = ""
    planned_at: datetime | None
    actual_at: datetime | None
    location: str | None
    source: MilestoneSource
    note: str | None
    # Earlier times of this milestone (ETA revisions), newest first.
    revisions: list[MilestoneRevisionRead] = Field(default_factory=list)

    @model_validator(mode="after")
    def _label(self) -> MilestoneRead:
        self.label = MILESTONE_LABELS.get(self.code.value, self.code.value)
        return self


# ---------------------------------------------------------------- tasks


class TaskCreate(StrictModel):
    title: Name
    detail: Annotated[str, Field(max_length=5000)] | None = None
    assignee_type: TaskAssigneeType = TaskAssigneeType.HUMAN
    assignee_user_id: uuid.UUID | None = None
    due_at: AwareDatetime | None = None
    subject_type: Annotated[str, StringConstraints(pattern=r"^[a-z_]{2,40}$")] | None = None
    subject_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _subject_pair(self) -> TaskCreate:
        if (self.subject_type is None) != (self.subject_id is None):
            raise ValueError("Set the subject type and id together.")
        return self


class TaskUpdate(StrictModel):
    title: Name | None = None
    detail: Annotated[str, Field(max_length=5000)] | None = None
    assignee_user_id: uuid.UUID | None = None
    due_at: AwareDatetime | None = None
    status: TaskStatus | None = None

    @model_validator(mode="after")
    def _required_stay_set(self) -> TaskUpdate:
        for name in ("title", "status"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be empty.")
        return self


class TaskRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    shipment_id: uuid.UUID | None
    subject_type: str | None
    subject_id: uuid.UUID | None
    title: str
    detail: str | None
    assignee_type: TaskAssigneeType
    assignee_user_id: uuid.UUID | None
    status: TaskStatus
    due_at: datetime | None
    completed_at: datetime | None
    source: TaskSource
    created_at: datetime


# ---------------------------------------------------------------- detail


class ShipmentDetail(ShipmentRead):
    customer_name: str | None
    phase_label: str
    # Every move the change-status dialog can offer now (allowed or not, with what's missing).
    transitions: list[TransitionOptionRead]
    lines: list[ShipmentLineRead]
    bookings: list[BookingRead]
    current_booking: BookingRead | None
    cutoffs: list[CutoffRead]
    containers: list[ContainerRead]
    milestones: list[MilestoneRead]
    open_tasks: list[TaskRead]


# ---------------------------------------------------------------- list and board


class ShipmentRow(BaseModel):
    id: uuid.UUID
    ref: str
    trade_direction: TradeDirection
    status: ShipmentStatus
    phase: ShipmentPhase
    tracks: ShipmentTracks
    stage: ShipmentStage = Field(deprecated=_STAGE_DEPRECATED)
    risk_level: RiskLevel
    risk_reasons: list[RiskReasonRead]
    customer_id: uuid.UUID
    entity_id: uuid.UUID | None = None
    customer_name: str | None
    origin_country: str | None = None
    destination_country: str
    pol: str | None
    pod: str | None
    etd: datetime | None
    eta: datetime | None
    value_amount: Decimal4 | None
    value_currency: str | None
    vessel_name: str | None
    voyage_no: str | None
    booking_number: str | None
    owner_user_id: uuid.UUID | None
    version: int
    updated_at: datetime


class MoneyTotal(BaseModel):
    currency: str
    amount: Decimal4


class ShipmentGroup(BaseModel):
    key: str | None
    label: str
    count: int
    # One total per currency; amounts in different currencies are never added together.
    totals: list[MoneyTotal]
    # The rows of this page that fall in the group.
    items: list[ShipmentRow]


class ShipmentList(BaseModel):
    items: list[ShipmentRow]
    next_cursor: str | None = None
    group_by: ShipmentGroupBy = ShipmentGroupBy.NONE
    groups: list[ShipmentGroup] | None = None


# ---------------------------------------------------------------- timeline, calendar, map


class GanttBar(BaseModel):
    shipment_id: uuid.UUID
    ref: str
    phase: ShipmentPhase
    tracks: ShipmentTracks
    stage: ShipmentStage = Field(deprecated=_STAGE_DEPRECATED)
    risk_level: RiskLevel
    customer_name: str | None
    start: datetime
    end: datetime
    etd: datetime | None
    eta: datetime | None
    cutoffs: list[CutoffRead]


class ShipmentGantt(BaseModel):
    window_start: datetime
    window_end: datetime
    bars: list[GanttBar]


class CalendarItem(BaseModel):
    kind: CalendarItemKind
    at: datetime
    shipment_id: uuid.UUID
    ref: str
    label: str
    cutoff_kind: CutoffKind | None = None
    task_id: uuid.UUID | None = None


class CalendarDay(BaseModel):
    date: date
    items: list[CalendarItem]


class ShipmentCalendar(BaseModel):
    week: str
    timezone: str
    start: datetime
    end: datetime
    days: list[CalendarDay]


class MapPort(BaseModel):
    unlocode: str
    name: str | None
    latitude: float | None
    longitude: float | None


class MapShipment(BaseModel):
    id: uuid.UUID
    ref: str
    phase: ShipmentPhase
    tracks: ShipmentTracks
    stage: ShipmentStage = Field(deprecated=_STAGE_DEPRECATED)
    risk_level: RiskLevel
    etd: datetime | None
    eta: datetime | None
    # From live tracking, when the shipment is tracked (ADR 0056).
    vessel_position: TrackingMapPosition | None = None
    latest_event: TrackingMapEvent | None = None


class MapLane(BaseModel):
    pol: MapPort
    pod: MapPort
    shipment_count: int
    shipments: list[MapShipment]


class ShipmentMap(BaseModel):
    lanes: list[MapLane]
    # Active shipments without both ports yet.
    unplaced_count: int


class TimelineItem(BaseModel):
    kind: TimelineItemKind
    at: datetime
    type: str
    label: str
    actor_type: ActorType | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ShipmentTimeline(BaseModel):
    shipment_id: uuid.UUID
    items: list[TimelineItem]


class ShipmentFilters(BaseModel):
    """Parsed list filters (query string)."""

    destination_country: list[CountryCode] = Field(default_factory=list)
    etd_from: date | None = None
    etd_to: date | None = None
    phase: list[ShipmentPhase] = Field(default_factory=list)
    ops: list[OpsState] = Field(default_factory=list)
    documents: list[DocumentsState] = Field(default_factory=list)
    money: list[MoneyState] = Field(default_factory=list)
    regulatory: list[RegulatoryState] = Field(default_factory=list)
    risk: list[RiskLevel] = Field(default_factory=list)
    customer_id: uuid.UUID | None = None
    cargo: ProductCategory | None = None
    trade_direction: TradeDirection | None = None
    q: str | None = None

    @field_validator("q")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None
