"""Money at risk (#661, ADR 0701): the queries of the two new alert sources (incentives not claimed,
scrips expiring), the snapshot table, and the batched reads that decide how an item ended.

One statement per kind or per record type, so query counts do not grow with the data. Incentive
claims carry an explicit `entity_id IN (...)` for a restricted member (ADR 0130, the
`AlertMoneyLcQueries._in_scope` pattern); scrips belong to no entity, so such a member gets none."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import case, exists, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.alert_constants import MAX_PER_SOURCE
from app.core.bank_constants import BankSubmissionStatus
from app.core.ids import new_id
from app.core.money_at_risk_constants import MoneyAtRiskResolution
from app.core.payment_constants import IncentiveStatus
from app.db.entities import entity_scope
from app.models.bank_charge_dispute import BankChargeDispute  # --- #876
from app.models.bank_submission import BankSubmission
from app.models.fx_contract import FxContract
from app.models.letter_of_credit import LetterOfCredit
from app.models.money_at_risk import MoneyAtRiskItem
from app.models.payments import IncentiveClaim, Invoice, RealisationRecord
from app.models.scrip import (
    OPEN_SALE_PAYMENT_STATUSES,  # --- #909
    OPEN_SCRIP_STATUSES,
    Scrip,
    ScripMovement,
    ScripMovementKind,
)
from app.models.shipment import Shipment

UNCLAIMED_STATUSES = (IncentiveStatus.ELIGIBLE, IncentiveStatus.BLOCKED)


@dataclass(frozen=True)
class UnclaimedRow:
    id: uuid.UUID
    pack_code: str
    programme_code: str
    shipment_ref: str
    currency: str
    expected_amount: Decimal
    status: str
    claim_deadline: date | None


@dataclass(frozen=True)
class ScripRow:
    id: uuid.UUID
    number: str
    programme_code: str
    currency: str
    balance_amount: Decimal
    expires_on: date


@dataclass(frozen=True)
class SnapshotItem:
    """One live item as the snapshot writes it."""

    key: str
    kind: str
    subject_type: str
    subject_id: uuid.UUID
    currency: str
    amount: Decimal


@dataclass(frozen=True)
class SubjectState:
    """What a record looks like now, for the resolution rules (`None` fields: not that type)."""

    status: str | None = None
    archived: bool = False
    received_in_full: bool = False
    certificate_linked: bool = False
    lodged: bool = False
    # Realisation records: the invoice the money was received against.
    invoice_id: uuid.UUID | None = None
    # --- #876 receipts: the bank's live answer to the charge dispute
    dispute_outcome: str | None = None
    refunded_amount: Decimal | None = None
    # --- #909 scrips: a live transfer with an open sale; scrip sales: the scrip was flagged
    # `scrip_expiring` (a row of that kind exists for the sale's scrip, any resolution)
    open_sale: bool = False
    scrip_flagged: bool = False


@dataclass(frozen=True)
class CurrencySum:
    currency: str
    amount: Decimal
    count: int


class MoneyAtRiskQueries:
    """Read-only queries of the two new alert sources."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def _in_scope(self, *models: Any) -> builtins.list[ColumnElement[bool]]:
        scope = entity_scope(self.db.sync_session)
        if scope is None:
            return []
        allowed = sorted(scope)
        return [m.entity_id.in_(allowed) for m in models]

    async def incentives_unclaimed(self) -> list[UnclaimedRow]:
        """Eligible or blocked claims with an expected amount in a currency."""
        stmt = (
            select(
                IncentiveClaim.id,
                IncentiveClaim.pack_code,
                IncentiveClaim.programme_code,
                Shipment.ref,
                IncentiveClaim.currency,
                IncentiveClaim.expected_amount,
                IncentiveClaim.status,
                IncentiveClaim.claim_deadline,
            )
            .join(Shipment, Shipment.id == IncentiveClaim.shipment_id)
            .where(
                IncentiveClaim.status.in_([s.value for s in UNCLAIMED_STATUSES]),
                IncentiveClaim.currency.is_not(None),
                IncentiveClaim.expected_amount > 0,
                *self._in_scope(IncentiveClaim),
            )
            .order_by(IncentiveClaim.claim_deadline.asc().nulls_last(), IncentiveClaim.id)
            .limit(MAX_PER_SOURCE)
        )
        return [
            UnclaimedRow(r[0], r[1], r[2], r[3], r[4], Decimal(r[5]), r[6], r[7])
            for r in (await self.db.execute(stmt)).all()
            if r[4] is not None and r[5] is not None
        ]

    async def scrips_expiring(self, until: date) -> list[ScripRow]:
        """Live open scrips with a balance expiring on or before `until`."""
        if entity_scope(self.db.sync_session) is not None:
            return []
        stmt = (
            select(
                Scrip.id,
                Scrip.number,
                Scrip.programme_code,
                Scrip.currency,
                Scrip.balance_amount,
                Scrip.expires_on,
            )
            .where(
                Scrip.archived_at.is_(None),
                Scrip.status.in_([s.value for s in OPEN_SCRIP_STATUSES]),
                Scrip.balance_amount > 0,
                Scrip.expires_on <= until,
            )
            .order_by(Scrip.expires_on, Scrip.id)
            .limit(MAX_PER_SOURCE)
        )
        return [
            ScripRow(r[0], r[1], r[2], r[3], Decimal(r[4]), r[5])
            for r in (await self.db.execute(stmt)).all()
        ]


class MoneyAtRiskItemRepository:
    """The snapshot table (`money_at_risk_items`)."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def first_seen(self, keys: Sequence[str]) -> dict[str, date]:
        if not keys:
            return {}
        stmt = select(MoneyAtRiskItem.item_key, MoneyAtRiskItem.first_seen_on).where(
            MoneyAtRiskItem.item_key.in_(list(keys))
        )
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    async def recovered(self, since: date, kinds: Collection[str]) -> list[CurrencySum]:
        """Σ recovered amounts of items resolved `recovered` on or after `since`, per currency."""
        stmt = (
            select(
                MoneyAtRiskItem.currency,
                func.sum(MoneyAtRiskItem.recovered_amount),
                func.count(MoneyAtRiskItem.id),
            )
            .where(
                MoneyAtRiskItem.resolution == MoneyAtRiskResolution.RECOVERED.value,
                MoneyAtRiskItem.resolved_on >= since,
                MoneyAtRiskItem.kind.in_(list(kinds)),
            )
            .group_by(MoneyAtRiskItem.currency)
            .order_by(MoneyAtRiskItem.currency)
        )
        return [
            CurrencySum(r[0], Decimal(r[1] or 0), int(r[2]))
            for r in (await self.db.execute(stmt)).all()
        ]

    async def upsert(self, tenant_id: uuid.UUID, items: Sequence[SnapshotItem], today: date) -> int:
        """Insert new items, refresh the last amount and date of known ones, and reopen any that
        were resolved. Returns how many rows changed (0 when the snapshot already ran today with
        the same amounts)."""
        if not items:
            return 0
        insert = pg_insert(MoneyAtRiskItem).values(
            [
                {
                    "id": new_id(),
                    "tenant_id": tenant_id,
                    "item_key": i.key,
                    "kind": i.kind,
                    "subject_type": i.subject_type,
                    "subject_id": i.subject_id,
                    "currency": i.currency,
                    "first_amount": i.amount,
                    "last_amount": i.amount,
                    "first_seen_on": today,
                    "last_seen_on": today,
                }
                for i in items
            ]
        )
        excluded = insert.excluded
        row = MoneyAtRiskItem
        changed = (
            (row.last_amount != excluded.last_amount)
            | (row.last_seen_on != excluded.last_seen_on)
            | (row.currency != excluded.currency)
            | row.resolution.is_not(None)
        )
        stmt = insert.on_conflict_do_update(
            index_elements=["tenant_id", "item_key"],
            set_={
                "currency": excluded.currency,
                "last_amount": excluded.last_amount,
                "last_seen_on": excluded.last_seen_on,
                "resolved_on": None,
                "resolution": None,
                "recovered_amount": None,
                "updated_at": func.now(),
            },
            where=changed,
        ).returning(MoneyAtRiskItem.id)
        return len((await self.db.execute(stmt)).all())

    async def open_rows(self, live_keys: Collection[str]) -> list[MoneyAtRiskItem]:
        """Unresolved rows whose item is no longer produced."""
        stmt = (
            select(MoneyAtRiskItem)
            .where(MoneyAtRiskItem.resolution.is_(None))
            .order_by(MoneyAtRiskItem.item_key)
        )
        if live_keys:
            stmt = stmt.where(MoneyAtRiskItem.item_key.not_in(list(live_keys)))
        return list((await self.db.execute(stmt)).scalars().all())

    async def resolve_many(
        self, row_ids: Sequence[uuid.UUID], resolution: MoneyAtRiskResolution, on: date
    ) -> None:
        """One statement per resolution; `recovered` keeps the last amount flagged."""
        if not row_ids:
            return
        recovered = resolution is MoneyAtRiskResolution.RECOVERED
        await self.db.execute(
            update(MoneyAtRiskItem)
            .where(MoneyAtRiskItem.id.in_(list(row_ids)))
            .values(
                resolution=resolution.value,
                resolved_on=on,
                recovered_amount=MoneyAtRiskItem.last_amount if recovered else None,
                updated_at=func.now(),
            )
        )

    # --- #876 bank charge disputes: late answers and capped recovered amounts

    async def resolved_rows(
        self, kind: str, live_keys: Collection[str]
    ) -> builtins.list[MoneyAtRiskItem]:
        """Resolved rows of `kind` whose item is not produced this run."""
        stmt = (
            select(MoneyAtRiskItem)
            .where(MoneyAtRiskItem.kind == kind, MoneyAtRiskItem.resolution.is_not(None))
            .order_by(MoneyAtRiskItem.item_key)
        )
        if live_keys:
            stmt = stmt.where(MoneyAtRiskItem.item_key.not_in(list(live_keys)))
        return list((await self.db.execute(stmt)).scalars().all())

    async def set_recovered_amounts(self, amounts: Mapping[uuid.UUID, Decimal]) -> None:
        """Set `recovered_amount` per row id, in one statement."""
        if not amounts:
            return
        ids = sorted(amounts)
        await self.db.execute(
            update(MoneyAtRiskItem)
            .where(MoneyAtRiskItem.id.in_(ids))
            .values(
                recovered_amount=case({i: amounts[i] for i in ids}, value=MoneyAtRiskItem.id),
                updated_at=func.now(),
            )
        )

    async def recovered_invoices(self, invoice_ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
        """Of these invoices, those whose proceeds item was already resolved `recovered`."""
        if not invoice_ids:
            return set()
        stmt = select(MoneyAtRiskItem.subject_id).where(
            MoneyAtRiskItem.subject_type == "invoice",
            MoneyAtRiskItem.resolution == MoneyAtRiskResolution.RECOVERED.value,
            MoneyAtRiskItem.subject_id.in_(list(invoice_ids)),
        )
        return set((await self.db.execute(stmt)).scalars().all())

    # ---------------------------------------------------------------- how items ended

    async def subject_states(
        self, ids_by_type: dict[str, set[uuid.UUID]]
    ) -> dict[tuple[str, uuid.UUID], SubjectState]:
        """One read per record type that has rows to resolve."""
        out: dict[tuple[str, uuid.UUID], SubjectState] = {}
        for subject_type, ids in ids_by_type.items():
            if not ids:
                continue
            reader = _READERS.get(subject_type)
            if reader is None:
                continue
            for subject_id, state in (await reader(self.db, sorted(ids))).items():
                out[(subject_type, subject_id)] = state
        return out


async def _claims(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    owed = func.coalesce(IncentiveClaim.claimed_amount, IncentiveClaim.expected_amount)
    stmt = select(
        IncentiveClaim.id,
        IncentiveClaim.status,
        (IncentiveClaim.status == IncentiveStatus.RECEIVED.value)
        & (func.coalesce(IncentiveClaim.received_amount, 0) >= func.coalesce(owed, 0)),
    ).where(IncentiveClaim.id.in_(ids))
    return {
        r[0]: SubjectState(status=r[1], received_in_full=bool(r[2]))
        for r in (await db.execute(stmt)).all()
    }


async def _scrips(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    # --- #909 a live transfer with an open sale (one EXISTS, still one statement)
    open_sale = (
        exists()
        .where(
            ScripMovement.scrip_id == Scrip.id,
            ScripMovement.kind == ScripMovementKind.TRANSFER.value,
            ScripMovement.reversed_at.is_(None),
            ScripMovement.payment_status.in_([s.value for s in OPEN_SALE_PAYMENT_STATUSES]),
        )
        .correlate(Scrip)
    )
    stmt = select(Scrip.id, Scrip.status, Scrip.archived_at, open_sale).where(Scrip.id.in_(ids))
    return {
        r[0]: SubjectState(status=r[1], archived=r[2] is not None, open_sale=bool(r[3]))
        for r in (await db.execute(stmt)).all()
    }


# --- #909 scrip sales: the movement's payment status; archived when the transfer was reversed or
# the scrip archived; flagged when the scrip has a `scrip_expiring` row (open or resolved)
async def _scrip_sales(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    flagged = (
        exists()
        .where(
            MoneyAtRiskItem.kind == "scrip_expiring",
            MoneyAtRiskItem.subject_type == "scrip",
            MoneyAtRiskItem.subject_id == ScripMovement.scrip_id,
        )
        .correlate(ScripMovement)
    )
    stmt = (
        select(
            ScripMovement.id,
            ScripMovement.payment_status,
            ScripMovement.reversed_at.is_not(None) | Scrip.archived_at.is_not(None),
            flagged,
        )
        .join(Scrip, Scrip.id == ScripMovement.scrip_id)
        .where(ScripMovement.id.in_(ids))
    )
    return {
        r[0]: SubjectState(status=r[1], archived=bool(r[2]), scrip_flagged=bool(r[3]))
        for r in (await db.execute(stmt)).all()
    }


async def _invoices(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    stmt = select(Invoice.id, Invoice.status).where(Invoice.id.in_(ids))
    return {r[0]: SubjectState(status=r[1]) for r in (await db.execute(stmt)).all()}


async def _realisations(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    stmt = select(
        RealisationRecord.id,
        RealisationRecord.status,
        RealisationRecord.certificate_id,
        RealisationRecord.invoice_id,
    ).where(RealisationRecord.id.in_(ids))
    return {
        r[0]: SubjectState(status=r[1], certificate_linked=r[2] is not None, invoice_id=r[3])
        for r in (await db.execute(stmt)).all()
    }


async def _forwards(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    stmt = select(FxContract.id, FxContract.status, FxContract.archived_at).where(
        FxContract.id.in_(ids)
    )
    return {
        r[0]: SubjectState(status=r[1], archived=r[2] is not None)
        for r in (await db.execute(stmt)).all()
    }


async def _lcs(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    lodged = (
        exists()
        .where(
            BankSubmission.lc_id == LetterOfCredit.id,
            BankSubmission.status.not_in(
                [BankSubmissionStatus.DRAFT.value, BankSubmissionStatus.CANCELLED.value]
            ),
        )
        .correlate(LetterOfCredit)
    )
    stmt = select(LetterOfCredit.id, LetterOfCredit.status, lodged).where(
        LetterOfCredit.id.in_(ids)
    )
    return {
        r[0]: SubjectState(status=r[1], lodged=bool(r[2])) for r in (await db.execute(stmt)).all()
    }


# --- #876 receipts: the bank's live answer to the charge dispute (absent: none)
async def _payments(db: AsyncSession, ids: list[uuid.UUID]) -> dict[uuid.UUID, SubjectState]:
    stmt = select(
        BankChargeDispute.payment_id, BankChargeDispute.outcome, BankChargeDispute.refunded_amount
    ).where(BankChargeDispute.payment_id.in_(ids), BankChargeDispute.archived_at.is_(None))
    return {
        r[0]: SubjectState(
            dispute_outcome=r[1], refunded_amount=Decimal(r[2]) if r[2] is not None else None
        )
        for r in (await db.execute(stmt)).all()
    }


_READERS = {
    "incentive_claim": _claims,
    "scrip": _scrips,
    "invoice": _invoices,
    "realisation": _realisations,
    "fx_contract": _forwards,
    "letter_of_credit": _lcs,
    "payment": _payments,  # --- #876
    "scrip_sale": _scrip_sales,  # --- #909
}
