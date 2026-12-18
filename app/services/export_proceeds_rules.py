"""The money and deadline rules of the export proceeds countdown (#865, RLS-01). Pure functions
over plain dataclasses: no database, no clock (today is passed in).

- `steps_for`: the chain shipping bill -> invoice -> the pack's realisation stages, with a status
  per step. A live IRM allocation proves the bank-advice stage (index 1) of a record when the
  pack has a remittance scheme and at least two stages.
- `fallback_due_date`: the invoice-date rule realisation records use today (issue date + the
  pack's period for that date and currency). #823 changes this one function.
- `invoice_due_date`: an approved extension, else the earliest open record deadline, else the
  fallback.
- `band_for`: `ok`, `due_soon`, `overdue`, `caution`, `no_due_date`, with the alerts feed's window.
- `next_action` and `drafts_for`: what to do next, and ready-to-POST extension / write-off bodies.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from app.core.alert_constants import PROCEEDS_NEAR_DAYS
from app.core.export_proceeds_constants import (
    DRAFT_EXTENSION_DAYS,
    DueDateBasis,
    NextAction,
    ProceedsBand,
    ProceedsStepStatus,
)
from app.core.payment_constants import OPEN_INVOICE_STATUSES, RealisationStatus
from app.packs.base import CautionRule, RealisationRequestKind, RealisationScheme
from app.packs.base import irm_rule_applies as irm_rule_applies
from app.repositories.export_proceeds import InvoiceFact, RecordFact, RequestFact
from app.schemas.realisation_request import (
    LIVE_REQUEST_STATUSES,
    RealisationRequestCreate,
    RealisationRequestStatus,
)
from app.services.payments_support import add_months

SHIPPING_BILL_STEP = "shipping_bill"
INVOICE_STEP = "invoice"
# Kinds the countdown drafts (a reduction is not offered from here).
DRAFT_KINDS = (RealisationRequestKind.EXTENSION, RealisationRequestKind.WRITE_OFF)
_ZERO = Decimal(0)
_OPEN_INVOICE = frozenset(s.value for s in OPEN_INVOICE_STATUSES)
_LIVE = frozenset(s.value for s in LIVE_REQUEST_STATUSES)


@dataclass(frozen=True, slots=True)
class Step:
    step: str
    status: ProceedsStepStatus


@dataclass(frozen=True, slots=True)
class DueDate:
    on: date
    basis: DueDateBasis


@dataclass(frozen=True, slots=True)
class Draft:
    kind: RealisationRequestKind
    currency: str
    body: RealisationRequestCreate


# ------------------------------------------------------------------------------- steps


def record_reach(
    record: RecordFact, record_scheme: RealisationScheme | None, *, irm_mapped: bool
) -> int:
    """The highest stage index a record reached, by its own pack's scheme (a complete record
    reached the last stage); a mapped IRM counts as index 1 (`irm_mapped` already says whether
    the rule applies)."""
    if record_scheme is None:
        reached = 0
    elif record.status == RealisationStatus.COMPLETE.value:
        reached = len(record_scheme.stages) - 1
    elif record_scheme.stage(record.current_stage) is not None:
        reached = record_scheme.index(record.current_stage)
    else:
        reached = 0
    return max(reached, 1) if irm_mapped else reached


def fully_realised(invoice: InvoiceFact, records: Sequence[RecordFact]) -> bool:
    """Nothing outstanding and every (non-cancelled) record complete."""
    return invoice.outstanding_amount == _ZERO and all(
        r.status == RealisationStatus.COMPLETE.value for r in records
    )


def is_closed(invoices: Sequence[InvoiceFact], records: Sequence[RecordFact]) -> bool:
    return bool(invoices) and all(
        fully_realised(i, [r for r in records if r.invoice_id == i.id]) for i in invoices
    )


def steps_for(
    scheme: RealisationScheme,
    invoices: Sequence[InvoiceFact],
    records: Sequence[RecordFact],
    reach: Mapping[uuid.UUID, int],
) -> list[Step]:
    """Step statuses (`reach`: record id -> highest stage index reached)."""
    out = [Step(SHIPPING_BILL_STEP, ProceedsStepStatus.DONE)]
    out.append(
        Step(INVOICE_STEP, ProceedsStepStatus.DONE if invoices else ProceedsStepStatus.MISSING)
    )
    outstanding = sum((i.outstanding_amount for i in invoices), _ZERO)
    received = sum((r.amount for r in records), _ZERO)
    if not invoices:
        payment = ProceedsStepStatus.NOT_YET
    elif outstanding == _ZERO:
        payment = ProceedsStepStatus.DONE
    elif received > _ZERO:
        payment = ProceedsStepStatus.PARTIAL
    else:
        payment = ProceedsStepStatus.MISSING
    out.append(Step(scheme.stages[0].code, payment))
    for k, stage in enumerate(scheme.stages[1:], start=1):
        reached = [reach.get(r.id, 0) >= k for r in records]
        if not records:
            status = ProceedsStepStatus.NOT_YET
        elif all(reached) and payment is ProceedsStepStatus.DONE:
            status = ProceedsStepStatus.DONE
        elif any(reached):
            status = ProceedsStepStatus.PARTIAL
        else:
            status = ProceedsStepStatus.MISSING
        out.append(Step(stage.code, status))
    return out


def missing_step(steps: Sequence[Step], *, closed: bool) -> str | None:
    if closed:
        return None
    return next((s.step for s in steps if s.status is not ProceedsStepStatus.DONE), None)


# ---------------------------------------------------------------------------- due dates


def fallback_due_date(scheme: RealisationScheme, issue_date: date, currency: str) -> date | None:
    """Issue date + the pack's period for that date and currency (the rule realisation records
    use today); None when the pack has no period. #823 moves the start to the shipping bill."""
    months = scheme.deadline_months_for(issue_date, currency)
    return add_months(issue_date, months) if months else None


def invoice_due_date(
    scheme: RealisationScheme,
    invoice: InvoiceFact,
    records: Sequence[RecordFact],
    requests: Sequence[RequestFact],
) -> DueDate | None:
    """The invoice's due date: the latest approved extension covering it, else the earliest
    deadline of its open records, else the invoice-date fallback."""
    extended = [
        r.extended_deadline
        for r in requests
        if r.kind == RealisationRequestKind.EXTENSION.value
        and r.status == RealisationRequestStatus.APPROVED.value
        and r.extended_deadline is not None
        and invoice.id in r.invoice_ids
    ]
    if extended:
        return DueDate(max(extended), DueDateBasis.EXTENSION)
    deadlines = [
        r.deadline
        for r in records
        if r.invoice_id == invoice.id
        and r.status == RealisationStatus.OPEN.value
        and r.deadline is not None
    ]
    if deadlines:
        return DueDate(min(deadlines), DueDateBasis.REALISATION_RECORD)
    fallback = fallback_due_date(scheme, invoice.issue_date, invoice.currency)
    return DueDate(fallback, DueDateBasis.INVOICE_DATE) if fallback is not None else None


def row_due_date(
    scheme: RealisationScheme,
    invoices: Sequence[InvoiceFact],
    records: Sequence[RecordFact],
    requests: Sequence[RequestFact],
    *,
    closed: bool,
) -> tuple[DueDate | None, dict[uuid.UUID, DueDate | None]]:
    """An open row's due date: the earliest due date of its invoices with money still to
    receive. An invoice whose money is fully received isn't overdue while its proof (bank
    advice, certificate) is pending: it leaves the row's date (orchestrator, 2026-12-11). A
    closed row keeps its last due date: the latest of its invoices'. Also each invoice's own."""
    per_invoice: dict[uuid.UUID, DueDate | None] = {}
    candidates: list[DueDate] = []
    for invoice in invoices:
        own = [r for r in records if r.invoice_id == invoice.id]
        due = invoice_due_date(scheme, invoice, own, requests)
        per_invoice[invoice.id] = due
        if due is not None and (closed or invoice.outstanding_amount > _ZERO):
            candidates.append(due)
    if not candidates:
        return None, per_invoice
    pick = max if closed else min
    return pick(candidates, key=lambda d: d.on), per_invoice


def row_band(
    days_left: int | None,
    caution: CautionRule | None,
    invoices: Sequence[InvoiceFact],
    *,
    closed: bool,
) -> ProceedsBand:
    """`band_for`, except that an open row whose money is fully received (only its proof is
    pending) is `ok`, never overdue."""
    if not closed and invoices and all(i.outstanding_amount == _ZERO for i in invoices):
        return ProceedsBand.OK
    return band_for(days_left, caution)


def band_for(days_left: int | None, caution: CautionRule | None) -> ProceedsBand:
    if days_left is None:
        return ProceedsBand.NO_DUE_DATE
    if days_left > PROCEEDS_NEAR_DAYS:
        return ProceedsBand.OK
    if days_left >= 0:
        return ProceedsBand.DUE_SOON
    threshold = caution.after_days_overdue if caution is not None else None
    if threshold is not None and -days_left > threshold:
        return ProceedsBand.CAUTION
    return ProceedsBand.OVERDUE


# ------------------------------------------------------------------------- next action


def allows(scheme: RealisationScheme, kind: RealisationRequestKind) -> bool:
    return any(rule.kind is kind for rule in scheme.requests)


def live_requests(
    requests: Sequence[RequestFact], invoice_ids: Sequence[uuid.UUID]
) -> list[RequestFact]:
    ids = set(invoice_ids)
    return [r for r in requests if r.status in _LIVE and ids.intersection(r.invoice_ids)]


def next_action(
    scheme: RealisationScheme,
    steps: Sequence[Step],
    *,
    closed: bool,
    band: ProceedsBand,
    extension_live: bool,
    has_remittance_scheme: bool,
) -> tuple[NextAction, str | None]:
    """What to do next, and the stage to complete (`complete_stage` only)."""
    if closed:
        return NextAction.NONE, None
    status = {s.step: s.status for s in steps}
    if status[INVOICE_STEP] is not ProceedsStepStatus.DONE:
        return NextAction.ADD_INVOICE, None
    if status[scheme.stages[0].code] is not ProceedsStepStatus.DONE:
        if (
            band in (ProceedsBand.OVERDUE, ProceedsBand.CAUTION)
            and allows(scheme, RealisationRequestKind.EXTENSION)
            and not extension_live
        ):
            return NextAction.REQUEST_EXTENSION, None
        return NextAction.COLLECT_PAYMENT, None
    for k, stage in enumerate(scheme.stages[1:], start=1):
        if status[stage.code] is ProceedsStepStatus.DONE:
            continue
        if k == 1 and has_remittance_scheme:
            return NextAction.GET_BANK_ADVICE, None
        return NextAction.COMPLETE_STAGE, stage.code
    return NextAction.NONE, None


# ------------------------------------------------------------------------------ drafts

# The request body's own limits (`RealisationRequestCreate`).
MAX_DRAFT_INVOICES = 50
MAX_DRAFT_RECORDS = 100
DRAFTS_BANDS = frozenset({ProceedsBand.DUE_SOON, ProceedsBand.OVERDUE, ProceedsBand.CAUTION})

# (kind, shipping bill number, its date, invoice refs, due date) -> the request's reason.
type ReasonText = Callable[[RealisationRequestKind, str, date | None, list[str], date | None], str]


def drafts_for(
    scheme: RealisationScheme,
    *,
    shipping_bill_number: str,
    shipping_bill_date: date | None,
    invoices: Sequence[InvoiceFact],
    records: Sequence[RecordFact],
    requests: Sequence[RequestFact],
    due_dates: Mapping[uuid.UUID, DueDate | None],
    band: ProceedsBand,
    closed: bool,
    today: date,
    reason: ReasonText,
) -> list[Draft]:
    """One draft per kind the pack allows (extension, write-off) per currency (and legal
    entity) of the row's open invoices, for an open row due soon or overdue with money
    outstanding. A kind is skipped when a live request of it covers one of those invoices.
    Each body is what `POST /realisation-requests` accepts as is."""
    if closed or band not in DRAFTS_BANDS:
        return []
    open_invoices = [
        i for i in invoices if i.status in _OPEN_INVOICE and i.outstanding_amount > _ZERO
    ]
    if not open_invoices:
        return []
    groups: dict[tuple[str, uuid.UUID], list[InvoiceFact]] = {}
    for invoice in sorted(open_invoices, key=lambda i: (i.issue_date, i.ref or "", str(i.id))):
        groups.setdefault((invoice.currency, invoice.entity_id), []).append(invoice)
    out: list[Draft] = []
    for (currency, _entity), group in sorted(groups.items(), key=lambda g: (g[0][0], str(g[0][1]))):
        ids = [i.id for i in group]
        refs = [i.ref or "" for i in group]
        open_records = [
            r for r in records if r.invoice_id in ids and r.status == RealisationStatus.OPEN.value
        ]
        dues = [d.on for i in group if (d := due_dates.get(i.id)) is not None]
        earliest_due = min(dues) if dues else None
        if len(ids) > MAX_DRAFT_INVOICES or len(open_records) > MAX_DRAFT_RECORDS:
            continue  # beyond what one request takes: the person splits it by hand
        live = live_requests(requests, ids)
        for kind in DRAFT_KINDS:
            if not allows(scheme, kind) or any(r.kind == kind.value for r in live):
                continue
            text = reason(kind, shipping_bill_number, shipping_bill_date, refs, earliest_due)
            if kind is RealisationRequestKind.EXTENSION:
                body = RealisationRequestCreate(
                    kind=kind,
                    invoice_ids=ids,
                    realisation_ids=[r.id for r in open_records],
                    reason=text,
                    requested_date=_requested_date(scheme, group, open_records, dues, today),
                )
            else:
                body = RealisationRequestCreate(
                    kind=kind,
                    invoice_ids=ids,
                    realisation_ids=[],
                    reason=text,
                    amount=sum((i.outstanding_amount for i in group), _ZERO),
                )
            out.append(Draft(kind, currency, body))
    return out


def _requested_date(
    scheme: RealisationScheme,
    invoices: Sequence[InvoiceFact],
    records: Sequence[RecordFact],
    dues: Sequence[date],
    today: date,
) -> date:
    """`DRAFT_EXTENSION_DAYS` after the latest current deadline of the invoices (or today, if
    later), so the request service's "after the current deadline" check accepts it."""
    current = [*dues, *(r.deadline for r in records if r.deadline is not None)]
    for invoice in invoices:
        fallback = fallback_due_date(scheme, invoice.issue_date, invoice.currency)
        if fallback is not None:
            current.append(fallback)
    return max([*current, today]) + timedelta(days=DRAFT_EXTENSION_DAYS)


# --- #885 caution alert
# One rule for the alerts feed's `proceeds_caution_risk` (and, later, money at risk): how close an
# open shipping bill with money outstanding is to the pack's limits. Two limits, both pack data on
# `CautionRule`: the caution list (`after_days_overdue` days past the due date) and the
# regulator's restriction on further exports (`restriction_after_months` after the due date).
# Each limit is checked on its own; the more severe result wins, a tie goes to the caution list
# (orchestrator s18, 2026-12-11).
from app.core.export_proceeds_constants import CautionRiskReason  # noqa: E402
from app.core.money_constants import AlertSeverity  # noqa: E402

_SEVERITY_RANK = {AlertSeverity.WARNING: 1, AlertSeverity.CRITICAL: 2}


@dataclass(frozen=True, slots=True)
class CautionRisk:
    severity: AlertSeverity  # WARNING or CRITICAL
    reason: CautionRiskReason
    limit_on: date


def caution_risk(
    *,
    due_date: date | None,
    days_left: int | None,
    band: ProceedsBand,
    caution: CautionRule | None,
    today: date,
    open_: bool,
    owed: bool,
) -> CautionRisk | None:
    """The risk of an open row (`owed`: money outstanding in some currency), or None."""
    if not open_ or not owed or caution is None or due_date is None or days_left is None:
        return None
    found: list[CautionRisk] = []
    threshold = caution.after_days_overdue
    if threshold is not None:
        limit = due_date + timedelta(days=threshold)
        if band is ProceedsBand.CAUTION:
            found.append(CautionRisk(AlertSeverity.CRITICAL, CautionRiskReason.CAUTION_LIST, limit))
        elif band is ProceedsBand.OVERDUE and threshold - (-days_left) <= PROCEEDS_NEAR_DAYS:
            found.append(CautionRisk(AlertSeverity.WARNING, CautionRiskReason.CAUTION_LIST, limit))
    months = caution.restriction_after_months
    if months is not None:
        limit = add_months(due_date, months)
        left = (limit - today).days
        if left < 0:
            found.append(CautionRisk(AlertSeverity.CRITICAL, CautionRiskReason.RESTRICTION, limit))
        elif left <= PROCEEDS_NEAR_DAYS:
            found.append(CautionRisk(AlertSeverity.WARNING, CautionRiskReason.RESTRICTION, limit))
    if not found:
        return None
    # `found` lists the caution list first: `max` keeps the first of equal severity.
    return max(found, key=lambda r: _SEVERITY_RANK[r.severity])


# --- end #885
