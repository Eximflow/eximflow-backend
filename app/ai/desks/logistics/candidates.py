"""The Logistics desk's candidates (pure; ADR 0456 "Logistics desk (#81)").

Built per item with the helpers in `app.ai.desks.candidates`: messages use our own templates
(`copy.DESK_LOGISTICS_MESSAGES`) and a recipient from master data (the party and contact the
snapshot read); money comes from the freight quote record; record changes are
`apply_record_change` proposals at the shipment version the snapshot read. Only
`shipment.task_add` (questions to a person) and `shipment.risk_refresh` are submitted directly.
A cut-off that has passed leaves only a question for a person.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal

from pydantic import JsonValue

from app.ai.desks.candidates import (
    CandidateType,
    OpenItem,
    ProposalDraft,
    ask_person,
    propose,
    submit_command,
    wait,
)
from app.ai.desks.logistics.items import (
    bc_etd_differs,
    bc_voyage_differs,
    dt,
    earliest_cutoff,
    port_time,
    port_zone,
)
from app.ai.desks.snapshot import Snapshot
from app.core import copy
from app.core.approval_constants import ActionType
from app.core.constants import Channel
from app.schemas.approval import MoneyIn, Reasoning
from app.schemas.record_change import ChangeLine, EvidenceRef
from app.schemas.shipment import BookingUpdate, ShipmentUpdate
from app.services.record_changes import shipment_change_payload
from app.services.shipments.proposals import BookingUpdated, DetailsUpdated

SHIPMENT = "shipment"
# Items whose deadline is a cut-off: once it has passed, only a person can decide.
CUTOFF_ITEMS = frozenset(
    {
        "booking_unconfirmed",
        "si_cutoff",
        "vgm_cutoff",
        "docs_cutoff",
        "gate_in_cutoff",
        "cargo_ready_late",
    }
)

Builder = Callable[[Snapshot, OpenItem, datetime], list[CandidateType]]


# ---------------------------------------------------------------- helpers


def _str(snapshot: Snapshot, key: str) -> str | None:
    value = snapshot.value(key)
    return value if isinstance(value, str) and value else None


def _uuid(snapshot: Snapshot, key: str) -> uuid.UUID | None:
    raw = _str(snapshot, key)
    try:
        return uuid.UUID(raw) if raw else None
    except ValueError:
        return None


def _ref(snapshot: Snapshot) -> str:
    return _str(snapshot, "shipment.ref") or str(snapshot.subject_id)


def _label(key: str, **values: object) -> str:
    return copy.DESK_LOGISTICS_LABELS[key].format(**values)[:200]


def _at(snapshot: Snapshot, at: datetime | None) -> str:
    return port_time(at, snapshot) if at is not None else "-"


def ask(snapshot: Snapshot, item: OpenItem, key: str, *, priority: int = 50) -> CandidateType:
    return ask_person(
        item,
        title=copy.DESK_LOGISTICS_TASKS[key].format(ref=_ref(snapshot))[:200],
        label=_label(key),
        due_at=item.deadline,
        priority=priority,
    )


def recipient(snapshot: Snapshot, role: str) -> tuple[uuid.UUID, uuid.UUID, Channel, str] | None:
    """Party, contact, channel and name from master data (None: nobody to write to)."""
    party = _uuid(snapshot, f"{role}.party_id")
    contact = _uuid(snapshot, f"{role}.contact_id")
    channel = _str(snapshot, f"{role}.channel")
    if party is None or contact is None or channel not in (Channel.EMAIL, Channel.WHATSAPP):
        return None
    return party, contact, Channel(channel), _str(snapshot, f"{role}.name") or role


def message(
    snapshot: Snapshot,
    item: OpenItem,
    *,
    template: str,
    reasoning: str,
    role: str,
    action: ActionType,
    values: dict[str, str],
    attachments: Sequence[uuid.UUID] = (),
    priority: int = 10,
) -> CandidateType | None:
    """A templated message to the role's master-data contact (None without one)."""
    found = recipient(snapshot, role)
    if found is None:
        return None
    party, contact, channel, name = found
    words = {"ref": _ref(snapshot), "party": name, **values}
    text = copy.DESK_LOGISTICS_MESSAGES[template]
    why = copy.DESK_LOGISTICS_REASONING[reasoning]
    payload: dict[str, JsonValue] = {
        "subject": text["subject"].format(**words)[:300],
        "body": text["body"].format(**words),
        "attachments": [str(a) for a in attachments],
    }
    draft = ProposalDraft(
        action_type=action,
        summary=_label(template, party=name),
        subject_type=SHIPMENT,
        subject_id=snapshot.subject_id,
        channel=channel,
        recipient_party_id=party,
        recipient_contact_ids=(contact,),
        payload=payload,
        reasoning=Reasoning(
            trigger=why["trigger"].format(**words),
            reasoning=why["reasoning"].format(**words),
            if_approved=why["if_approved"].format(**words),
        ),
    )
    return propose(item, draft=draft, label=_label(template, party=name), priority=priority)


def buyer_update(
    snapshot: Snapshot, item: OpenItem, news: str, **values: str
) -> CandidateType | None:
    return message(
        snapshot,
        item,
        template="buyer_update",
        reasoning="buyer_update",
        role="buyer",
        action=ActionType.SEND_BUYER_UPDATE,
        values={"news": copy.DESK_LOGISTICS_NEWS[news].format(**values)},
        priority=20,
    )


def _some(*candidates: CandidateType | None) -> list[CandidateType]:
    return [c for c in candidates if c is not None]


# ---------------------------------------------------------------- per item


def _no_booking(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    out: list[CandidateType] = [ask(snapshot, item, "ask_quotes")]
    quote = _uuid(snapshot, "quote.id")
    provider = _uuid(snapshot, "quote.provider_party_id")
    amount = snapshot.value("quote.amount")
    currency = _str(snapshot, "quote.currency")
    if quote is None or provider is None or not isinstance(amount, Decimal) or not currency:
        return out
    if amount <= 0:
        return out
    name = _str(snapshot, "quote.provider_name") or "the forwarder"
    lane = _str(snapshot, "quote.lane") or ""
    words = {"ref": _ref(snapshot), "party": name}
    why = copy.DESK_LOGISTICS_REASONING["select_quote"]
    draft = ProposalDraft(
        action_type=ActionType.SELECT_FREIGHT_QUOTE,
        summary=_label("select_quote", party=name),
        subject_type="freight_quote",
        subject_id=quote,
        recipient_party_id=provider,
        payload={
            "quote_version": snapshot.value("quote.version"),
            "quote_id": str(quote),
            "shipment_id": str(snapshot.subject_id),
            "provider_party_id": str(provider),
            "lane": lane,
        },
        money=MoneyIn(amount=amount, currency=currency),
        reasoning=Reasoning(
            trigger=why["trigger"].format(**words),
            reasoning=why["reasoning"].format(**words),
            if_approved=why["if_approved"].format(**words),
        ),
    )
    out.append(propose(item, draft=draft, label=_label("select_quote", party=name), priority=10))
    return out


def _booking_unconfirmed(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    remind = message(
        snapshot,
        item,
        template="remind_booking",
        reasoning="remind_booking",
        role="forwarder",
        action=ActionType.SEND_REMINDER,
        values={"at": _at(snapshot, earliest_cutoff(snapshot))},
    )
    return [remind] if remind is not None else [ask(snapshot, item, "ask_booking")]


def _record_change(
    snapshot: Snapshot,
    item: OpenItem,
    *,
    key: str,
    change: DetailsUpdated | BookingUpdated,
    line: ChangeLine,
    value: str,
) -> CandidateType | None:
    version = snapshot.version_of(SHIPMENT, snapshot.subject_id)
    doc = _uuid(snapshot, "bc.document_id")
    if version is None or doc is None:
        return None
    payload = shipment_change_payload(
        shipment_id=snapshot.subject_id,
        expected_version=version,
        change=change,
        evidence=[EvidenceRef(kind="document", id=doc)],
        lines=[line],
    )
    words = {"ref": _ref(snapshot), "value": value}
    why = copy.DESK_LOGISTICS_REASONING[key]
    draft = ProposalDraft(
        action_type=ActionType.APPLY_RECORD_CHANGE,
        summary=_label(key),
        subject_type=SHIPMENT,
        subject_id=snapshot.subject_id,
        payload=payload,
        reasoning=Reasoning(
            trigger=why["trigger"].format(**words),
            reasoning=why["reasoning"].format(**words),
            if_approved=why["if_approved"].format(**words),
        ),
    )
    return propose(item, draft=draft, label=_label(key), priority=10)


def proposed_etd(snapshot: Snapshot, read: date) -> datetime:
    """The read sailing date at the current ETD's local time (midnight without one), in the
    port of loading's zone."""
    zone = port_zone(snapshot)
    current = dt(snapshot, "shipment.etd")
    clock = current.astimezone(zone).time() if current is not None else time(0, 0)
    return datetime.combine(read, clock).replace(tzinfo=zone).astimezone(UTC)


def _confirmation(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    out: list[CandidateType | None] = []
    read = snapshot.value("bc.etd")
    if bc_etd_differs(snapshot) and isinstance(read, date):
        etd = proposed_etd(snapshot, read)
        before = dt(snapshot, "shipment.etd")
        out.append(
            _record_change(
                snapshot,
                item,
                key="apply_etd",
                change=DetailsUpdated(changes=ShipmentUpdate(etd=etd)),
                line=ChangeLine(
                    field="etd",
                    before=before.isoformat() if before else None,
                    after=etd.isoformat(),
                ),
                value=port_time(etd, snapshot),
            )
        )
    voyage = _str(snapshot, "bc.voyage")
    booking = _uuid(snapshot, "booking.id")
    if bc_voyage_differs(snapshot) and voyage and booking is not None:
        out.append(
            _record_change(
                snapshot,
                item,
                key="apply_voyage",
                change=BookingUpdated(booking_id=booking, changes=BookingUpdate(voyage_no=voyage)),
                line=ChangeLine(
                    field="voyage_no", before=_str(snapshot, "booking.voyage_no"), after=voyage
                ),
                value=voyage,
            )
        )
    if snapshot.value("bc.vessel_differs") is True:
        # The vessel's name is text read from outside: a person checks it.
        out.append(ask(snapshot, item, "ask_vessel", priority=30))
    return _some(*out)


def _si(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    document = _uuid(snapshot, "si.document_id")
    send = (
        message(
            snapshot,
            item,
            template="send_si",
            reasoning="send_si",
            role="forwarder",
            action=ActionType.SUBMIT_SHIPPING_INSTRUCTIONS,
            values={"at": _at(snapshot, item.deadline)},
            attachments=(document,),
        )
        if document is not None
        else None
    )
    return _some(send, ask(snapshot, item, "ask_si"))


def _vgm(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    remind = message(
        snapshot,
        item,
        template="remind_vgm",
        reasoning="remind_vgm",
        role="forwarder",
        action=ActionType.SEND_REMINDER,
        values={"at": _at(snapshot, item.deadline)},
    )
    return _some(remind, ask(snapshot, item, "ask_vgm"))


def _docs(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    return [ask(snapshot, item, "ask_docs")]


def _gate_in(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    remind = message(
        snapshot,
        item,
        template="remind_gate_in",
        reasoning="remind_gate_in",
        role="supplier",
        action=ActionType.SEND_REMINDER,
        values={"at": _at(snapshot, item.deadline)},
    )
    return _some(remind, ask(snapshot, item, "ask_gate_in"))


def _cargo_unknown(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    """One request per distinct supplier on the shipment's purchase orders."""
    at = _at(snapshot, earliest_cutoff(snapshot))
    suppliers = snapshot.value("suppliers")
    roles = (
        [f"supplier.{h}" for h in suppliers if isinstance(h, str)]
        if isinstance(suppliers, list)
        else []
    )
    reminders = _some(
        *(
            message(
                snapshot,
                item,
                template="remind_cargo_ready",
                reasoning="remind_cargo_ready",
                role=role,
                action=ActionType.SEND_REMINDER,
                values={"at": at},
            )
            for role in roles
        )
    )
    return reminders or [ask(snapshot, item, "ask_cargo_ready")]


def _booking_window(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    return [
        wait(
            item,
            reason="booking_window",
            label=_label("wait_window"),
            until=item.deadline,
        )
    ]


def _cargo_late(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    return _some(
        ask(snapshot, item, "ask_cargo_late"), buyer_update(snapshot, item, "cargo_ready_late")
    )


def _tracking(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    return [
        submit_command(
            item,
            command="shipment.risk_refresh",
            args={"shipment_id": str(snapshot.subject_id)},
            label=_label("risk_refresh"),
            priority=10,
        ),
        ask(snapshot, item, "ask_alert"),
    ]


def _exception(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    return _some(
        ask(snapshot, item, "ask_exception", priority=10),
        buyer_update(snapshot, item, "exception_open"),
    )


def _rolled(snapshot: Snapshot, item: OpenItem, now: datetime) -> list[CandidateType]:
    at = _at(snapshot, item.deadline)
    remind = message(
        snapshot,
        item,
        template="remind_rolled",
        reasoning="remind_rolled",
        role="forwarder",
        action=ActionType.SEND_REMINDER,
        values={"at": at},
        priority=20,
    )
    return _some(buyer_update(snapshot, item, "container_rolled", at=at), remind)


BUILDERS: dict[str, Builder] = {
    "no_booking_near_etd": _no_booking,
    "booking_window": _booking_window,
    "booking_unconfirmed": _booking_unconfirmed,
    "booking_confirmation_to_apply": _confirmation,
    "si_cutoff": _si,
    "vgm_cutoff": _vgm,
    "docs_cutoff": _docs,
    "gate_in_cutoff": _gate_in,
    "cargo_ready_unknown": _cargo_unknown,
    "cargo_ready_late": _cargo_late,
    "tracking_alert_open": _tracking,
    "exception_open": _exception,
    "container_rolled": _rolled,
}


def code_of(item: OpenItem) -> str:
    return item.key.split(":", 1)[0]


def candidates_for(
    snapshot: Snapshot, items: Sequence[OpenItem], now: datetime
) -> list[CandidateType]:
    out: list[CandidateType] = []
    for item in items:
        code = code_of(item)
        if code in CUTOFF_ITEMS and item.deadline is not None and item.deadline <= now:
            out.append(ask(snapshot, item, "ask_late", priority=10))
            continue
        out += BUILDERS[code](snapshot, item, now)
    return out
