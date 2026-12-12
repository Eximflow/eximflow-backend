"""report schedule alerts: notifications.kind gains report_schedule_problem

Revision ID: 0909
Revises: 0908
Create Date: 2026-12-12

Written by hand (ticket #893). The CHECK is read from the catalog and extended, so it composes
with other migrations that add kinds in either order. Downgrade deletes those notifications and
shrinks the CHECK. No new table, FK or RLS change.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0909"
down_revision: str | None = "0915"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOTIFICATION_KIND = "report_schedule_problem"


def _name(table: str, column: str) -> str:
    return f"ck_{table}_{column}_valid"


def _live_values(table: str, column: str) -> list[str]:
    """The values the column's CHECK allows today (whatever migrations ran before)."""
    definition = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = :name AND conrelid = CAST(:table AS regclass)"
            ),
            {"name": _name(table, column), "table": table},
        )
        .scalar_one()
    )
    return list(dict.fromkeys(re.findall(r"'([^']+)'", str(definition))))


def _set(table: str, column: str, values: Sequence[str]) -> None:
    allowed = ", ".join(f"'{v}'" for v in values)
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {_name(table, column)}")
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT {_name(table, column)} CHECK ({column} IN ({allowed}))"
    )


def _extend(table: str, column: str, *added: str) -> None:
    current = _live_values(table, column)
    _set(table, column, [*current, *(v for v in added if v not in current)])


def _shrink(table: str, column: str, *removed: str) -> None:
    _set(table, column, [v for v in _live_values(table, column) if v not in removed])


def _unforced(table: str, *statements: str) -> None:
    """Statements over every tenant's rows: FORCE RLS hides them even from the owner, so it is
    lifted for these statements, inside the migration's transaction."""
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    for statement in statements:
        op.execute(statement)
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _extend("notifications", "kind", NOTIFICATION_KIND)


def downgrade() -> None:
    _unforced("notifications", f"DELETE FROM notifications WHERE kind = '{NOTIFICATION_KIND}'")
    _shrink("notifications", "kind", NOTIFICATION_KIND)
