"""Tax refund claims (#867): a refund of unutilised tax credit claimed for a tax id and a period
under a pack's scheme (India: GST RFD-01), and its stages as events. Record only: EximFlow never
files and never calls the tax portal.

The claim belongs to a legal entity (ADR 0130; the `set_entity_id` trigger fills it when an insert
gives none). Amounts are NUMERIC(18,4) in the scheme's currency. Status and amounts are folded from
the live events (never incremented in place), so reversing the latest event restores the claim
exactly. Both tables are tenant data under forced RLS (migration 0908).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.tax_refund_constants import TaxRefundEventKind, TaxRefundStatus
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
from app.db.entities import EntityScopedMixin


def _not_negative(column: str) -> CheckConstraint:
    return CheckConstraint(f"{column} IS NULL OR {column} >= 0", name=f"{column}_not_negative")


class TaxRefundClaim(
    EntityScopedMixin,
    UUIDPrimaryKeyMixin,
    TenantMixin,
    TimestampMixin,
    AuditMixin,
    ArchiveMixin,
    VersionMixin,
    Base,
):
    """One refund claim: the figures, the frozen working, and the state its stages fold to."""

    __tablename__ = "tax_refund_claims"
    __table_args__ = (
        # One live claim per scheme, tax id and period; a rejected or withdrawn one may be
        # followed by a new claim for the same period.
        Index(
            "uq_tax_refund_claims_period",
            "tenant_id",
            "scheme_code",
            "tax_id",
            "period_from",
            "period_to",
            unique=True,
            postgresql_where=text(
                "archived_at IS NULL AND status NOT IN ('rejected', 'withdrawn')"
            ),
        ),
        Index("ix_tax_refund_claims_status", "tenant_id", "status", "reply_due_on"),
        Index("ix_tax_refund_claims_recent", "tenant_id", "created_at", "id"),
        enum_check("status", TaxRefundStatus),
        CheckConstraint("scheme_code ~ '^[A-Z][A-Z0-9_]{1,47}$'", name="scheme_code_format"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_format"),
        CheckConstraint("period_to >= period_from", name="period_order"),
        CheckConstraint("calculated_amount >= 0", name="calculated_not_negative"),
        _not_negative("claimed_amount"),
        _not_negative("provisional_amount"),
        _not_negative("sanctioned_amount"),
        CheckConstraint("received_amount >= 0", name="received_not_negative"),
    )

    pack_code: Mapped[str] = mapped_column(String(8))
    scheme_code: Mapped[str] = mapped_column(String(48))
    tax_id: Mapped[str] = mapped_column(String(32))
    period_from: Mapped[date] = mapped_column(Date)
    period_to: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3))
    # {input code: decimal string}, as entered.
    inputs: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # The working the scheme gave for them: steps, limited_by, warnings, formula_amount.
    working: Mapped[dict[str, Any]] = mapped_column(JSONB)
    calculated_amount: Mapped[Decimal] = mapped_column()
    status: Mapped[str] = mapped_column(
        String(32), default=TaxRefundStatus.DRAFT, server_default=text("'draft'")
    )
    # The application's reference (India: the ARN of the latest RFD-01).
    arn: Mapped[str | None] = mapped_column(String(64), default=None)
    filed_on: Mapped[date | None] = mapped_column(Date, default=None)
    claimed_amount: Mapped[Decimal | None] = mapped_column(default=None)
    provisional_amount: Mapped[Decimal | None] = mapped_column(default=None)
    sanctioned_amount: Mapped[Decimal | None] = mapped_column(default=None)
    received_amount: Mapped[Decimal] = mapped_column(default=Decimal(0), server_default=text("0"))
    # The open reply deadline (a show-cause notice's, or one entered for a deficiency memo).
    reply_due_on: Mapped[date | None] = mapped_column(Date, default=None)
    # Entered by a person; not computed (the relevant date is for a tax adviser to judge).
    filing_deadline: Mapped[date | None] = mapped_column(Date, default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)


class TaxRefundClaimEvent(UUIDPrimaryKeyMixin, TenantMixin, Base):
    """A stage of a claim (filed, acknowledged, deficiency memo, show-cause notice, reply,
    sanction, rejection, payment, withdrawal). A mistaken one is reversed with a reason (only the
    latest live one), never deleted."""

    __tablename__ = "tax_refund_claim_events"
    __table_args__ = (
        enum_check("kind", TaxRefundEventKind),
        CheckConstraint("amount IS NULL OR amount > 0", name="amount_positive"),
        CheckConstraint(
            "(reversed_at IS NULL) = (reversal_reason IS NULL)", name="reversal_has_reason"
        ),
        Index("ix_tax_refund_claim_events_claim", "tenant_id", "claim_id", "created_at"),
    )

    claim_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tax_refund_claims.id", ondelete="RESTRICT"), index=True
    )
    kind: Mapped[str] = mapped_column(String(32))
    on: Mapped[date] = mapped_column(Date)
    # The application reference (ARN), order or notice number.
    reference: Mapped[str | None] = mapped_column(String(64), default=None)
    amount: Mapped[Decimal | None] = mapped_column(default=None)
    reply_due_on: Mapped[date | None] = mapped_column(Date, default=None)
    note: Mapped[str | None] = mapped_column(String(1000), default=None)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
    reversed_at: Mapped[datetime | None] = mapped_column(default=None)
    reversal_reason: Mapped[str | None] = mapped_column(String(500), default=None)
