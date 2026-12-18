"""Operators manage watched regulator pages (`/ops/v1/reg-sources`, #169, ADR 0269).

Writes run in the platform workspace's transaction together with their `ops_audit` row and the
source's check timer (`regwatch.check`), so all commit or roll back together. A new active source
is checked at once; a change of URL or interval, or reactivation, re-arms the timer; a
deactivated source has none. Every URL passes the outbound URL guard when saved (and again, with
DNS, when fetched).
"""

from __future__ import annotations

import uuid
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from typing import Any

from app.core import clock
from app.core.copy.regwatch import REG_SOURCES
from app.core.exceptions import ConflictError, NotFoundError, UnprocessableError
from app.core.http import ensure_version
from app.core.logging import get_logger
from app.core.platform_ops_constants import OpsAuditAction, OpsAuditTarget, RegSourceStatus
from app.core.url_guard import UnsafeUrlError, check_outbound_url
from app.db.session import DbSession, SessionMaker, tenant_session
from app.repositories.platform_ops import (
    DuplicateRegSourceError,
    PlatformOpsRepository,
    RegWatchRepository,
    new_reg_source,
)
from app.repositories.reliability import TimerRepository
from app.schemas.platform_ops import Operator
from app.schemas.regwatch import (
    RegChangeRead,
    RegSourceCreate,
    RegSourceRead,
    RegSourceUpdate,
    schedule_text,
)
from app.services.platform_ops_service import PlatformOpsService
from app.services.regwatch import CHECK_TIMER, COLLECT_TIMER, SNAPSHOT_SUBJECT, SOURCE_SUBJECT
from app.services.regwatch.targets import known_pack

log = get_logger("regwatch")

LIST_DEFAULT, LIST_MAX = 200, 500
_FIELDS = ("pack", "regulator", "url", "kind", "fetch_interval_hours", "active")


def not_found() -> NotFoundError:
    return NotFoundError(REG_SOURCES["not_found"], details={"code": "reg_source_not_found"})


def source_read(row: Any) -> RegSourceRead:
    """`row` is a `reg_sources` row (any object with its attributes)."""
    return RegSourceRead.model_validate(
        {
            **{f: getattr(row, f) for f in RegSourceRead.model_fields if f != "schedule"},
            "schedule": schedule_text(row.fetch_interval_hours),
        }
    )


def _check_url(url: str) -> str:
    try:
        return check_outbound_url(url)
    except UnsafeUrlError as exc:
        raise UnprocessableError(
            REG_SOURCES["url_unsafe"], details={"code": "reg_source_url_unsafe", "reason": exc.code}
        ) from exc


def _check_pack(code: str) -> None:
    if known_pack(code) is None:
        raise UnprocessableError(
            REG_SOURCES["unknown_pack"].format(pack=code),
            details={"code": "unknown_pack", "pack": code},
        )


def check_dedupe_key(source_id: uuid.UUID, due_at: datetime) -> str:
    return f"{CHECK_TIMER}:{source_id}:{due_at.isoformat()}"


async def arm_check(
    timers: TimerRepository, tenant_id: uuid.UUID, source_id: uuid.UUID, due_at: datetime
) -> None:
    """The source's next check (one timer per slot: a fired slot stays fired)."""
    await timers.schedule(
        tenant_id=tenant_id,
        kind=CHECK_TIMER,
        subject_type=SOURCE_SUBJECT,
        subject_id=source_id,
        due_at=due_at,
        dedupe_key=check_dedupe_key(source_id, due_at),
    )


class RegSourceService:
    """`/ops/v1` regulatory sources, one instance per request."""

    def __init__(self, sessions: SessionMaker, operator: Operator) -> None:
        self._sessions = sessions
        self._operator = operator
        self._ctx = PlatformOpsService.platform_context(operator.request_id)

    def _session(self) -> AbstractAsyncContextManager[DbSession]:
        return tenant_session(self._ctx, self._sessions)

    async def list_sources(
        self, *, pack: str | None = None, limit: int = LIST_DEFAULT
    ) -> list[RegSourceRead]:
        async with self._session() as db:
            rows = await RegWatchRepository(db).list_sources(
                limit=min(max(limit, 1), LIST_MAX), pack=pack.strip().upper() if pack else None
            )
            return [source_read(r) for r in rows]

    async def get(self, source_id: uuid.UUID) -> RegSourceRead:
        async with self._session() as db:
            row = await RegWatchRepository(db).get_source(source_id)
            if row is None:
                raise not_found()
            return source_read(row)

    async def create(self, body: RegSourceCreate) -> RegSourceRead:
        _check_pack(body.pack)
        url = _check_url(body.url)
        now = clock.now()
        async with self._session() as db:
            repo = RegWatchRepository(db)
            try:
                row = await repo.add_source(
                    new_reg_source(
                        pack=body.pack,
                        regulator=body.regulator,
                        url=url,
                        kind=body.kind.value,
                        fetch_interval_hours=body.fetch_interval_hours,
                        status=RegSourceStatus.OK.value,
                        active=body.active,
                        created_by=self._operator.user_id,
                    )
                )
            except DuplicateRegSourceError as exc:
                raise self._duplicate() from exc
            read = source_read(row)
            if read.active:
                await arm_check(TimerRepository(db), self._ctx.tenant_id, read.id, now)
            await self._audit(db, OpsAuditAction.REG_SOURCE_CREATED, read, {"after": _state(read)})
            log.info("reg_source_created", source_id=str(read.id), pack=read.pack)
            return read

    async def update(
        self, source_id: uuid.UUID, body: RegSourceUpdate, *, expected_version: int
    ) -> RegSourceRead:
        changes = body.model_dump(exclude_unset=True, exclude_none=True)
        if not changes:
            raise UnprocessableError(REG_SOURCES["empty_patch"], details={"code": "empty_patch"})
        if "pack" in changes:
            _check_pack(changes["pack"])
        if "url" in changes:
            changes["url"] = _check_url(changes["url"])
        if "kind" in changes:
            changes["kind"] = changes["kind"].value
        async with self._session() as db:
            repo = RegWatchRepository(db)
            row = await repo.get_source(source_id, lock=True)
            if row is None:
                raise not_found()
            ensure_version(expected_version, row.version)
            before = source_read(row)
            for field, value in changes.items():
                setattr(row, field, value)
            row.version = row.version + 1
            try:
                await repo.flush_source()
            except DuplicateRegSourceError as exc:
                raise self._duplicate() from exc
            await repo.refresh(row)
            after = source_read(row)
            await self._rearm(db, before, after)
            await self._audit(
                db,
                OpsAuditAction.REG_SOURCE_UPDATED,
                after,
                {"before": _state(before), "after": _state(after)},
            )
            log.info("reg_source_updated", source_id=str(source_id), fields=sorted(changes))
            return after

    async def _rearm(self, db: DbSession, before: RegSourceRead, after: RegSourceRead) -> None:
        moved = (
            before.url != after.url
            or before.fetch_interval_hours != after.fetch_interval_hours
            or before.active != after.active
        )
        if not moved:
            return
        timers = TimerRepository(db)
        await timers.cancel_for_subject(SOURCE_SUBJECT, after.id)
        if not after.active:
            return
        now = clock.now()
        due = now
        if before.url == after.url and after.last_checked_at is not None:
            due = max(now, after.last_checked_at + timedelta(hours=after.fetch_interval_hours))
        await arm_check(timers, self._ctx.tenant_id, after.id, due)

    async def list_changes(
        self,
        *,
        pack: str | None = None,
        source_id: uuid.UUID | None = None,
        limit: int = LIST_DEFAULT,
    ) -> list[RegChangeRead]:
        async with self._session() as db:
            repo = RegWatchRepository(db)
            rows = await repo.list_changes(
                limit=min(max(limit, 1), LIST_MAX),
                pack=pack.strip().upper() if pack else None,
                source_id=source_id,
            )
            ids = [snap.id for snap, _ in rows]
            counts = await repo.proposal_counts(ids)
            parked = await TimerRepository(db).parked_submission_stages(
                COLLECT_TIMER, SNAPSHOT_SUBJECT, ids
            )
            out = []
            for snap, src in rows:
                out.append(
                    RegChangeRead(
                        snapshot_id=snap.id,
                        source_id=src.id,
                        pack=src.pack,
                        regulator=src.regulator,
                        url=src.url,
                        fetched_at=snap.fetched_at,
                        content_hash=snap.content_hash,
                        content_type=snap.content_type,
                        size_bytes=snap.size_bytes,
                        previous_snapshot_id=snap.diff_from,
                        proposal_count=counts.get(snap.id, 0),
                        reconciliation_stage=parked.get(snap.id),
                    )
                )
            return out

    def _duplicate(self) -> ConflictError:
        return ConflictError(REG_SOURCES["duplicate"], details={"code": "reg_source_duplicate"})

    async def _audit(
        self, db: DbSession, action: str, read: RegSourceRead, details: dict[str, Any]
    ) -> None:
        await PlatformOpsService.audit(
            PlatformOpsRepository(db),
            actor=self._operator,
            action=action,
            target_type=OpsAuditTarget.REG_SOURCE,
            target_id=str(read.id),
            details=details,
        )


def _state(read: RegSourceRead) -> dict[str, Any]:
    return {f: read.model_dump(mode="json")[f] for f in _FIELDS}
