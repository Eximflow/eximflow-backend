"""Data access for tax refund claims (#867). Tenant-scoped by RLS; entity-scoped for members limited
to some entities (a claim of another entity is a 403, not a 404: the member named it). The list is
keyset-paged reply deadline first (none last), then latest period first; a page loads its events
in one query."""

from __future__ import annotations

import builtins
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import date

from sqlalchemy import Date, func, literal, select, tuple_

from app.core.exceptions import BadRequestError
from app.core.pagination import clamp_limit, decode_cursor, encode_cursor
from app.db.entities import EntityForbiddenError, entity_scope
from app.models.company import CompanyRegistration
from app.models.tax_refund import TaxRefundClaim, TaxRefundClaimEvent
from app.repositories.base import BaseRepository

# A claim without a reply deadline sorts after every dated one.
_NO_DATE = date(9999, 12, 31)
# Days from a period's end back to this date sort latest period first. (Not `_NO_DATE`: asyncpg
# sends `date.max` as 'infinity', which can't be subtracted.)
_EPOCH = date(2000, 1, 1)


class TaxRefundRepository(BaseRepository[TaxRefundClaim]):
    model = TaxRefundClaim

    async def get_one(self, claim_id: uuid.UUID, *, lock: bool = False) -> TaxRefundClaim | None:
        """A live claim of the workspace (RLS). One of an entity the member can't work in is
        answered with 403 `entity_forbidden`."""
        stmt = (
            select(TaxRefundClaim)
            .where(TaxRefundClaim.id == claim_id, TaxRefundClaim.archived_at.is_(None))
            .execution_options(entity_scope=False)
        )
        if lock:
            stmt = stmt.with_for_update()
        found = (await self.db.execute(stmt)).scalar_one_or_none()
        scope = entity_scope(self.db.sync_session)
        if found is not None and scope is not None and found.entity_id not in scope:
            raise EntityForbiddenError(found.entity_id)
        return found

    def check_scope(self, entity_id: uuid.UUID) -> None:
        """A member limited to other entities can't put a claim in this one (403)."""
        scope = entity_scope(self.db.sync_session)
        if scope is not None and entity_id not in scope:
            raise EntityForbiddenError(entity_id)

    async def live_claim_exists(
        self,
        *,
        scheme_code: str,
        tax_id: str,
        period_from: date,
        period_to: date,
        excluding: uuid.UUID | None = None,
    ) -> bool:
        """A live claim for the same scheme, tax id and period that isn't rejected or withdrawn
        (any entity: the unique index is per workspace)."""
        stmt = select(TaxRefundClaim.id).where(
            TaxRefundClaim.scheme_code == scheme_code,
            TaxRefundClaim.tax_id == tax_id,
            TaxRefundClaim.period_from == period_from,
            TaxRefundClaim.period_to == period_to,
            TaxRefundClaim.archived_at.is_(None),
            TaxRefundClaim.status.not_in(("rejected", "withdrawn")),
        )
        if excluding is not None:
            stmt = stmt.where(TaxRefundClaim.id != excluding)
        stmt = stmt.execution_options(entity_scope=False)
        return (await self.db.execute(stmt)).first() is not None

    async def tax_id_registered(self, entity_id: uuid.UUID, type_code: str, number: str) -> bool:
        """The entity holds a live registration of `type_code` with this number."""
        stmt = select(CompanyRegistration.id).where(
            CompanyRegistration.entity_id == entity_id,
            CompanyRegistration.type_code == type_code,
            func.upper(func.trim(CompanyRegistration.number)) == number,
            CompanyRegistration.archived_at.is_(None),
        )
        return (await self.db.execute(stmt)).first() is not None

    async def search(
        self,
        *,
        statuses: Sequence[str] | None,
        scheme_code: str | None,
        tax_id: str | None,
        reply_due_before: date | None,
        open_statuses: Sequence[str] | None,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[TaxRefundClaim], str | None]:
        """Live claims, reply deadline soonest first (none last), then latest period first, then
        id; keyset-paged on (deadline or 9999-12-31, days from period end to 2000-01-01, id)."""
        due = func.coalesce(TaxRefundClaim.reply_due_on, literal(_NO_DATE, Date))
        # Ascending on this is descending on `period_to` (date - date is a day count).
        later = literal(_EPOCH, Date) - TaxRefundClaim.period_to
        stmt = select(TaxRefundClaim).where(TaxRefundClaim.archived_at.is_(None))
        if statuses:
            stmt = stmt.where(TaxRefundClaim.status.in_(statuses))
        if open_statuses is not None:
            stmt = stmt.where(TaxRefundClaim.status.in_(open_statuses))
        if scheme_code is not None:
            stmt = stmt.where(TaxRefundClaim.scheme_code == scheme_code)
        if tax_id is not None:
            stmt = stmt.where(TaxRefundClaim.tax_id == tax_id)
        if reply_due_before is not None:
            stmt = stmt.where(TaxRefundClaim.reply_due_on < reply_due_before)
        if cursor is not None:
            after = decode_cursor(cursor, arity=3)
            if not (
                isinstance(after[0], date)
                and isinstance(after[1], int)
                and isinstance(after[2], uuid.UUID)
            ):
                raise BadRequestError("This page link is no longer valid. Reload the list.")
            stmt = stmt.where(tuple_(due, later, TaxRefundClaim.id) > tuple_(*after))
        size = clamp_limit(limit)
        rows = list(
            (
                await self.db.execute(stmt.order_by(due, later, TaxRefundClaim.id).limit(size + 1))
            ).scalars()
        )
        if len(rows) <= size:
            return rows, None
        rows = rows[:size]
        last = rows[-1]
        return rows, encode_cursor(
            (last.reply_due_on or _NO_DATE, (_EPOCH - last.period_to).days, last.id)
        )

    # ---------------------------------------------------------------- events

    async def add_event(self, event: TaxRefundClaimEvent) -> TaxRefundClaimEvent:
        self.db.add(event)
        await self.db.flush()
        return event

    async def event(
        self, claim_id: uuid.UUID, event_id: uuid.UUID, *, lock: bool = False
    ) -> TaxRefundClaimEvent | None:
        stmt = select(TaxRefundClaimEvent).where(
            TaxRefundClaimEvent.id == event_id, TaxRefundClaimEvent.claim_id == claim_id
        )
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def events(
        self, claim_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[TaxRefundClaimEvent]]:
        """Every event, reversed ones included, in the order recorded; one query for any number
        of claims."""
        out: dict[uuid.UUID, builtins.list[TaxRefundClaimEvent]] = defaultdict(list)
        if not claim_ids:
            return out
        stmt = (
            select(TaxRefundClaimEvent)
            .where(TaxRefundClaimEvent.claim_id.in_(claim_ids))
            .order_by(TaxRefundClaimEvent.created_at, TaxRefundClaimEvent.id)
        )
        for row in (await self.db.execute(stmt)).scalars():
            out[row.claim_id].append(row)
        return out
