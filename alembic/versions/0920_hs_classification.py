"""HS classification runs and decisions (ADR 0084 amendment 2): two tenant tables, forced RLS.

The app role cannot UPDATE either table: both are history."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from app.db.rls import APP_ROLE, tenant_rls_sql

revision = "0920"
down_revision = "0919"
branch_labels = None
depends_on = None

RUNS = "hs_classification_runs"
DECISIONS = "hs_classification_decisions"


def _ck(table: str, name: str, expr: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(expr, name=op.f(f"ck_{table}_{name}"))


def upgrade() -> None:
    t = RUNS
    op.create_table(
        t,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("country", sa.String(2), nullable=False),
        sa.Column("classified_on", sa.Date(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.Column("facts_hash", sa.String(64), nullable=False),
        sa.Column("facts", JSONB(), nullable=False),
        sa.Column("candidates", JSONB(), nullable=False),
        sa.Column("options", JSONB(), nullable=False),
        sa.Column("question", JSONB(), nullable=True),
        sa.Column("ai_run_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            name=op.f(f"fk_{t}_product_id_products"),
            ondelete="CASCADE",
        ),
        _ck(t, "country_format", "country ~ '^[A-Z]{2}$'"),
        _ck(t, "state_known", "state IN ('options', 'question', 'unresolved')"),
        _ck(t, "unresolved_reason", "(state = 'unresolved') = (reason IS NOT NULL)"),
    )
    op.create_index(op.f(f"ix_{t}_tenant_id"), t, ["tenant_id"])
    op.create_index(f"ix_{t}_product", t, ["product_id", "country", "created_at"])
    t = DECISIONS
    op.create_table(
        t,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("country", sa.String(2), nullable=False),
        sa.Column("classified_on", sa.Date(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("code", sa.String(12), nullable=True),
        sa.Column("previous_code", sa.String(12), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("facts_hash", sa.String(64), nullable=False),
        sa.Column("line", JSONB(), nullable=True),
        sa.Column("decided_by", sa.Uuid(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{t}")),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            name=op.f(f"fk_{t}_product_id_products"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"], [f"{RUNS}.id"], name=op.f(f"fk_{t}_run_id_{RUNS}"), ondelete="SET NULL"
        ),
        _ck(t, "country_format", "country ~ '^[A-Z]{2}$'"),
        _ck(t, "outcome_known", "outcome IN ('approved', 'corrected', 'rejected')"),
        _ck(t, "code_unless_rejected", "(outcome = 'rejected') = (code IS NULL)"),
        _ck(t, "code_format", "code IS NULL OR code ~ '^[0-9]{6,12}$'"),
        _ck(t, "reason_given", "outcome = 'approved' OR reason IS NOT NULL"),
    )
    op.create_index(op.f(f"ix_{t}_tenant_id"), t, ["tenant_id"])
    op.create_index(f"ix_{t}_product", t, ["product_id", "country", "created_at"])
    for table in (RUNS, DECISIONS):
        for stmt in tenant_rls_sql(table):
            op.execute(stmt)
        # History: rows are added, never edited. DELETE stays for erasing a workspace.
        op.execute(f"REVOKE UPDATE ON {table} FROM {APP_ROLE}")


def downgrade() -> None:
    op.drop_table(DECISIONS)
    op.drop_table(RUNS)
