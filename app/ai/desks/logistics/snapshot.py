"""The Logistics desk's snapshot reader (ADR 0210 §4.1 row 2, ADR 0456 "Logistics desk").

One read per source through the turn's repositories, no writes and no model calls. Every value
becomes a typed fact with provenance; what a reader took from a document sent from outside the
company is `ai_untrusted_input` and only ever a date or a short code (a vessel name is compared
here and kept as a yes/no fact, never as text). Party names and contact ids come from master data.

Per-record lists (tracking alerts, exceptions, roll-overs) keep the oldest `PER_RECORD_CAP` so the
plan stays inside the selector's limits (`MAX_ITEMS`, `MAX_CANDIDATES`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.ai.desks.base import CaseRef, DeskScope
from app.ai.desks.snapshot import CODE, Fact, RecordVersion, Snapshot, fact
from app.core.constants import TradeDirection
from app.core.delivery import COUNTRY_TIME_ZONES
from app.core.desk_constants import DeskKey, Provenance
from app.core.document_constants import HUMAN_FIELD_STATUSES
from app.core.shipment_constants import (
    REQUIREMENT_DONE,
    BookingStatus,
    MilestoneCode,
)
from app.core.tracking_constants import ExceptionStatus, FreightQuoteSource, FreightQuoteStatus
from app.models.document import Document
from app.models.freight import FreightQuote
from app.models.party import Contact
from app.models.reference import Port
from app.models.shipment import Booking, Shipment
from app.repositories.document import DocumentFieldRepository, DocumentRepository
from app.repositories.freight import FreightQuoteRepository, QuoteFilters
from app.repositories.orders import ListFilters, PurchaseOrderRepository
from app.repositories.party import ContactRepository
from app.repositories.shipment import (
    BookingRepository,
    MilestoneRepository,
    ShipmentRepository,
    TaskRepository,
)
from app.repositories.shipment_execution import BookingRolloverRepository, VgmDeclarationRepository
from app.repositories.shipment_requirement import ShipmentDocRequirementRepository
from app.repositories.si_draft import SiDraftRepository
from app.repositories.tracking import ShipmentExceptionRepository
from app.services.calendars.ports import port_time_zone

SHIPMENT = "shipment"
# The booking confirmation's document type (migration 0013) and the fields compared.
BOOKING_CONFIRMATION_TYPE = "BKG"
BC_ETD, BC_VESSEL, BC_VOYAGE = "transport.etd", "transport.vessel", "transport.voyage"
PER_RECORD_CAP = 5
DEAD_BOOKINGS = frozenset({BookingStatus.CANCELLED.value, BookingStatus.REJECTED.value})
CONFIRMED_BOOKINGS = frozenset({BookingStatus.CONFIRMED.value, BookingStatus.COMPLETED.value})
# Cut-off kinds the desk plans with, by booking column.
CUTOFF_COLUMNS = {"si": "si_cutoff", "vgm": "vgm_cutoff", "cy": "cy_cutoff", "doc": "doc_cutoff"}
# Document field statuses a person decided (the value is then the person's).
PERSON_FIELD_STATUSES = frozenset(s.value for s in HUMAN_FIELD_STATUSES)
_MD, _P, _D = Provenance.MASTER_DATA, Provenance.PERSON, Provenance.DETERMINISTIC


def zone_for(code: str | None, ports: Mapping[str, Port]) -> tuple[str, bool]:
    """`(zone, exact)`: the port's IANA zone (the reference seed's), else its country's (from the
    UN/LOCODE, not exact), else UTC (not exact)."""
    if not code:
        return "UTC", False
    port = ports.get(code)
    if port is not None:
        return port_time_zone(port)
    return COUNTRY_TIME_ZONES.get(code[:2].upper(), "UTC"), False


def _norm(text: str | None) -> str:
    return " ".join((text or "").upper().split())


def _code(text: str | None) -> str | None:
    value = "".join((text or "").upper().split())
    return value if value and CODE.fullmatch(value) else None


def _date(value: object) -> date | None:
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


async def _contact(scope: DeskScope, party_id: uuid.UUID) -> tuple[Contact, str] | None:
    """The party's primary contact with an email (else any with email, else WhatsApp)."""
    contacts = await scope.repo(ContactRepository).for_party(party_id)
    ordered = sorted(contacts, key=lambda c: (not c.is_primary, c.name, str(c.id)))
    for c in ordered:
        if c.email:
            return c, "email"
    for c in ordered:
        if c.whatsapp:
            return c, "whatsapp"
    return None


async def _party(
    scope: DeskScope,
    facts: dict[str, Fact],
    role: str,
    party_id: uuid.UUID | None,
    names: dict[uuid.UUID, str],
) -> None:
    if party_id is None:
        return
    facts[f"{role}.party_id"] = fact(str(party_id), _MD, f"party:{party_id}")
    facts[f"{role}.name"] = fact(names.get(party_id, "")[:120] or None, _MD)
    found = await _contact(scope, party_id)
    if found is not None:
        contact, channel = found
        facts[f"{role}.contact_id"] = fact(str(contact.id), _MD, f"contact:{contact.id}")
        facts[f"{role}.channel"] = fact(channel, _MD)


async def read_snapshot(scope: DeskScope, case: CaseRef, *, now: datetime) -> Snapshot:
    sid = case.subject_id
    ships = scope.repo(ShipmentRepository)
    shipment = await ships.get(sid)
    if shipment is None:
        return Snapshot(desk=DeskKey.LOGISTICS, subject_type=SHIPMENT, subject_id=sid, taken_at=now)
    src = f"shipment:{sid}"
    facts: dict[str, Fact] = {
        "shipment.status": fact(shipment.status, _D, src),
        "shipment.ops_state": fact(shipment.ops_state, _D, src),
        "shipment.ref": fact(shipment.ref, _P, src),
        "shipment.etd": fact(shipment.etd, _P, src),
        "shipment.trade_direction": fact(shipment.trade_direction, _P, src),
    }
    ports = await ships.ports([shipment.pol] if shipment.pol else [])
    pol = ports.get(shipment.pol) if shipment.pol else None
    facts["port.pol.code"] = fact(shipment.pol, _P, src)
    facts["port.pol.name"] = fact(pol.name[:120] if pol else shipment.pol, _MD)
    zone, exact = zone_for(shipment.pol, ports)
    facts["port.pol.time_zone"] = fact(zone, _D)
    facts["port.pol.zone_exact"] = fact(exact, _D)

    booking = await scope.repo(BookingRepository).current_for(sid)
    live = booking if booking is not None and booking.status not in DEAD_BOOKINGS else None
    await _booking_facts(facts, live)

    milestones = await scope.repo(MilestoneRepository).for_shipment(sid)
    done = {m.code for m in milestones if m.actual_at is not None}
    planned_ready = next(
        (m.planned_at for m in milestones if m.code == MilestoneCode.CARGO_READY.value), None
    )
    facts["milestone.si_submitted"] = fact(MilestoneCode.SI_SUBMITTED.value in done, _D)
    facts["milestone.vgm_submitted"] = fact(MilestoneCode.VGM_SUBMITTED.value in done, _D)
    facts["milestone.gate_in"] = fact(MilestoneCode.GATE_IN.value in done, _D)
    facts["milestone.docs_submitted"] = fact(MilestoneCode.DOCS_SUBMITTED.value in done, _D)
    facts["milestone.cargo_ready"] = fact(MilestoneCode.CARGO_READY.value in done, _D)
    facts["milestone.sailed"] = fact(MilestoneCode.SAILED.value in done, _D)

    draft = await scope.repo(SiDraftRepository).for_shipment(sid)
    si_doc = (draft.document_id or draft.generated_document_id) if draft else None
    facts["si.sent"] = fact(bool(draft and draft.sent_at), _D)
    facts["si.document_id"] = fact(str(si_doc) if si_doc else None, _D)
    facts["vgm.declared"] = fact(
        await scope.repo(VgmDeclarationRepository).any_for_shipment(sid), _D
    )
    requirements = await scope.repo(ShipmentDocRequirementRepository).for_shipment(
        sid, only_required=True
    )
    done_states = {s.value for s in REQUIREMENT_DONE}
    facts["docs.open_required"] = fact(
        sum(1 for r in requirements if r.status not in done_states), _D
    )

    # The supplier and the cargo-ready date: the shipment's planned milestone, else the latest
    # date on the linked purchase orders (cargo is ready when every order is).
    suppliers: list[uuid.UUID] = []
    ready: date | None = None
    ready_source = None
    if planned_ready is not None:
        ready = planned_ready.astimezone(_zone(facts)).date()
        ready_source = "milestone"
    if shipment.sales_order_id is not None:
        orders, _ = await scope.repo(PurchaseOrderRepository).search(
            ListFilters(sales_order_id=shipment.sales_order_id), cursor=None, limit=20
        )
        if orders:
            for o in sorted(orders, key=lambda o: (o.created_at, str(o.id))):
                if o.supplier_id not in suppliers:
                    suppliers.append(o.supplier_id)
            suppliers = suppliers[:PER_RECORD_CAP]
            dates = [o.cargo_ready_date for o in orders if o.cargo_ready_date is not None]
            if ready is None and dates and len(dates) == len(orders):
                ready, ready_source = max(dates), "purchase_order"
    facts["cargo.ready_date"] = fact(ready, _P)
    facts["cargo.ready_source"] = fact(ready_source, _D)

    forwarder_id = (live.forwarder_id if live else None) or shipment.forwarder_id
    buyer_id = (
        shipment.customer_id if shipment.trade_direction == TradeDirection.EXPORT.value else None
    )
    names = await ships.party_names([p for p in (forwarder_id, buyer_id, *suppliers) if p])
    await _party(scope, facts, "forwarder", forwarder_id, names)
    await _party(scope, facts, "buyer", buyer_id, names)
    # The first purchase order's supplier hauls to the gate; every distinct supplier is asked
    # for its cargo-ready date.
    await _party(scope, facts, "supplier", suppliers[0] if suppliers else None, names)
    facts["suppliers"] = fact([p.hex for p in suppliers], _MD)
    for p in suppliers:
        await _party(scope, facts, f"supplier.{p.hex}", p, names)

    await _quote_facts(scope, facts, shipment, names, now=now)
    await _tracking_facts(scope, facts, sid)
    await _rollover_facts(scope, facts, live)
    await _booking_confirmation_facts(scope, facts, shipment, live)

    return Snapshot(
        desk=DeskKey.LOGISTICS,
        subject_type=SHIPMENT,
        subject_id=sid,
        taken_at=now,
        facts=facts,
        versions=(RecordVersion(subject_type=SHIPMENT, subject_id=sid, version=shipment.version),),
    )


def _zone(facts: dict[str, Fact]) -> ZoneInfo:
    return ZoneInfo(str(facts["port.pol.time_zone"].value))


async def _booking_facts(facts: dict[str, Fact], booking: Booking | None) -> None:
    facts["booking.present"] = fact(booking is not None, _D)
    if booking is None:
        return
    src = f"booking:{booking.id}"
    facts["booking.id"] = fact(str(booking.id), _D, src)
    facts["booking.status"] = fact(booking.status, _P, src)
    facts["booking.confirmed"] = fact(booking.status in CONFIRMED_BOOKINGS, _D, src)
    facts["booking.voyage_no"] = fact(booking.voyage_no, _P, src)
    for kind, column in CUTOFF_COLUMNS.items():
        facts[f"cutoff.{kind}"] = fact(getattr(booking, column), _P, src)


def selectable_quote(quote: FreightQuote, *, today: date) -> bool:
    """A quote `FreightQuoteService.ensure_selectable` accepts and nobody chose yet: received,
    checked by a person, still valid, with a landed total."""
    return (
        quote.status == FreightQuoteStatus.RECEIVED.value
        and not quote.needs_review
        and (quote.valid_until is None or quote.valid_until >= today)
        and quote.landed_amount is not None
        and bool(quote.landed_currency)
    )


def cheapest_quote(selectable: Sequence[FreightQuote]) -> FreightQuote | None:
    """The cheapest selectable quote, only when they all share one currency (no FX guesses)."""
    if not selectable or len({q.landed_currency for q in selectable}) != 1:
        return None
    return min(selectable, key=lambda q: (q.landed_amount or 0, q.created_at, str(q.id)))


async def _quote_facts(
    scope: DeskScope,
    facts: dict[str, Fact],
    shipment: Shipment,
    names: dict[uuid.UUID, str],
    *,
    now: datetime,
) -> None:
    quotes, _ = await scope.repo(FreightQuoteRepository).search(
        QuoteFilters(shipment_id=shipment.id),
        cursor=None,
        limit=20,
    )
    selectable = [q for q in quotes if selectable_quote(q, today=now.date())]
    facts["quotes.count"] = fact(len(selectable), _D)
    best = cheapest_quote(selectable)
    if best is None:
        return
    prov = _P if best.source == FreightQuoteSource.MANUAL.value else Provenance.AI_UNTRUSTED_INPUT
    src = f"freight_quote:{best.id}"
    facts["quote.id"] = fact(str(best.id), _D, src)
    facts["quote.version"] = fact(best.version, _D, src)
    facts["quote.amount"] = fact(best.landed_amount, prov, src)
    facts["quote.currency"] = fact(best.landed_currency, prov, src)
    facts["quote.provider_party_id"] = fact(str(best.provider_party_id), _MD, src)
    provider = names.get(best.provider_party_id)
    if provider is None:
        found = await scope.repo(ShipmentRepository).party_names([best.provider_party_id])
        provider = found.get(best.provider_party_id)
    facts["quote.provider_name"] = fact(provider[:120] if provider else None, _MD)
    facts["quote.lane"] = fact(
        f"{best.origin}-{best.destination}/{best.container_count}x{best.equipment}", _D, src
    )


async def _tracking_facts(scope: DeskScope, facts: dict[str, Fact], sid: uuid.UUID) -> None:
    # A tracking alert someone must act on is an open task the tracking service raised.
    prefix = f"tracking:{sid}:"
    tasks = await scope.repo(TaskRepository).for_shipment(sid, open_only=True)
    alerts = sorted(
        (t for t in tasks if t.dedupe_key and t.dedupe_key.startswith(prefix)),
        key=lambda t: (t.created_at, str(t.id)),
    )[:PER_RECORD_CAP]
    facts["tracking.alerts_open"] = fact([t.id.hex for t in alerts], _D)
    exceptions = sorted(
        (
            e
            for e in await scope.repo(ShipmentExceptionRepository).for_shipment(sid)
            if e.status == ExceptionStatus.OPEN.value
        ),
        key=lambda e: (e.created_at, str(e.id)),
    )[:PER_RECORD_CAP]
    facts["exceptions.open"] = fact([e.id.hex for e in exceptions], _D)
    for e in exceptions:
        facts[f"exception.{e.id.hex}.kind"] = fact(e.kind, _D, f"shipment_exception:{e.id}")


async def _rollover_facts(
    scope: DeskScope, facts: dict[str, Fact], booking: Booking | None
) -> None:
    rows = (
        (await scope.repo(BookingRolloverRepository).for_bookings([booking.id])).get(booking.id, [])
        if booking is not None
        else []
    )
    oldest = sorted(rows, key=lambda r: (r.rolled_at, str(r.id)))[:PER_RECORD_CAP]
    facts["rollovers"] = fact([r.id.hex for r in oldest], _D)
    for r in oldest:
        facts[f"rollover.{r.id.hex}.to_etd"] = fact(r.to_etd, _P, f"booking_rollover:{r.id}")


async def latest_confirmation(scope: DeskScope, shipment_id: uuid.UUID) -> Document | None:
    """The newest current booking confirmation on the shipment."""
    docs, _ = await scope.repo(DocumentRepository).search(
        shipment_id=shipment_id,
        sales_order_id=None,
        purchase_order_id=None,
        type_code=BOOKING_CONFIRMATION_TYPE,
        status=None,
        include_superseded=False,
        cursor=None,
        limit=20,
    )
    return max(docs, key=lambda d: (d.created_at, str(d.id))) if docs else None


async def _booking_confirmation_facts(
    scope: DeskScope, facts: dict[str, Fact], shipment: Shipment, booking: Booking | None
) -> None:
    doc = await latest_confirmation(scope, shipment.id)
    if doc is None:
        return
    src = f"document:{doc.id}"
    facts["bc.document_id"] = fact(str(doc.id), _D, src)
    fields = {
        f.field_key: f for f in await scope.repo(DocumentFieldRepository).for_document(doc.id)
    }

    def prov(key: str) -> Provenance:
        field = fields[key]
        return _P if field.status in PERSON_FIELD_STATUSES else Provenance.AI_UNTRUSTED_INPUT

    if BC_ETD in fields:
        etd = _date(fields[BC_ETD].normalized) or _date(fields[BC_ETD].value_text)
        facts["bc.etd"] = fact(etd, prov(BC_ETD), src)
    if BC_VOYAGE in fields:
        facts["bc.voyage"] = fact(_code(fields[BC_VOYAGE].value_text), prov(BC_VOYAGE), src)
    if BC_VESSEL in fields and booking is not None and booking.vessel_name:
        read = _norm(fields[BC_VESSEL].value_text)
        facts["bc.vessel_differs"] = fact(
            bool(read) and read != _norm(booking.vessel_name), prov(BC_VESSEL), src
        )
