"""`ShipmentCoordinator`: the single writer of shipment state (ADR 0002, ADR 0021).

Every change to a shipment, its lines, bookings, cut-offs, containers, milestones and tasks is a
typed proposal applied here, inside the caller's tenant transaction:

1. lock the shipment row (`SELECT … FOR UPDATE`) and check `If-Match` when given,
2. apply the proposal (a person's status move through the pure track machines and their guards),
3. derive the status tracks from the facts now recorded (ADR 0071): each track moves forward to
   the furthest state its evidence proves and its guards allow; every move gets a history row,
4. recompute the phase and risk, re-plan cut-off reminder timers,
5. bump `version` by exactly one, write the audit entry and the domain event.

A proposal that changes nothing (a duplicate reminder, an unchanged field) bumps nothing.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.core import clock, copy
from app.core.constants import (
    AuditAction,
    MembershipStatus,
    PartyRole,
    TimerStatus,
    TradeDirection,
    TradeFlow,
)
from app.core.diff import changes_between
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    UnprocessableError,
)
from app.core.http import ensure_version
from app.core.rules_constants import STAGE_ORDER, RequirementKind
from app.core.shipment_constants import (
    CUTOFF_DONE_MILESTONE,
    TERMINAL_STATUSES,
    TRACK_PATHS,
    TRIP_DEPARTED,
    TRIP_FINAL,
    BookingStatus,
    CutoffKind,
    DocumentsState,
    MilestoneCode,
    MoneyState,
    OpsState,
    RegulatoryState,
    RequiredDocStatus,
    ShipmentStatus,
    TaskAssigneeType,
    TaskSource,
    TaskStatus,
    TimerKind,
    Track,
    TripStatus,
    trip_transition_allowed,
)
from app.core.shipment_status import checkpoint, phase_of, position, snapshot_of
from app.core.tenancy import TenantContext
from app.models.inland_trip import InlandTrip
from app.models.shipment import (
    Booking,
    Container,
    ContainerContent,
    Milestone,
    Shipment,
    ShipmentTrackChange,
)
from app.models.shipment import ShipmentLine as LineRow
from app.models.shipment_requirement import ShipmentDocRequirement
from app.models.task import Task
from app.packs.registry import get_pack
from app.repositories.inland_trip import InlandTripRepository
from app.repositories.shipment import ShipmentRepositories
from app.schemas.shipment import ShipmentCreate, ShipmentRead, check_incoterm
from app.services.numbering_service import NumberingService
from app.services.shipments import reminders, risk, tracks
from app.services.shipments.execution import ExecutionHandlers
from app.services.shipments.order_capacity import check_capacity
from app.services.shipments.outcome import UNCHANGED, Outcome, jsonable
from app.services.shipments.proposals import (
    EXECUTION_PROPOSALS,
    BookingConfirmed,
    BookingRecorded,
    BookingUpdated,
    ContainerAdded,
    ContainerContentAdded,
    ContainerUpdated,
    CutoffChanged,
    CutoffReminderDue,
    DetailsUpdated,
    LineAdded,
    LineRemoved,
    LineUpdated,
    MilestoneRecorded,
    OpeningBalanceRecorded,
    ReferenceRecorded,
    RequirementsRefreshRequested,
    RequirementUnwaived,
    RequirementWaived,
    RiskRefreshRequested,
    RiskSignalsUpdated,
    ScheduleUpdated,
    ShipmentProposal,
    TaskAdded,
    TaskUpdated,
    TracksRefreshRequested,
    TransitionRequested,
    TripRecorded,
    TripUpdated,
)
from app.services.shipments.requirements import (
    FACT_FIELDS,
    Blocker,
    RequirementSync,
    SyncResult,
)
from app.services.shipments.terms import with_incoterm_defaults
from app.services.trade_flow import ensure_trade_flow_countries

SUBJECT = "shipment"
# Milestones reported as "actual" can't be further in the future than this (clock skew).
ACTUAL_TIME_TOLERANCE = timedelta(hours=1)
DEAD_BOOKING_STATUSES = frozenset({BookingStatus.CANCELLED.value, BookingStatus.REJECTED.value})
# Proposals that still make sense once a shipment is closed or cancelled (they no-op or only
# touch risk): other modules keep reporting facts without having to know the shipment closed.
_TERMINAL_OK = (RiskRefreshRequested, CutoffReminderDue, RiskSignalsUpdated, TracksRefreshRequested)


@dataclass(frozen=True)
class ApplyResult:
    shipment: ShipmentRead
    changed: bool
    # The row the proposal created or changed (line, booking, container, task ...), if any.
    subject_id: uuid.UUID | None = None


_Outcome = Outcome
_UNCHANGED = UNCHANGED


def _cutoff_column(kind: CutoffKind) -> str:
    return f"{kind.value}_cutoff"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class ShipmentCoordinator(ExecutionHandlers):
    def __init__(
        self,
        ctx: TenantContext,
        repos: ShipmentRepositories,
        numbering: NumberingService | None = None,
    ) -> None:
        self._ctx = ctx
        self._r = repos
        self._numbering = numbering
        self.requirements = RequirementSync(ctx, repos)
        self._realises: dict[str, bool] | None = None

    # ---------------------------------------------------------------- create

    async def create(self, data: ShipmentCreate, *, ref: str | None = None) -> ShipmentRead:
        """`ref`: the number an imported shipment already has (an open-balance import,
        ADR 0112 §4); otherwise the next number of the direction's series."""
        if self._numbering is None and ref is None:
            raise RuntimeError("ShipmentCoordinator.create needs a NumberingService")
        if ref is not None and await self._r.shipments.ref_taken(ref):
            raise ConflictError(
                copy.OPENING_BALANCES["shipment_number_taken"].format(number=ref),
                details={"code": "shipment_number_taken"},
            )
        await self._check_parties(
            data.customer_id,
            data.shipper_id,
            data.consignee_id,
            data.notify_party_id,
            data.forwarder_id,
            data.cha_id,
        )
        data = with_incoterm_defaults(data)
        if data.owner_user_id is not None:
            await self._require_member(data.owner_user_id)
        await self._check_ports(data.pol, data.pod)
        await self._check_links(data.sales_order_id, data.lc_id)
        await self._check_trade_flow(  # --- #38 trade flow
            data.trade_flow, origin=data.origin_country, destination=data.destination_country
        )
        if ref is None:
            assert self._numbering is not None
            series = (
                "shipment" if data.trade_direction is TradeDirection.EXPORT else "import_shipment"
            )
            # A shipment from a sales order belongs to the order's entity and takes its
            # numbering (ADR 0130); the trigger sets the same entity on insert.
            entity_id = (
                await self._r.shipments.sales_order_entity(data.sales_order_id)
                if data.sales_order_id is not None
                else None
            )
            ref = await self._numbering.next(series, entity_id=entity_id)
        now = clock.now()
        shipment = await self._r.shipments.add(
            Shipment(
                tenant_id=self._ctx.tenant_id,
                ref=ref,
                status=ShipmentStatus.OPEN.value,
                status_since=now,
                ops_state=OpsState.PLANNING.value,
                ops_since=now,
                documents_state=DocumentsState.NOT_STARTED.value,
                documents_since=now,
                money_state=MoneyState.NOT_INVOICED.value,
                money_since=now,
                regulatory_state=RegulatoryState.NOT_STARTED.value,
                regulatory_since=now,
                realisation_required=await self._realisation_required(data.trade_direction),
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **{
                    **data.model_dump(),
                    "freight_terms": data.freight_terms.value if data.freight_terms else None,
                    "insurance_responsibility": (
                        data.insurance_responsibility.value
                        if data.insurance_responsibility
                        else None
                    ),
                },
            )
        )
        await self._r.shipments.flush()
        await self.requirements.recompute(shipment, now=now)
        await self._derive(shipment, "created", now=now)
        shipment.phase = phase_of(snapshot_of(shipment)).value
        await self._recompute_risk(shipment, now=now)
        await self._r.shipments.flush()
        await self._r.shipments.refresh(shipment)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=shipment.id,
            summary=f"Created shipment {ref}",
        )
        await self._r.events.append(
            self._ctx,
            type="shipment.created",
            subject_type=SUBJECT,
            subject_id=shipment.id,
            payload={"ref": ref, "trade_direction": shipment.trade_direction},
        )
        return ShipmentRead.model_validate(shipment)

    # ---------------------------------------------------------------- apply

    async def lock(
        self, shipment_id: uuid.UUID, *, expected_version: int | None = None
    ) -> Shipment:
        """Lock the shipment row for a write that spans several steps (draft a document, then
        apply the proposal that records it), checking `If-Match` and that it is still open."""
        shipment = await self._r.shipments.get_live(shipment_id, lock=True)
        if shipment is None:
            raise NotFoundError(
                copy.SHIPMENT["not_found"], context={"shipment_id": str(shipment_id)}
            )
        if expected_version is not None:
            ensure_version(expected_version, shipment.version)
        if shipment.status in TERMINAL_STATUSES:
            raise ConflictError(copy.SHIPMENT["closed"], details={"code": "shipment_closed"})
        return shipment

    async def apply(
        self,
        shipment_id: uuid.UUID,
        proposal: ShipmentProposal,
        *,
        expected_version: int | None = None,
    ) -> ApplyResult:
        shipment = await self._r.shipments.get_live(shipment_id, lock=True)
        if shipment is None:
            raise NotFoundError(
                copy.SHIPMENT["not_found"], context={"shipment_id": str(shipment_id)}
            )
        # --- #38 trade flow: the lock answers before the version (status before version).
        await self._ensure_trade_flow_unlocked(shipment, proposal)
        # --- end #38
        await self._ensure_reference_target(shipment, proposal)  # --- #128 status before version
        if expected_version is not None:
            ensure_version(expected_version, shipment.version)
        terminal = shipment.status in TERMINAL_STATUSES
        if terminal and not isinstance(proposal, _TERMINAL_OK):
            raise ConflictError(copy.SHIPMENT["closed"], details={"code": "shipment_closed"})

        now = clock.now()
        if isinstance(proposal, RiskRefreshRequested):
            outcome = await self._risk_only(shipment, now=now)
        elif isinstance(proposal, RequirementsRefreshRequested):
            outcome = await self._requirements_only(shipment, now=now)
        elif isinstance(proposal, TracksRefreshRequested):
            outcome = _UNCHANGED if terminal else await self._tracks_only(shipment, now=now)
        else:
            outcome = await self._dispatch(shipment, proposal, now=now)
        if not outcome.changed:
            return ApplyResult(ShipmentRead.model_validate(shipment), False, outcome.subject_id)

        await self._r.shipments.flush()
        if not isinstance(proposal, TracksRefreshRequested):
            await self._sync_requirements(shipment, proposal, outcome, now=now)
            await self._derive_into(shipment, proposal.kind, outcome, now=now)
        shipment.phase = phase_of(snapshot_of(shipment)).value
        if not isinstance(proposal, RiskRefreshRequested):
            await self._recompute_risk(shipment, now=now)
        await self._sync_timers(shipment, now=now)
        shipment.version += 1
        shipment.updated_by = self._ctx.actor_id
        await self._r.shipments.flush()
        await self._r.shipments.refresh(shipment)

        label = copy.SHIPMENT_EVENTS.get(outcome.event, outcome.event)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=shipment.id,
            summary=f"{shipment.ref}: {label}",
            changes=outcome.changes,
        )
        await self._r.events.append(
            self._ctx,
            type=outcome.event,
            subject_type=SUBJECT,
            subject_id=shipment.id,
            payload={"ref": shipment.ref, **outcome.payload},
        )
        return ApplyResult(ShipmentRead.model_validate(shipment), True, outcome.subject_id)

    async def _dispatch(self, s: Shipment, p: ShipmentProposal, *, now: datetime) -> _Outcome:
        match p:
            case TransitionRequested():
                return await self._transition(s, p, now=now)
            case OpeningBalanceRecorded():
                return await self._opening_balance(s, p, now=now)
            case DetailsUpdated():
                return await self._update_details(s, p)
            case LineAdded():
                return await self._add_line(s, p)
            case LineUpdated():
                return await self._update_line(s, p)
            case LineRemoved():
                return await self._remove_line(s, p)
            case BookingRecorded():
                return await self._record_booking(s, p, now=now)
            case BookingConfirmed():
                return await self._confirm_booking(s, p, now=now)
            case BookingUpdated():
                return await self._update_booking(s, p)
            case CutoffChanged():
                return await self._change_cutoff(s, p)
            case MilestoneRecorded():
                return await self._record_milestone(s, p, now=now)
            case ContainerAdded():
                return await self._add_container(s, p)
            case ContainerUpdated():
                return await self._update_container(s, p)
            case ContainerContentAdded():
                return await self._add_content(s, p)
            case TaskAdded():
                return await self._add_task(s, p)
            case TaskUpdated():
                return await self._update_task(s, p, now=now)
            case RiskSignalsUpdated():
                return self._risk_signals(s, p)
            case CutoffReminderDue():
                return await self._cutoff_reminder(s, p)
            case RequirementWaived():
                return await self._waive(s, p, now=now)
            case RequirementUnwaived():
                return await self._unwaive(s, p)
            case ReferenceRecorded():  # --- #128
                return await self._record_reference(s, p, now=now)
            case ScheduleUpdated():
                return await self._update_schedule(s, p)
            case TripRecorded():  # --- #186
                return await self._record_trip(s, p)
            case TripUpdated():  # --- #186
                return await self._update_trip(s, p, now=now)
            case _ if isinstance(p, EXECUTION_PROPOSALS):
                return await self._execute(s, p, now=now)
            case _:  # pragma: no cover - the union is exhaustive
                raise BadRequestError("Unknown proposal.")

    # ---------------------------------------------------------------- status tracks (ADR 0071)

    async def track_facts(self, s: Shipment) -> tracks.TrackFacts:
        """Everything the track machines read, gathered under the row lock."""
        booking = await self._r.bookings.current_for(s.id)
        documents = await self.requirements.document_facts(s.id)
        money = await self._r.track_facts.money(s.id)
        customs = await self._r.track_facts.customs(s.id, s.trade_direction)
        return tracks.TrackFacts(
            snapshot=snapshot_of(s),
            line_count=await self._r.lines.count_for_shipment(s.id),
            has_confirmed_booking=booking is not None
            and booking.status == BookingStatus.CONFIRMED.value,
            milestones_done=await self._done_milestones(s.id),
            required_documents=documents.required,
            documents_started=documents.started,
            documents_outstanding=documents.outstanding,
            pre_shipment_outstanding=documents.pre_shipment,
            invoices=money.invoices,
            invoices_with_payment=money.invoices_with_payment,
            invoices_paid=money.invoices_paid,
            realisations=money.realisations,
            realisations_complete=money.realisations_complete,
            incentive_claims_open=money.incentive_claims_open,
            transport_released=await self._r.transport_documents.any_released(s.id),
            customs_filed=customs.filed,
            customs_cleared=customs.cleared,
            documents_lodged=await self._r.track_facts.documents_lodged(s.id),
        )

    async def _transition(self, s: Shipment, p: TransitionRequested, *, now: datetime) -> _Outcome:
        # Shipments created before requirements were materialised get them now (a write path).
        await self.requirements.ensure(s, now=now)
        try:
            move = tracks.decide(await self.track_facts(s), p.track, p.to, p.reason)
        except tracks.TransitionError as exc:
            raise ConflictError(
                exc.message,
                details={
                    "code": exc.code,
                    "track": p.track.value,
                    "from": snapshot_of(s).state(p.track),
                    "to": p.to,
                    "missing": list(exc.missing),
                },
            ) from exc
        await self._ensure_not_held(s, move)  # --- #128 destination requirements
        if p.track is Track.SHIPMENT:
            status = ShipmentStatus(move.to_state)
            if status is ShipmentStatus.ON_HOLD:
                s.hold_reason = move.reason
            elif status is ShipmentStatus.CANCELLED:
                s.cancel_reason = move.reason
            if status is not ShipmentStatus.ON_HOLD:
                s.hold_reason = None
        change = await self._record(s, (move,), p.kind, now=now)
        event = "shipment.status_changed" if p.track is Track.SHIPMENT else "shipment.track_changed"
        return _Outcome(
            event=event,
            payload={
                "track": move.track.value,
                "from": move.from_state,
                "to": move.to_state,
                **({"reason": move.reason} if move.reason else {}),
                "track_changes": change,
            },
            changes={f"tracks.{move.track.value}": {"from": move.from_state, "to": move.to_state}},
        )

    async def _opening_balance(
        self, s: Shipment, p: OpeningBalanceRecorded, *, now: datetime
    ) -> _Outcome:
        """Where an imported shipment stood when the workspace started (ADR 0113): once, on a
        shipment whose tracks never moved, with states that fit together. Each moved track gets
        a history row with source `opening_balance`. Not held by open destination requirements
        (#128, ADR 0285): it records where the shipment already is, not a move."""
        moved_before = await self._r.track_changes.for_shipment(s.id, limit=1)
        try:
            if moved_before:
                raise tracks.IllegalTransitionError(
                    copy.OPENING_BALANCES["opening_balance_refused"]
                )
            moves = tracks.opening_moves(await self.track_facts(s), p.states, p.reason)
        except tracks.TransitionError as exc:
            raise ConflictError(
                exc.message,
                details={"code": "opening_balance_refused", "missing": list(exc.missing)},
            ) from exc
        if not moves:
            return _UNCHANGED
        change = await self._record(s, moves, p.kind, now=now)
        return _Outcome(
            event="shipment.opening_balance",
            payload={"track_changes": change, "reason": p.reason},
            changes={
                f"tracks.{m.track.value}": {"from": m.from_state, "to": m.to_state} for m in moves
            },
        )

    async def _tracks_only(self, s: Shipment, *, now: datetime) -> _Outcome:
        """Another module's facts changed: derive the tracks (from live facts). Writes, and
        refreshes the stored document statuses, only when a track moves."""
        outcome = _Outcome(event="shipment.tracks_updated")
        await self._derive_into(s, TracksRefreshRequested().kind, outcome, now=now)
        if "track_changes" not in outcome.payload:
            return _UNCHANGED
        await self.requirements.refresh_statuses(s)
        return outcome

    async def _derive(self, s: Shipment, proposal: str, *, now: datetime) -> list[dict[str, Any]]:
        """Move the tracks forward to what the recorded facts prove (never backwards)."""
        if s.status in TERMINAL_STATUSES:
            return []
        s.realisation_required = await self._realisation_required(s.trade_direction)
        facts = await self.track_facts(s)
        moves = tracks.derive(facts)
        if moves:  # --- #128: open destination requirements hold the checkpoint back
            moves = await self._held_back(s, facts, moves)
        return await self._record(s, moves, proposal, now=now) if moves else []

    async def _derive_into(
        self, s: Shipment, proposal: str, outcome: _Outcome, *, now: datetime
    ) -> None:
        derived = await self._derive(s, proposal, now=now)
        if not derived:
            return
        outcome.payload["track_changes"] = [*outcome.payload.get("track_changes", []), *derived]
        for item in derived:
            outcome.changes[f"tracks.{item['track']}"] = {"from": item["from"], "to": item["to"]}

    async def _record(
        self, s: Shipment, moves: tuple[tracks.TrackMove, ...], proposal: str, *, now: datetime
    ) -> list[dict[str, Any]]:
        """Write the moves on the shipment and append their history rows."""
        out: list[dict[str, Any]] = []
        for move in moves:
            if move.track is Track.SHIPMENT:
                s.status, s.status_since = move.to_state, now
            else:
                setattr(s, f"{move.track.value}_state", move.to_state)
                setattr(s, f"{move.track.value}_since", now)
            await self._r.track_changes.add(
                ShipmentTrackChange(
                    tenant_id=self._ctx.tenant_id,
                    shipment_id=s.id,
                    track=move.track.value,
                    from_state=move.from_state,
                    to_state=move.to_state,
                    source=move.source.value,
                    reason=move.reason,
                    evidence=list(move.evidence),
                    proposal=proposal,
                    actor_type=self._ctx.actor_type.value,
                    actor_id=self._ctx.actor_id,
                    at=now,
                )
            )
            out.append(
                {
                    "track": move.track.value,
                    "from": move.from_state,
                    "to": move.to_state,
                    "source": move.source.value,
                    **({"evidence": list(move.evidence)} if move.evidence else {}),
                }
            )
        return out

    async def _realisation_required(self, trade_direction: str) -> bool:
        """The tenant's country pack realises proceeds in this direction (ADR 0045)."""
        if self._realises is None:
            tenant = await self._r.tenants.get(self._ctx.tenant_id)
            scheme = get_pack(tenant.country if tenant else None).realisation
            directions = {d.value for d in scheme.directions} if scheme else set()
            self._realises = {d: d in directions for d in ("export", "import")}
        return self._realises.get(str(trade_direction), False)

    # --- #38 trade flow (ADR 0301)
    async def _check_trade_flow(
        self, flow: TradeFlow, *, origin: str | None, destination: str | None
    ) -> None:
        """422 `trade_flow_countries` when the countries don't suit the flow; `direct` needs no
        check (and no lookup)."""
        if flow is TradeFlow.DIRECT:
            return
        tenant = await self._r.tenants.get(self._ctx.tenant_id)
        ensure_trade_flow_countries(
            flow, origin=origin, destination=destination, home=tenant.country if tenant else None
        )

    async def _ensure_trade_flow_unlocked(self, s: Shipment, p: ShipmentProposal) -> None:
        """409 `trade_flow_locked` when a details update changes the flow of a shipment that has
        a customs declaration that isn't cancelled. Sending the flow it already has is no change.
        """
        if not isinstance(p, DetailsUpdated) or p.changes.trade_flow is None:
            return
        if p.changes.trade_flow.value == s.trade_flow:
            return
        if await self._r.track_facts.declaration_exists(s.id):
            raise ConflictError(copy.TRADE_FLOW["locked"], details={"code": "trade_flow_locked"})

    # --- end #38

    # ---------------------------------------------------------------- details

    async def _update_details(self, s: Shipment, p: DetailsUpdated) -> _Outcome:
        data = p.changes
        values = data.model_dump(exclude_unset=True)
        await self._check_parties(
            *(
                values.get(k)
                for k in (
                    "customer_id",
                    "shipper_id",
                    "consignee_id",
                    "notify_party_id",
                    "forwarder_id",
                    "cha_id",
                )
            )
        )
        for key in ("freight_terms", "insurance_responsibility"):
            if values.get(key) is not None:
                values[key] = values[key].value
        if values.get("owner_user_id") is not None:
            await self._require_member(values["owner_user_id"])
        await self._check_ports(values.get("pol"), values.get("pod"))
        await self._check_links(values.get("sales_order_id"), values.get("lc_id"))
        # --- #38 trade flow (ADR 0301)
        # (the lock is checked in `apply`, before the version: `_ensure_trade_flow_unlocked`)
        if "trade_flow" in values:
            values["trade_flow"] = values["trade_flow"].value
        if {"trade_flow", "origin_country", "destination_country"} & set(values):
            await self._check_trade_flow(
                TradeFlow(values.get("trade_flow", s.trade_flow)),
                origin=values.get("origin_country", s.origin_country),
                destination=values.get("destination_country", s.destination_country),
            )
        # --- end #38
        before = {k: _jsonable(getattr(s, k)) for k in values}
        problem = check_incoterm(
            values.get("incoterm", s.incoterm),
            values.get("incoterm_place", s.incoterm_place),
            values.get("mode", s.mode),
        )
        if problem:
            raise BadRequestError(problem, details={"field": "incoterm"})
        etd = values.get("etd", s.etd)
        eta = values.get("eta", s.eta)
        if etd is not None and eta is not None and eta < etd:
            raise BadRequestError("ETA can't be before ETD.")
        for key, value in values.items():
            setattr(s, key, value)
        after = {k: _jsonable(getattr(s, k)) for k in values}
        diff = changes_between(before, after)
        if not diff:
            return _UNCHANGED
        return _Outcome(event="shipment.updated", payload={"fields": sorted(diff)}, changes=diff)

    # ---------------------------------------------------------------- lines

    async def _add_line(self, s: Shipment, p: LineAdded) -> _Outcome:
        line = p.line
        if line.product_id is not None and await self._r.products.get_live(line.product_id) is None:
            raise BadRequestError(
                copy.SHIPMENT["product_not_found"], details={"field": "product_id"}
            )
        await check_capacity(
            self._r.lines,
            s.sales_order_id,
            line.sales_order_line_id,
            line.quantity,
            line.quantity_unit,
        )
        await self._check_currency(s, line.value_currency, ignore_line=None)
        row = await self._r.lines.add(
            LineRow(
                tenant_id=self._ctx.tenant_id,
                shipment_id=s.id,
                line_no=await self._r.lines.next_line_no(s.id),
                **line.model_dump(exclude_none=False),
            )
        )
        await self._refresh_value(s)
        return _Outcome(
            event="shipment.line_added",
            payload={"line_id": str(row.id), "line_no": row.line_no},
            subject_id=row.id,
        )

    async def _update_line(self, s: Shipment, p: LineUpdated) -> _Outcome:
        row = await self._r.lines.get_for_shipment(s.id, p.line_id)
        if row is None:
            raise NotFoundError(copy.SHIPMENT["line_not_found"])
        values = p.changes.model_dump(exclude_unset=True)
        if (
            values.get("product_id") is not None
            and await self._r.products.get_live(values["product_id"]) is None
        ):
            raise BadRequestError(
                copy.SHIPMENT["product_not_found"], details={"field": "product_id"}
            )
        if {"quantity", "quantity_unit", "sales_order_line_id"} & values.keys():
            await check_capacity(
                self._r.lines,
                s.sales_order_id,
                values.get("sales_order_line_id", row.sales_order_line_id),
                values.get("quantity", row.quantity),
                values.get("quantity_unit", row.quantity_unit),
                row.id,
            )
        if "value_currency" in values or "value_amount" in values:
            amount = values.get("value_amount", row.value_amount)
            currency = values.get("value_currency", row.value_currency)
            if (amount is None) != (currency is None):
                raise BadRequestError("Set the value and its currency together.")
            await self._check_currency(s, currency, ignore_line=row.id)
        before = {k: _jsonable(getattr(row, k)) for k in values}
        for key, value in values.items():
            setattr(row, key, value)
        diff = changes_between(before, {k: _jsonable(getattr(row, k)) for k in values})
        if not diff:
            return _Outcome(event="", changed=False, subject_id=row.id)
        await self._r.lines.flush()
        await self._refresh_value(s)
        return _Outcome(
            event="shipment.line_updated",
            payload={"line_id": str(row.id), "fields": sorted(diff)},
            changes=diff,
            subject_id=row.id,
        )

    async def _remove_line(self, s: Shipment, p: LineRemoved) -> _Outcome:
        row = await self._r.lines.get_for_shipment(s.id, p.line_id)
        if row is None:
            raise NotFoundError(copy.SHIPMENT["line_not_found"])
        if await self._r.contents.exists_for_line(row.id):
            raise ConflictError(copy.SHIPMENT["line_has_contents"])
        if await self._r.packages.exists_for_line(row.id):
            raise ConflictError(
                copy.EXECUTION["line_has_packages"], details={"code": "line_has_packages"}
            )
        await self._r.lines.delete(row)
        await self._refresh_value(s)
        return _Outcome(
            event="shipment.line_removed",
            payload={"line_id": str(p.line_id), "line_no": row.line_no},
            subject_id=p.line_id,
        )

    async def _check_currency(
        self, s: Shipment, currency: str | None, *, ignore_line: uuid.UUID | None
    ) -> None:
        if currency is None:
            return
        for line in await self._r.lines.for_shipment(s.id):
            if line.id == ignore_line or line.value_currency is None:
                continue
            if line.value_currency != currency:
                raise ConflictError(
                    copy.SHIPMENT["currency_mismatch"],
                    details={"code": "currency_mismatch", "currency": line.value_currency},
                )

    async def _refresh_value(self, s: Shipment) -> None:
        totals = await self._r.lines.value_totals(s.id)
        if len(totals) == 1:
            s.value_currency, s.value_amount = totals[0]
        else:
            s.value_currency, s.value_amount = None, None

    # ---------------------------------------------------------------- bookings

    async def _record_booking(self, s: Shipment, p: BookingRecorded, *, now: datetime) -> _Outcome:
        data = p.booking
        await self._check_parties(data.carrier_id, data.forwarder_id)
        await self._r.bookings.clear_current(s.id)
        booking = await self._r.bookings.add(
            Booking(
                tenant_id=self._ctx.tenant_id,
                shipment_id=s.id,
                is_current=True,
                confirmed_at=now if data.status is BookingStatus.CONFIRMED else None,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **{**data.model_dump(), "status": data.status.value},
            )
        )
        self._copy_dates(s, booking)
        return _Outcome(
            event="shipment.booking_recorded",
            payload={
                "booking_id": str(booking.id),
                "status": booking.status,
                "booking_number": booking.booking_number,
            },
            subject_id=booking.id,
        )

    async def _confirm_booking(
        self, s: Shipment, p: BookingConfirmed, *, now: datetime
    ) -> _Outcome:
        booking = await self._booking(s, p.booking_id)
        if booking.status in DEAD_BOOKING_STATUSES:
            raise ConflictError(copy.SHIPMENT["booking_cancelled"])
        values = p.confirmation.model_dump(exclude_unset=True)
        await self._check_parties(values.get("carrier_id"), values.get("forwarder_id"))
        self._check_booking_dates(booking, values)
        for key, value in values.items():
            setattr(booking, key, value)
        booking.status = BookingStatus.CONFIRMED.value
        booking.confirmed_at = now
        booking.updated_by = self._ctx.actor_id
        if not booking.is_current:
            await self._r.bookings.clear_current(s.id)
            await self._r.bookings.flush()
            booking.is_current = True
        await self._r.bookings.flush()
        self._copy_dates(s, booking)
        return _Outcome(
            event="shipment.booking_confirmed",
            payload={
                "booking_id": str(booking.id),
                "booking_number": booking.booking_number,
                "vessel_name": booking.vessel_name,
            },
            changes={"booking_status": {"to": BookingStatus.CONFIRMED.value}},
            subject_id=booking.id,
        )

    async def _update_booking(self, s: Shipment, p: BookingUpdated) -> _Outcome:
        booking = await self._booking(s, p.booking_id)
        values = p.changes.model_dump(exclude_unset=True)
        if "status" in values:
            values["status"] = values["status"].value
        await self._check_parties(values.get("carrier_id"), values.get("forwarder_id"))
        self._check_booking_dates(booking, values)
        before = {k: _jsonable(getattr(booking, k)) for k in values}
        for key, value in values.items():
            setattr(booking, key, value)
        if booking.carrier_id is None and booking.forwarder_id is None:
            raise BadRequestError("Choose the carrier or the forwarder.")
        diff = changes_between(before, {k: _jsonable(getattr(booking, k)) for k in values})
        if not diff:
            return _Outcome(event="", changed=False, subject_id=booking.id)
        if booking.status in DEAD_BOOKING_STATUSES:
            booking.is_current = False
        booking.updated_by = self._ctx.actor_id
        await self._r.bookings.flush()
        if booking.is_current:
            self._copy_dates(s, booking)
        return _Outcome(
            event="shipment.booking_updated",
            payload={"booking_id": str(booking.id), "fields": sorted(diff)},
            changes=diff,
            subject_id=booking.id,
        )

    async def _change_cutoff(self, s: Shipment, p: CutoffChanged) -> _Outcome:
        booking = await self._booking(s, p.booking_id)
        column = _cutoff_column(p.cutoff)
        before: datetime | None = getattr(booking, column)
        if before == p.at:
            return _Outcome(event="", changed=False, subject_id=booking.id)
        setattr(booking, column, p.at)
        booking.updated_by = self._ctx.actor_id
        await self._r.bookings.flush()
        return _Outcome(
            event="shipment.cutoff_changed",
            payload={
                "booking_id": str(booking.id),
                "cutoff": p.cutoff.value,
                "from": _iso(before),
                "to": _iso(p.at),
            },
            changes={column: {"from": _iso(before), "to": _iso(p.at)}},
            subject_id=booking.id,
        )

    async def _booking(self, s: Shipment, booking_id: uuid.UUID) -> Booking:
        booking = await self._r.bookings.get_for_shipment(s.id, booking_id)
        if booking is None:
            raise NotFoundError(copy.SHIPMENT["booking_not_found"])
        return booking

    @staticmethod
    def _check_booking_dates(booking: Booking, values: dict[str, Any]) -> None:
        etd = values.get("etd", booking.etd)
        eta = values.get("eta", booking.eta)
        if etd is not None and eta is not None and eta < etd:
            raise BadRequestError("ETA can't be before ETD.")

    @staticmethod
    def _copy_dates(s: Shipment, booking: Booking) -> None:
        """The current booking's dates are the shipment's dates."""
        if booking.etd is not None:
            s.etd = booking.etd
        if booking.eta is not None:
            s.eta = booking.eta

    # ---------------------------------------------------------------- milestones

    async def _record_milestone(
        self, s: Shipment, p: MilestoneRecorded, *, now: datetime
    ) -> _Outcome:
        m = p.milestone
        if m.actual_at is not None and m.actual_at > now + ACTUAL_TIME_TOLERANCE:
            raise BadRequestError(
                "An actual time can't be in the future.", details={"field": "actual_at"}
            )
        values = m.model_dump(exclude_unset=True, exclude={"code"})
        if "source" in values:
            values["source"] = values["source"].value
        row = await self._r.milestones.get_by_code(s.id, m.code.value)
        if row is None:
            row = await self._r.milestones.add(
                Milestone(
                    tenant_id=self._ctx.tenant_id,
                    shipment_id=s.id,
                    code=m.code.value,
                    source=m.source.value,
                    **{k: v for k, v in values.items() if k != "source"},
                )
            )
        else:
            times = (row.planned_at, row.actual_at)
            before = {k: _jsonable(getattr(row, k)) for k in values}
            for key, value in values.items():
                setattr(row, key, value)
            if not changes_between(before, {k: _jsonable(getattr(row, k)) for k in values}):
                return _Outcome(event="", changed=False, subject_id=row.id)
            await self._r.milestones.flush()
            # Recording it again keeps the earlier times (ETA revisions, ADR 0090).
            await self._revise(s, row, times, remark=m.note, source=m.source, now=now)
        self.eta_follows(s, row, m.source)
        return _Outcome(
            event="shipment.milestone_recorded",
            payload={
                "code": row.code,
                "actual_at": _iso(row.actual_at),
                "planned_at": _iso(row.planned_at),
                "source": row.source,
            },
            subject_id=row.id,
        )

    # ---------------------------------------------------------------- containers

    async def _add_container(self, s: Shipment, p: ContainerAdded) -> _Outcome:
        c = p.container
        await self._check_container(s, c.container_number, c.booking_id, except_id=None)
        row = await self._r.containers.add(
            Container(
                tenant_id=self._ctx.tenant_id,
                shipment_id=s.id,
                **{
                    **c.model_dump(),
                    "vgm_method": c.vgm_method.value if c.vgm_method else None,
                },
            )
        )
        return _Outcome(
            event="shipment.container_added",
            payload={"container_id": str(row.id), "container_number": row.container_number},
            subject_id=row.id,
        )

    async def _update_container(self, s: Shipment, p: ContainerUpdated) -> _Outcome:
        row = await self._live_container(s, p.container_id)
        values = p.changes.model_dump(exclude_unset=True)
        if values.get("vgm_method") is not None:
            values["vgm_method"] = values["vgm_method"].value
        await self._check_container(
            s,
            values.get("container_number"),
            values.get("booking_id"),
            except_id=row.id,
        )
        before = {k: _jsonable(getattr(row, k)) for k in values}
        for key, value in values.items():
            setattr(row, key, value)
        diff = changes_between(before, {k: _jsonable(getattr(row, k)) for k in values})
        if not diff:
            return _Outcome(event="", changed=False, subject_id=row.id)
        await self._r.containers.flush()
        return _Outcome(
            event="shipment.container_updated",
            payload={"container_id": str(row.id), "fields": sorted(diff)},
            changes=diff,
            subject_id=row.id,
        )

    async def _check_container(
        self,
        s: Shipment,
        number: str | None,
        booking_id: uuid.UUID | None,
        *,
        except_id: uuid.UUID | None,
    ) -> None:
        # The number's format and ISO 6346 check digit are validated by the schema.
        if number is not None and await self._r.containers.number_taken(
            s.id, number, except_id=except_id
        ):
            raise ConflictError(
                "This container is already on the shipment.",
                details={"code": "container_exists"},
            )
        if booking_id is not None:
            await self._booking(s, booking_id)

    async def _add_content(self, s: Shipment, p: ContainerContentAdded) -> _Outcome:
        container = await self._live_container(s, p.container_id)
        line = await self._r.lines.get_for_shipment(s.id, p.content.shipment_line_id)
        if line is None:
            raise NotFoundError(copy.SHIPMENT["line_not_found"])
        row = await self._r.contents.add(
            ContainerContent(
                tenant_id=self._ctx.tenant_id,
                container_id=container.id,
                **p.content.model_dump(),
            )
        )
        await self.check_allocation(s, line.id)
        return _Outcome(
            event="shipment.container_content_added",
            payload={"container_id": str(container.id), "line_id": str(line.id)},
            subject_id=row.id,
        )

    # ---------------------------------------------------------------- tasks

    async def _add_task(self, s: Shipment, p: TaskAdded) -> _Outcome:
        if p.dedupe_key is not None:
            existing = await self._r.tasks.get_by_dedupe_key(p.dedupe_key)
            if existing is not None:
                return _Outcome(event="", changed=False, subject_id=existing.id)
        if p.task.assignee_user_id is not None:
            await self._require_member(p.task.assignee_user_id)
        row = await self._r.tasks.add(
            Task(
                tenant_id=self._ctx.tenant_id,
                shipment_id=s.id,
                source=p.source.value,
                dedupe_key=p.dedupe_key,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **{**p.task.model_dump(), "assignee_type": p.task.assignee_type.value},
            )
        )
        return _Outcome(
            event="shipment.task_added",
            payload={"task_id": str(row.id), "title": row.title, "due_at": _iso(row.due_at)},
            subject_id=row.id,
        )

    async def _update_task(self, s: Shipment, p: TaskUpdated, *, now: datetime) -> _Outcome:
        row = await self._r.tasks.get_for_shipment(s.id, p.task_id)
        if row is None:
            raise NotFoundError(copy.SHIPMENT["task_not_found"])
        values = p.changes.model_dump(exclude_unset=True)
        if "status" in values:
            values["status"] = values["status"].value
        if values.get("assignee_user_id") is not None:
            await self._require_member(values["assignee_user_id"])
        before = {k: _jsonable(getattr(row, k)) for k in values}
        for key, value in values.items():
            setattr(row, key, value)
        diff = changes_between(before, {k: _jsonable(getattr(row, k)) for k in values})
        if not diff:
            return _Outcome(event="", changed=False, subject_id=row.id)
        if "status" in diff:
            closed = row.status in (TaskStatus.DONE.value, TaskStatus.CANCELLED.value)
            row.completed_at = now if closed else None
        row.updated_by = self._ctx.actor_id
        await self._r.tasks.flush()
        return _Outcome(
            event="shipment.task_updated",
            payload={"task_id": str(row.id), "fields": sorted(diff), "status": row.status},
            changes=diff,
            subject_id=row.id,
        )

    # ---------------------------------------------------------------- risk signals and reminders

    def _risk_signals(self, s: Shipment, p: RiskSignalsUpdated) -> _Outcome:
        before = {
            "open_blocking_discrepancies": s.open_blocking_discrepancies,
            "payment_overdue": s.payment_overdue,
        }
        if p.open_blocking_discrepancies is not None:
            s.open_blocking_discrepancies = p.open_blocking_discrepancies
        if p.payment_overdue is not None:
            s.payment_overdue = p.payment_overdue
        after = {
            "open_blocking_discrepancies": s.open_blocking_discrepancies,
            "payment_overdue": s.payment_overdue,
        }
        diff = changes_between(before, after)
        if not diff:
            return _UNCHANGED
        return _Outcome(event="shipment.risk_signals_updated", payload=after, changes=diff)

    async def _cutoff_reminder(self, s: Shipment, p: CutoffReminderDue) -> _Outcome:
        """Create the reminder task, unless the reminder went stale (the cut-off moved, the
        booking changed, the cut-off is done, or the shipment moved past it)."""
        if s.status in TERMINAL_STATUSES:
            return _UNCHANGED
        booking = await self._r.bookings.current_for(s.id)
        if booking is None or booking.id != p.booking_id:
            return _UNCHANGED
        if getattr(booking, _cutoff_column(p.cutoff)) != p.cutoff_at:
            return _UNCHANGED
        done = await self._done_milestones(s.id)
        if CUTOFF_DONE_MILESTONE[p.cutoff] in done:
            return _UNCHANGED
        if OpsState(s.ops_state) not in risk.CUTOFF_OPS:
            return _UNCHANGED
        if await self._r.tasks.get_by_dedupe_key(p.dedupe_key) is not None:
            return _UNCHANGED
        label = copy.CUTOFF_LABELS[p.cutoff.value]
        task = await self._r.tasks.add(
            Task(
                tenant_id=self._ctx.tenant_id,
                shipment_id=s.id,
                subject_type="booking",
                subject_id=booking.id,
                title=copy.REMINDERS["task_title"].format(
                    label=label, ref=s.ref, hours=p.hours_before
                ),
                detail=copy.REMINDERS["task_detail"].format(
                    label=label, at=p.cutoff_at.strftime("%Y-%m-%d %H:%M")
                ),
                assignee_type=TaskAssigneeType.HUMAN.value,
                assignee_user_id=s.owner_user_id,
                due_at=p.cutoff_at,
                source=TaskSource.TIMER.value,
                dedupe_key=p.dedupe_key,
                created_by=self._ctx.actor_id,
            )
        )
        return _Outcome(
            event="shipment.cutoff_reminder",
            payload={
                "cutoff": p.cutoff.value,
                "cutoff_at": p.cutoff_at.isoformat(),
                "hours_before": p.hours_before,
                "task_id": str(task.id),
            },
            subject_id=task.id,
        )

    async def _update_schedule(self, s: Shipment, p: ScheduleUpdated) -> _Outcome:
        """Tracking's ETD/ETA/vessel onto the current booking and the shipment (ADR 0056)."""
        booking = await self._r.bookings.current_for(s.id)
        if booking is not None and booking.status in DEAD_BOOKING_STATUSES:
            booking = None
        etd = p.etd if p.etd is not None else s.etd
        eta = p.eta if p.eta is not None else s.eta
        if etd is not None and eta is not None and eta < etd:
            raise BadRequestError("ETA can't be before ETD.")
        before = {
            "etd": _jsonable(s.etd),
            "eta": _jsonable(s.eta),
            "vessel_name": booking.vessel_name if booking else None,
            "voyage_no": booking.voyage_no if booking else None,
        }
        if s.baseline_eta is None and (s.eta is not None or p.eta is not None):
            s.baseline_eta = s.eta if s.eta is not None else p.eta
        s.etd, s.eta = etd, eta
        if booking is not None:
            if p.etd is not None:
                booking.etd = p.etd
            if p.eta is not None:
                booking.eta = p.eta
            if booking.etd is not None and booking.eta is not None and booking.eta < booking.etd:
                raise BadRequestError("ETA can't be before ETD.")
            if p.vessel_name is not None:
                booking.vessel_name = p.vessel_name
            if p.voyage_no is not None:
                booking.voyage_no = p.voyage_no
            booking.updated_by = self._ctx.actor_id
            await self._r.bookings.flush()
        delay = 0
        if s.baseline_eta is not None and s.eta is not None and s.eta > s.baseline_eta:
            delay = math.ceil((s.eta - s.baseline_eta).total_seconds() / 3600)
        s.tracking_delay_hours = delay
        after = {
            "etd": _jsonable(s.etd),
            "eta": _jsonable(s.eta),
            "vessel_name": booking.vessel_name if booking else None,
            "voyage_no": booking.voyage_no if booking else None,
        }
        diff = changes_between(before, after)
        if not diff:
            return _UNCHANGED
        return _Outcome(
            event="shipment.schedule_changed",
            payload={**after, "delay_hours": delay},
            changes=diff,
            subject_id=booking.id if booking else None,
        )

    async def _risk_only(self, s: Shipment, *, now: datetime) -> _Outcome:
        before = (s.risk_level, [r.get("code") for r in s.risk_reasons])
        await self._recompute_risk(s, now=now)
        after = (s.risk_level, [r.get("code") for r in s.risk_reasons])
        if before == after:
            return _UNCHANGED
        return _Outcome(
            event="shipment.risk_changed",
            payload={"from": before[0], "to": after[0]},
            changes={"risk_level": {"from": before[0], "to": after[0]}},
        )

    # ---------------------------------------------------------------- required documents

    async def _sync_requirements(
        self, s: Shipment, p: ShipmentProposal, outcome: _Outcome, *, now: datetime
    ) -> None:
        """Recompute when the facts the rules read may have changed; otherwise refresh the
        stored statuses from the documents. Changes ride on the proposal's one event."""
        if isinstance(p, RequirementsRefreshRequested):
            return  # already done by `_requirements_only`
        facts_changed = isinstance(p, LineAdded | LineUpdated | LineRemoved) or (
            isinstance(p, DetailsUpdated) and bool(FACT_FIELDS & set(outcome.changes))
        )
        if not facts_changed:
            await self.requirements.refresh_statuses(s)
            return
        result = await self.requirements.recompute(s, now=now)
        self._note_requirements(outcome, result)

    @staticmethod
    def _note_requirements(outcome: _Outcome, result: SyncResult) -> None:
        if result.changed:
            outcome.payload["required_documents"] = result.as_payload()
            outcome.changes["required_documents"] = {
                "added": list(result.added),
                "removed": list(result.removed),
            }

    async def _requirements_only(self, s: Shipment, *, now: datetime) -> _Outcome:
        result = await self.requirements.recompute(s, now=now)
        statuses = await self.requirements.refresh_statuses(s)
        if not result.changed and not statuses:
            return _UNCHANGED
        outcome = _Outcome(event="shipment.requirements_changed")
        self._note_requirements(outcome, result)
        return outcome

    async def _requirement(self, s: Shipment, code: str) -> ShipmentDocRequirement:
        await self.requirements.ensure(s, now=clock.now())
        for row in await self._r.requirements.for_shipment(s.id, only_required=True):
            if row.document_type_code == code:
                return row
        raise NotFoundError(
            copy.SHIPMENT["requirement_not_found"], details={"document_type_code": code}
        )

    async def _waive(self, s: Shipment, p: RequirementWaived, *, now: datetime) -> _Outcome:
        row = await self._requirement(s, p.document_type_code)
        reason = p.reason.strip()
        if not reason:
            raise BadRequestError(copy.SHIPMENT["waive_reason"])
        if row.waived_reason == reason:
            return _UNCHANGED
        before = row.status
        row.waived_reason = reason
        row.waived_by = self._ctx.actor_id
        row.waived_at = now
        row.status = RequiredDocStatus.WAIVED.value
        return _Outcome(
            event="shipment.requirement_waived",
            payload={"document_type_code": row.document_type_code, "reason": reason},
            changes={
                f"required_documents.{row.document_type_code}": {"from": before, "to": "waived"}
            },
            subject_id=row.id,
        )

    async def _unwaive(self, s: Shipment, p: RequirementUnwaived) -> _Outcome:
        row = await self._requirement(s, p.document_type_code)
        if row.waived_reason is None:
            return _UNCHANGED
        row.waived_reason = None
        row.waived_by = None
        row.waived_at = None
        row.status = RequiredDocStatus.MISSING.value  # refreshed from the documents below
        return _Outcome(
            event="shipment.requirement_unwaived",
            payload={"document_type_code": row.document_type_code},
            changes={f"required_documents.{row.document_type_code}": {"from": "waived"}},
            subject_id=row.id,
        )

    # ---------------------------------------------------------------- derived state

    async def _done_milestones(self, shipment_id: uuid.UUID) -> frozenset[MilestoneCode]:
        return frozenset(
            MilestoneCode(m.code)
            for m in await self._r.milestones.for_shipment(shipment_id)
            if m.actual_at is not None
        )

    @staticmethod
    def cutoffs_of(
        booking: Booking | None, done: frozenset[MilestoneCode]
    ) -> tuple[risk.CutoffInfo, ...]:
        if booking is None or booking.status in DEAD_BOOKING_STATUSES:
            return ()
        out: list[risk.CutoffInfo] = []
        for kind in CutoffKind:
            at: datetime | None = getattr(booking, _cutoff_column(kind))
            if at is not None:
                out.append(risk.CutoffInfo(kind, at, CUTOFF_DONE_MILESTONE[kind] in done))
        return tuple(out)

    async def _recompute_risk(self, s: Shipment, *, now: datetime) -> None:
        booking = await self._r.bookings.current_for(s.id)
        done = await self._done_milestones(s.id)
        assessment = risk.assess(
            risk.RiskInputs(
                now=now,
                ops=OpsState(s.ops_state),
                status=ShipmentStatus(s.status),
                etd=s.etd,
                has_confirmed_booking=booking is not None
                and booking.status == BookingStatus.CONFIRMED.value,
                cutoffs=self.cutoffs_of(booking, done),
                overdue_tasks=await self._r.tasks.count_overdue(s.id, now=now),
                open_blocking_discrepancies=s.open_blocking_discrepancies,
                payment_overdue=s.payment_overdue,
                tracking_delay_hours=s.tracking_delay_hours,
            )
        )
        s.risk_level = assessment.level.value
        s.risk_reasons = assessment.reasons_json()
        s.risk_computed_at = now

    async def _sync_timers(self, s: Shipment, *, now: datetime) -> None:
        """Make the pending cut-off reminders match the current booking (ADR 0022)."""
        if s.status in TERMINAL_STATUSES:
            await self._r.timers.cancel_for_subject(SUBJECT, s.id)
            return
        booking = await self._r.bookings.current_for(s.id)
        plan = reminders.plan_reminders(
            s.id,
            ops=OpsState(s.ops_state),
            cutoffs=self.cutoffs_of(booking, await self._done_milestones(s.id)),
            now=now,
        )
        wanted = {p.dedupe_key: p for p in plan}
        for timer in await self._r.timers.pending_for_subject(SUBJECT, s.id):
            if timer.kind == TimerKind.CUTOFF_REMINDER.value and timer.dedupe_key not in wanted:
                timer.status = TimerStatus.CANCELLED.value
        for p in plan:
            assert booking is not None
            payload: dict[str, Any] = {
                "shipment_id": str(s.id),
                "booking_id": str(booking.id),
                "cutoff": p.kind.value,
                "cutoff_at": p.cutoff_at.isoformat(),
                "hours_before": p.hours_before,
            }
            timer = await self._r.timers.schedule(
                tenant_id=self._ctx.tenant_id,
                kind=TimerKind.CUTOFF_REMINDER.value,
                subject_type=SUBJECT,
                subject_id=s.id,
                due_at=p.due_at,
                payload=payload,
                dedupe_key=p.dedupe_key,
            )
            if timer.status == TimerStatus.CANCELLED.value:
                # Cancelled before it fired (the cut-off moved away and back): arm it again.
                timer.status = TimerStatus.PENDING.value
                timer.due_at = p.due_at
                timer.payload = payload
        await self._r.timers.flush()

    # ---------------------------------------------------------------- reference checks

    async def _check_parties(self, *ids: Any) -> None:
        for raw in ids:
            if raw is None:
                continue
            party_id = raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
            if await self._r.parties.get_live(party_id) is None:
                raise BadRequestError(
                    copy.SHIPMENT["party_not_found"], details={"party_id": str(party_id)}
                )

    async def _check_ports(self, *codes: str | None) -> None:
        """POL/POD must be known UN/LOCODEs (reference `ports`), so the map can place them."""
        wanted = [c for c in codes if c]
        if not wanted:
            return
        known = await self._r.shipments.ports(wanted)
        for code in wanted:
            if code not in known:
                raise UnprocessableError(
                    copy.SHIPMENT["port_unknown"].format(code=code),
                    details={"code": "port_unknown", "unlocode": code},
                )

    async def _check_links(self, sales_order_id: uuid.UUID | None, lc_id: uuid.UUID | None) -> None:
        if sales_order_id is not None and not await self._r.shipments.sales_order_exists(
            sales_order_id
        ):
            raise UnprocessableError(
                copy.SHIPMENT["sales_order_not_found"],
                details={"code": "sales_order_not_found", "sales_order_id": str(sales_order_id)},
            )
        if lc_id is not None and not await self._r.shipments.lc_exists(lc_id):
            raise UnprocessableError(
                copy.SHIPMENT["lc_not_found"],
                details={"code": "lc_not_found", "lc_id": str(lc_id)},
            )

    async def _require_member(self, user_id: uuid.UUID) -> None:
        member = await self._r.memberships.get_by_user(user_id)
        if member is None or member.status != MembershipStatus.ACTIVE.value:
            raise BadRequestError(
                copy.SHIPMENT["user_not_found"], details={"user_id": str(user_id)}
            )

    # --- #128 destination requirements (ADR 0285)
    async def _record_reference(
        self, s: Shipment, p: ReferenceRecorded, *, now: datetime
    ) -> _Outcome:
        row = await self._requirement(s, p.document_type_code)
        t = copy.DESTINATION_REQUIREMENTS
        code = row.document_type_code
        if row.requirement_kind != RequirementKind.REFERENCE:
            raise ConflictError(
                t["not_reference"].format(code=code),
                details={"code": "requirement_not_reference", "document_type_code": code},
            )
        label = row.reference_label or row.name
        value = p.value.strip()
        if not value:
            raise UnprocessableError(
                t["reference_empty"].format(label=label),
                details={"code": "reference_invalid", "document_type_code": code},
            )
        if row.reference_pattern and re.fullmatch(row.reference_pattern, value) is None:
            raise UnprocessableError(
                t["reference_invalid"].format(label=label),
                details={
                    "code": "reference_invalid",
                    "document_type_code": code,
                    "pattern": row.reference_pattern,
                },
            )
        if row.reference_value == value:
            return _UNCHANGED
        before = row.reference_value
        row.reference_value = value
        row.reference_recorded_at = now
        return _Outcome(
            event="shipment.reference_recorded",
            payload={"document_type_code": code, "value": value},
            changes={f"required_documents.{code}.reference": {"from": before, "to": value}},
            subject_id=row.id,
        )

    async def _ensure_reference_target(self, s: Shipment, p: ShipmentProposal) -> None:
        """A reference recorded on a requirement of another kind is refused (409) before the
        version is checked, so a retry with an old ETag still gets the meaningful answer. Rows
        not materialised yet are checked again by `_record_reference`."""
        if not isinstance(p, ReferenceRecorded):
            return
        code = p.document_type_code.upper()
        for row in await self._r.requirements.for_shipment(s.id, only_required=True):
            if row.document_type_code == code and row.requirement_kind != RequirementKind.REFERENCE:
                raise ConflictError(
                    copy.DESTINATION_REQUIREMENTS["not_reference"].format(code=code),
                    details={"code": "requirement_not_reference", "document_type_code": code},
                )

    async def _ensure_not_held(self, s: Shipment, move: tracks.TrackMove) -> None:
        """A person's move may not take the checkpoint past a stage an open requirement blocks
        (409 `destination_requirement_open`). Moves that don't advance the checkpoint pass."""
        blockers = await self.requirements.blocking(s.id)
        if not blockers:
            return
        start = snapshot_of(s)
        before = STAGE_ORDER.index(checkpoint(start))
        after = STAGE_ORDER.index(checkpoint(tracks.apply_moves(start, (move,))))
        passed = [b for b in blockers if after > max(before, STAGE_ORDER.index(b.stage))]
        if not passed:
            return
        stage = passed[0].stage
        raise ConflictError(
            copy.DESTINATION_REQUIREMENTS["open"].format(
                stage=copy.REPORT_OPTIONS["stage"].get(stage.value, stage.value),
                names=", ".join(b.name for b in passed),
            ),
            details={
                "code": "destination_requirement_open",
                "stage": stage.value,
                "requirements": [b.code for b in passed],
                "track": move.track.value,
                "to": move.to_state,
            },
        )

    async def _held_back(
        self, s: Shipment, facts: tracks.TrackFacts, moves: tuple[tracks.TrackMove, ...]
    ) -> tuple[tracks.TrackMove, ...]:
        blockers = await self.requirements.blocking(s.id)
        if not blockers:
            return moves
        return hold_back(facts, moves, blockers)

    # --- #186 inland trips (ADR 0350)
    # Trips are child records of the shipment: written here, under the shipment's row lock, so
    # its `version`, audit entry and events stay in step. They never move the status tracks.

    TRIP_TRANSPORTER_ROLES = frozenset({PartyRole.TRUCKER.value, PartyRole.FREIGHT_FORWARDER.value})
    TRIP_FIELDS = (
        "leg",
        "transporter_party_id",
        "transporter_name",
        "vehicle_number",
        "driver_name",
        "driver_phone",
        "consignment_note_no",
        "transport_permit_no",
        "transport_permit_valid_until",
        "from_place",
        "to_place",
        "planned_departure_at",
        "departed_at",
        "arrived_at",
        "status",
        "notes",
    )

    @property
    def _trips(self) -> InlandTripRepository:
        return InlandTripRepository(self._r.shipments.db)

    async def _trip_transporter(self, party_id: uuid.UUID) -> str:
        """The party's display name, when it is a live trucker or freight forwarder."""
        party = await self._r.parties.get_live(party_id)
        if party is None or not self.TRIP_TRANSPORTER_ROLES.intersection(party.roles):
            raise UnprocessableError(
                copy.TRIPS["transporter_invalid"],
                details={"code": "trip_transporter_invalid", "party_id": str(party_id)},
            )
        return (party.display_name or party.legal_name)[:200]

    async def _trip_containers(self, s: Shipment, container_ids: list[uuid.UUID]) -> None:
        found = await self._trips.live_container_ids(s.id, container_ids)
        foreign = [str(c) for c in container_ids if c not in found]
        if foreign:
            raise UnprocessableError(
                copy.TRIPS["container_foreign"],
                details={"code": "trip_container_foreign", "container_ids": foreign},
            )

    @staticmethod
    def _trip_needs_transporter(party_id: uuid.UUID | None, name: str | None) -> None:
        if party_id is None and name is None:
            raise UnprocessableError(
                copy.TRIPS["transporter_missing"], details={"code": "trip_transporter_missing"}
            )

    async def _record_trip(self, s: Shipment, p: TripRecorded) -> _Outcome:
        data = p.trip
        self._trip_needs_transporter(data.transporter_party_id, data.transporter_name)
        name = data.transporter_name
        if data.transporter_party_id is not None:
            name = await self._trip_transporter(data.transporter_party_id)
        await self._trip_containers(s, data.container_ids)
        values = data.model_dump(exclude={"container_ids", "transporter_name"})
        values["leg"] = data.leg.value
        trip = await self._trips.add(
            InlandTrip(
                tenant_id=self._ctx.tenant_id,
                shipment_id=s.id,
                transporter_name=name,
                status=TripStatus.PLANNED.value,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **values,
            )
        )
        await self._trips.set_containers(trip, data.container_ids)
        await self._trips.refresh(trip)
        return _Outcome(
            event="shipment.trip_recorded",
            payload={"trip_id": str(trip.id), "status": trip.status},
            changes={"trip": {"from": None, "to": str(trip.id)}},
            subject_id=trip.id,
        )

    async def _update_trip(self, s: Shipment, p: TripUpdated, *, now: datetime) -> _Outcome:
        trip = await self._trips.get_for_shipment(s.id, p.trip_id)
        if trip is None:
            raise NotFoundError(copy.TRIPS["not_found"], context={"trip_id": str(p.trip_id)})
        values = p.changes.model_dump(exclude_unset=True, exclude={"container_ids"})
        for key in ("leg", "status"):
            if key in values:
                values[key] = values[key].value
        current = TripStatus(trip.status)
        target = TripStatus(values["status"]) if "status" in values else current
        # Status before version: a repeated move with the old ETag still gets the meaningful 409.
        # Only a status in the request is a move; other edits of a final trip go through.
        if (
            "status" in values
            and (target is not current or current in TRIP_FINAL)
            and not trip_transition_allowed(current, target)
        ):
            raise ConflictError(
                copy.TRIPS["transition_invalid"].format(current=current.value, target=target.value),
                details={
                    "code": "trip_transition_invalid",
                    "from": current.value,
                    "to": target.value,
                },
            )
        ensure_version(p.if_match_version, trip.version)

        party_id = values.get("transporter_party_id", trip.transporter_party_id)
        if party_id is None:
            name = values.get("transporter_name", trip.transporter_name)
        elif "transporter_party_id" in values:
            # Only a party sent now is checked; a recorded one stays as it was.
            name = await self._trip_transporter(party_id)
        else:
            name = trip.transporter_name
        self._trip_needs_transporter(party_id, name)
        values["transporter_name"] = name
        if (
            target is TripStatus.CANCELLED
            and target is not current
            and not (values.get("notes", trip.notes) or "").strip()
        ):
            raise UnprocessableError(
                copy.TRIPS["cancel_reason_missing"],
                details={"code": "trip_cancel_reason_missing"},
            )
        departed = values.get("departed_at", trip.departed_at)
        arrived = values.get("arrived_at", trip.arrived_at)
        if target is not current:
            if target in TRIP_DEPARTED and departed is None:
                departed = values["departed_at"] = now
            if target is TripStatus.DELIVERED and arrived is None:
                arrived = values["arrived_at"] = now
        if departed is not None and arrived is not None and arrived < departed:
            raise UnprocessableError(
                copy.TRIPS["times_invalid"], details={"code": "trip_times_invalid"}
            )
        container_ids = p.changes.container_ids
        held: list[uuid.UUID] = []
        if container_ids is not None:
            held = (await self._trips.container_ids([trip.id]))[trip.id]
            # Containers already on the trip stay valid even if archived since.
            await self._trip_containers(s, [c for c in container_ids if c not in held])

        before = {k: _jsonable(getattr(trip, k)) for k in values}
        for key, value in values.items():
            setattr(trip, key, value)
        diff = changes_between(before, {k: _jsonable(getattr(trip, k)) for k in values})
        if container_ids is not None and sorted(held, key=str) != sorted(container_ids, key=str):
            diff["container_ids"] = {
                "from": [str(c) for c in held],
                "to": [str(c) for c in container_ids],
            }
            await self._trips.set_containers(trip, container_ids)
        if not diff:
            return _Outcome(event="", changed=False, subject_id=trip.id)
        trip.version += 1
        trip.updated_by = self._ctx.actor_id
        await self._trips.flush()
        await self._trips.refresh(trip)
        return _Outcome(
            event="shipment.trip_updated",
            payload={"trip_id": str(trip.id), "status": trip.status},
            changes=diff,
            subject_id=trip.id,
        )

    # --- end #186

    # --- #199 split merge (ADR 0351)
    # A split or merge spans several shipments. Each one involved is locked here (ascending id,
    # `split_merge.lock_order`), checked, changed and then settled like an `apply` (required
    # documents, tracks, phase, risk, timers, version, audit, event), in the caller's one
    # transaction. Status guards answer before the version check (status before version).

    SPLIT_COPY_FIELDS = (
        "trade_direction",
        "trade_flow",
        "customer_id",
        "shipper_id",
        "consignee_id",
        "consignee_text",
        "notify_party_id",
        "notify_text",
        "forwarder_id",
        "cha_id",
        "freight_terms",
        "insurance_responsibility",
        "mode",
        "origin_country",
        "destination_country",
        "place_of_receipt",
        "pol",
        "pod",
        "place_of_delivery",
        "incoterm",
        "incoterm_place",
        "payment_method",
        "payment_terms_days",
        "sales_order_id",
        "packing_material",
        "is_fcl",
        "owner_user_id",
    )
    SPLIT_LINE_COPY_FIELDS = (
        "product_id",
        "sales_order_line_id",
        "description",
        "hs_code",
        "quantity_unit",
        "package_type",
        "weight_unit",
        "volume_unit",
        "value_currency",
        "origin_country",
        "marks_and_numbers",
    )
    SPLIT_FIGURE_FIELDS = (
        "quantity",
        "packages_count",
        "net_weight",
        "gross_weight",
        "volume",
        "value_amount",
    )

    async def split(
        self, shipment_id: uuid.UUID, p: ShipmentSplit, *, expected_version: int | None = None
    ) -> SplitApplied:
        """Move the chosen lines (whole, or part of their quantity) to a new shipment that copies
        the source's parties, route and terms. The new shipment starts in planning."""
        now = clock.now()
        source = await self._split_lock(shipment_id)
        await self._ensure_splittable(source, split_merge.SPLITTABLE_OPS)
        if expected_version is not None:
            ensure_version(expected_version, source.version)
        rows = await self._r.lines.for_shipment(source.id)
        by_id = {row.id: row for row in rows}
        try:
            split_merge.check_requested_lines([item.line_id for item in p.lines], by_id)
        except split_merge.SplitQuantityError as exc:
            raise self._split_quantity_invalid(exc, None) from exc
        plan: list[tuple[LineRow, split_merge.SplitParts]] = []
        for item in p.lines:
            row = by_id[item.line_id]
            try:
                parts = split_merge.proportional_split(
                    self._split_figures(row),
                    item.quantity,
                    quantity_places=await self._split_quantity_places(row.quantity_unit),
                    money_places=_split_money_places(row.value_currency),
                    packages_count=item.packages_count,
                )
            except split_merge.SplitQuantityError as exc:
                raise self._split_quantity_invalid(exc, row) from exc
            plan.append((row, parts))
        await self._ensure_unpacked([row for row, _ in plan])
        await self._ensure_unreserved([row for row, _ in plan])
        if split_merge.takes_everything((parts for _, parts in plan), source_line_count=len(rows)):
            raise UnprocessableError(
                copy.SHIPMENT["split_takes_everything"],
                details={"code": "split_takes_everything"},
            )

        created = await self._split_shipment(source, now=now)
        line_ids = [str(row.id) for row, _ in plan]
        for line_no, (row, parts) in enumerate(sorted(plan, key=lambda x: x[0].line_no), 1):
            if parts.kept is None:
                row.shipment_id, row.line_no = created.id, line_no
                continue
            self._split_set_figures(row, parts.kept)
            await self._r.lines.add(
                LineRow(
                    tenant_id=self._ctx.tenant_id,
                    shipment_id=created.id,
                    line_no=line_no,
                    **{name: getattr(row, name) for name in self.SPLIT_LINE_COPY_FIELDS},
                    **self._split_figure_values(parts.moved),
                )
            )
        await self._r.lines.flush()
        payload: dict[str, Any] = {
            "source_id": str(source.id),
            "created_id": str(created.id),
            "line_ids": line_ids,
            **({"reason": p.reason} if p.reason else {}),
        }

        await self._refresh_value(created)
        created_changes = await self._split_settle(created, p.kind, recompute=True, now=now)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=created.id,
            summary=copy.SHIPMENT["split_created"].format(ref=created.ref, source=source.ref),
            changes={"split_from_shipment_id": {"from": None, "to": str(source.id)}},
        )
        await self._r.events.append(
            self._ctx,
            type="shipment.created",
            subject_type=SUBJECT,
            subject_id=created.id,
            payload={"ref": created.ref, "trade_direction": created.trade_direction},
        )
        await self._r.events.append(
            self._ctx,
            type="shipment.split",
            subject_type=SUBJECT,
            subject_id=created.id,
            payload={"ref": created.ref, **payload, **created_changes},
        )

        await self._refresh_value(source)
        source_changes = await self._split_settle(source, p.kind, recompute=True, now=now)
        source.version += 1
        source.updated_by = self._ctx.actor_id
        await self._r.shipments.flush()
        await self._r.shipments.refresh(source)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=source.id,
            summary=copy.SHIPMENT["split_audit"].format(ref=source.ref, created=created.ref),
            changes={"lines_split_off": {"from": None, "to": line_ids}},
        )
        await self._r.events.append(
            self._ctx,
            type="shipment.split",
            subject_type=SUBJECT,
            subject_id=source.id,
            payload={"ref": source.ref, **payload, **source_changes},
        )
        return SplitApplied(
            source=ShipmentRead.model_validate(source),
            created=ShipmentRead.model_validate(created),
        )

    async def merge(self, p: ShipmentsMerged, *, expected_version: int) -> MergeApplied:
        """Append the sources' lines to the target (numbered after its last line), then cancel
        each source through its normal transition with the merge reason. Sources must be in
        planning with nothing that would stay behind (bookings, containers, documents, tasks)."""
        now = clock.now()
        locked: dict[uuid.UUID, Shipment] = {}
        for shipment_id in split_merge.lock_order([p.into_shipment_id, *p.from_shipment_ids]):
            locked[shipment_id] = await self._split_lock(shipment_id)
        target = locked[p.into_shipment_id]
        sources = [locked[i] for i in p.from_shipment_ids]
        await self._ensure_splittable(target, split_merge.MERGE_TARGET_OPS)
        for src in sources:
            if not split_merge.merge_source_ok(src.status, src.ops_state):
                raise ConflictError(
                    copy.SHIPMENT["merge_source_not_planning"].format(ref=src.ref),
                    details={
                        "code": "merge_source_not_planning",
                        "shipment_id": str(src.id),
                        "status": src.status,
                        "ops_state": src.ops_state,
                    },
                )
        source_lines = {src.id: await self._r.lines.for_shipment(src.id) for src in sources}
        target_lines = await self._r.lines.for_shipment(target.id)
        fields = split_merge.incompatible_fields(
            self._merge_key(target, target_lines),
            [self._merge_key(src, source_lines[src.id]) for src in sources],
        )
        if fields:
            labels = ", ".join(copy.SPLIT_MERGE_FIELD_LABELS[f] for f in fields)
            raise ConflictError(
                copy.SHIPMENT["merge_incompatible"].format(fields=labels),
                details={"code": "merge_incompatible", "fields": fields},
            )
        for src in sources:
            kinds = await self._merge_children(src)
            if kinds:
                raise ConflictError(
                    copy.SHIPMENT["merge_has_children"].format(
                        ref=src.ref,
                        kinds=", ".join(copy.SPLIT_MERGE_CHILD_LABELS[k] for k in kinds),
                    ),
                    details={
                        "code": "merge_has_children",
                        "shipment_id": str(src.id),
                        "kinds": kinds,
                    },
                )
        moving = [row for rows in source_lines.values() for row in rows]
        await self._ensure_unpacked(moving)
        await self._ensure_unreserved(moving)
        ensure_version(expected_version, target.version)

        line_no = await self._r.lines.next_line_no(target.id)
        for src in sources:
            for row in source_lines[src.id]:
                row.shipment_id, row.line_no = target.id, line_no
                line_no += 1
        await self._r.lines.flush()
        payload: dict[str, Any] = {
            "into_id": str(target.id),
            "from_ids": [str(src.id) for src in sources],
        }

        for src in sources:
            src.merged_into_shipment_id = target.id
            await self._refresh_value(src)
            cancel = TransitionRequested(
                track=Track.SHIPMENT,
                to=ShipmentStatus.CANCELLED.value,
                reason=copy.SHIPMENT["merged_into"].format(ref=target.ref, reason=p.reason),
            )
            outcome = await self._transition(src, cancel, now=now)
            await self._split_settle(src, p.kind, recompute=False, now=now)
            src.version += 1
            src.updated_by = self._ctx.actor_id
            await self._r.shipments.flush()
            await self._r.shipments.refresh(src)
            await self._r.audit.record(
                self._ctx,
                action=AuditAction.UPDATE,
                subject_type=SUBJECT,
                subject_id=src.id,
                summary=f"{src.ref}: {cancel.reason}"[:500],
                changes={
                    **outcome.changes,
                    "merged_into_shipment_id": {"from": None, "to": str(target.id)},
                },
            )
            await self._r.events.append(
                self._ctx,
                type=outcome.event,
                subject_type=SUBJECT,
                subject_id=src.id,
                payload={"ref": src.ref, **outcome.payload},
            )
            await self._r.events.append(
                self._ctx,
                type="shipment.merged",
                subject_type=SUBJECT,
                subject_id=src.id,
                payload={"ref": src.ref, **payload},
            )

        await self._refresh_value(target)
        changes = await self._split_settle(target, p.kind, recompute=True, now=now)
        target.version += 1
        target.updated_by = self._ctx.actor_id
        await self._r.shipments.flush()
        await self._r.shipments.refresh(target)
        refs = ", ".join(src.ref for src in sources)
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=target.id,
            summary=copy.SHIPMENT["merge_audit"].format(ref=target.ref, refs=refs)[:500],
            changes={"merged_from": {"from": None, "to": payload["from_ids"]}},
        )
        await self._r.events.append(
            self._ctx,
            type="shipment.merged",
            subject_type=SUBJECT,
            subject_id=target.id,
            payload={"ref": target.ref, **payload, "reason": p.reason, **changes},
        )
        return MergeApplied(
            shipment=ShipmentRead.model_validate(target),
            merged=[(src.id, src.ref) for src in sources],
        )

    async def _split_lock(self, shipment_id: uuid.UUID) -> Shipment:
        """Lock a live shipment of this tenant (404 for another tenant's or an unknown id)."""
        shipment = await self._r.shipments.get_live(shipment_id, lock=True)
        if shipment is None:
            raise NotFoundError(
                copy.SHIPMENT["not_found"], context={"shipment_id": str(shipment_id)}
            )
        return shipment

    async def _ensure_splittable(self, s: Shipment, allowed: frozenset[OpsState]) -> None:
        refusal = split_merge.split_refusal(
            s.status,
            s.ops_state,
            has_final_document=await self._has_final_document(s),
            allowed_ops=allowed,
        )
        if refusal is None:
            return
        raise ConflictError(
            copy.SHIPMENT[f"not_splittable_{refusal.value}"].format(ref=s.ref),
            details={
                "code": "shipment_not_splittable",
                "reason": refusal.value,
                "shipment_id": str(s.id),
            },
        )

    async def _has_final_document(self, s: Shipment) -> bool:
        """A generated document of the shipment was issued (finalised, read-only, ADR 0095)."""
        lookups = ComposeLookupRepository(self._r.shipments.db)
        documents = await lookups.current_documents(s.id)
        generated = await lookups.generated_by_documents([d.id for d in documents])
        for doc in documents:
            gen = generated.get(doc.id)
            if gen is not None and (
                gen.status == GeneratedStatus.ISSUED.value or doc.locked_at is not None
            ):
                return True
        return False

    async def _merge_children(self, s: Shipment) -> list[str]:
        lookups = ComposeLookupRepository(self._r.shipments.db)
        drawdowns = await ExportLicenceDrawdownRepository(self._r.shipments.db).for_shipment(s.id)
        return split_merge.child_kinds(
            bookings=len(await self._r.bookings.for_shipment(s.id)),
            containers=len(await self._r.containers.for_shipment(s.id)),
            documents=len(await lookups.current_documents(s.id)),
            open_tasks=len(await self._r.tasks.for_shipment(s.id, open_only=True)),
            licence_drawdowns=sum(1 for d in drawdowns if d.reversed_at is None),
        )

    @staticmethod
    def _merge_key(s: Shipment, rows: list[LineRow]) -> split_merge.MergeKey:
        """The shipment's merge key. Currency comes from its lines (`_check_currency` keeps them
        to one); the header's derived `value_currency` only covers lines with an amount."""
        currencies = {row.value_currency for row in rows if row.value_currency is not None}
        return split_merge.MergeKey(
            customer=s.customer_id,
            consignee=split_merge.consignee_label(s.consignee_id, s.consignee_text),
            trade_direction=s.trade_direction,
            currency=currencies.pop() if len(currencies) == 1 else s.value_currency,
            incoterm=s.incoterm,
            entity=s.entity_id,
        )

    async def _ensure_unpacked(self, rows: list[LineRow]) -> None:
        """409 `line_packed` when a line to move is in a container or on the packing list."""
        for row in sorted(rows, key=lambda r: r.line_no):
            contents = await self._r.contents.for_line(row.id)
            if contents or await self._r.packages.exists_for_line(row.id):
                container_ids = sorted({str(c.container_id) for c in contents})
                raise ConflictError(
                    copy.SHIPMENT["line_packed"].format(line_no=row.line_no),
                    details={
                        "code": "line_packed",
                        "line_id": str(row.id),
                        "line_no": row.line_no,
                        "container_ids": container_ids,
                    },
                )

    async def _ensure_unreserved(self, rows: list[LineRow]) -> None:
        """409 `line_reserved` when a line to move still has an active lot allocation or an
        unreversed export licence drawdown: both point at the line and its shipment, and a part
        line would keep the whole line's reservation. Release or reverse them first."""
        db = self._r.shipments.db
        allocations = LotAllocationRepository(db)
        drawn: dict[uuid.UUID, int] = {}
        for shipment_id in {row.shipment_id for row in rows}:
            for d in await ExportLicenceDrawdownRepository(db).for_shipment(shipment_id):
                if d.reversed_at is None and d.shipment_line_id is not None:
                    drawn[d.shipment_line_id] = drawn.get(d.shipment_line_id, 0) + 1
        for row in sorted(rows, key=lambda r: (str(r.shipment_id), r.line_no)):
            kinds = split_merge.reservation_kinds(
                lot_allocations=len(await allocations.active_for_target(shipment_line_id=row.id)),
                licence_drawdowns=drawn.get(row.id, 0),
            )
            if kinds:
                raise ConflictError(
                    copy.SHIPMENT["line_reserved"].format(
                        line_no=row.line_no,
                        kinds=" and ".join(copy.SPLIT_MERGE_RESERVATION_LABELS[k] for k in kinds),
                    ),
                    details={
                        "code": "line_reserved",
                        "shipment_id": str(row.shipment_id),
                        "line_id": str(row.id),
                        "line_no": row.line_no,
                        "kinds": kinds,
                    },
                )

    async def _split_quantity_places(self, unit_code: str) -> int:
        unit = await UnitRepository(self._r.shipments.db).get_by_code(unit_code)
        return split_merge.quantity_places(unit.kind if unit is not None else None)

    @staticmethod
    def _split_quantity_invalid(
        exc: split_merge.SplitQuantityError, row: LineRow | None
    ) -> UnprocessableError:
        return UnprocessableError(
            copy.SHIPMENT[f"split_quantity_{exc.problem.value}"],
            details={
                "code": "split_quantity_invalid",
                "problem": exc.problem.value,
                **({"line_id": str(row.id), "line_no": row.line_no} if row is not None else {}),
            },
        )

    @staticmethod
    def _split_figures(row: LineRow) -> split_merge.LineFigures:
        return split_merge.LineFigures(
            quantity=row.quantity,
            packages_count=row.packages_count,
            net_weight=row.net_weight,
            gross_weight=row.gross_weight,
            volume=row.volume,
            value_amount=row.value_amount,
        )

    def _split_figure_values(self, figures: split_merge.LineFigures) -> dict[str, Any]:
        return {name: getattr(figures, name) for name in self.SPLIT_FIGURE_FIELDS}

    def _split_set_figures(self, row: LineRow, figures: split_merge.LineFigures) -> None:
        for name, value in self._split_figure_values(figures).items():
            setattr(row, name, value)

    async def _split_shipment(self, source: Shipment, *, now: datetime) -> Shipment:
        """The new shipment of a split: the source's parties, route, terms, sales order link and
        legal entity (numbered in the entity's series), in planning, linked to its source."""
        if self._numbering is None:
            raise RuntimeError("ShipmentCoordinator.split needs a NumberingService")
        series = (
            "shipment"
            if source.trade_direction == TradeDirection.EXPORT.value
            else "import_shipment"
        )
        ref = await self._numbering.next(series, entity_id=source.entity_id)
        shipment = await self._r.shipments.add(
            Shipment(
                tenant_id=self._ctx.tenant_id,
                entity_id=source.entity_id,
                ref=ref,
                status=ShipmentStatus.OPEN.value,
                status_since=now,
                ops_state=OpsState.PLANNING.value,
                ops_since=now,
                documents_state=DocumentsState.NOT_STARTED.value,
                documents_since=now,
                money_state=MoneyState.NOT_INVOICED.value,
                money_since=now,
                regulatory_state=RegulatoryState.NOT_STARTED.value,
                regulatory_since=now,
                realisation_required=await self._realisation_required(source.trade_direction),
                split_from_shipment_id=source.id,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
                **{name: getattr(source, name) for name in self.SPLIT_COPY_FIELDS},
            )
        )
        await self._r.shipments.flush()
        return shipment

    async def _split_settle(
        self, s: Shipment, proposal: str, *, recompute: bool, now: datetime
    ) -> dict[str, Any]:
        """What `apply` does after a change: required documents (recomputed when the lines
        changed on a live shipment), derived tracks, phase, risk and timers. Returns the
        payload additions (track changes, required documents)."""
        await self._r.shipments.flush()
        outcome = _Outcome(event="")
        if recompute:
            self._note_requirements(outcome, await self.requirements.recompute(s, now=now))
        else:
            await self.requirements.refresh_statuses(s)
        await self._derive_into(s, proposal, outcome, now=now)
        s.phase = phase_of(snapshot_of(s)).value
        await self._recompute_risk(s, now=now)
        await self._sync_timers(s, now=now)
        await self._r.shipments.flush()
        await self._r.shipments.refresh(s)
        return outcome.payload

    # --- end #199


_jsonable = jsonable


def hold_back(
    facts: tracks.TrackFacts, moves: tuple[tracks.TrackMove, ...], blockers: tuple[Blocker, ...]
) -> tuple[tracks.TrackMove, ...]:
    """The derived moves, shortened so the checkpoint doesn't pass the earliest stage an open
    requirement blocks (or where it already is, if further). Of the shortened moves whose
    states still meet their requirements, the furthest along wins (earlier tracks first on a
    tie). Pure."""
    start = facts.snapshot
    limit = max(
        STAGE_ORDER.index(checkpoint(start)), min(STAGE_ORDER.index(b.stage) for b in blockers)
    )
    if STAGE_ORDER.index(checkpoint(tracks.apply_moves(start, moves))) <= limit:
        return moves
    choices: list[list[str]] = []
    for m in moves:
        path = TRACK_PATHS[m.track]
        if m.from_state not in path or m.to_state not in path:
            choices.append([m.to_state])
            continue
        low, high = path.index(m.from_state), path.index(m.to_state)
        choices.append([path[i] for i in range(high, low - 1, -1)])
    best: tuple[int, tuple[str, ...]] | None = None
    for combo in itertools.product(*choices):
        shortened = tuple(
            dataclasses.replace(m, to_state=st) for m, st in zip(moves, combo, strict=True)
        )
        snapshot = tracks.apply_moves(start, shortened)
        if STAGE_ORDER.index(checkpoint(snapshot)) > limit:
            continue
        held = facts.with_snapshot(snapshot)
        if any(
            m.to_state != m.from_state and tracks.requirements(held, m.track, m.to_state)
            for m in shortened
        ):
            continue
        score = sum(position(m.track, m.to_state) for m in shortened)
        if best is None or score > best[0]:
            best = (score, combo)
    if best is None:
        return ()
    return tuple(
        dataclasses.replace(m, to_state=st)
        for m, st in zip(moves, best[1], strict=True)
        if st != m.from_state
    )


# --- end #128


# --- #199 split merge (ADR 0351): module-level part (imports used by the methods above)
from app.core.compose_constants import GeneratedStatus  # noqa: E402
from app.repositories.buying import LotAllocationRepository  # noqa: E402
from app.repositories.compose import ComposeLookupRepository  # noqa: E402
from app.repositories.export_controls import ExportLicenceDrawdownRepository  # noqa: E402
from app.repositories.reference import UnitRepository  # noqa: E402
from app.services.shipments import split_merge  # noqa: E402
from app.services.shipments.proposals import ShipmentsMerged, ShipmentSplit  # noqa: E402
from app.validators.iso import minor_units  # noqa: E402


@dataclass(frozen=True)
class SplitApplied:
    source: ShipmentRead
    created: ShipmentRead


@dataclass(frozen=True)
class MergeApplied:
    shipment: ShipmentRead
    # The cancelled sources: (id, ref), in the order they were given.
    merged: list[tuple[uuid.UUID, str]]


def _split_money_places(currency: str | None) -> int:
    """Decimals of a part's value: the currency's minor units, within the column's 4."""
    places = minor_units(currency) if currency else None
    return min(places if places is not None else 2, split_merge.MEASURE_PLACES)


# --- end #199
