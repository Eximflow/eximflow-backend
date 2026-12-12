"""Report schedules (ADR 0393). Tenant-scoped through RLS; every member who reads trade records
sees the workspace's schedules."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import MembershipStatus
from app.core.exceptions import BadRequestError
from app.core.pagination import clamp_limit, decode_cursor, encode_cursor
from app.models.approval import Approval
from app.models.dashboard import Dashboard
from app.models.membership import Membership
from app.models.report_schedule import ReportSchedule, ReportScheduleRun
from app.models.user import User


@dataclass(frozen=True, slots=True)
class MemberContact:
    """An active member of this workspace, as a schedule recipient (from master data)."""

    user_id: uuid.UUID
    email: str
    name: str


class ReportScheduleRepository:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def add(self, schedule: ReportSchedule) -> ReportSchedule:
        self.db.add(schedule)
        await self.db.flush()
        return schedule

    async def flush(self) -> None:
        await self.db.flush()

    async def refresh(self, schedule: ReportSchedule) -> None:
        await self.db.refresh(schedule)

    async def get(self, schedule_id: uuid.UUID, *, lock: bool = False) -> ReportSchedule | None:
        """A schedule of this workspace, archived or not."""
        stmt = select(ReportSchedule).where(ReportSchedule.id == schedule_id)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def search(
        self,
        *,
        report_key: str | None,
        dashboard_id: uuid.UUID | None,
        status: str | None,
        include_archived: bool,
        cursor: str | None,
        limit: int | None,
    ) -> tuple[builtins.list[ReportSchedule], str | None]:
        """By `(lower(name), id)`, keyset-paged."""
        folded = func.lower(ReportSchedule.name)
        stmt = select(ReportSchedule, folded.label("folded"))
        if report_key is not None:
            stmt = stmt.where(
                ReportSchedule.target["kind"].astext == "report",
                ReportSchedule.target["report_key"].astext == report_key,
            )
        if dashboard_id is not None:
            stmt = stmt.where(
                ReportSchedule.target["kind"].astext == "dashboard",
                ReportSchedule.target["dashboard_id"].astext == str(dashboard_id),
            )
        if status is not None:
            stmt = stmt.where(ReportSchedule.status == status)
        if not include_archived:
            stmt = stmt.where(ReportSchedule.archived_at.is_(None))
        if cursor is not None:
            after = decode_cursor(cursor, arity=2)
            if not isinstance(after[0], str) or not isinstance(after[1], uuid.UUID):
                raise BadRequestError("This page link is no longer valid. Reload the list.")
            stmt = stmt.where(tuple_(folded, ReportSchedule.id) > tuple_(*after))
        size = clamp_limit(limit)
        rows = list(
            (await self.db.execute(stmt.order_by(folded, ReportSchedule.id).limit(size + 1))).all()
        )
        page = [row[0] for row in rows[:size]]
        if len(rows) <= size:
            return page, None
        return page, encode_cursor((rows[size - 1][1], rows[size - 1][0].id))

    # ---------------------------------------------------------------- members (master data)

    async def active_members_by_ids(
        self, user_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, MemberContact]:
        if not user_ids:
            return {}
        stmt = (
            select(User.id, User.email, User.full_name)
            .join(Membership, Membership.user_id == User.id)
            .where(
                User.id.in_(list(user_ids)),
                User.is_active.is_(True),
                Membership.status == MembershipStatus.ACTIVE.value,
            )
        )
        return {r[0]: MemberContact(r[0], r[1], r[2]) for r in (await self.db.execute(stmt)).all()}

    async def active_members_by_emails(self, emails: Sequence[str]) -> dict[str, MemberContact]:
        """Keyed by lower-cased address (users' emails are stored lower-cased)."""
        if not emails:
            return {}
        stmt = (
            select(User.id, User.email, User.full_name)
            .join(Membership, Membership.user_id == User.id)
            .where(
                User.email.in_([e.lower() for e in emails]),
                User.is_active.is_(True),
                Membership.status == MembershipStatus.ACTIVE.value,
            )
        )
        return {
            r[1].lower(): MemberContact(r[0], r[1], r[2])
            for r in (await self.db.execute(stmt)).all()
        }

    async def live_dashboard_exists(self, dashboard_id: uuid.UUID) -> bool:
        """Whoever's it is: a live dashboard of this workspace with this id."""
        stmt = select(Dashboard.id).where(
            Dashboard.id == dashboard_id, Dashboard.archived_at.is_(None)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def user_timezone(self, user_id: uuid.UUID) -> str | None:
        """The member's own time zone from their profile (`users.timezone`)."""
        stmt = select(User.timezone).where(User.id == user_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def rejection_reasons(
        self, approval_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str | None]:
        """Why a person rejected these approvals (one statement for a page of schedules)."""
        if not approval_ids:
            return {}
        stmt = select(Approval.id, Approval.reject_reason).where(
            Approval.id.in_(list(approval_ids))
        )
        return {r[0]: r[1] for r in (await self.db.execute(stmt)).all()}

    # --- #890 member email attachments
    async def schedule_for_run(self, run_id: uuid.UUID) -> ReportSchedule | None:
        """The schedule a run belongs to (archived or not), through the tenant's RLS session."""
        from app.models.report_schedule import ReportScheduleRun

        stmt = (
            select(ReportSchedule)
            .join(ReportScheduleRun, ReportScheduleRun.schedule_id == ReportSchedule.id)
            .where(ReportScheduleRun.id == run_id)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    # --- end #890

    # --- #281 schedule runs
    async def add_run(self, run: ReportScheduleRun) -> ReportScheduleRun:
        self.db.add(run)
        await self.db.flush()
        return run

    async def run_for_slot(
        self, schedule_id: uuid.UUID, scheduled_for: datetime
    ) -> ReportScheduleRun | None:
        """The scheduled run already written for this slot, if any."""
        stmt = select(ReportScheduleRun).where(
            ReportScheduleRun.schedule_id == schedule_id,
            ReportScheduleRun.trigger == "schedule",
            ReportScheduleRun.scheduled_for == scheduled_for,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def list_runs(
        self, schedule_id: uuid.UUID, *, cursor: str | None, limit: int | None
    ) -> tuple[builtins.list[ReportScheduleRun], str | None]:
        """Newest first by `(ran_at, id)` DESC, keyset-paged."""
        stmt = select(ReportScheduleRun).where(ReportScheduleRun.schedule_id == schedule_id)
        if cursor is not None:
            after = decode_cursor(cursor, arity=2)
            if not isinstance(after[0], datetime) or not isinstance(after[1], uuid.UUID):
                raise BadRequestError("This page link is no longer valid. Reload the list.")
            stmt = stmt.where(
                tuple_(ReportScheduleRun.ran_at, ReportScheduleRun.id) < tuple_(*after)
            )
        size = clamp_limit(limit)
        order = (ReportScheduleRun.ran_at.desc(), ReportScheduleRun.id.desc())
        rows = list((await self.db.execute(stmt.order_by(*order).limit(size + 1))).scalars())
        page = rows[:size]
        if len(rows) <= size:
            return page, None
        last = rows[size - 1]
        return page, encode_cursor((last.ran_at, last.id))

    async def manual_runs_since(
        self, schedule_id: uuid.UUID, since: datetime
    ) -> builtins.list[datetime]:
        """When this schedule's "Send now" runs after `since` ran, oldest first."""
        stmt = (
            select(ReportScheduleRun.ran_at)
            .where(
                ReportScheduleRun.schedule_id == schedule_id,
                ReportScheduleRun.trigger == "manual",
                ReportScheduleRun.ran_at > since,
            )
            .order_by(ReportScheduleRun.ran_at)
        )
        return list((await self.db.execute(stmt)).scalars())

    # --- end #281

    # --- #893 report schedule alerts
    async def recent_scheduled_statuses(
        self, schedule_id: uuid.UUID, limit: int
    ) -> builtins.list[tuple[str, str | None]]:
        """`(status, error)` of the schedule's latest `trigger = 'schedule'` runs, newest first
        (ran_at DESC, id DESC)."""
        stmt = (
            select(ReportScheduleRun.status, ReportScheduleRun.error)
            .where(
                ReportScheduleRun.schedule_id == schedule_id,
                ReportScheduleRun.trigger == "schedule",
            )
            .order_by(ReportScheduleRun.ran_at.desc(), ReportScheduleRun.id.desc())
            .limit(limit)
        )
        return [(status, error) for status, error in (await self.db.execute(stmt)).all()]

    # --- end #893

    # --- #891 outside recipients
    async def run_document(self, run_id: uuid.UUID) -> uuid.UUID | None:
        """The run's stored file (a `REPORT_EXPORT` document), through the tenant's RLS session;
        None when the run has none or isn't this workspace's."""
        stmt = select(ReportScheduleRun.document_id).where(ReportScheduleRun.id == run_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    # --- end #891
