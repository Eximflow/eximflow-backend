"""Tax refund claims (#867): the calculator, and the claim register with its stages.

A country pack declares its refunds of unutilised tax credit as `TaxRefundScheme`s (India:
`IN_ITC_ZERO_RATED`, rule 89(4); `IN_ITC_INVERTED_DUTY`, rule 89(5)). The calculator validates the
figures a person enters against the scheme's inputs and runs the scheme's pure `calculate`; a
claim keeps those figures and the working, recomputed on every change while it is a draft and
frozen once it is filed. Stages are events; the claim's status and amounts are folded from its
live events (`fold`), never incremented in place, so reversing the latest event restores the
claim exactly.

Record only: EximFlow never files and never calls a tax portal. Finance data: reads and the
calculator need `finance:read`, writes `finance:write`. Events carry no amounts (ADR 0025 §5);
audit entries carry them. The claim belongs to a legal entity (ADR 0130), and its tax id must be a
live registration of the scheme's type in that entity.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from app.core import clock
from app.core.constants import AuditAction
from app.core.copy.tax_refunds import (
    TAX_REFUND_EVENT_LABELS,
    TAX_REFUND_EVENTS,
    TAX_REFUND_STATUS_LABELS,
    TAX_REFUNDS,
)
from app.core.diff import changes_between
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.ids import new_id
from app.core.rules_constants import FactStatus
from app.core.tax_refund_constants import (
    CLOSED_TAX_REFUND_STATUSES,
    NEXT_EVENTS,
    STATUS_KEEPING_EVENTS,
    TAX_REFUND_SUBJECT,
    TaxRefundEventKind,
    TaxRefundStatus,
)
from app.core.tenancy import TenantContext
from app.models.tax_refund import TaxRefundClaim, TaxRefundClaimEvent
from app.models.tenant import Tenant
from app.packs.base import CountryPack
from app.packs.tax_refunds import TaxRefundCalcError, TaxRefundScheme, TaxRefundWorking
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.entity import LegalEntityRepository
from app.repositories.identity import TenantRepository
from app.repositories.tax_refund import TaxRefundRepository
from app.schemas.pagination import Page
from app.schemas.tax_refund import (
    TaxRefundCalculate,
    TaxRefundCalculation,
    TaxRefundClaimCreate,
    TaxRefundClaimRead,
    TaxRefundClaimUpdate,
    TaxRefundEventCreate,
    TaxRefundEventRead,
    TaxRefundInputRead,
    TaxRefundSchemeRead,
    TaxRefundStageRead,
    TaxRefundStepRead,
    TaxRefundWarning,
)
from app.services.entity_support import resolve_entity
from app.services.payments.money import fits_minor_unit, fmt
from app.services.payments_support import pack_for, tenant_today

SUBJECT = TAX_REFUND_SUBJECT
ZERO = Decimal(0)
S = TaxRefundStatus
E = TaxRefundEventKind
# Events that need an amount; the rest don't take one (an amount sent with them is not kept).
AMOUNT_EVENTS = frozenset({E.FILED, E.PROVISIONALLY_SANCTIONED, E.SANCTIONED, E.PAYMENT})
REPLY_EVENTS = frozenset({E.DEFICIENCY_MEMO, E.SHOW_CAUSE_NOTICE})
_AUDITED = (
    "period_from",
    "period_to",
    "inputs",
    "calculated_amount",
    "status",
    "arn",
    "filed_on",
    "claimed_amount",
    "provisional_amount",
    "sanctioned_amount",
    "received_amount",
    "reply_due_on",
    "filing_deadline",
    "notes",
)


# ================================================================ pure fold


class EventLike(Protocol):
    @property
    def kind(self) -> str: ...
    @property
    def on(self) -> date: ...
    @property
    def reference(self) -> str | None: ...
    @property
    def amount(self) -> Decimal | None: ...
    @property
    def reply_due_on(self) -> date | None: ...
    @property
    def note(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class StageEvent:
    """An event as `fold` reads it (a stored event, or one about to be recorded)."""

    kind: str
    on: date
    reference: str | None = None
    amount: Decimal | None = None
    reply_due_on: date | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class ClaimState:
    status: TaxRefundStatus = S.DRAFT
    arn: str | None = None
    filed_on: date | None = None
    claimed_amount: Decimal | None = None
    provisional_amount: Decimal | None = None
    sanctioned_amount: Decimal | None = None
    rejected_amount: Decimal | None = None
    received_amount: Decimal = ZERO
    reply_due_on: date | None = None

    @property
    def outstanding_amount(self) -> Decimal:
        """What is still owed: the sanctioned amount once sanctioned, else the claimed amount,
        less what was received (never below 0); 0 for a draft or a closed claim."""
        if self.status is S.DRAFT or self.status in CLOSED_TAX_REFUND_STATUSES:
            return ZERO
        base = self.sanctioned_amount if self.status is S.SANCTIONED else self.claimed_amount
        return max((base or ZERO) - self.received_amount, ZERO)


class FoldError(Exception):
    """An event the claim's state can't take: its `code`, HTTP status and `details`."""

    def __init__(self, code: str, http_status: int, **details: Any) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.details = details


def _ordered(kinds: frozenset[TaxRefundEventKind]) -> list[TaxRefundEventKind]:
    return [k for k in TaxRefundEventKind if k in kinds]


def step(state: ClaimState, event: EventLike) -> ClaimState:
    """The state after one event (raises `FoldError` when the event can't follow)."""
    kind = TaxRefundEventKind(event.kind)
    allowed = NEXT_EVENTS[state.status]
    if kind not in allowed:
        if state.status in CLOSED_TAX_REFUND_STATUSES:
            raise FoldError("tax_refund_closed", 409, status=state.status.value)
        raise FoldError(
            "tax_refund_stage_order",
            409,
            status=state.status.value,
            kind=kind.value,
            allowed=[k.value for k in _ordered(allowed)],
        )
    amount = event.amount
    if kind in AMOUNT_EVENTS and (amount is None or amount <= 0):
        raise FoldError("amount_required", 422)
    claimed = state.claimed_amount or ZERO
    new = state
    if kind is E.FILED:
        if not event.reference:
            raise FoldError("reference_required", 422)
        assert amount is not None
        new = replace(new, claimed_amount=amount, arn=event.reference, filed_on=event.on)
    elif kind in (E.PROVISIONALLY_SANCTIONED, E.SANCTIONED):
        assert amount is not None
        if amount > claimed:
            raise FoldError("exceeds_claimed", 422)
        if kind is E.PROVISIONALLY_SANCTIONED:
            new = replace(new, provisional_amount=amount)
        else:
            new = replace(new, sanctioned_amount=amount, rejected_amount=claimed - amount)
    elif kind is E.REJECTED:
        new = replace(new, sanctioned_amount=ZERO, rejected_amount=claimed)
    elif kind is E.PAYMENT:
        assert amount is not None
        received = state.received_amount + amount
        if received > claimed:
            raise FoldError("exceeds_claimed", 422)
        new = replace(new, received_amount=received)
    elif kind is E.WITHDRAWN and not (event.note and event.note.strip()):
        raise FoldError("note_required", 422)

    if kind not in STATUS_KEEPING_EVENTS:
        new = replace(new, status=TaxRefundStatus(kind.value), reply_due_on=None)
    if kind is E.REPLY_FILED:
        new = replace(new, reply_due_on=None)
    if kind in REPLY_EVENTS:
        new = replace(new, reply_due_on=event.reply_due_on)
    if (
        new.status is S.SANCTIONED
        and new.sanctioned_amount is not None
        and new.received_amount >= new.sanctioned_amount
    ):
        new = replace(new, status=S.PAID)
    return new


def fold(events: Sequence[EventLike]) -> ClaimState:
    """The claim's state from its live events, in the order recorded."""
    state = ClaimState()
    for event in events:
        state = step(state, event)
    return state


def next_events(status: TaxRefundStatus) -> list[TaxRefundEventKind]:
    return _ordered(NEXT_EVENTS[status])


# ================================================================ helpers


def _error(code: str, **params: Any) -> UnprocessableError:
    details: dict[str, Any] = {"code": code}
    details.update({k: v for k, v in params.items() if k in ("input",)})
    return UnprocessableError(TAX_REFUNDS[code].format(**params), details=details)


def _money(value: Decimal | None) -> str | None:
    return None if value is None else f"{value.normalize():f}"


def _snapshot(c: TaxRefundClaim) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in _AUDITED:
        value = getattr(c, name)
        if isinstance(value, Decimal):
            value = _money(value)
        elif isinstance(value, date):
            value = value.isoformat()
        out[name] = value
    return out


def _period(c: TaxRefundClaim) -> str:
    return f"{c.period_from.isoformat()} to {c.period_to.isoformat()}"


def _working_json(w: TaxRefundWorking) -> dict[str, Any]:
    return {
        "formula_amount": _money(w.formula_amount),
        "claimable_amount": _money(w.claimable_amount),
        "steps": [
            {"code": s.code, "label": s.label, "formula": s.formula, "amount": _money(s.amount)}
            for s in w.steps
        ],
        "limited_by": w.limited_by,
        "warnings": [{"code": c, "message": m} for c, m in w.warnings],
    }


def _calculation(
    scheme: TaxRefundScheme | None,
    *,
    scheme_code: str,
    currency: str,
    working: Mapping[str, Any],
    calculated: Decimal,
) -> TaxRefundCalculation:
    return TaxRefundCalculation(
        scheme_code=scheme_code,
        scheme_name=scheme.name if scheme is not None else scheme_code,
        form=scheme.form if scheme is not None else "",
        legal_basis=scheme.legal_basis if scheme is not None else "",
        currency=currency,
        claimable_amount=calculated,
        formula_amount=Decimal(str(working.get("formula_amount") or calculated)),
        steps=[
            TaxRefundStepRead(
                code=s["code"], label=s["label"], formula=s["formula"], amount=Decimal(s["amount"])
            )
            for s in working.get("steps", [])
        ],
        limited_by=working.get("limited_by"),
        warnings=[TaxRefundWarning(**w) for w in working.get("warnings", [])],
        **_verification(scheme),
    )


def _verification(scheme: TaxRefundScheme | None) -> dict[str, Any]:
    if scheme is None:
        return {"verified": False, "verify": None, "sources": []}
    return {
        "verified": scheme.status is FactStatus.VERIFIED,
        "verify": scheme.provenance.verify,
        "sources": list(scheme.provenance.sources),
    }


def scheme_read(scheme: TaxRefundScheme) -> TaxRefundSchemeRead:
    return TaxRefundSchemeRead(
        code=scheme.code,
        name=scheme.name,
        form=scheme.form,
        legal_basis=scheme.legal_basis,
        tax_id_type=scheme.tax_id_type,
        currency=scheme.currency,
        inputs=[
            TaxRefundInputRead(code=i.code, label=i.label, help=i.help, required=i.required)
            for i in scheme.inputs
        ],
        stages=[
            TaxRefundStageRead(
                status=s.status,
                document=s.document,
                legal_basis=s.legal_basis,
                reply_days=s.reply_days,
            )
            for s in scheme.stages
        ],
        **_verification(scheme),
    )


def _document(scheme: TaxRefundScheme | None, kind: str) -> str | None:
    if scheme is None:
        return None
    stage = scheme.stage(kind)
    return stage.document if stage is not None else None


def _status_document(scheme: TaxRefundScheme | None, status: TaxRefundStatus) -> str | None:
    if status is S.DRAFT:
        return None
    return _document(scheme, E.PAYMENT.value if status is S.PAID else status.value)


# ================================================================ service


@dataclass(frozen=True)
class TaxRefundRepositories:
    claims: TaxRefundRepository
    entities: LegalEntityRepository
    tenants: TenantRepository
    audit: AuditRepository
    events: EventRepository


class TaxRefundService:
    def __init__(self, ctx: TenantContext, repos: TaxRefundRepositories) -> None:
        self._ctx = ctx
        self._r = repos
        self._tenant_row: Tenant | None = None

    async def _tenant(self) -> Tenant | None:
        if self._tenant_row is None:
            self._tenant_row = await self._r.tenants.get(self._ctx.tenant_id)
        return self._tenant_row

    async def _pack(self) -> CountryPack:
        return pack_for(await self._tenant())

    async def _today(self) -> date:
        return tenant_today(await self._tenant())

    # ---------------------------------------------------------------- schemes and calculator

    async def schemes(self) -> builtins.list[TaxRefundSchemeRead]:
        """The workspace pack's schemes in force today."""
        today = await self._today()
        pack = await self._pack()
        return [scheme_read(s) for s in pack.tax_refund_schemes if s.in_force(today)]

    async def _scheme(self, code: str) -> TaxRefundScheme:
        scheme = (await self._pack()).tax_refund_scheme(code, await self._today())
        if scheme is None:
            raise _error("scheme_unknown", scheme=code)
        return scheme

    @staticmethod
    def _work(
        scheme: TaxRefundScheme, inputs: Mapping[str, Decimal]
    ) -> tuple[dict[str, Decimal], TaxRefundWorking]:
        """The figures checked against the scheme's inputs, and the scheme's working."""
        values: dict[str, Decimal] = {}
        for code, value in inputs.items():
            if scheme.input(code) is None:
                raise _error("input_unknown", input=code)
            if not fits_minor_unit(value, scheme.currency):
                raise _error("amount_precision", currency=scheme.currency)
            values[code] = value
        for item in scheme.inputs:
            if item.required and item.code not in values:
                raise _error("input_missing", input=item.code)
        try:
            working = scheme.calculate(values)
        except TaxRefundCalcError as err:
            details: dict[str, Any] = {"code": err.code}
            if err.input is not None:
                details["input"] = err.input
            raise UnprocessableError(err.detail, details=details) from err
        return values, working

    async def calculate(self, data: TaxRefundCalculate) -> TaxRefundCalculation:
        scheme = await self._scheme(data.scheme_code)
        _, working = self._work(scheme, data.inputs)
        return _calculation(
            scheme,
            scheme_code=scheme.code,
            currency=scheme.currency,
            working=_working_json(working),
            calculated=working.claimable_amount,
        )

    # ---------------------------------------------------------------- writes

    async def create(self, data: TaxRefundClaimCreate) -> TaxRefundClaimRead:
        scheme = await self._scheme(data.scheme_code)
        if data.period_to < data.period_from:
            raise _error("period_order")
        values, working = self._work(scheme, data.inputs)
        entity_id = await resolve_entity(self._r.entities, data.entity_id)
        self._r.claims.check_scope(entity_id)
        tax_id = data.tax_id.strip().upper()
        if not await self._r.claims.tax_id_registered(entity_id, scheme.tax_id_type, tax_id):
            raise _error("tax_id_unknown", type=scheme.tax_id_type, tax_id=tax_id)
        if await self._r.claims.live_claim_exists(
            scheme_code=scheme.code,
            tax_id=tax_id,
            period_from=data.period_from,
            period_to=data.period_to,
        ):
            raise ConflictError(
                TAX_REFUNDS["tax_refund_exists"].format(tax_id=tax_id),
                details={"code": "tax_refund_exists"},
            )
        claim = await self._r.claims.add(
            TaxRefundClaim(
                id=new_id(),
                tenant_id=self._ctx.tenant_id,
                entity_id=entity_id,
                pack_code=(await self._pack()).code,
                scheme_code=scheme.code,
                tax_id=tax_id,
                period_from=data.period_from,
                period_to=data.period_to,
                currency=scheme.currency,
                inputs={k: _money(v) for k, v in values.items()},
                working=_working_json(working),
                calculated_amount=working.claimable_amount,
                status=S.DRAFT.value,
                received_amount=ZERO,
                filing_deadline=data.filing_deadline,
                notes=data.notes,
                version=1,
                created_by=self._ctx.actor_id,
                updated_by=self._ctx.actor_id,
            )
        )
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.CREATE,
            subject_type=SUBJECT,
            subject_id=claim.id,
            summary=TAX_REFUNDS["created"].format(
                scheme=scheme.code,
                tax_id=tax_id,
                period=_period(claim),
                amount=fmt(claim.calculated_amount, claim.currency),
            )[:500],
            changes=changes_between({}, _snapshot(claim)),
        )
        await self._event(claim, "tax_refund.created")
        return await self._fresh(claim)

    async def update(
        self, claim_id: uuid.UUID, data: TaxRefundClaimUpdate, *, expected_version: int
    ) -> TaxRefundClaimRead:
        claim = await self._writable(claim_id)
        sent = data.model_fields_set
        figures = sent & {"period_from", "period_to", "inputs"}
        if figures and claim.status != S.DRAFT.value:
            raise ConflictError(
                TAX_REFUNDS["tax_refund_filed"], details={"code": "tax_refund_filed"}
            )
        ensure_version(expected_version, claim.version)
        before = _snapshot(claim)
        if figures:
            period_from = data.period_from or claim.period_from
            period_to = data.period_to or claim.period_to
            if period_to < period_from:
                raise _error("period_order")
            scheme = await self._scheme(claim.scheme_code)
            raw = (
                data.inputs
                if data.inputs is not None
                else {k: Decimal(v) for k, v in claim.inputs.items()}
            )
            values, working = self._work(scheme, raw)
            if (period_from, period_to) != (claim.period_from, claim.period_to) and (
                await self._r.claims.live_claim_exists(
                    scheme_code=claim.scheme_code,
                    tax_id=claim.tax_id,
                    period_from=period_from,
                    period_to=period_to,
                    excluding=claim.id,
                )
            ):
                raise ConflictError(
                    TAX_REFUNDS["tax_refund_exists"].format(tax_id=claim.tax_id),
                    details={"code": "tax_refund_exists"},
                )
            claim.period_from, claim.period_to = period_from, period_to
            claim.inputs = {k: _money(v) for k, v in values.items()}
            claim.working = _working_json(working)
            claim.calculated_amount = working.claimable_amount
        if "filing_deadline" in sent:
            claim.filing_deadline = data.filing_deadline
        if "notes" in sent:
            claim.notes = data.notes
        changes = changes_between(before, _snapshot(claim))
        if not changes:
            return await self._fresh(claim)
        claim.version += 1
        claim.updated_by = self._ctx.actor_id
        await self._r.claims.flush()
        if "calculated_amount" in changes:
            summary = TAX_REFUNDS["recalculated"].format(
                scheme=claim.scheme_code,
                tax_id=claim.tax_id,
                period=_period(claim),
                before=fmt(Decimal(before["calculated_amount"]), claim.currency),
                amount=fmt(claim.calculated_amount, claim.currency),
            )
        else:
            summary = TAX_REFUNDS["updated"].format(
                scheme=claim.scheme_code, tax_id=claim.tax_id, period=_period(claim)
            )
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=claim.id,
            summary=summary[:500],
            changes=changes,
        )
        await self._event(claim, "tax_refund.updated", fields=sorted(changes))
        return await self._fresh(claim)

    async def record(
        self, claim_id: uuid.UUID, data: TaxRefundEventCreate, *, expected_version: int
    ) -> TaxRefundClaimRead:
        claim = await self._writable(claim_id)
        status = TaxRefundStatus(claim.status)
        # Status before version: a repeated request with an old ETag gets the meaningful 409.
        if status in CLOSED_TAX_REFUND_STATUSES:
            self._raise(FoldError("tax_refund_closed", 409, status=status.value))
        if data.kind not in NEXT_EVENTS[status]:
            self._raise(
                FoldError(
                    "tax_refund_stage_order",
                    409,
                    status=status.value,
                    kind=data.kind.value,
                    allowed=[k.value for k in next_events(status)],
                )
            )
        ensure_version(expected_version, claim.version)
        today = await self._today()
        on = data.on or today
        if on > today:
            raise _error("event_date_future")
        live = [
            e
            for e in (await self._r.claims.events([claim.id])).get(claim.id, [])
            if not e.reversed_at
        ]
        if live and on < live[-1].on:
            raise _error("event_date_order", previous=live[-1].on.strftime("%d %b %Y"))
        if (
            data.amount is not None
            and data.kind in AMOUNT_EVENTS
            and not fits_minor_unit(data.amount, claim.currency)
        ):
            raise _error("amount_precision", currency=claim.currency)
        scheme = (await self._pack()).tax_refund_scheme(claim.scheme_code)
        reply_due = data.reply_due_on if data.kind in REPLY_EVENTS else None
        if data.kind is E.SHOW_CAUSE_NOTICE and reply_due is None and scheme is not None:
            stage = scheme.stage(E.SHOW_CAUSE_NOTICE)
            if stage is not None and stage.reply_days is not None:
                reply_due = on + timedelta(days=stage.reply_days)
        new = StageEvent(
            kind=data.kind.value,
            on=on,
            reference=data.reference,
            amount=data.amount if data.kind in AMOUNT_EVENTS else None,
            reply_due_on=reply_due,
            note=data.note,
        )
        try:
            state = step(fold(live), new)
        except FoldError as err:
            self._raise(err, claim)
        before = _snapshot(claim)
        event = await self._r.claims.add_event(
            TaxRefundClaimEvent(
                id=new_id(),
                tenant_id=self._ctx.tenant_id,
                claim_id=claim.id,
                kind=new.kind,
                on=new.on,
                reference=new.reference,
                amount=new.amount,
                reply_due_on=new.reply_due_on,
                note=new.note,
                created_by=self._ctx.actor_id,
            )
        )
        self._apply(claim, state)
        claim.version += 1
        claim.updated_by = self._ctx.actor_id
        await self._r.claims.flush()
        changes = changes_between(before, _snapshot(claim))
        changes["event"] = {"from": None, "to": str(event.id)}
        if new.amount is not None:
            changes["event_amount"] = {"from": None, "to": _money(new.amount)}
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=claim.id,
            summary=TAX_REFUNDS["stage_recorded"].format(
                scheme=claim.scheme_code,
                tax_id=claim.tax_id,
                kind=TAX_REFUND_EVENT_LABELS[new.kind].lower(),
                amount=f": {fmt(new.amount, claim.currency)}" if new.amount is not None else "",
            )[:500],
            changes=changes,
        )
        await self._event(
            claim, "tax_refund.stage_recorded", event_id=str(event.id), kind=event.kind
        )
        return await self._fresh(claim)

    async def reverse(
        self,
        claim_id: uuid.UUID,
        event_id: uuid.UUID,
        *,
        reason: str,
        expected_version: int,
    ) -> TaxRefundClaimRead:
        """Undo the latest live stage entered by mistake: it stays in the history with the
        reason; the claim comes back exactly as the remaining stages make it."""
        reason = reason.strip()
        if not reason:
            raise _error("reversal_reason")
        claim = await self._writable(claim_id)
        event = await self._r.claims.event(claim.id, event_id, lock=True)
        if event is None:
            raise NotFoundError(TAX_REFUNDS["event_not_found"])
        if event.reversed_at is not None:
            raise ConflictError(TAX_REFUNDS["event_reversed"], details={"code": "event_reversed"})
        live = [
            e
            for e in (await self._r.claims.events([claim.id])).get(claim.id, [])
            if not e.reversed_at
        ]
        if live[-1].id != event.id:
            raise ConflictError(
                TAX_REFUNDS["not_latest_event"], details={"code": "not_latest_event"}
            )
        restored = fold(live[:-1])
        # Undoing a rejection or withdrawal reopens the claim: another live claim may have taken
        # its scheme, tax id and period since (the unique index would refuse it).
        if (
            TaxRefundStatus(claim.status) in (S.REJECTED, S.WITHDRAWN)
            and restored.status not in (S.REJECTED, S.WITHDRAWN)
            and await self._r.claims.live_claim_exists(
                scheme_code=claim.scheme_code,
                tax_id=claim.tax_id,
                period_from=claim.period_from,
                period_to=claim.period_to,
                excluding=claim.id,
            )
        ):
            raise ConflictError(
                TAX_REFUNDS["tax_refund_exists"].format(tax_id=claim.tax_id),
                details={"code": "tax_refund_exists"},
            )
        ensure_version(expected_version, claim.version)
        before = _snapshot(claim)
        event.reversed_at = clock.now()
        event.reversal_reason = reason
        self._apply(claim, restored)
        claim.version += 1
        claim.updated_by = self._ctx.actor_id
        await self._r.claims.flush()
        changes = changes_between(before, _snapshot(claim))
        changes["reversed_event"] = {"from": None, "to": str(event.id)}
        if event.amount is not None:
            changes["event_amount"] = {"from": _money(event.amount), "to": None}
        await self._r.audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=claim.id,
            summary=TAX_REFUNDS["stage_reversed"].format(
                scheme=claim.scheme_code,
                tax_id=claim.tax_id,
                kind=TAX_REFUND_EVENT_LABELS[event.kind].lower(),
                reason=reason,
            )[:500],
            changes=changes,
        )
        await self._event(
            claim, "tax_refund.stage_reversed", event_id=str(event.id), kind=event.kind
        )
        return await self._fresh(claim)

    # ---------------------------------------------------------------- write helpers

    @staticmethod
    def _apply(claim: TaxRefundClaim, state: ClaimState) -> None:
        claim.status = state.status.value
        claim.arn = state.arn
        claim.filed_on = state.filed_on
        claim.claimed_amount = state.claimed_amount
        claim.provisional_amount = state.provisional_amount
        claim.sanctioned_amount = state.sanctioned_amount
        claim.received_amount = state.received_amount
        claim.reply_due_on = state.reply_due_on

    @staticmethod
    def _raise(err: FoldError, claim: TaxRefundClaim | None = None) -> Any:
        status_label = TAX_REFUND_STATUS_LABELS[err.details.get("status", "draft")].lower()
        if err.http_status == 409:
            if err.code == "tax_refund_closed":
                message = TAX_REFUNDS[err.code].format(status=status_label)
            else:
                message = TAX_REFUNDS[err.code].format(
                    kind=TAX_REFUND_EVENT_LABELS[err.details["kind"]], status=status_label
                )
            raise ConflictError(message, details={"code": err.code, **err.details})
        params: dict[str, str] = {}
        if err.code == "exceeds_claimed" and claim is not None:
            params["claimed"] = fmt(claim.claimed_amount or ZERO, claim.currency)
        raise UnprocessableError(TAX_REFUNDS[err.code].format(**params), details={"code": err.code})

    async def _writable(self, claim_id: uuid.UUID) -> TaxRefundClaim:
        claim = await self._r.claims.get_one(claim_id, lock=True)
        if claim is None:
            raise NotFoundError(TAX_REFUNDS["not_found"])
        return claim

    async def _event(self, claim: TaxRefundClaim, type_: str, **extra: Any) -> None:
        # No amounts in events: the activity feed is workspace-wide (ADR 0025 §5).
        await self._r.events.append(
            self._ctx,
            type=type_,
            subject_type=SUBJECT,
            subject_id=claim.id,
            payload={
                "label": TAX_REFUND_EVENTS[type_],
                "scheme_code": claim.scheme_code,
                "status": claim.status,
                **extra,
            },
        )

    # ---------------------------------------------------------------- reads

    async def get(self, claim_id: uuid.UUID) -> TaxRefundClaimRead:
        claim = await self._r.claims.get_one(claim_id)
        if claim is None:
            raise NotFoundError(TAX_REFUNDS["not_found"])
        (read,) = await self._reads([claim])
        return read

    async def list(
        self,
        *,
        statuses: Sequence[TaxRefundStatus] | None,
        scheme_code: str | None,
        tax_id: str | None,
        reply_due_before: date | None,
        open_only: bool,
        cursor: str | None,
        limit: int | None,
    ) -> Page[TaxRefundClaimRead]:
        open_statuses = (
            [s.value for s in TaxRefundStatus if s not in CLOSED_TAX_REFUND_STATUSES]
            if open_only
            else None
        )
        rows, next_cursor = await self._r.claims.search(
            statuses=[s.value for s in statuses] if statuses else None,
            scheme_code=scheme_code.strip().upper() if scheme_code else None,
            tax_id=tax_id.strip().upper() if tax_id else None,
            reply_due_before=reply_due_before,
            open_statuses=open_statuses,
            cursor=cursor,
            limit=limit,
        )
        return Page(items=await self._reads(rows), next_cursor=next_cursor)

    async def _fresh(self, claim: TaxRefundClaim) -> TaxRefundClaimRead:
        await self._r.claims.flush()
        await self._r.claims.refresh(claim)
        (read,) = await self._reads([claim])
        return read

    async def _reads(self, rows: Sequence[TaxRefundClaim]) -> builtins.list[TaxRefundClaimRead]:
        if not rows:
            return []
        events = await self._r.claims.events([r.id for r in rows])
        pack = await self._pack()
        today = await self._today()
        out: builtins.list[TaxRefundClaimRead] = []
        for claim in rows:
            scheme = pack.tax_refund_scheme(claim.scheme_code)
            out.append(_read(claim, scheme, events.get(claim.id, []), today))
        return out


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value))
    except InvalidOperation:  # pragma: no cover - stored by this service
        return ZERO


def _read(
    c: TaxRefundClaim,
    scheme: TaxRefundScheme | None,
    events: Sequence[TaxRefundClaimEvent],
    today: date,
) -> TaxRefundClaimRead:
    status = TaxRefundStatus(c.status)
    state = fold([e for e in events if e.reversed_at is None])
    return TaxRefundClaimRead(
        id=c.id,
        entity_id=c.entity_id,
        pack_code=c.pack_code,
        scheme_code=c.scheme_code,
        scheme_name=scheme.name if scheme is not None else c.scheme_code,
        form=scheme.form if scheme is not None else "",
        tax_id=c.tax_id,
        period_from=c.period_from,
        period_to=c.period_to,
        currency=c.currency,
        inputs={k: _decimal(v) for k, v in c.inputs.items()},
        working=_calculation(
            scheme,
            scheme_code=c.scheme_code,
            currency=c.currency,
            working=c.working,
            calculated=c.calculated_amount,
        ),
        calculated_amount=c.calculated_amount,
        status=status,
        status_label=TAX_REFUND_STATUS_LABELS[c.status],
        status_document=_status_document(scheme, status),
        arn=c.arn,
        filed_on=c.filed_on,
        filing_deadline=c.filing_deadline,
        claimed_amount=c.claimed_amount,
        claimed_exceeds_calculated=(
            c.claimed_amount is not None and c.claimed_amount > c.calculated_amount
        ),
        provisional_amount=c.provisional_amount,
        sanctioned_amount=c.sanctioned_amount,
        rejected_amount=state.rejected_amount,
        received_amount=c.received_amount,
        outstanding_amount=state.outstanding_amount,
        reply_due_on=c.reply_due_on,
        days_to_reply=(c.reply_due_on - today).days if c.reply_due_on is not None else None,
        next_events=next_events(status),
        events=[
            TaxRefundEventRead(
                id=e.id,
                kind=TaxRefundEventKind(e.kind),
                kind_label=TAX_REFUND_EVENT_LABELS[e.kind],
                document=_document(scheme, e.kind),
                on=e.on,
                reference=e.reference,
                amount=e.amount,
                reply_due_on=e.reply_due_on,
                note=e.note,
                created_at=e.created_at,
                created_by=e.created_by,
                reversed_at=e.reversed_at,
                reversal_reason=e.reversal_reason,
            )
            for e in events
        ],
        **{k: v for k, v in _verification(scheme).items() if k != "sources"},
        notes=c.notes,
        version=c.version,
        created_at=c.created_at,
    )
