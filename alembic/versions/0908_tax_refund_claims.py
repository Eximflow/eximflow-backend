"""tax refund claims (unutilised ITC refunds, RFD-01) and their stage events

Revision ID: 0908
Revises: 0904
Create Date: 2026-12-12

Written by hand (#867). The ticket reserved "0826"; that id was stale when it was built (dev head
0904), so the orchestrator assigned "0908".

- `tax_refund_claims` (tenant table, forced RLS, entity-scoped, ADR 0130: the `set_entity_id`
  trigger fills the entity when an insert gives none): one claim per scheme, tax id and period
  among live claims that aren't rejected or withdrawn.
- `tax_refund_claim_events` (tenant table, forced RLS): the claim's stages; a mistaken one is
  reversed with a reason, never deleted.

Reversible: the downgrade drops the events, then the claims (their trigger goes with them). No
shared table is changed.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.rls import tenant_rls_sql

revision: str = "0908"
down_revision: str | None = "0912"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CLAIMS = "tax_refund_claims"
EVENTS = "tax_refund_claim_events"
MONEY = sa.Numeric(precision=18, scale=4)
STATUSES = (
    "draft",
    "filed",
    "acknowledged",
    "deficiency_memo",
    "show_cause_notice",
    "provisionally_sanctioned",
    "sanctioned",
    "rejected",
    "paid",
    "withdrawn",
)
EVENT_KINDS = (
    "filed",
    "acknowledged",
    "deficiency_memo",
    "show_cause_notice",
    "reply_filed",
    "provisionally_sanctioned",
    "sanctioned",
    "rejected",
    "payment",
    "withdrawn",
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _ck(table: str, name: str, expr: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(expr, name=op.f(f"ck_{table}_{name}"))


def _not_negative(table: str, column: str) -> sa.CheckConstraint:
    return _ck(table, f"{column}_not_negative", f"{column} IS NULL OR {column} >= 0")


def upgrade() -> None:
    t = CLAIMS
    op.create_table(
        t,
        sa.Column("pack_code", sa.String(length=8), nullable=False),
        sa.Column("scheme_code", sa.String(length=48), nullable=False),
        sa.Column("tax_id", sa.String(length=32), nullable=False),
        sa.Column("period_from", sa.Date(), nullable=False),
        sa.Column("period_to", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("inputs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("working", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("calculated_amount", MONEY, nullable=False),
        sa.Column(
            "status", sa.String(length=32), server_default=sa.text("'draft'"), nullable=False
        ),
        sa.Column("arn", sa.String(length=64), nullable=True),
        sa.Column("filed_on", sa.Date(), nullable=True),
        sa.Column("claimed_amount", MONEY, nullable=True),
        sa.Column("provisional_amount", MONEY, nullable=True),
        sa.Column("sanctioned_amount", MONEY, nullable=True),
        sa.Column("received_amount", MONEY, server_default=sa.text("0"), nullable=False),
        sa.Column("reply_due_on", sa.Date(), nullable=True),
        sa.Column("filing_deadline", sa.Date(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        _ck(t, "status_valid", _in("status", STATUSES)),
        _ck(t, "scheme_code_format", "scheme_code ~ '^[A-Z][A-Z0-9_]{1,47}$'"),
        _ck(t, "currency_format", "currency ~ '^[A-Z]{3}$'"),
        _ck(t, "period_order", "period_to >= period_from"),
        _ck(t, "calculated_not_negative", "calculated_amount >= 0"),
        _not_negative(t, "claimed_amount"),
        _not_negative(t, "provisional_amount"),
        _not_negative(t, "sanctioned_amount"),
        _ck(t, "received_not_negative", "received_amount >= 0"),
        sa.ForeignKeyConstraint(
            ["entity_id"],
            ["legal_entities.id"],
            name=op.f(f"fk_{t}_entity_id_legal_entities"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
    )
    op.create_index(op.f(f"ix_{t}_tenant_id"), t, ["tenant_id"])
    op.create_index(op.f(f"ix_{t}_entity_id"), t, ["entity_id"])
    op.create_index(
        "uq_tax_refund_claims_period",
        t,
        ["tenant_id", "scheme_code", "tax_id", "period_from", "period_to"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL AND status NOT IN ('rejected', 'withdrawn')"),
    )
    op.create_index("ix_tax_refund_claims_status", t, ["tenant_id", "status", "reply_due_on"])
    op.create_index("ix_tax_refund_claims_recent", t, ["tenant_id", "created_at", "id"])
    # The caller's chosen entity, else the workspace default, when an insert gives none.
    op.execute(
        f"CREATE TRIGGER trg_{t}_entity BEFORE INSERT ON {t} "
        "FOR EACH ROW EXECUTE FUNCTION set_entity_id()"
    )
    for statement in tenant_rls_sql(t):
        op.execute(statement)

    e = EVENTS
    op.create_table(
        e,
        sa.Column("claim_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("on", sa.Date(), nullable=False),
        sa.Column("reference", sa.String(length=64), nullable=True),
        sa.Column("amount", MONEY, nullable=True),
        sa.Column("reply_due_on", sa.Date(), nullable=True),
        sa.Column("note", sa.String(length=1000), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reversal_reason", sa.String(length=500), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _ck(e, "kind_valid", _in("kind", EVENT_KINDS)),
        _ck(e, "amount_positive", "amount IS NULL OR amount > 0"),
        _ck(e, "reversal_has_reason", "(reversed_at IS NULL) = (reversal_reason IS NULL)"),
        sa.ForeignKeyConstraint(
            ["claim_id"],
            [f"{CLAIMS}.id"],
            name=op.f(f"fk_{e}_claim_id_{CLAIMS}"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{e}")),
    )
    op.create_index(op.f(f"ix_{e}_tenant_id"), e, ["tenant_id"])
    op.create_index(op.f(f"ix_{e}_claim_id"), e, ["claim_id"])
    op.create_index("ix_tax_refund_claim_events_claim", e, ["tenant_id", "claim_id", "created_at"])
    for statement in tenant_rls_sql(e):
        op.execute(statement)


def downgrade() -> None:
    # Dropping a table drops its indexes, constraints, trigger, grants and policy with it.
    op.drop_table(EVENTS)
    op.drop_table(CLAIMS)
