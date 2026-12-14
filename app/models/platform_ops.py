"""Platform operators and the regulatory-watch base tables (#168, ADR 0269, ADR 0210 §10).

All seven are global tables (no `tenant_id`, no RLS; migration 0615), reached only through
`app.repositories.platform_ops`. The app role has no DELETE on any of them; `ops_audit`,
`reg_snapshots` and `pack_updates` are append-only (SELECT, INSERT). A hermetic test pins which
modules may import this one.

- `platform_operators`: EximFlow staff allowed into `/ops/v1` (with the staff organisation and a
  recent second factor).
- `ops_audit`: operator actions (writes), one row each.
- `reg_sources` / `reg_snapshots`: regulator pages watched and their fetched copies (#169).
- `pack_change_proposals` / `pack_updates`: proposed pack changes, reviewed by staff, and the pack
  versions that shipped them (#171). AI never edits a pack.
- `published_ai_metrics`: published accuracy per AI job and period (#172).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, CHAR, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.platform_ops_constants import (
    NOTE_MAX,
    SHA256_HEX_PATTERN,
    OperatorRole,
    ProposalKind,
    ProposalStatus,
    ProposalValueType,
    RegSourceKind,
    RegSourceStatus,
)
from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin, enum_check


class _CreatedAt:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PlatformOperator(UUIDPrimaryKeyMixin, _CreatedAt, Base):
    __tablename__ = "platform_operators"
    __table_args__ = (
        enum_check("role", OperatorRole),
        Index(
            "uq_platform_operators_active",
            "user_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    role: Mapped[str] = mapped_column(String(16))
    # NULL: granted from the command line.
    added_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), default=None)
    added_at: Mapped[datetime] = mapped_column(server_default=func.now())
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), default=None)
    revoked_at: Mapped[datetime | None] = mapped_column(default=None)
    note: Mapped[str | None] = mapped_column(String(NOTE_MAX), default=None)


class OpsAudit(UUIDPrimaryKeyMixin, _CreatedAt, Base):
    __tablename__ = "ops_audit"
    __table_args__ = (
        Index("ix_ops_audit_at", text("at DESC")),
        Index("ix_ops_audit_target", "target_type", "target_id"),
    )

    at: Mapped[datetime] = mapped_column(server_default=func.now())
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), default=None)
    actor_label: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(80))
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str] = mapped_column(String(64))
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    request_id: Mapped[str | None] = mapped_column(String(64), default=None)


class RegSource(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "reg_sources"
    __table_args__ = (
        enum_check("kind", RegSourceKind),
        enum_check("status", RegSourceStatus),
        CheckConstraint(
            "fetch_interval_hours BETWEEN 1 AND 720", name="fetch_interval_hours_range"
        ),
        UniqueConstraint("pack", "url", name="uq_reg_sources_pack_url"),
    )

    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    pack: Mapped[str] = mapped_column(String(8))
    regulator: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(String(2048))
    kind: Mapped[str] = mapped_column(String(8))
    fetch_interval_hours: Mapped[int] = mapped_column(default=24, server_default=text("24"))
    status: Mapped[str] = mapped_column(
        String(20), default=RegSourceStatus.OK, server_default=text("'ok'")
    )
    robots_ok: Mapped[bool | None] = mapped_column(default=None)
    terms_checked_at: Mapped[datetime | None] = mapped_column(default=None)
    last_checked_at: Mapped[datetime | None] = mapped_column(default=None)
    last_change_at: Mapped[datetime | None] = mapped_column(default=None)
    active: Mapped[bool] = mapped_column(default=True, server_default=text("true"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), default=None)


class RegSnapshot(UUIDPrimaryKeyMixin, _CreatedAt, Base):
    __tablename__ = "reg_snapshots"
    __table_args__ = (
        CheckConstraint(f"content_hash ~ '{SHA256_HEX_PATTERN}'", name="content_hash_hex"),
        CheckConstraint("size_bytes >= 0", name="size_bytes_nonnegative"),
        Index("ix_reg_snapshots_source_fetched", "source_id", text("fetched_at DESC")),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reg_sources.id", ondelete="RESTRICT"))
    fetched_at: Mapped[datetime]
    content_hash: Mapped[str] = mapped_column(CHAR(64))
    object_key: Mapped[str] = mapped_column(String(500))
    content_type: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    diff_from: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("reg_snapshots.id"), default=None
    )
    changed: Mapped[bool] = mapped_column(default=False, server_default=text("false"))


class PackChangeProposal(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "pack_change_proposals"
    __table_args__ = (
        enum_check("kind", ProposalKind),
        enum_check("value_type", ProposalValueType),
        enum_check("status", ProposalStatus),
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from", name="effective_range"
        ),
        Index("ix_pack_change_proposals_pack_status", "pack", "status"),
        # --- #169: one proposal per datum per fetched copy (redelivered steps write nothing).
        Index(
            "uq_pack_change_proposals_snapshot_target",
            "snapshot_id",
            "target_key",
            unique=True,
            postgresql_where=text("snapshot_id IS NOT NULL"),
        ),
    )

    version: Mapped[int] = mapped_column(default=1, server_default=text("1"))
    pack: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(16))
    target_key: Mapped[str] = mapped_column(String(200))
    target_label: Mapped[str] = mapped_column(String(300))
    value_type: Mapped[str] = mapped_column(String(16))
    unit: Mapped[str | None] = mapped_column(String(16), default=None)
    current_value: Mapped[str | None] = mapped_column(Text, default=None)
    proposed_value: Mapped[str] = mapped_column(Text)
    effective_from: Mapped[date]
    effective_to: Mapped[date | None] = mapped_column(default=None)
    summary: Mapped[str] = mapped_column(Text)
    citations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )
    second_opinion: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    status: Mapped[str] = mapped_column(
        String(16), default=ProposalStatus.PROPOSED, server_default=text("'proposed'")
    )
    source_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("reg_sources.id"), default=None)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("reg_snapshots.id"), default=None
    )
    # No foreign key: `ai_runs` is partitioned.
    ai_run_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    detected_at: Mapped[datetime] = mapped_column(server_default=func.now())
    decided_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), default=None)
    decided_at: Mapped[datetime | None] = mapped_column(default=None)
    decision_note: Mapped[str | None] = mapped_column(Text, default=None)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pack_change_proposals.id"), default=None
    )


class PackUpdate(UUIDPrimaryKeyMixin, _CreatedAt, Base):
    __tablename__ = "pack_updates"
    __table_args__ = (UniqueConstraint("pack", "version", name="uq_pack_updates_pack_version"),)

    pack: Mapped[str] = mapped_column(String(8))
    version: Mapped[str] = mapped_column(String(40))
    applied_at: Mapped[datetime]
    proposal_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(Uuid()),
        default=list,
        server_default=text("'{}'"),
    )
    summary: Mapped[str] = mapped_column(Text)
    sources: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb")
    )


class PublishedAIMetric(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "published_ai_metrics"
    __table_args__ = (
        CheckConstraint("period_end >= period_start", name="period_range"),
        CheckConstraint("n >= 0", name="n_nonnegative"),
        CheckConstraint("rate BETWEEN 0 AND 1", name="rate_unit"),
        CheckConstraint("lower BETWEEN 0 AND 1", name="lower_unit"),
        CheckConstraint("upper BETWEEN 0 AND 1", name="upper_unit"),
        CheckConstraint("lower <= rate AND rate <= upper", name="interval_order"),
        CheckConstraint("workspace_count >= 0", name="workspace_count_nonnegative"),
        UniqueConstraint(
            "job", "period_start", "period_end", name="uq_published_ai_metrics_job_period"
        ),
    )

    job: Mapped[str] = mapped_column(String(80))
    period_start: Mapped[date]
    period_end: Mapped[date]
    n: Mapped[int]
    rate: Mapped[Decimal] = mapped_column(Numeric(6, 5))
    lower: Mapped[Decimal] = mapped_column(Numeric(6, 5))
    upper: Mapped[Decimal] = mapped_column(Numeric(6, 5))
    workspace_count: Mapped[int]
    published_at: Mapped[datetime] = mapped_column(server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
