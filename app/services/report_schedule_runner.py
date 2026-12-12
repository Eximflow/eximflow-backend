"""Report schedule runs (#281, RPT-15, ADR 0393 "Runs"): send on time and on demand.

Timing is a timer per slot (ADR 0022/0042), kind `report_schedule.run`, subject the schedule,
payload `{schedule_id, scheduled_for}`, deduped per slot. `arm_schedule` keeps exactly one pending
timer at the schedule's `next_run_at`; the schedule service calls it after every write that sets
`next_run_at`, and the handler arms the next slot after a run. A timer whose slot no longer equals
`next_run_at` (edited, paused, archived) or whose schedule isn't live and active does nothing:
checked under the schedule's row lock, with a partial unique index on the slot behind it.

A run renders the report (with its saved view's filters, grouping, sort and columns) with the
**creator's current access** through the report engine, stores the file under
`report-schedules/{run_id}`, and queues one `notification.email` per active member recipient with
the file attached (part 1: members only; outside recipients are recorded as `external_not_sent`).
A dashboard target (#892) renders one table per widget in one XLSX or PDF. Missed slots are skipped, not caught up. Runs are
system writes: they never bump the schedule's `version`.
"""

from __future__ import annotations

import builtins
import re
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final, Protocol

from app.clients.pdf.base import PdfRenderer
from app.clients.storage.base import ObjectStorage
from app.core import clock, copy
from app.core.access_policy import AccessPolicy
from app.core.constants import AuditAction, MembershipStatus
from app.core.copy.report_schedule_dashboards import REPORT_SCHEDULE_DASHBOARDS
from app.core.copy.report_schedule_runs import REPORT_SCHEDULE_RUNS
from app.core.diff import changes_between
from app.core.exceptions import NotFoundError, PermissionDeniedError, ValidationFailedError
from app.core.ids import new_id
from app.core.logging import get_logger
from app.core.record_constants import (
    NOTIFICATION_EMAIL_KIND,
    REPORT_SCHEDULE_RUN_EMAIL_SUBJECT,
    ExportFormat,
)
from app.core.report_constants import REPORT_EXPORT_BATCH, REPORT_PDF_MAX_ROWS
from app.core.tenancy import TenantContext
from app.models.report_schedule import (
    ReportSchedule,
    ReportScheduleRun,
    ScheduleRunStatus,
    ScheduleRunTrigger,
    ScheduleStatus,
)
from app.repositories.activity import AuditRepository, EventRepository
from app.repositories.dashboard import DashboardDefinitionRepository
from app.repositories.identity import TenantRepository
from app.repositories.membership import MembershipRepository
from app.repositories.platform_access import CustomRoleRepository
from app.repositories.reliability import OutboxRepository
from app.repositories.report_schedule import ReportScheduleRepository
from app.repositories.reports import ReportRepository
from app.repositories.unit_of_work import UnitOfWork
from app.repositories.view import SavedViewRepository
from app.schemas.report_schedules import ScheduleRunRead
from app.services.auth_service import membership_access
from app.services.export_service import ExportSettings
from app.services.record_support import jsonable
from app.services.report_schedule_cadence import Cadence, next_run, parse_cadence
from app.services.report_service import PreparedReport, ReportService
from app.services.reports.files import (
    DashboardFileBuilder,
    DashboardSection,
    ReportFileBuilder,
    ReportLayout,
)

if TYPE_CHECKING:
    from app.services.timer_handlers import TimerHandlerRegistry, TimerJob

log = get_logger("report_schedules")

TIMER_KIND = "report_schedule.run"
SUBJECT = "report_schedule"
STORAGE_PREFIX = "report-schedules/"

# --- #893 report schedule alerts and file clean-up
# Subject of the clean-up timer is the run, never the schedule: `arm_schedule` cancels every
# pending timer whose subject is the schedule, which would cancel the clean-up on every edit.
FILE_EXPIRE_KIND = "report_schedule.file_expire"
RUN_SUBJECT = "report_schedule_run"
FILE_KEEP_DAYS: Final = 30
FAILURES_BEFORE_ALERT: Final = 3
# --- end #893


class ScheduleRunError(StrEnum):
    """Why a run didn't (fully) send; stored on the run as a code the frontend words."""

    CREATOR_NO_ACCESS = "creator_no_access"
    SAVED_VIEW_UNAVAILABLE = "saved_view_unavailable"
    REPORT_UNAVAILABLE = "report_unavailable"
    TOO_MANY_ROWS = "too_many_rows"
    TARGET_NOT_SUPPORTED = "target_not_supported"
    EXTERNAL_NOT_SENT = "external_not_sent"
    RENDER_FAILED = "render_failed"
    DASHBOARD_UNAVAILABLE = "dashboard_unavailable"  # --- #892


# ---------------------------------------------------------------- pure helpers


def cadence_of(schedule: ReportSchedule) -> Cadence:
    return parse_cadence(schedule.cadence)


def next_slot(cadence: Cadence, scheduled_for: datetime, now: datetime) -> datetime:
    """The slot after a scheduled run: missed slots are skipped, not caught up."""
    return next_run(cadence, max(now, scheduled_for))


def slot_key(schedule_id: uuid.UUID, slot: datetime) -> str:
    return f"{TIMER_KIND}:{schedule_id}:{slot.astimezone(UTC).isoformat()}"


def file_name(report_key: str, extension: str, cadence: Cadence, now: datetime) -> str:
    """`receivables-ageing-2026-12-03.xlsx`: the date is today in the cadence's time zone."""
    local_date = now.astimezone(cadence.zone).date().isoformat()
    return f"{report_key.replace('_', '-')}-{local_date}{extension}"


# --- #892 dashboard file names
DASHBOARD_WIDGET_LIMIT = 20


def dashboard_slug(name: str) -> str:
    """`Monday review` -> `monday-review`: lower-case, runs of other characters become `-`."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-") or "dashboard"


def dashboard_file_name(name: str, extension: str, cadence: Cadence, now: datetime) -> str:
    """`dashboard-monday-review-2026-12-03.xlsx`: the date is today in the cadence's zone."""
    local_date = now.astimezone(cadence.zone).date().isoformat()
    return f"dashboard-{dashboard_slug(name)}-{local_date}{extension}"


# --- end #892


class ScheduleTimers(Protocol):
    """The parts of `TimerRepository` arming uses."""

    async def cancel_for_subject(self, subject_type: str, subject_id: uuid.UUID) -> int: ...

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
    ) -> object: ...


async def arm_schedule(
    timers: ScheduleTimers, schedule: ReportSchedule, *, cancel_others: bool
) -> None:
    """Keep exactly one pending `report_schedule.run` timer, due at `next_run_at` (none when it
    is null). `cancel_others` cancels the schedule's pending timers first (every write path); the
    timer handler passes False so the timer that is firing stays for the dispatcher to mark fired.
    Only `report_schedule.run` timers have a report schedule as their subject."""
    if cancel_others:
        await timers.cancel_for_subject(SUBJECT, schedule.id)
    slot = schedule.next_run_at
    if slot is None:
        return
    await timers.schedule(
        tenant_id=schedule.tenant_id,
        kind=TIMER_KIND,
        subject_type=SUBJECT,
        subject_id=schedule.id,
        due_at=slot,
        payload={"schedule_id": str(schedule.id), "scheduled_for": slot.isoformat()},
        dedupe_key=slot_key(schedule.id, slot),
        rearm=True,
    )


def run_read(run: ReportScheduleRun) -> ScheduleRunRead:
    return ScheduleRunRead.model_validate(run)


# ---------------------------------------------------------------- rendering


class _RefusedError(Exception):
    """The run can't go: its error code, and whether the schedule is paused for it."""

    def __init__(self, code: ScheduleRunError, *, pause: bool = False) -> None:
        super().__init__(code.value)
        self.code = code
        self.pause = pause


@dataclass(frozen=True)
class _File:
    rows: int
    file_name: str
    storage_key: str
    mime_type: str


@dataclass(frozen=True)
class _Outcome:
    status: ScheduleRunStatus
    rows: int | None = None
    file: _File | None = None
    error: ScheduleRunError | None = None
    pause: bool = False


def _layout(prep: PreparedReport, columns: builtins.list[Any], totals: Any) -> ReportLayout:
    """As the report export lays out a file (`export_service._layout`, copied: not imported)."""
    generated = clock.now().astimezone(prep.zone)
    return ReportLayout(
        title=prep.report.title,
        columns=columns,
        group=prep.request.group,
        base_currency=prep.base_currency,
        zone=prep.zone,
        about=prep.about(totals, generated=generated),
        notes=prep.notes(totals),
        meta_line=prep.meta_line(generated=generated),
    )


class ReportScheduleRunner:
    """Runs one schedule in the caller's transaction: the timer's (system actor) or the
    request's (the person pressing "Send now")."""

    def __init__(
        self,
        ctx: TenantContext,
        uow: UnitOfWork,
        storage: ObjectStorage,
        pdf: Callable[[], PdfRenderer],
        settings: ExportSettings,
    ) -> None:
        self._ctx = ctx
        self._uow = uow
        self._storage = storage
        self._pdf = pdf
        self._settings = settings
        self._schedules = uow.repo(ReportScheduleRepository)
        self._memberships = uow.repo(MembershipRepository)
        self._custom_roles = uow.repo(CustomRoleRepository)
        self._reports = uow.repo(ReportRepository)
        self._tenants = uow.repo(TenantRepository)
        self._views = uow.repo(SavedViewRepository)
        self._dashboards = uow.repo(DashboardDefinitionRepository)  # --- #892
        self._outbox = uow.repo(OutboxRepository)
        self._audit = uow.repo(AuditRepository)
        self._events = uow.repo(EventRepository)

    # ---------------------------------------------------------------- entry points

    async def run_slot(
        self, schedule_id: uuid.UUID, scheduled_for: datetime, *, attempts: int
    ) -> ScheduleRunRead | None:
        """The timer's run for one slot; None when the timer is stale or the slot already ran.
        On the first attempt an unexpected error propagates (the dispatcher retries with
        backoff); on a later one it is a `failed` run with `render_failed`."""
        schedule = await self._schedules.get(schedule_id, lock=True)
        if (
            schedule is None
            or schedule.archived_at is not None
            or schedule.status != ScheduleStatus.ACTIVE.value
            or schedule.next_run_at is None
            or schedule.next_run_at != scheduled_for
        ):
            return None
        if await self._schedules.run_for_slot(schedule.id, scheduled_for) is not None:
            return None
        return await self._execute(
            schedule, ScheduleRunTrigger.SCHEDULE, scheduled_for, reraise=attempts == 0
        )

    async def run_manual(self, schedule: ReportSchedule) -> ScheduleRunRead:
        """A person's "Send now" on a schedule the service already locked and checked. Never
        moves `next_run_at`."""
        return await self._execute(schedule, ScheduleRunTrigger.MANUAL, None, reraise=False)

    # ---------------------------------------------------------------- the run

    async def _execute(
        self,
        schedule: ReportSchedule,
        trigger: ScheduleRunTrigger,
        scheduled_for: datetime | None,
        *,
        reraise: bool,
    ) -> ScheduleRunRead:
        run_id = new_id()
        try:
            async with self._uow.savepoint():
                outcome = await self._produce(schedule, run_id)
        except _RefusedError as refused:
            outcome = _Outcome(ScheduleRunStatus.FAILED, error=refused.code, pause=refused.pause)
        except Exception:
            if reraise:
                raise
            log.exception(
                "report_schedule_run_failed", schedule_id=str(schedule.id), trigger=trigger.value
            )
            outcome = _Outcome(ScheduleRunStatus.FAILED, error=ScheduleRunError.RENDER_FAILED)
        snapshot = _schedule_state(schedule)
        try:
            async with self._uow.savepoint():
                return await self._finish(schedule, run_id, trigger, scheduled_for, outcome)
        except Exception:
            if reraise:
                raise
            # The savepoint took back anything `_finish` queued (no email goes out for a run
            # that is recorded as failed); the schedule object is put back before the retry.
            log.exception(
                "report_schedule_finish_failed", schedule_id=str(schedule.id), trigger=trigger.value
            )
            _restore_schedule_state(schedule, snapshot)
        return await self._finish_failed(schedule, run_id, trigger, scheduled_for)

    async def _finish_failed(
        self,
        schedule: ReportSchedule,
        run_id: uuid.UUID,
        trigger: ScheduleRunTrigger,
        scheduled_for: datetime | None,
    ) -> ScheduleRunRead:
        """The minimal record of a run whose `_finish` failed: a `render_failed` run row, the
        schedule's run fields and the next slot, so the timer is not left parked on the old one.
        No file, no email, no audit."""
        now = clock.now()
        run = await self._schedules.add_run(
            ReportScheduleRun(
                id=run_id,
                tenant_id=schedule.tenant_id,
                schedule_id=schedule.id,
                ran_at=now,
                status=ScheduleRunStatus.FAILED.value,
                recipient_count=0,
                row_count=None,
                file_name=None,
                error=ScheduleRunError.RENDER_FAILED.value,
                trigger=trigger.value,
                scheduled_for=scheduled_for,
            )
        )
        schedule.last_run_at = now
        schedule.last_run_status = ScheduleRunStatus.FAILED.value
        if trigger is ScheduleRunTrigger.SCHEDULE and scheduled_for is not None:
            schedule.next_run_at = next_slot(cadence_of(schedule), scheduled_for, now)
        await self._schedules.flush()
        if trigger is ScheduleRunTrigger.SCHEDULE:
            await arm_schedule(self._uow.timers, schedule, cancel_others=False)
        return run_read(run)

    async def _creator_policy(self, schedule: ReportSchedule) -> AccessPolicy:
        """The creator's access now (custom role included), not when they made the schedule."""
        member = await self._memberships.get_by_user(schedule.created_by)
        if member is None or member.status != MembershipStatus.ACTIVE.value:
            raise _RefusedError(ScheduleRunError.CREATOR_NO_ACCESS, pause=True)
        policy, _ = await membership_access(self._custom_roles, member)
        return policy

    async def _produce(self, schedule: ReportSchedule, run_id: uuid.UUID) -> _Outcome:
        """Render and store the file, or say why not."""
        target: Mapping[str, Any] = schedule.target
        if target.get("kind") == "dashboard":  # --- #892
            return await self._produce_dashboard(schedule, run_id)
        if target.get("kind") != "report":
            raise _RefusedError(ScheduleRunError.TARGET_NOT_SUPPORTED)
        policy = await self._creator_policy(schedule)
        filters: Mapping[str, object] = {}
        group_by: str | None = None
        sort: str | None = None
        columns: builtins.list[str] | None = None
        if target.get("saved_view_id"):
            view = await self._views.get_visible(
                uuid.UUID(str(target["saved_view_id"])), schedule.created_by
            )
            if view is None:
                raise _RefusedError(ScheduleRunError.SAVED_VIEW_UNAVAILABLE)
            filters, group_by, sort, columns = (
                view.filters or {},
                view.group_by,
                view.sort,
                (view.columns),
            )
        service = ReportService(
            self._ctx, policy.permissions, self._reports, self._tenants, policy=policy
        )
        report_key = str(target.get("report_key"))
        try:
            prep = await service.prepare(report_key, filters=filters, group_by=group_by, sort=sort)
        except PermissionDeniedError as exc:
            raise _RefusedError(ScheduleRunError.CREATOR_NO_ACCESS, pause=True) from exc
        except (NotFoundError, ValidationFailedError) as exc:
            raise _RefusedError(ScheduleRunError.REPORT_UNAVAILABLE) from exc
        # The creator's visibility decides the columns, never the recipient's (ADR 0393).
        shown = {c.key: c for c in prep.report.columns}
        chosen = [shown[k] for k in (columns or list(shown)) if k in shown] or list(shown.values())
        fmt = ExportFormat(schedule.format)
        limit = self._settings.max_rows
        if fmt is ExportFormat.PDF:
            limit = min(limit, REPORT_PDF_MAX_ROWS)
        rows = await service.count(prep)
        if rows > limit:
            raise _RefusedError(ScheduleRunError.TOO_MANY_ROWS)
        if rows == 0 and schedule.skip_if_empty:
            return _Outcome(ScheduleRunStatus.SKIPPED_EMPTY, rows=0)
        totals = await service.all_totals(prep)
        with tempfile.SpooledTemporaryFile(max_size=8 * 2**20) as spool:
            builder = ReportFileBuilder(
                fmt,
                _layout(prep, chosen, totals),
                spool,
                group_totals={g.key: g.aggregate for g in totals.groups},
                group_labels={
                    g.key: prep.group_label(g.label) or copy.REPORTS["none"] for g in totals.groups
                },
            )
            async for batch in service.stream(prep, batch=REPORT_EXPORT_BATCH, max_rows=limit):
                builder.add(batch)
            rendered = await builder.finish(
                totals.total, self._pdf() if fmt is ExportFormat.PDF else None
            )
        if builder.rows_written == 0 and schedule.skip_if_empty:
            return _Outcome(ScheduleRunStatus.SKIPPED_EMPTY, rows=0)
        key = f"{STORAGE_PREFIX}{run_id}{rendered.extension}"
        await self._storage.put(self._ctx, key, rendered.data, rendered.mime_type)
        name = file_name(report_key, rendered.extension, cadence_of(schedule), clock.now())
        return _Outcome(
            ScheduleRunStatus.SENT,
            rows=builder.rows_written,
            file=_File(builder.rows_written, name, key, rendered.mime_type),
        )

    # --- #892 dashboard targets
    async def _produce_dashboard(self, schedule: ReportSchedule, run_id: uuid.UUID) -> _Outcome:
        """One table per widget, each from its report with the widget's view, filters and
        grouping, for the creator's current access; widgets they can't open are listed, not
        sent."""
        policy = await self._creator_policy(schedule)
        dashboard = await self._dashboards.get_visible(
            uuid.UUID(str(schedule.target["dashboard_id"])), schedule.created_by
        )
        if dashboard is None or dashboard.archived_at is not None or not dashboard.widgets:
            raise _RefusedError(ScheduleRunError.DASHBOARD_UNAVAILABLE)
        service = ReportService(
            self._ctx, policy.permissions, self._reports, self._tenants, policy=policy
        )
        text = REPORT_SCHEDULE_DASHBOARDS
        left_out: builtins.list[tuple[str, str]] = []
        ready: builtins.list[tuple[str, PreparedReport, builtins.list[Any]]] = []
        for number, widget in enumerate(dashboard.widgets):
            label = str(widget.get("title") or _catalogue_title(str(widget.get("report_key"))))
            if number >= DASHBOARD_WIDGET_LIMIT:
                left_out.append((label, text["over_widget_limit"]))
                continue
            filters: dict[str, object] = {}
            group_by: str | None = None
            sort: str | None = None
            columns: builtins.list[str] | None = None
            if widget.get("saved_view_id"):
                view = await self._views.get_visible(
                    uuid.UUID(str(widget["saved_view_id"])), schedule.created_by
                )
                if view is None:
                    left_out.append((label, text["view_gone"]))
                    continue
                filters, group_by, sort, columns = (
                    dict(view.filters or {}),
                    view.group_by,
                    view.sort,
                    view.columns,
                )
            filters.update(widget.get("filters") or {})
            group_by = widget.get("group_by") or group_by
            try:
                prep = await service.prepare(
                    str(widget.get("report_key")), filters=filters, group_by=group_by, sort=sort
                )
            except PermissionDeniedError:
                left_out.append((label, text["hidden_for_owner"]))
                continue
            except (NotFoundError, ValidationFailedError):
                left_out.append((label, text["report_unavailable"]))
                continue
            shown = {c.key: c for c in prep.report.columns}
            chosen = [shown[k] for k in (columns or list(shown)) if k in shown] or list(
                shown.values()
            )
            ready.append((str(widget.get("title") or prep.report.title), prep, chosen))
        if not ready:
            raise _RefusedError(ScheduleRunError.DASHBOARD_UNAVAILABLE)
        fmt = ExportFormat(schedule.format)
        limit = self._settings.max_rows
        if fmt is ExportFormat.PDF:
            limit = min(limit, REPORT_PDF_MAX_ROWS)
        rows = sum([await service.count(prep) for _, prep, _ in ready])
        if rows > limit:
            raise _RefusedError(ScheduleRunError.TOO_MANY_ROWS)
        if rows == 0 and schedule.skip_if_empty:
            return _Outcome(ScheduleRunStatus.SKIPPED_EMPTY, rows=0)
        cadence = cadence_of(schedule)
        generated = clock.now().astimezone(cadence.zone).strftime("%Y-%m-%d %H:%M")
        with tempfile.SpooledTemporaryFile(max_size=8 * 2**20) as spool:
            builder = DashboardFileBuilder(
                fmt,
                spool,
                title=dashboard.name,
                about=[
                    (text["about_dashboard"], dashboard.name),
                    (text["about_generated"], generated),
                    (text["about_for"], schedule.name),
                ],
                not_included=left_out,
            )
            for title, prep, chosen in ready:
                totals = await service.all_totals(prep)
                section = builder.section(
                    DashboardSection(
                        title=title,
                        layout=_layout(prep, chosen, totals),
                        group_totals={g.key: g.aggregate for g in totals.groups},
                        group_labels={
                            g.key: prep.group_label(g.label) or copy.REPORTS["none"]
                            for g in totals.groups
                        },
                        total=totals.total,
                    )
                )
                async for batch in service.stream(
                    prep, batch=REPORT_EXPORT_BATCH, max_rows=limit - builder.rows_written
                ):
                    section.add(batch)
            rendered = await builder.finish(self._pdf() if fmt is ExportFormat.PDF else None)
            if builder.rows_written == 0 and schedule.skip_if_empty:
                return _Outcome(ScheduleRunStatus.SKIPPED_EMPTY, rows=0)
        key = f"{STORAGE_PREFIX}{run_id}{rendered.extension}"
        await self._storage.put(self._ctx, key, rendered.data, rendered.mime_type)
        name = dashboard_file_name(dashboard.name, rendered.extension, cadence, clock.now())
        return _Outcome(
            ScheduleRunStatus.SENT,
            rows=builder.rows_written,
            file=_File(builder.rows_written, name, key, rendered.mime_type),
        )

    # --- end #892

    async def _finish(
        self,
        schedule: ReportSchedule,
        run_id: uuid.UUID,
        trigger: ScheduleRunTrigger,
        scheduled_for: datetime | None,
        outcome: _Outcome,
    ) -> ScheduleRunRead:
        """The run row, the member emails, the schedule's run fields, audit and event."""
        now = clock.now()
        status, error = outcome.status, outcome.error
        members: builtins.list[Any] = []
        if outcome.file is not None:
            wanted = [
                uuid.UUID(str(r["user_id"]))
                for r in schedule.recipients
                if not r.get("external") and r.get("user_id")
            ]
            # Addresses from the member record now; a member who left is skipped.
            found = await self._schedules.active_members_by_ids(wanted)
            members = [found[u] for u in dict.fromkeys(wanted) if u in found]
            if any(r.get("external") for r in schedule.recipients):
                error = ScheduleRunError.EXTERNAL_NOT_SENT
                if not members:
                    status = ScheduleRunStatus.FAILED
        run = await self._schedules.add_run(
            ReportScheduleRun(
                id=run_id,
                tenant_id=schedule.tenant_id,
                schedule_id=schedule.id,
                ran_at=now,
                status=status.value,
                recipient_count=len(members),
                row_count=outcome.rows,
                file_name=outcome.file.file_name if outcome.file else None,
                error=error.value if error else None,
                trigger=trigger.value,
                scheduled_for=scheduled_for,
            )
        )
        if outcome.file is not None:
            await self._email(schedule, run, outcome.file, members, now)
            await self._uow.timers.schedule(  # --- #893
                tenant_id=schedule.tenant_id,
                kind=FILE_EXPIRE_KIND,
                subject_type=RUN_SUBJECT,
                subject_id=run.id,
                due_at=now + timedelta(days=FILE_KEEP_DAYS),
                payload={"storage_key": outcome.file.storage_key},
                dedupe_key=f"{FILE_EXPIRE_KIND}:{run.id}",
            )

        before = _run_fields(schedule)
        schedule.last_run_at = now
        schedule.last_run_status = status.value
        paused = outcome.pause and schedule.status == ScheduleStatus.ACTIVE.value
        if paused:
            schedule.status = ScheduleStatus.PAUSED.value
            schedule.next_run_at = None
            schedule.version += 1
            schedule.updated_by = None
        elif trigger is ScheduleRunTrigger.SCHEDULE and scheduled_for is not None:
            schedule.next_run_at = next_slot(cadence_of(schedule), scheduled_for, now)
        await self._schedules.flush()
        if trigger is ScheduleRunTrigger.SCHEDULE or paused:
            # The firing timer is never cancelled: the dispatcher marks it fired.
            await arm_schedule(
                self._uow.timers, schedule, cancel_others=trigger is ScheduleRunTrigger.MANUAL
            )
        await self._record_run(schedule, run, before)
        if paused:
            await self._record_pause(schedule, before)
        return run_read(run)

    async def _email(
        self,
        schedule: ReportSchedule,
        run: ReportScheduleRun,
        file: _File,
        members: builtins.list[Any],
        now: datetime,
    ) -> None:
        """One `notification.email` per member, the file attached (ADR 0076 amendment 2)."""
        title = _report_title(schedule)
        local = now.astimezone(cadence_of(schedule).zone).date().isoformat()
        subject = schedule.subject or REPORT_SCHEDULE_RUNS["email_subject"].format(
            name=schedule.name
        )
        footer = REPORT_SCHEDULE_RUNS["email_footer"].format(report=title, date=local)
        body = f"{schedule.message}\n\n{footer}" if schedule.message else footer
        attachment = {
            "storage_key": file.storage_key,
            "file_name": file.file_name,
            "mime_type": file.mime_type,
        }
        for member in members:
            await self._outbox.enqueue(
                tenant_id=schedule.tenant_id,
                kind=NOTIFICATION_EMAIL_KIND,
                payload={
                    "to": member.email,
                    "subject": subject,
                    "body_text": body,
                    "summary": REPORT_SCHEDULE_RUNS["email_summary"].format(
                        name=schedule.name, member=member.name
                    ),
                    "user_id": str(member.user_id),
                    "attachments": [attachment],
                },
                idempotency_key=f"report_schedule_run:{run.id}:{member.user_id}",
                now=now,
                subject_type=REPORT_SCHEDULE_RUN_EMAIL_SUBJECT,
                subject_id=run.id,
            )

    async def _record_run(
        self, schedule: ReportSchedule, run: ReportScheduleRun, before: dict[str, Any]
    ) -> None:
        status = ScheduleRunStatus(run.status)
        event = {
            ScheduleRunStatus.SENT: "run_sent",
            ScheduleRunStatus.SKIPPED_EMPTY: "run_skipped",
            ScheduleRunStatus.FAILED: "run_failed",
        }[status]
        audit_key = f"audit_{event}"
        payload: dict[str, Any] = {
            "run_id": str(run.id),
            "trigger": run.trigger,
            "status": run.status,
            "error": run.error,
            "recipient_count": run.recipient_count,
        }
        if status is ScheduleRunStatus.FAILED:  # --- #893 what the alert rule needs
            payload.update(
                consecutive_failures=await self._consecutive_failures(schedule, run),
                created_by=str(schedule.created_by) if schedule.created_by else None,
                name=schedule.name,
            )
        if run.error == ScheduleRunError.DASHBOARD_UNAVAILABLE.value:  # --- #892
            summary = REPORT_SCHEDULE_DASHBOARDS["audit_run_failed_dashboard"].format(
                name=schedule.name, error=run.error
            )
        else:
            summary = REPORT_SCHEDULE_RUNS[audit_key].format(
                name=schedule.name, count=run.recipient_count, error=run.error
            )
        changes = changes_between(before, _run_fields(schedule), fields=set(before))
        changes["run"] = {"to": str(run.id)}
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=schedule.id,
            summary=summary[:500],
            changes=changes,
        )
        await self._events.append(
            self._ctx,
            type=f"report_schedule.{event}",
            subject_type=SUBJECT,
            subject_id=schedule.id,
            payload=payload,
        )

    async def _consecutive_failures(self, schedule: ReportSchedule, run: ReportScheduleRun) -> int:
        """How many of the schedule's latest scheduled runs (this one included) failed in a row,
        at most `FAILURES_BEFORE_ALERT + 1` (one more than the alert needs, so the 4th failure is
        told apart from the 3rd); 0 for a manual run."""
        if run.trigger != ScheduleRunTrigger.SCHEDULE.value:
            return 0
        latest = await self._schedules.recent_scheduled_statuses(
            schedule.id, FAILURES_BEFORE_ALERT + 1
        )
        count = 0
        for status, error in latest:
            # A success or a pause for lost access ends the streak: counting restarts after a
            # resume.
            if (
                status != ScheduleRunStatus.FAILED.value
                or error == ScheduleRunError.CREATOR_NO_ACCESS.value
            ):
                break
            count += 1
        return count

    async def _record_pause(self, schedule: ReportSchedule, before: dict[str, Any]) -> None:
        """The creator lost access: the schedule is paused (an admin's alert is a follow-up)."""
        after = _run_fields(schedule)
        await self._audit.record(
            self._ctx,
            action=AuditAction.UPDATE,
            subject_type=SUBJECT,
            subject_id=schedule.id,
            summary=REPORT_SCHEDULE_RUNS["audit_paused_no_access"].format(name=schedule.name)[:500],
            changes={
                k: v
                for k, v in changes_between(before, after, fields=set(before)).items()
                if k in ("status", "next_run_at")
            },
        )
        await self._events.append(
            self._ctx,
            type="report_schedule.paused",
            subject_type=SUBJECT,
            subject_id=schedule.id,
            payload={
                "name": schedule.name,
                "status": schedule.status,
                "reason": ScheduleRunError.CREATOR_NO_ACCESS.value,
            },
        )


def _schedule_state(schedule: ReportSchedule) -> dict[str, Any]:
    """The fields `_finish` writes on the schedule, to put back if it fails."""
    return {
        k: getattr(schedule, k)
        for k in (
            "status",
            "next_run_at",
            "last_run_at",
            "last_run_status",
            "version",
            "updated_by",
        )
    }


def _restore_schedule_state(schedule: ReportSchedule, state: Mapping[str, Any]) -> None:
    for key, value in state.items():
        setattr(schedule, key, value)


def _run_fields(schedule: ReportSchedule) -> dict[str, Any]:
    return {
        "status": schedule.status,
        "next_run_at": jsonable(schedule.next_run_at),
        "last_run_at": jsonable(schedule.last_run_at),
        "last_run_status": schedule.last_run_status,
    }


def _catalogue_title(key: str) -> str:
    """The report's catalogue title, or the key when it isn't one."""
    from app.core.report_constants import ReportKey
    from app.core.reports import CATALOGUE

    try:
        return CATALOGUE[ReportKey(key)].title
    except (KeyError, ValueError):
        return key


def _report_title(schedule: ReportSchedule) -> str:
    if schedule.target.get("kind") == "dashboard":  # --- #892
        return schedule.name
    return _catalogue_title(str(schedule.target.get("report_key")))


# ---------------------------------------------------------------- the timer


async def handle_report_schedule_run(ctx: TenantContext, uow: UnitOfWork, job: TimerJob) -> None:
    """`report_schedule.run`: run the slot in the payload (a stale timer does nothing)."""
    try:
        schedule_id = uuid.UUID(str(job.payload["schedule_id"]))
        scheduled_for = datetime.fromisoformat(str(job.payload["scheduled_for"]))
    except (KeyError, ValueError):
        log.warning("report_schedule_timer_bad_payload", timer_id=str(job.id))
        return
    from app.clients.pdf.factory import get_pdf_renderer
    from app.clients.storage.factory import get_storage
    from app.core.config import get_settings
    from app.services.export_service import export_settings

    runner = ReportScheduleRunner(
        ctx, uow, get_storage(), get_pdf_renderer, export_settings(get_settings())
    )
    await runner.run_slot(schedule_id, scheduled_for, attempts=job.attempts)


# --- #893 report schedule alerts and file clean-up
async def handle_report_schedule_file_expire(
    ctx: TenantContext, uow: UnitOfWork, job: TimerJob
) -> None:
    """`report_schedule.file_expire`: delete the run's stored file (twice is harmless; no row
    changes). A key outside `report-schedules/` is refused: a tampered payload must not delete
    another file."""
    key = job.payload.get("storage_key")
    if not isinstance(key, str) or not key.startswith(STORAGE_PREFIX):
        log.warning("report_schedule_file_expire_bad_key", timer_id=str(job.id))
        return
    from app.clients.storage.factory import get_storage

    await get_storage().delete(ctx, [key])


# --- end #893


def register_report_schedule_timers(registry: TimerHandlerRegistry) -> None:
    registry.register(TIMER_KIND, handle_report_schedule_run)
    registry.register(FILE_EXPIRE_KIND, handle_report_schedule_file_expire)  # --- #893
