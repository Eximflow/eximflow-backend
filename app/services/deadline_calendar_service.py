"""Deadlines calendar (CAL-01): every dated deadline of the workspace in a time range, read from
the existing tables (cut-offs, ETD/ETA, LC dates, realisation, invoices, certificates, tasks).
Read-only. Money kinds need `finance:read`; everything else `trade:read`."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.core import copy
from app.core.exceptions import UnprocessableError
from app.core.permissions import Permission
from app.core.subjects import SubjectType
from app.repositories.deadline_calendar import CUTOFFS, DeadlineRow
from app.schemas.deadline_calendar import (
    FINANCE_KINDS,
    MAX_RANGE_DAYS,
    CalendarEvent,
    CalendarEventKind,
    CalendarRange,
)
from app.services.subject_access import SubjectAccess


class DeadlineSource(Protocol):
    async def deadlines(
        self,
        *,
        start: datetime,
        end: datetime,
        kinds: Collection[str],
        task_record_types: Sequence[str],
    ) -> list[DeadlineRow]: ...


def _aware(value: datetime) -> datetime:
    """Naive values are UTC; an offset the caller sent is kept (it decides which day is theirs)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _zone_or_none(name: str | None) -> str | None:
    """A port's zone as stored, or None when it isn't a zone the server knows."""
    if not name:
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return name


class DeadlineCalendarService:
    def __init__(self, source: DeadlineSource, access: SubjectAccess) -> None:
        self._source = source
        self._access = access

    async def list(
        self,
        start: datetime,
        end: datetime,
        kinds: Collection[CalendarEventKind] | None = None,
    ) -> CalendarRange:
        start, end = _aware(start), _aware(end)
        if end <= start:
            raise UnprocessableError(
                copy.CALENDAR["calendar_range_invalid"], details={"code": "calendar_range_invalid"}
            )
        if end - start > timedelta(days=MAX_RANGE_DAYS):
            raise UnprocessableError(
                copy.CALENDAR["calendar_range_too_long"].format(days=MAX_RANGE_DAYS),
                details={"code": "calendar_range_too_long"},
            )
        permissions = self._access.permissions
        wanted = set(kinds) if kinds else set(CalendarEventKind)
        if Permission.FINANCE_READ not in permissions:
            wanted -= FINANCE_KINDS
        # `licence_expiry` has no source yet (duty-relief and export licences): accepted, empty.
        wanted.discard(CalendarEventKind.LICENCE_EXPIRY)
        task_types = (
            [t.value for t in self._access.readable()]
            if CalendarEventKind.TASK_DUE in wanted
            else []
        )
        rows = await self._source.deadlines(
            start=start,
            end=end,
            kinds=[k.value for k in wanted],
            task_record_types=task_types,
        )
        documents = await self._document_task_refs(rows)
        events: list[CalendarEvent] = []
        for row in rows:
            if row.kind == CalendarEventKind.TASK_DUE.value:
                ref = row.ref if row.ref is not None else documents.get(row.on_id)
                if ref is None:
                    continue  # the record it is on isn't readable by this caller
            elif row.kind == CalendarEventKind.GUARANTEE_EXPIRY.value:
                ref = row.ref or copy.BANK_GUARANTEES["label"]
            else:
                ref = row.ref or ""
            events.append(self._event(row, ref))
        events.sort(key=lambda e: (e.at, e.kind.value, e.id))
        return CalendarRange(items=events)

    async def _document_task_refs(self, rows: Sequence[DeadlineRow]) -> dict[uuid.UUID | None, str]:
        """References of the documents tasks are on: only those the caller may read (documents
        showing supplier costs can be hidden from a role), one lookup for all."""
        wanted = [
            (SubjectType.DOCUMENT, r.on_id)
            for r in rows
            if r.kind == CalendarEventKind.TASK_DUE.value
            and r.on_type == SubjectType.DOCUMENT.value
            and r.on_id is not None
        ]
        if not wanted:
            return {}
        visible = await self._access.visible(wanted)
        return {i: (s.ref or s.title or "") for (_, i), s in visible.items()}

    def _event(self, row: DeadlineRow, ref: str) -> CalendarEvent:
        kind = CalendarEventKind(row.kind)
        if kind is CalendarEventKind.CUTOFF:
            if row.sub not in CUTOFFS:  # pragma: no cover - the repository only emits these
                raise ValueError(f"unknown cut-off {row.sub!r}")
            label = copy.CALENDAR[f"cutoff_{row.sub}"]
        else:
            label = copy.CALENDAR[kind.value]
        parts = [kind.value, *([row.sub] if row.sub else []), str(row.record_id)]
        return CalendarEvent(
            id=":".join(parts),
            kind=kind,
            label=label,
            at=row.at,
            all_day=row.all_day,
            time_zone=_zone_or_none(row.time_zone),
            subject_type=row.subject_type,
            subject_id=row.subject_id,
            ref=ref,
            detail=row.detail,
            done=False,
        )
