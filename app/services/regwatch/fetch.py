"""Fetch a watched page and detect a change, deterministically (#169, ADR 0269).

Runs with AI on or off. A fetch the `WebFetcher` refuses (robots, size, time, SSRF, content type)
marks the source `blocked_by_terms` (robots) or `failing`, and nothing is stored. A fetched page
whose SHA-256 or normalised text equals the last stored copy's only updates `last_checked_at`
(markup-only changes are not changes). The first copy is the
baseline (`changed` false). A different copy is stored in object storage (key by hash, so a
redelivered task writes the same object) and recorded as a `reg_snapshots` row with
`changed = true` and `diff_from` the previous copy: the "source changed" item a person sees in
`GET /ops/v1/reg-changes`. Only then, and only with AI on, `RegWatchAI.start` runs. Every check
arms the source's next one.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from app.clients.storage.base import ObjectStorage
from app.clients.web_fetch.base import FetchRefusal, WebFetcher, WebFetchError
from app.clients.web_fetch.text import page_text
from app.core import clock
from app.core.logging import get_logger
from app.core.platform_ops_constants import RegSourceStatus
from app.db.session import DbSession, SessionMaker, tenant_session
from app.repositories.platform_ops import RegWatchRepository, new_reg_snapshot
from app.repositories.reliability import TimerRepository
from app.services.platform_ops_service import PlatformOpsService
from app.services.regwatch.diff import content_hash, same_text
from app.services.regwatch.extract import RegWatchAI, kind_of, snapshot_key
from app.services.regwatch.sources import arm_check

log = get_logger("regwatch")


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    """`skipped` (no such active source), `refused`, `unchanged`, `baseline` or `changed`."""

    status: str
    snapshot_id: uuid.UUID | None = None
    refusal: FetchRefusal | None = None
    ai: str | None = None


class RegWatchChecker:
    def __init__(
        self,
        sessions: SessionMaker,
        fetcher: WebFetcher,
        storage: ObjectStorage,
        ai: RegWatchAI | None = None,
    ) -> None:
        self._sessions = sessions
        self._fetcher = fetcher
        self._storage = storage
        self._ai = ai
        self._ctx = PlatformOpsService.platform_context()

    async def check(self, source_id: uuid.UUID) -> CheckOutcome:
        async with tenant_session(self._ctx, self._sessions) as db:
            source = await RegWatchRepository(db).get_source(source_id)
            if source is None or not source.active:
                return CheckOutcome("skipped")
            url = source.url
        try:
            page = await self._fetcher.fetch(url)
        except WebFetchError as exc:
            await self._refused(source_id, exc)
            return CheckOutcome("refused", refusal=exc.code)
        digest = content_hash(page.body)
        key = snapshot_key(source_id, digest)
        now = clock.now()
        async with tenant_session(self._ctx, self._sessions) as db:
            repo = RegWatchRepository(db)
            source = await repo.get_source(source_id, lock=True)
            if source is None or not source.active:
                return CheckOutcome("skipped")
            last = await repo.latest_snapshot(source_id)
            source.status = RegSourceStatus.OK.value
            source.robots_ok = True
            source.last_checked_at = now
            await self._arm_next(db, source_id, source.fetch_interval_hours)
            if last is not None and last.content_hash == digest:
                return CheckOutcome("unchanged", snapshot_id=last.id)
            if last is not None:
                # Same text in different markup (session tokens, ads, layout): not a change.
                before = await self._storage.get(self._ctx, last.object_key)
                text = page_text(page.kind, page.body, page.charset)
                if same_text(page_text(kind_of(last.content_type), before, page.charset), text):
                    log.info("regwatch_markup_only", source_id=str(source_id))
                    return CheckOutcome("unchanged", snapshot_id=last.id)
            await self._storage.put(self._ctx, key, page.body, page.content_type)
            snap = await repo.add_snapshot(
                new_reg_snapshot(
                    source_id=source_id,
                    fetched_at=page.fetched_at,
                    content_hash=digest,
                    object_key=key,
                    content_type=page.content_type,
                    size_bytes=len(page.body),
                    diff_from=last.id if last is not None else None,
                    changed=last is not None,
                )
            )
            if last is not None:
                source.last_change_at = now
            snapshot_id = snap.id
        if last is None:
            log.info("regwatch_baseline", source_id=str(source_id))
            return CheckOutcome("baseline", snapshot_id=snapshot_id)
        log.info("regwatch_source_changed", source_id=str(source_id), snapshot_id=str(snapshot_id))
        ai = await self._ai.start(snapshot_id) if self._ai is not None else "ai_off"
        return CheckOutcome("changed", snapshot_id=snapshot_id, ai=ai)

    async def _refused(self, source_id: uuid.UUID, exc: WebFetchError) -> None:
        log.warning(
            "regwatch_fetch_refused",
            source_id=str(source_id),
            code=exc.code.value,
            status=exc.status,
        )
        async with tenant_session(self._ctx, self._sessions) as db:
            source = await RegWatchRepository(db).get_source(source_id, lock=True)
            if source is None:
                return
            robots = exc.code is FetchRefusal.ROBOTS_DISALLOWED
            source.status = (
                RegSourceStatus.BLOCKED_BY_TERMS.value if robots else RegSourceStatus.FAILING.value
            )
            if robots:
                source.robots_ok = False
            source.last_checked_at = clock.now()
            if source.active:
                await self._arm_next(db, source_id, source.fetch_interval_hours)

    async def _arm_next(self, db: DbSession, source_id: uuid.UUID, hours: int) -> None:
        await arm_check(
            TimerRepository(db),
            self._ctx.tenant_id,
            source_id,
            clock.now() + timedelta(hours=hours),
        )
