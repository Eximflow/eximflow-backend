"""List and report exports (IMX-01, IMX-03, RPT-02): a background job writes a CSV, XLSX or PDF
file to object storage (ADR 0076, 0111)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, CheckConstraint, Index, String, Uuid
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.record_constants import ExportFormat, ExportResource, ExportStatus
from app.core.report_constants import ReportKey
from app.db.base import (
    AuditMixin,
    Base,
    TenantMixin,
    TimestampMixin,
    UUIDPrimaryKeyMixin,
    enum_check,
)


class ExportJob(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, AuditMixin, Base):
    __tablename__ = "exports"
    __table_args__ = (
        enum_check("resource", ExportResource),
        enum_check("format", ExportFormat),
        enum_check("status", ExportStatus),
        enum_check("report", ReportKey, nullable=True),
        CheckConstraint("row_count IS NULL OR row_count >= 0", name="row_count_not_negative"),
        CheckConstraint("(resource = 'report') = (report IS NOT NULL)", name="report_named"),
        Index("ix_exports_requester", "tenant_id", "created_by", "created_at"),
    )

    entity_access: Mapped[list[uuid.UUID] | None] = mapped_column(ARRAY(Uuid()), default=None)
    resource: Mapped[str] = mapped_column(String(32))
    format: Mapped[str] = mapped_column(String(8))
    filters: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    columns: Mapped[list[str]] = mapped_column(ARRAY(String(64)), default=list)
    status: Mapped[str] = mapped_column(String(16), default=ExportStatus.QUEUED)
    row_count: Mapped[int | None] = mapped_column(default=None)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, default=None)
    storage_key: Mapped[str | None] = mapped_column(String(300), default=None)
    file_name: Mapped[str | None] = mapped_column(String(200), default=None)
    error: Mapped[str | None] = mapped_column(String(300), default=None)
    started_at: Mapped[datetime | None] = mapped_column(default=None)
    finished_at: Mapped[datetime | None] = mapped_column(default=None)
    expires_at: Mapped[datetime | None] = mapped_column(default=None)
    # Report exports (ADR 0111): which report, grouped and sorted how.
    report: Mapped[str | None] = mapped_column(String(40), default=None)
    group_by: Mapped[str | None] = mapped_column(String(32), default=None)
    sort: Mapped[str | None] = mapped_column(String(40), default=None)
