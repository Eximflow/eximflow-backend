"""Data access for the deadlines calendar (CAL-01): one read-only UNION ALL over the existing
tables, each branch bounded by the range and its own cap. Tenant-scoped by RLS; entity scope
(ADR 0130) applies to the entity-scoped models like any other ORM read."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Select,
    String,
    Text,
    and_,
    case,
    cast,
    func,
    literal,
    literal_column,
    null,
    select,
    type_coerce,
    union,
    union_all,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from app.core.bank_constants import BankSubmissionStatus
from app.core.money_constants import GUARANTEE_SUBJECT, LIVE_GUARANTEE_STATUSES
from app.core.payment_constants import InvoiceKind, InvoiceStatus, RealisationStatus
from app.core.rules_constants import LC_ENDED_STATUSES
from app.core.shipment_constants import OPEN_TASK_STATUSES, TERMINAL_STATUSES
from app.core.subjects import SubjectType
from app.models.bank_guarantee import BankGuarantee
from app.models.bank_submission import BankSubmission
from app.models.letter_of_credit import LCLink, LetterOfCredit
from app.models.party import Party
from app.models.party_kyc import PartyKycDocument
from app.models.payments import Invoice, RealisationRecord
from app.models.product import Product
from app.models.quality import ProductCertificate
from app.models.reference import Port
from app.models.shipment import Booking, Shipment
from app.models.shipment_execution import TransportDocument
from app.models.task import Task
from app.repositories.subjects import KINDS

# Per source: more rows than this in one range are cut (soonest first). A 93-day range of one
# workspace stays far below it.
SOURCE_CAP = 2000

# Booking cut-off columns: sub-id in the event id -> column.
CUTOFFS: dict[str, str] = {
    "si": "si_cutoff",
    "vgm": "vgm_cutoff",
    "dg": "dg_cutoff",
    "cy": "cy_cutoff",
    "doc": "doc_cutoff",
}

_UTC_DATETIME = DateTime(timezone=True)

# A column or expression of a mapped model.
type _Col = ColumnElement[Any] | InstrumentedAttribute[Any]


@dataclass(frozen=True, slots=True)
class DeadlineRow:
    """One dated deadline as read; the service turns it into an event (label, id)."""

    kind: str
    sub: str | None
    record_id: uuid.UUID
    subject_type: str
    subject_id: uuid.UUID
    at: datetime
    all_day: bool
    time_zone: str | None
    ref: str | None
    detail: str | None
    # Tasks only: the record the task is on (its reference is looked up by the service).
    on_type: str | None = None
    on_id: uuid.UUID | None = None


def date_bounds(start: datetime, end: datetime) -> tuple[date, date]:
    """Calendar days of the caller: dates whose midnight, in the offset the caller sent, lies in
    [start, end). `lo` inclusive, `hi` exclusive."""
    lo = (
        start.date()
        if start.timetz().replace(tzinfo=None) == time(0)
        else start.date() + timedelta(days=1)
    )
    hi = (
        end.date()
        if end.timetz().replace(tzinfo=None) == time(0)
        else end.date() + timedelta(days=1)
    )
    return lo, hi


def _midnight(day: _Col) -> ColumnElement[datetime]:
    """A date as midnight UTC (timestamptz)."""
    return type_coerce(func.timezone("UTC", cast(day, DateTime)), _UTC_DATETIME)


def _branch(stmt: Select[Any], order: _Col, cap: int = SOURCE_CAP) -> Select[Any]:
    """Cap one branch (soonest first) so a runaway source can't flood the union."""
    sub = stmt.order_by(order).limit(cap).subquery()
    return select(*sub.c)


def _columns(
    *,
    kind: str,
    sub: str | None,
    record_id: _Col,
    subject_type: str,
    subject_id: _Col,
    at: _Col,
    all_day: bool,
    time_zone: _Col | None,
    ref: _Col | None,
    detail: _Col | None,
    on_type: _Col | None = None,
    on_id: _Col | None = None,
) -> list[ColumnElement[Any]]:
    return [
        literal(kind, String).label("kind"),
        (literal(sub, String) if sub is not None else cast(null(), String)).label("sub"),
        record_id.label("record_id"),
        literal(subject_type, String).label("subject_type"),
        subject_id.label("subject_id"),
        at.label("at"),
        literal(all_day, Boolean).label("all_day"),
        (time_zone if time_zone is not None else cast(null(), String)).label("time_zone"),
        (ref if ref is not None else cast(null(), String)).label("ref"),
        (detail if detail is not None else cast(null(), Text)).label("detail"),
        (on_type if on_type is not None else cast(null(), String)).label("on_type"),
        (on_id if on_id is not None else cast(null(), PG_UUID)).label("on_id"),
    ]


def _live_shipment() -> list[ColumnElement[bool]]:
    return [
        Shipment.archived_at.is_(None),
        Shipment.status.notin_([s.value for s in TERMINAL_STATUSES]),
    ]


def _party_name() -> ColumnElement[str]:
    return func.coalesce(Party.display_name, Party.legal_name)


class DeadlineCalendarRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def deadlines(
        self,
        *,
        start: datetime,
        end: datetime,
        kinds: Collection[str],
        task_record_types: Sequence[str],
    ) -> list[DeadlineRow]:
        """Deadlines of `kinds` inside [start, end), as ONE statement (unsorted)."""
        lo, hi = date_bounds(start, end)
        wanted = set(kinds)
        branches: list[Select[Any]] = []
        if "cutoff" in wanted:
            branches += self._cutoffs(start, end)
        if "etd" in wanted:
            branches.append(self._shipment_date("etd", Shipment.etd, start, end))
        if "eta" in wanted:
            branches.append(self._shipment_date("eta", Shipment.eta, start, end))
        if "guarantee_expiry" in wanted:
            branches.append(self._guarantee_expiry(lo, hi))
        if "bank_maturity" in wanted:
            branches.append(self._bank_maturity(lo, hi))
        if "lc_expiry" in wanted:
            branches.append(self._lc_expiry(lo, hi))
        if "lc_presentation" in wanted:
            branches.append(self._lc_presentation(lo, hi))
        if "realisation_due" in wanted:
            branches.append(self._realisation_due(lo, hi))
        if "payment_due" in wanted:
            branches.append(self._payment_due(lo, hi))
        if "certificate_expiry" in wanted:
            branches += [self._product_certificates(lo, hi), self._kyc_documents(lo, hi)]
        if "task_due" in wanted and task_record_types:
            branches.append(self._tasks(start, end, task_record_types))
        if not branches:
            return []
        stmt = union_all(*branches) if len(branches) > 1 else branches[0]
        rows = (await self.db.execute(stmt)).all()
        return [DeadlineRow(*row) for row in rows]

    # ---------------------------------------------------------------- sources

    def _cutoffs(self, start: datetime, end: datetime) -> list[Select[Any]]:
        out: list[Select[Any]] = []
        for sub, column in CUTOFFS.items():
            at = getattr(Booking, column)
            stmt = (
                select(
                    *_columns(
                        kind="cutoff",
                        sub=sub,
                        record_id=Booking.id,
                        subject_type="shipment",
                        subject_id=Shipment.id,
                        at=at,
                        all_day=False,
                        time_zone=Port.time_zone,
                        ref=Shipment.ref,
                        detail=_party_name(),
                    )
                )
                .select_from(Booking)
                .join(Shipment, Shipment.id == Booking.shipment_id)
                .join(Party, Party.id == Shipment.customer_id)
                .outerjoin(Port, Port.unlocode == Shipment.pol)
                .where(
                    Booking.is_current.is_(True),
                    Booking.cancelled_at.is_(None),
                    at >= start,
                    at < end,
                    *_live_shipment(),
                )
            )
            out.append(_branch(stmt, at))
        return out

    def _shipment_date(
        self, kind: str, column: _Col, start: datetime, end: datetime
    ) -> Select[Any]:
        stmt = (
            select(
                *_columns(
                    kind=kind,
                    sub=None,
                    record_id=Shipment.id,
                    subject_type="shipment",
                    subject_id=Shipment.id,
                    at=column,
                    all_day=False,
                    time_zone=None,
                    ref=Shipment.ref,
                    detail=_party_name(),
                )
            )
            .select_from(Shipment)
            .join(Party, Party.id == Shipment.customer_id)
            .where(column >= start, column < end, *_live_shipment())
        )
        return _branch(stmt, column)

    def _guarantee_expiry(self, lo: date, hi: date) -> Select[Any]:
        stmt = select(
            *_columns(
                kind="guarantee_expiry",
                sub=None,
                record_id=BankGuarantee.id,
                subject_type=GUARANTEE_SUBJECT,
                subject_id=BankGuarantee.id,
                at=_midnight(BankGuarantee.expiry_date),
                all_day=True,
                time_zone=None,
                ref=func.coalesce(BankGuarantee.our_ref, BankGuarantee.bank_ref),
                detail=None,
            )
        ).where(
            BankGuarantee.archived_at.is_(None),
            BankGuarantee.status.in_([s.value for s in LIVE_GUARANTEE_STATUSES]),
            BankGuarantee.expiry_date >= lo,
            BankGuarantee.expiry_date < hi,
        )
        return _branch(stmt, BankGuarantee.expiry_date)

    def _bank_maturity(self, lo: date, hi: date) -> Select[Any]:
        stmt = select(
            *_columns(
                kind="bank_maturity",
                sub=None,
                record_id=BankSubmission.id,
                subject_type=SubjectType.BANK_SUBMISSION.value,
                subject_id=BankSubmission.id,
                at=_midnight(BankSubmission.maturity_date),
                all_day=True,
                time_zone=None,
                ref=BankSubmission.ref,
                detail=None,
            )
        ).where(
            BankSubmission.status == BankSubmissionStatus.ACCEPTED.value,
            BankSubmission.maturity_date >= lo,
            BankSubmission.maturity_date < hi,
        )
        return _branch(stmt, BankSubmission.maturity_date)

    def _lc_expiry(self, lo: date, hi: date) -> Select[Any]:
        stmt = select(
            *_columns(
                kind="lc_expiry",
                sub=None,
                record_id=LetterOfCredit.id,
                subject_type="letter_of_credit",
                subject_id=LetterOfCredit.id,
                at=_midnight(LetterOfCredit.expiry_date),
                all_day=True,
                time_zone=None,
                ref=LetterOfCredit.lc_number,
                detail=_first_line(LetterOfCredit.issuing_bank),
            )
        ).where(
            LetterOfCredit.status.notin_([s.value for s in LC_ENDED_STATUSES]),
            LetterOfCredit.expiry_date >= lo,
            LetterOfCredit.expiry_date < hi,
        )
        return _branch(stmt, LetterOfCredit.expiry_date)

    def _lc_presentation(self, lo: date, hi: date) -> Select[Any]:
        """Last presentation day: the first shipped-on-board (else issue) date of the shipment's
        transport documents + the LC's presentation days, never after the LC's expiry."""
        shipped = (
            select(
                TransportDocument.shipment_id.label("shipment_id"),
                func.min(
                    func.coalesce(TransportDocument.on_board_date, TransportDocument.issue_date)
                ).label("shipped_on"),
            )
            .group_by(TransportDocument.shipment_id)
            .subquery()
        )
        # An LC's shipments: the one it was created with, the live links made later (LC-06) and
        # shipments naming it (`Shipment.lc_id`). One event per LC, for the earliest shipped date.
        pairs = union(
            select(LetterOfCredit.id.label("lc_id"), LetterOfCredit.shipment_id.label("sid")).where(
                LetterOfCredit.shipment_id.is_not(None)
            ),
            select(LCLink.lc_id, LCLink.shipment_id).where(
                LCLink.link_type == "shipment",
                LCLink.archived_at.is_(None),
                LCLink.shipment_id.is_not(None),
            ),
            select(Shipment.lc_id, Shipment.id).where(Shipment.lc_id.is_not(None)),
        ).subquery()
        earliest = (
            select(pairs.c.lc_id, func.min(shipped.c.shipped_on).label("shipped_on"))
            .join(shipped, shipped.c.shipment_id == pairs.c.sid)
            .group_by(pairs.c.lc_id)
            .subquery()
        )
        last_day = func.least(
            cast(earliest.c.shipped_on + LetterOfCredit.presentation_days, Date),
            LetterOfCredit.expiry_date,
        )
        stmt = (
            select(
                *_columns(
                    kind="lc_presentation",
                    sub=None,
                    record_id=LetterOfCredit.id,
                    subject_type="letter_of_credit",
                    subject_id=LetterOfCredit.id,
                    at=_midnight(last_day),
                    all_day=True,
                    time_zone=None,
                    ref=LetterOfCredit.lc_number,
                    detail=_first_line(LetterOfCredit.issuing_bank),
                )
            )
            .select_from(LetterOfCredit)
            .join(earliest, earliest.c.lc_id == LetterOfCredit.id)
            .where(
                LetterOfCredit.status.notin_([s.value for s in LC_ENDED_STATUSES]),
                earliest.c.shipped_on.is_not(None),
                and_(last_day >= lo, last_day < hi),
            )
        )
        return _branch(stmt, last_day)

    def _realisation_due(self, lo: date, hi: date) -> Select[Any]:
        stmt = (
            select(
                *_columns(
                    kind="realisation_due",
                    sub=None,
                    record_id=RealisationRecord.id,
                    subject_type="realisation",
                    subject_id=RealisationRecord.id,
                    at=_midnight(RealisationRecord.deadline),
                    all_day=True,
                    time_zone=None,
                    ref=Invoice.ref,
                    detail=_party_name(),
                )
            )
            .select_from(RealisationRecord)
            .join(Invoice, Invoice.id == RealisationRecord.invoice_id)
            .join(Party, Party.id == Invoice.customer_id)
            .where(
                RealisationRecord.status == RealisationStatus.OPEN.value,
                RealisationRecord.deadline >= lo,
                RealisationRecord.deadline < hi,
            )
        )
        return _branch(stmt, RealisationRecord.deadline)

    def _payment_due(self, lo: date, hi: date) -> Select[Any]:
        stmt = (
            select(
                *_columns(
                    kind="payment_due",
                    sub=None,
                    record_id=Invoice.id,
                    subject_type="invoice",
                    subject_id=Invoice.id,
                    at=_midnight(Invoice.due_date),
                    all_day=True,
                    time_zone=None,
                    ref=Invoice.ref,
                    detail=_party_name(),
                )
            )
            .select_from(Invoice)
            .join(Party, Party.id == Invoice.customer_id)
            .where(
                Invoice.kind == InvoiceKind.COMMERCIAL.value,
                Invoice.status.in_([InvoiceStatus.OPEN.value, InvoiceStatus.PARTIALLY_PAID.value]),
                Invoice.due_date >= lo,
                Invoice.due_date < hi,
            )
        )
        return _branch(stmt, Invoice.due_date)

    def _product_certificates(self, lo: date, hi: date) -> Select[Any]:
        stmt = (
            select(
                *_columns(
                    kind="certificate_expiry",
                    sub="product",
                    record_id=ProductCertificate.id,
                    subject_type="product",
                    subject_id=Product.id,
                    at=_midnight(ProductCertificate.valid_to),
                    all_day=True,
                    time_zone=None,
                    ref=Product.name,
                    detail=ProductCertificate.name,
                )
            )
            .select_from(ProductCertificate)
            .join(Product, Product.id == ProductCertificate.product_id)
            .where(
                ProductCertificate.archived_at.is_(None),
                Product.archived_at.is_(None),
                ProductCertificate.valid_to >= lo,
                ProductCertificate.valid_to < hi,
            )
        )
        return _branch(stmt, ProductCertificate.valid_to)

    def _kyc_documents(self, lo: date, hi: date) -> Select[Any]:
        stmt = (
            select(
                *_columns(
                    kind="certificate_expiry",
                    sub="kyc",
                    record_id=PartyKycDocument.id,
                    subject_type="party",
                    subject_id=Party.id,
                    at=_midnight(PartyKycDocument.expires_on),
                    all_day=True,
                    time_zone=None,
                    ref=_party_name(),
                    detail=func.coalesce(PartyKycDocument.title, PartyKycDocument.kind),
                )
            )
            .select_from(PartyKycDocument)
            .join(Party, Party.id == PartyKycDocument.party_id)
            .where(
                PartyKycDocument.archived_at.is_(None),
                Party.archived_at.is_(None),
                PartyKycDocument.expires_on >= lo,
                PartyKycDocument.expires_on < hi,
            )
        )
        return _branch(stmt, PartyKycDocument.expires_on)

    def _tasks(self, start: datetime, end: datetime, record_types: Sequence[str]) -> Select[Any]:
        """Open tasks due in range on a record type the caller may read. `ref` is the record's
        reference (else title), read in the same statement; NULL when the record is out of the
        caller's entity scope, and for documents (the service checks those: cost documents can
        be hidden)."""
        stmt = select(
            *_columns(
                kind="task_due",
                sub=None,
                record_id=Task.id,
                subject_type="task",
                subject_id=Task.id,
                at=Task.due_at,
                all_day=False,
                time_zone=None,
                ref=_record_ref(record_types),
                detail=Task.title,
                on_type=Task.record_type,
                on_id=Task.record_id,
            )
        ).where(
            Task.archived_at.is_(None),
            Task.status.in_([s.value for s in OPEN_TASK_STATUSES]),
            Task.record_type.in_(list(record_types)),
            Task.due_at >= start,
            Task.due_at < end,
        )
        return _branch(stmt, Task.due_at)


def _record_ref(record_types: Sequence[str]) -> _Col:
    """The reference (else the title) of the record a task is on, by record type."""
    cases = []
    for name in record_types:
        subject_type = SubjectType(name)
        kind = KINDS.get(subject_type)
        if kind is None or subject_type in (SubjectType.DOCUMENT, SubjectType.TASK):
            continue
        parts = [c for c in (kind.ref, kind.title) if c is not None]
        if not parts:
            continue
        label = (
            select(cast(func.coalesce(*parts), String))
            .where(kind.id == Task.record_id)
            .scalar_subquery()
        )
        cases.append((Task.record_type == name, label))
    return case(*cases, else_=cast(null(), String))


def _first_line(column: _Col) -> ColumnElement[str]:
    return func.nullif(func.btrim(func.split_part(column, literal_column("chr(10)"), 1)), "")
