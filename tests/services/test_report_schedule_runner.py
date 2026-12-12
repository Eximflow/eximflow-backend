"""Report schedule runs (#281), the pure parts: missed slots are skipped, the file name's date
is the cadence's local date, and arming dedupes per slot; plus the runner's failure paths
(#1027) against fakes. No database."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import clock
from app.core.exceptions import NotFoundError, PermissionDeniedError
from app.models.report_schedule import ReportSchedule, ReportScheduleRun
from app.services import report_schedule_runner as runner_module
from app.services.report_schedule_cadence import parse_cadence
from app.services.report_schedule_runner import (
    TIMER_KIND,
    ReportScheduleRunner,
    arm_schedule,
    file_name,
    next_slot,
)

DAILY_KOLKATA = {"frequency": "daily", "time": "09:00", "timezone": "Asia/Kolkata"}


def test_next_slot_skips_missed() -> None:
    cadence = parse_cadence(DAILY_KOLKATA)
    slot = datetime(2026, 12, 5, 3, 30, tzinfo=UTC)
    # On time: the next day's slot.
    assert next_slot(cadence, slot, slot) == datetime(2026, 12, 6, 3, 30, tzinfo=UTC)
    # Worker down three days: the 12-05 slot fires on 12-08 05:00Z; 12-06..12-08 are skipped.
    late = datetime(2026, 12, 8, 5, 0, tzinfo=UTC)
    assert next_slot(cadence, slot, late) == datetime(2026, 12, 9, 3, 30, tzinfo=UTC)


def test_file_name_uses_cadence_timezone() -> None:
    kolkata = parse_cadence(DAILY_KOLKATA)
    utc = parse_cadence({**DAILY_KOLKATA, "timezone": "UTC"})
    # 20:00Z on 12-02 is already 12-03 in Kolkata.
    at = datetime(2026, 12, 2, 20, 0, tzinfo=UTC)
    assert file_name("receivables-ageing", ".xlsx", kolkata, at) == (
        "receivables-ageing-2026-12-03.xlsx"
    )
    assert file_name("order_book", ".csv", utc, at) == "order-book-2026-12-02.csv"


class FakeTimers:
    def __init__(self) -> None:
        self.cancelled: list[tuple[str, uuid.UUID]] = []
        self.scheduled: list[dict[str, Any]] = []

    async def cancel_for_subject(self, subject_type: str, subject_id: uuid.UUID) -> int:
        self.cancelled.append((subject_type, subject_id))
        return 1

    async def schedule(self, **kw: Any) -> object:
        self.scheduled.append(kw)
        return object()


def _schedule(next_run_at: datetime | None) -> ReportSchedule:
    return ReportSchedule(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), cadence=DAILY_KOLKATA, next_run_at=next_run_at
    )


@pytest.mark.asyncio
async def test_arm_schedule_dedupe_key() -> None:
    slot = datetime(2026, 12, 4, 3, 30, tzinfo=UTC)
    schedule = _schedule(slot)
    timers = FakeTimers()
    await arm_schedule(timers, schedule, cancel_others=True)
    assert timers.cancelled == [("report_schedule", schedule.id)]
    [armed] = timers.scheduled
    assert armed == {
        "tenant_id": schedule.tenant_id,
        "kind": TIMER_KIND,
        "subject_type": "report_schedule",
        "subject_id": schedule.id,
        "due_at": slot,
        "payload": {"schedule_id": str(schedule.id), "scheduled_for": slot.isoformat()},
        "dedupe_key": f"report_schedule.run:{schedule.id}:{slot.isoformat()}",
        "rearm": True,
    }
    # The handler never cancels the timer that is firing.
    handler = FakeTimers()
    await arm_schedule(handler, schedule, cancel_others=False)
    assert handler.cancelled == []
    assert len(handler.scheduled) == 1
    # No next run (paused, archived, pending approval): cancelled, nothing armed.
    idle = FakeTimers()
    await arm_schedule(idle, _schedule(None), cancel_others=True)
    assert len(idle.cancelled) == 1
    assert idle.scheduled == []


# ------------------------------------------------------------- the runner, against fakes


class FakeSchedules:
    def __init__(self, schedule: ReportSchedule) -> None:
        self.schedule = schedule
        self.runs: list[ReportScheduleRun] = []
        self.fail_flush = 0

    async def get(self, _id: uuid.UUID, *, lock: bool = False) -> ReportSchedule:
        return self.schedule

    async def run_for_slot(self, *_a: Any) -> None:
        return None

    async def add_run(self, run: ReportScheduleRun) -> ReportScheduleRun:
        self.runs.append(run)
        return run

    async def flush(self) -> None:
        if self.fail_flush:
            self.fail_flush -= 1
            raise RuntimeError("database went away")

    async def active_members_by_ids(self, _ids: Any) -> dict[Any, Any]:
        return {}

    async def recent_scheduled_statuses(
        self, *_a: object, **_k: object
    ) -> list[tuple[str, str | None]]:
        return []


class Sink:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def record(self, *_a: Any, **kw: Any) -> None:
        self.calls.append(kw)

    async def append(self, *_a: Any, **kw: Any) -> None:
        self.calls.append(kw)

    async def enqueue(self, **kw: Any) -> None:
        self.calls.append(kw)


class FakeUow:
    def __init__(self, schedules: FakeSchedules) -> None:
        self.timers = FakeTimers()
        self.savepoints = 0
        self.rolled_back = 0
        self.sink = Sink()
        self._schedules = schedules

    def repo(self, cls: type) -> Any:
        return self._schedules if cls.__name__ == "ReportScheduleRepository" else self.sink

    @contextlib.asynccontextmanager
    async def savepoint(self) -> AsyncIterator[None]:
        self.savepoints += 1
        kept = len(self._schedules.runs)
        try:
            yield
        except BaseException:
            self.rolled_back += 1
            del self._schedules.runs[kept:]  # the rollback takes the rows back
            raise


def _runner(schedule: ReportSchedule, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, FakeUow]:
    schedules = FakeSchedules(schedule)
    uow = FakeUow(schedules)
    monkeypatch.setattr(runner_module, "run_read", lambda run: run)
    runner = ReportScheduleRunner(
        SimpleNamespace(),  # type: ignore[arg-type]
        uow,  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        lambda: SimpleNamespace(),  # type: ignore[arg-type,return-value]
        SimpleNamespace(max_rows=1000),  # type: ignore[arg-type]
    )
    return runner, uow


def _live(cadence: dict[str, str], slot: datetime) -> ReportSchedule:
    return ReportSchedule(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        created_by=uuid.uuid4(),
        cadence=cadence,
        next_run_at=slot,
        status="active",
        version=3,
        recipients=[],
        target={"kind": "report", "report_key": "order_book"},
        format="csv",
        skip_if_empty=False,
    )


def _prepare_raises(monkeypatch: pytest.MonkeyPatch, runner: Any, exc: Exception) -> None:
    class FakeService:
        def __init__(self, *_a: Any, **_k: Any) -> None: ...

        async def prepare(self, *_a: Any, **_k: Any) -> None:
            raise exc

    async def policy(_schedule: ReportSchedule) -> Any:
        return SimpleNamespace(permissions=set())

    monkeypatch.setattr(runner_module, "ReportService", FakeService)
    monkeypatch.setattr(runner, "_creator_policy", policy)


SLOT = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
DAILY_UTC = {"frequency": "daily", "time": "09:00", "timezone": "UTC"}


@pytest.mark.asyncio
async def test_prepare_permission_denied_pauses_for_creator_no_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = _live(DAILY_UTC, SLOT)
    runner, uow = _runner(schedule, monkeypatch)
    _prepare_raises(monkeypatch, runner, PermissionDeniedError("no"))
    with clock.frozen_at(SLOT):
        await runner.run_slot(schedule.id, SLOT, attempts=0)
    [run] = runner._schedules.runs
    assert (run.status, run.error) == ("failed", "creator_no_access")
    assert schedule.status == "paused"
    assert schedule.next_run_at is None
    assert schedule.version == 4
    assert uow.timers.scheduled == []  # paused: nothing to arm


@pytest.mark.asyncio
async def test_prepare_not_found_is_report_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    schedule = _live(DAILY_UTC, SLOT)
    runner, uow = _runner(schedule, monkeypatch)
    _prepare_raises(monkeypatch, runner, NotFoundError("gone"))
    with clock.frozen_at(SLOT):
        await runner.run_slot(schedule.id, SLOT, attempts=0)
    [run] = runner._schedules.runs
    assert (run.status, run.error) == ("failed", "report_unavailable")
    assert schedule.status == "active"
    assert schedule.next_run_at == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert len(uow.timers.scheduled) == 1


@pytest.mark.asyncio
async def test_finish_failing_records_render_failed_and_advances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = _live(DAILY_UTC, SLOT)
    runner, uow = _runner(schedule, monkeypatch)
    _prepare_raises(monkeypatch, runner, PermissionDeniedError("no"))
    runner._schedules.fail_flush = 1  # `_finish` fails; the minimal record's flush works
    with clock.frozen_at(SLOT):
        await runner.run_slot(schedule.id, SLOT, attempts=2)
    [run] = runner._schedules.runs
    assert (run.status, run.error, run.recipient_count, run.file_name) == (
        "failed",
        "render_failed",
        0,
        None,
    )
    assert uow.rolled_back == 2  # the refused produce, then the failed finish
    # Put back from the failed `_finish` (it had paused the schedule), then advanced one slot.
    assert schedule.status == "active"
    assert schedule.version == 3
    assert schedule.next_run_at == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert schedule.last_run_status == "failed"
    [armed] = uow.timers.scheduled
    assert armed["due_at"] == schedule.next_run_at
    assert uow.sink.calls == []  # no email, no audit from the minimal record


@pytest.mark.asyncio
async def test_finish_failing_on_the_first_attempt_propagates_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = _live(DAILY_UTC, SLOT)
    runner, _ = _runner(schedule, monkeypatch)
    _prepare_raises(monkeypatch, runner, NotFoundError("gone"))
    runner._schedules.fail_flush = 1
    with clock.frozen_at(SLOT), pytest.raises(RuntimeError):
        await runner.run_slot(schedule.id, SLOT, attempts=0)
    assert schedule.next_run_at == SLOT or schedule.next_run_at is not None


@pytest.mark.asyncio
async def test_slot_and_file_name_across_london_spring_forward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cadence = {"frequency": "daily", "time": "09:00", "timezone": "Europe/London"}
    slot = datetime(2027, 3, 27, 9, 0, tzinfo=UTC)  # 09:00 GMT, the day before clocks go forward
    schedule = _live(cadence, slot)
    runner, uow = _runner(schedule, monkeypatch)
    _prepare_raises(monkeypatch, runner, NotFoundError("gone"))
    with clock.frozen_at(slot):
        await runner.run_slot(schedule.id, slot, attempts=0)
    # 09:00 BST on 03-28 is 08:00Z.
    assert schedule.next_run_at == datetime(2027, 3, 28, 8, 0, tzinfo=UTC)
    assert uow.timers.scheduled[0]["due_at"] == schedule.next_run_at
    # 23:30Z on 03-28 is 00:30 BST on 03-29: the file carries London's date.
    at = datetime(2027, 3, 28, 23, 30, tzinfo=UTC)
    assert (
        file_name("order_book", ".csv", parse_cadence(cadence), at) == "order-book-2027-03-29.csv"
    )
