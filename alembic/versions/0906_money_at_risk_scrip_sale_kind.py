"""money at risk kind scrip_sale_unpaid

Revision ID: 0906
Revises: 0907
Create Date: 2026-12-12

Written by hand (ticket #909, the pattern of migration 0904).

`money_at_risk_items.kind` CHECK is rebuilt from its live definition with `scrip_sale_unpaid`
added (the snapshot stores the kind like any other). No new table, no row-level security change.

The kind CHECK (ADR 0006: no Postgres enums) needs a migration. The id is the one the ticket
reserved; `down_revision` is the dev head when it was written, and the orchestrator re-chains it
in the train.

Downgrade deletes the `money_at_risk_items` rows of the kind (bookkeeping only; the next snapshot
rebuilds them) and rebuilds the CHECK without it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0906"
down_revision: str | None = "0913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ITEMS = "money_at_risk_items"
KIND_CHECK = "ck_money_at_risk_items_kind_valid"
NEW_KINDS = ("scrip_sale_unpaid",)


def _kinds() -> list[str]:
    """The values the kind CHECK allows today, read from the catalog."""
    definition = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c"
                " WHERE c.conrelid = CAST(:table AS regclass) AND c.conname = :name"
            ),
            {"table": ITEMS, "name": KIND_CHECK},
        )
        .scalar_one()
    )
    return list(dict.fromkeys(re.findall(r"'([a-z_]+)'", str(definition))))


def _set_kinds(values: Sequence[str]) -> None:
    listed = ", ".join(f"'{v}'" for v in values)
    op.execute(f"ALTER TABLE {ITEMS} DROP CONSTRAINT {KIND_CHECK}")
    op.execute(f"ALTER TABLE {ITEMS} ADD CONSTRAINT {KIND_CHECK} CHECK (kind IN ({listed}))")


def upgrade() -> None:
    kinds = _kinds()
    _set_kinds([*kinds, *(k for k in NEW_KINDS if k not in kinds)])


def downgrade() -> None:
    # FORCE RLS hides every tenant's rows even from the owner: lift it for the delete, inside the
    # migration's transaction.
    op.execute(f"ALTER TABLE {ITEMS} NO FORCE ROW LEVEL SECURITY")
    listed = ", ".join(f"'{k}'" for k in NEW_KINDS)
    op.execute(f"DELETE FROM {ITEMS} WHERE kind IN ({listed})")
    op.execute(f"ALTER TABLE {ITEMS} FORCE ROW LEVEL SECURITY")
    _set_kinds([k for k in _kinds() if k not in NEW_KINDS])
