"""Report schedules (RPT-15, ADR 0393): a report or dashboard emailed on a cadence, and the log of
its runs (written by the runner)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import (
    ArchiveMixin,
    AuditMixin,
    Base,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    VersionMixin,
    enum_check,
)


class ScheduleStatus(StrEnum):
    # Has an outside recipient and waits for a person's `approve_report_schedule` decision.
    PENDING_APPROVAL = "pending_approval"
    ACTIVE = "active"
    PAUSED = "paused"
    REJECTED = "rejected"


class ScheduleRunStatus(StrEnum):
    SENT = "sent"
    SKIPPED_EMPTY = "skipped_empty"
    FAILED = "failed"


class ScheduleRunTrigger(StrEnum):
    SCHEDULE = "schedule"
    # A person's "Send now".
    MANUAL = "manual"


class ReportSchedule(
    UUIDPrimaryKeyMixin,
    TenantMixin,
    TimestampMixin,
    AuditMixin,
    ArchiveMixin,
    VersionMixin,
    Base,
):
    """`target` is `{kind: "report", report_key, saved_view_id}` or `{kind: "dashboard",
    dashboard_id}`; `cadence` the frontend's `ScheduleCadence`; `recipients` `[{user_id, email,
    name, external}]`, members' addresses taken from their member record. `approved_fingerprint`
    is what a person approved for outside recipients (target, format, outside addresses, subject
    and message): a run sends to them only while it equals the schedule's current one."""

    __tablename__ = "report_schedules"
    __table_args__ = (
        enum_check("status", ScheduleStatus),
        CheckConstraint("length(trim(name)) > 0", name="name_not_blank"),
        CheckConstraint("format IN ('xlsx', 'csv', 'pdf')", name="format_valid"),
        Index(
            "ix_report_schedules_due",
            "status",
            "next_run_at",
            postgresql_where=text("archived_at IS NULL"),
        ),
    )

    name: Mapped[str] = mapped_column(String(120))
    target: Mapped[dict[str, Any]] = mapped_column(JSONB)
    cadence: Mapped[dict[str, Any]] = mapped_column(JSONB)
    format: Mapped[str] = mapped_column(String(8))
    recipients: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    subject: Mapped[str | None] = mapped_column(String(200), default=None)
    message: Mapped[str | None] = mapped_column(Text, default=None)
    skip_if_empty: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    status: Mapped[str] = mapped_column(String(20))
    approval_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    rejection_reason: Mapped[str | None] = mapped_column(Text, default=None)
    # Who made it: its report is rendered with their access at send time (ADR 0393).
    created_by: Mapped[uuid.UUID] = mapped_column()
    next_run_at: Mapped[datetime | None] = mapped_column(default=None)
    last_run_at: Mapped[datetime | None] = mapped_column(default=None)
    last_run_status: Mapped[str | None] = mapped_column(String(16), default=None)
    approved_fingerprint: Mapped[str | None] = mapped_column(String(64), default=None)


class ReportScheduleRun(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    """One run of a schedule, on time or on demand (written by the runner ticket)."""

    __tablename__ = "report_schedule_runs"
    __table_args__ = (
        enum_check("status", ScheduleRunStatus),
        enum_check("trigger", ScheduleRunTrigger),
        Index("ix_report_schedule_runs_schedule", "schedule_id", text("ran_at DESC")),
        # One scheduled run per slot (#281): a timer delivered twice never sends twice.
        Index(
            "ux_report_schedule_runs_slot",
            "schedule_id",
            "scheduled_for",
            unique=True,
            postgresql_where=text("trigger = 'schedule'"),
        ),
    )

    schedule_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("report_schedules.id", ondelete="RESTRICT")
    )
    ran_at: Mapped[datetime] = mapped_column()
    status: Mapped[str] = mapped_column(String(16))
    recipient_count: Mapped[int] = mapped_column()
    row_count: Mapped[int | None] = mapped_column(default=None)
    file_name: Mapped[str | None] = mapped_column(String(200), default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    trigger: Mapped[str] = mapped_column(String(8))
    # The slot a scheduled run was for (#281); null for a person's "Send now".
    scheduled_for: Mapped[datetime | None] = mapped_column(default=None)
    # --- #891 outside recipients
    # The run's file as a `REPORT_EXPORT` document, attached by the connected mailbox when the
    # run goes to outside recipients (ADR 0393 "Outside recipients"); written by the runner.
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "documents.id",
            ondelete="RESTRICT",
            name="fk_report_schedule_runs_document_id_documents",
        ),
        default=None,
        index=True,
    )
    # --- end #891
