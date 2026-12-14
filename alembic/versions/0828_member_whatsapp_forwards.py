"""member WhatsApp forwards: thread channel `whatsapp_member`, `messages.sent_by_user_id`

Revision ID: 0828
Revises: 0912
Create Date: 2026-12-12

Written by hand (ticket #659, ADR 0217; the pattern of migration 0612 for the shared CHECKs).

- `message_threads.channel` and `messages.channel` allow `whatsapp_member`. Each CHECK is rebuilt
  from what the database allows *now* (other modules extend it too). `messages` is partitioned:
  the CHECK on the parent reaches every partition.
- `messages.sent_by_user_id` (UUID, NULL, no default: metadata-only on Postgres; no foreign key,
  `messages` is partitioned and keeps its references FK-less like `connection_id`).

No new table, no row-level security change.

The downgrade refuses while a thread or message uses `whatsapp_member` (inbox history other
records point at); otherwise it drops the column and removes exactly that value from both CHECKs
(values other migrations added stay).
"""

from __future__ import annotations

import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0828"
down_revision: str | None = "0906"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHANNEL = "whatsapp_member"
COLUMN = "sent_by_user_id"
# (table, column) -> the values this migration adds to a CHECK other modules extend too.
ADDED: dict[tuple[str, str], tuple[str, ...]] = {
    ("message_threads", "channel"): (CHANNEL,),
    ("messages", "channel"): (CHANNEL,),
}
# Rows that make the downgrade refuse: history it must not delete.
IN_USE: dict[str, str] = {
    "message_threads": f"channel = '{CHANNEL}'",
    "messages": f"channel = '{CHANNEL}'",
}


def _in(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def _name(table: str, column: str) -> str:
    return f"ck_{table}_{column}_valid"


def _live_values(table: str, column: str) -> tuple[str, ...]:
    """The values the column's CHECK allows today (whatever migrations ran before)."""
    definition = str(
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
    return tuple(dict.fromkeys(re.findall(r"'([^']+)'", definition)))


def _set(table: str, column: str, values: Sequence[str]) -> None:
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {_name(table, column)}")
    op.execute(
        f"ALTER TABLE {table} ADD CONSTRAINT {_name(table, column)} "
        f"CHECK ({column} IN ({_in(values)}))"
    )


def _count(table: str, where: str) -> int:
    """Rows of every workspace: FORCE RLS hides them even from the owner, so it is lifted for
    this one statement, inside the migration's transaction."""
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    found = int(
        op.get_bind().execute(sa.text(f"SELECT count(*) FROM {table} WHERE {where}")).scalar_one()
    )
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    return found


def upgrade() -> None:
    for (table, column), values in ADDED.items():
        current = _live_values(table, column)
        _set(table, column, (*current, *(v for v in values if v not in current)))
    op.add_column("messages", sa.Column(COLUMN, sa.Uuid(), nullable=True))


def downgrade() -> None:
    for table, where in IN_USE.items():
        found = _count(table, where)
        if found:
            raise RuntimeError(
                f"Migration 0828 can't be downgraded: {found} row(s) in {table} use the channel "
                f"'{CHANNEL}' it added. They are inbox history; remove them deliberately first."
            )
    op.drop_column("messages", COLUMN)
    for (table, column), values in ADDED.items():
        _set(table, column, tuple(v for v in _live_values(table, column) if v not in values))
