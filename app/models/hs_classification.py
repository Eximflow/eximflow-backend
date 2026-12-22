"""HS classification of a product: what was suggested and what a person decided (ADR 0084
amendment 2).

- `HsClassificationRun`: one request for options, with the facts used, the tariff lines offered
  and the question still open. Written once, never changed.
- `HsClassificationDecision`: a person approved, corrected or rejected. Append-only: a later
  decision is a new row, so documents already issued keep the decision they were made under.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TenantMixin, TimestampMixin, UUIDPrimaryKeyMixin


class HsClassificationRun(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "hs_classification_runs"
    __table_args__ = (
        CheckConstraint("country ~ '^[A-Z]{2}$'", name="country_format"),
        CheckConstraint("state IN ('options', 'question', 'unresolved')", name="state_known"),
        CheckConstraint("(state = 'unresolved') = (reason IS NOT NULL)", name="unresolved_reason"),
        Index("ix_hs_classification_runs_product", "product_id", "country", "created_at"),
    )

    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    country: Mapped[str] = mapped_column(String(2))
    classified_on: Mapped[date] = mapped_column(Date)
    state: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(32), default=None)
    # `facts_hash` (app.rules.hs_facts) of the product when it was asked.
    facts_hash: Mapped[str] = mapped_column(String(64))
    facts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # Codes retrieved before ranking, in order; options are always a subset.
    candidates: Mapped[list[str]] = mapped_column(JSONB, default=list)
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    question: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    ai_run_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    created_by: Mapped[uuid.UUID | None] = mapped_column(default=None)


class HsClassificationDecision(UUIDPrimaryKeyMixin, TenantMixin, TimestampMixin, Base):
    __tablename__ = "hs_classification_decisions"
    __table_args__ = (
        CheckConstraint("country ~ '^[A-Z]{2}$'", name="country_format"),
        CheckConstraint("outcome IN ('approved', 'corrected', 'rejected')", name="outcome_known"),
        CheckConstraint("(outcome = 'rejected') = (code IS NULL)", name="code_unless_rejected"),
        CheckConstraint("code IS NULL OR code ~ '^[0-9]{6,12}$'", name="code_format"),
        CheckConstraint("outcome = 'approved' OR reason IS NOT NULL", name="reason_given"),
        Index("ix_hs_classification_decisions_product", "product_id", "country", "created_at"),
    )

    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("hs_classification_runs.id", ondelete="SET NULL"), default=None
    )
    country: Mapped[str] = mapped_column(String(2))
    classified_on: Mapped[date] = mapped_column(Date)
    outcome: Mapped[str] = mapped_column(String(16))
    code: Mapped[str | None] = mapped_column(String(12), default=None)
    previous_code: Mapped[str | None] = mapped_column(String(12), default=None)
    reason: Mapped[str | None] = mapped_column(Text, default=None)
    facts_hash: Mapped[str] = mapped_column(String(64))
    # The tariff line as it stood when decided (code, description, edition, valid_from, valid_to).
    line: Mapped[dict[str, Any] | None] = mapped_column(JSONB, default=None)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(default=None)
