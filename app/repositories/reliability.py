"""Outbox, timers and idempotency records (tenant-scoped), plus the cross-tenant due-work lookups
that go through SECURITY DEFINER functions (they return tenant ids only)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import ColumnElement, and_, case, delete, exists, func, or_, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import InstrumentedAttribute

from app.core.constants import OutboxStatus, TimerStatus
from app.core.platform_ops_constants import HOLD_EXEMPT_TIMER_KINDS
from app.models.outbox import IdempotencyRecord, OutboxItem, Timer
from app.models.tenant import Tenant
from app.repositories.base import BaseRepository


def connection_lost(error: Exception) -> bool:
    """Only a driver-invalidated connection warrants a retry on a fresh transaction."""
    return isinstance(error, DBAPIError) and error.connection_invalidated


def _tenant_held(tenant_id: InstrumentedAttribute[uuid.UUID]) -> ColumnElement[bool]:
    """--- #714 platform holds: the row's workspace is on hold (`tenants` is a global table)."""
    return exists().where(Tenant.id == tenant_id, Tenant.platform_hold.is_not(None))


class OutboxRepository(BaseRepository[OutboxItem]):
    model = OutboxItem

    async def delivery_states(
        self, ids: set[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[str, datetime | None]]:
        if not ids:
            return {}
        rows = await self.db.execute(
            select(OutboxItem.id, OutboxItem.status, OutboxItem.not_before).where(
                OutboxItem.id.in_(ids)
            )
        )
        return {
            item_id: (status, hold if status == OutboxStatus.PENDING else None)
            for item_id, status, hold in rows
        }

    async def enqueue(
        self,
        *,
        tenant_id: uuid.UUID,
        kind: str,
        payload: dict[str, Any],
        idempotency_key: str,
        now: datetime,
        not_before: datetime | None = None,
        approval_id: uuid.UUID | None = None,
        subject_type: str | None = None,
        subject_id: uuid.UUID | None = None,
    ) -> OutboxItem:
        """Insert once per idempotency key; a repeat returns the existing item unchanged."""
        stmt = (
            insert(OutboxItem)
            .values(
                tenant_id=tenant_id,
                kind=kind,
                payload=payload,
                idempotency_key=idempotency_key,
                status=OutboxStatus.PENDING.value,
                attempts=0,
                next_attempt_at=not_before or now,
                not_before=not_before,
                approval_id=approval_id,
                subject_type=subject_type,
                subject_id=subject_id,
            )
            .on_conflict_do_nothing(index_elements=["tenant_id", "idempotency_key"])
            .returning(OutboxItem.id)
        )
        new_id = (await self.db.execute(stmt)).scalar_one_or_none()
        if new_id is None:
            existing = select(OutboxItem).where(OutboxItem.idempotency_key == idempotency_key)
            return (await self.db.execute(existing)).scalar_one()
        item = await self.db.get(OutboxItem, new_id)
        assert item is not None
        return item

    async def claim_due(self, *, now: datetime, limit: int) -> list[OutboxItem]:
        """Lock due items for this transaction; concurrent dispatchers skip locked rows."""
        stmt = (
            select(OutboxItem)
            .where(
                OutboxItem.status == OutboxStatus.PENDING.value,
                OutboxItem.next_attempt_at <= now,
                (OutboxItem.not_before.is_(None)) | (OutboxItem.not_before <= now),
            )
            .order_by(OutboxItem.next_attempt_at, OutboxItem.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def cancel(self, item_id: uuid.UUID) -> bool:
        """Undo: only a still-pending item can be cancelled."""
        stmt = (
            update(OutboxItem)
            .where(OutboxItem.id == item_id, OutboxItem.status == OutboxStatus.PENDING.value)
            .values(status=OutboxStatus.CANCELLED.value)
            .returning(OutboxItem.id)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def tenants_with_due(self, *, now: datetime, max_tenants: int) -> list[uuid.UUID]:
        rows = await self.db.execute(
            text("SELECT due_outbox_tenants(:at, :n)"), {"at": now, "n": max_tenants}
        )
        return [r[0] for r in rows]

    # ------------------------------------------------------------ dispatcher (ADR 0027)

    async def claim_for_dispatch(self, *, now: datetime, limit: int) -> list[OutboxItem]:
        """Lock due items: pending ones past their undo window, and items whose dispatch lease
        expired (their worker died mid-send). Concurrent dispatchers skip locked rows."""
        pending_due = and_(
            OutboxItem.status == OutboxStatus.PENDING.value,
            OutboxItem.next_attempt_at <= now,
            (OutboxItem.not_before.is_(None)) | (OutboxItem.not_before <= now),
        )
        lease_expired = and_(
            OutboxItem.status == OutboxStatus.DISPATCHING.value,
            OutboxItem.next_attempt_at <= now,
        )
        stmt = (
            select(OutboxItem)
            .where(or_(pending_due, lease_expired))
            # --- #714 platform holds (ADR 0704): a held workspace's items wait for release.
            .where(~_tenant_held(OutboxItem.tenant_id))
            .order_by(OutboxItem.next_attempt_at, OutboxItem.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def begin_attempt(self, item: OutboxItem, *, lease_until: datetime) -> int:
        """Mark a claimed item as being sent; returns the attempt number that owns it."""
        item.status = OutboxStatus.DISPATCHING.value
        item.attempts += 1
        item.next_attempt_at = lease_until
        await self.db.flush()
        return item.attempts

    async def defer(self, item: OutboxItem, *, until: datetime, reason: str) -> None:
        """Not now (quiet hours, rate limit): back to pending without spending an attempt."""
        item.status = OutboxStatus.PENDING.value
        item.next_attempt_at = until
        item.last_error = reason
        await self.db.flush()

    async def fail(self, item: OutboxItem, *, error: str) -> None:
        item.status = OutboxStatus.FAILED.value
        item.last_error = error
        await self.db.flush()

    async def _owned(self, item_id: uuid.UUID, attempt: int) -> OutboxItem | None:
        """The item, locked, only if it is still in the given dispatch attempt."""
        stmt = (
            select(OutboxItem)
            .where(
                OutboxItem.id == item_id,
                OutboxItem.status == OutboxStatus.DISPATCHING.value,
                OutboxItem.attempts == attempt,
            )
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def mark_sent(
        self, item_id: uuid.UUID, *, attempt: int, provider_message_id: str | None, now: datetime
    ) -> OutboxItem | None:
        item = await self._owned(item_id, attempt)
        if item is not None:
            item.status = OutboxStatus.SENT.value
            item.provider_message_id = provider_message_id
            item.sent_at = now
            item.last_error = None
            await self.db.flush()
        return item

    async def retry_later(
        self, item_id: uuid.UUID, *, attempt: int, at: datetime, error: str
    ) -> OutboxItem | None:
        item = await self._owned(item_id, attempt)
        if item is not None:
            item.status = OutboxStatus.PENDING.value
            item.next_attempt_at = at
            item.last_error = error
            await self.db.flush()
        return item

    async def mark_failed(
        self, item_id: uuid.UUID, *, attempt: int, error: str
    ) -> OutboxItem | None:
        item = await self._owned(item_id, attempt)
        if item is not None:
            await self.fail(item, error=error)
        return item

    async def contacts_already_sent_to(self, contact_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """Which of these contacts have received at least one message (first-contact check)."""
        if not contact_ids:
            return set()
        wanted = {str(c) for c in contact_ids}
        recipients = OutboxItem.payload["recipient"]["contact_ids"]
        stmt = select(recipients).where(
            OutboxItem.status == OutboxStatus.SENT.value,
            recipients.has_any(postgresql.array(sorted(wanted))),
        )
        seen: set[uuid.UUID] = set()
        for row in (await self.db.execute(stmt)).scalars():
            if isinstance(row, list):
                seen.update(uuid.UUID(v) for v in row if isinstance(v, str) and v in wanted)
        return seen


class TimerRepository(BaseRepository[Timer]):
    model = Timer

    async def try_claim_timer_step(self, key: str) -> bool:
        """Hold a nonblocking claim until the caller's transaction ends."""
        stmt = select(func.pg_try_advisory_xact_lock(func.hashtextextended(key, 0)))
        return bool(await self.db.scalar(stmt))

    async def parked_submission_stages(
        self, kind: str, subject_type: str, ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        stage = Timer.payload["stage"].astext
        stmt = select(Timer.subject_id, stage).where(
            Timer.kind == kind,
            Timer.subject_type == subject_type,
            Timer.subject_id.in_(ids),
            Timer.status == TimerStatus.PARKED.value,
            Timer.payload["awaiting_ticket"].as_boolean().is_(True),
            stage.in_(["relevance", "extract", "second"]),
        )
        return {sid: value for sid, value in await self.db.execute(stmt)}

    async def unresolved_submission(self, key: str) -> bool:
        stmt = select(Timer.id).where(
            Timer.dedupe_key == key, Timer.payload["awaiting_ticket"].as_boolean().is_(True)
        )
        return await self.db.scalar(stmt) is not None

    async def clear_submission(self, key: str) -> None:
        await self.db.execute(
            update(Timer)
            .where(Timer.dedupe_key == key, Timer.payload["awaiting_ticket"].as_boolean().is_(True))
            .values(status=TimerStatus.CANCELLED.value, dedupe_key=None)
        )

    async def attach_ticket(self, key: str, payload: dict[str, Any], due_at: datetime) -> bool:
        stmt = (
            update(Timer)
            .where(
                Timer.dedupe_key == key,
                Timer.payload["awaiting_ticket"].as_boolean().is_(True),
                Timer.status.in_([TimerStatus.PENDING.value, TimerStatus.PARKED.value]),
            )
            .values(
                payload=payload,
                status=TimerStatus.PENDING.value,
                attempts=0,
                last_error=None,
                due_at=due_at,
            )
            .returning(Timer.id)
        )
        return await self.db.scalar(stmt) is not None

    async def has_scheduled(self, keys: list[str]) -> bool:
        """Include fired timers so redelivered work cannot replace an existing step."""
        stmt = select(Timer.id).where(Timer.dedupe_key.in_(keys)).limit(1)
        return (await self.db.scalar(stmt)) is not None

    async def schedule(
        self,
        *,
        tenant_id: uuid.UUID,
        kind: str,
        subject_type: str,
        subject_id: uuid.UUID,
        due_at: datetime,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        rearm: bool = False,
    ) -> Timer:
        """Schedule a timer. With a dedupe key, re-scheduling moves the pending timer instead of
        creating a second one; `rearm` also brings back a cancelled one (a reopened invoice gets
        its reminders back). Fired timers stay fired."""
        if dedupe_key is not None:
            stmt = select(Timer).where(Timer.dedupe_key == dedupe_key)
            existing = (await self.db.execute(stmt)).scalar_one_or_none()
            if existing is not None:
                revive = rearm and existing.status == TimerStatus.CANCELLED.value
                if existing.status == TimerStatus.PENDING.value or revive:
                    existing.status = TimerStatus.PENDING.value
                    existing.due_at = due_at
                    existing.payload = payload or {}
                    await self.db.flush()
                return existing
        return await self.add(
            Timer(
                tenant_id=tenant_id,
                kind=kind,
                subject_type=subject_type,
                subject_id=subject_id,
                due_at=due_at,
                payload=payload or {},
                dedupe_key=dedupe_key,
            )
        )

    async def cancel_for_subject(self, subject_type: str, subject_id: uuid.UUID) -> int:
        stmt = (
            update(Timer)
            .where(
                Timer.subject_type == subject_type,
                Timer.subject_id == subject_id,
                Timer.status == TimerStatus.PENDING.value,
            )
            .values(status=TimerStatus.CANCELLED.value)
            .returning(Timer.id)
        )
        return len((await self.db.execute(stmt)).all())

    async def claim_due(
        self, *, now: datetime, limit: int, kinds: Sequence[str] | None = None
    ) -> list[Timer]:
        stmt = select(Timer).where(Timer.status == TimerStatus.PENDING.value, Timer.due_at <= now)
        # --- #714 platform holds (ADR 0704): a held workspace's timers wait for release, except
        # data-rights timers (a declined sign-up is deleted, and its retention purges run).
        stmt = stmt.where(
            Timer.kind.in_(sorted(HOLD_EXEMPT_TIMER_KINDS)) | ~_tenant_held(Timer.tenant_id)
        )
        if kinds is not None:
            stmt = stmt.where(Timer.kind.in_(list(kinds)))
        stmt = stmt.order_by(Timer.due_at, Timer.id).limit(limit).with_for_update(skip_locked=True)
        return list((await self.db.execute(stmt)).scalars())

    async def record_failure(
        self, timer_id: uuid.UUID, *, error: str, retry_at: datetime, max_attempts: int
    ) -> tuple[int, str]:
        """Count a failed handler run: retry at `retry_at`, or park the timer after
        `max_attempts` failures in a row (ADR 0042). Returns (attempts, status). A plain UPDATE:
        the handler's savepoint was rolled back, so the ORM row may be stale."""
        attempts = Timer.attempts + 1
        stmt = (
            update(Timer)
            .where(Timer.id == timer_id, Timer.status == TimerStatus.PENDING.value)
            .values(
                attempts=attempts,
                last_error=error[:500],
                due_at=retry_at,
                status=case(
                    (attempts >= max_attempts, TimerStatus.PARKED.value),
                    else_=TimerStatus.PENDING.value,
                ),
            )
            .returning(Timer.attempts, Timer.status)
            .execution_options(synchronize_session=False)
        )
        row = (await self.db.execute(stmt)).one_or_none()
        return (int(row[0]), str(row[1])) if row is not None else (0, TimerStatus.PENDING.value)

    async def parked(self, *, limit: int = 100) -> list[Timer]:
        stmt = (
            select(Timer)
            .where(Timer.status == TimerStatus.PARKED.value)
            .order_by(Timer.updated_at.desc(), Timer.id)
            .limit(limit)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def release(self, timer_id: uuid.UUID, *, now: datetime) -> bool:
        """A person un-parks a timer: it runs again on the next scan with fresh attempts."""
        stmt = (
            update(Timer)
            .where(Timer.id == timer_id, Timer.status == TimerStatus.PARKED.value)
            .values(status=TimerStatus.PENDING.value, attempts=0, due_at=now)
            .returning(Timer.id)
            .execution_options(synchronize_session=False)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def mark_fired(self, timer: Timer, *, now: datetime) -> None:
        timer.status = TimerStatus.FIRED.value
        timer.fired_at = now
        await self.db.flush()

    async def pending_for_subject(self, subject_type: str, subject_id: uuid.UUID) -> list[Timer]:
        stmt = (
            select(Timer)
            .where(
                Timer.subject_type == subject_type,
                Timer.subject_id == subject_id,
                Timer.status == TimerStatus.PENDING.value,
            )
            .order_by(Timer.due_at)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def tenants_with_due(self, *, now: datetime, max_tenants: int) -> list[uuid.UUID]:
        rows = await self.db.execute(
            text("SELECT due_timer_tenants(:at, :n)"), {"at": now, "n": max_tenants}
        )
        return [r[0] for r in rows]


class IdempotencyRepository(BaseRepository[IdempotencyRecord]):
    model = IdempotencyRecord

    async def lock_key(self, tenant_id: uuid.UUID, key: str) -> None:
        """Serialize retries until the first transaction commits its response."""
        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"idempotency:{tenant_id}:{key}"},
        )

    async def find_live(self, key: str, *, now: datetime) -> IdempotencyRecord | None:
        stmt = select(IdempotencyRecord).where(
            IdempotencyRecord.key == key, IdempotencyRecord.expires_at > now
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def purge_expired(self, *, now: datetime) -> int:
        stmt = (
            delete(IdempotencyRecord)
            .where(IdempotencyRecord.expires_at <= now)
            .returning(IdempotencyRecord.id)
        )
        return len((await self.db.execute(stmt)).all())

    async def count(self) -> int:
        return (await self.db.execute(select(func.count(IdempotencyRecord.id)))).scalar_one()
