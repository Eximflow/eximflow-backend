"""user channel retention: blank revoked numbers

Revision ID: 0914
Revises: 0912
Create Date: 2026-12-12

Written by hand (ticket #1076, ADR 0210 §7 / 0217).

`user_channels` is global and the app role has no DELETE, so retention blanks rows instead of
deleting them (outbox rows keep pointing at them):

- `address` becomes nullable; `address_erased_at` (nullable) says when it was blanked.
- `address_e164` is replaced by `address IS NULL OR address ~ '<E164>'`.
- `erased_only_when_revoked`: the address is NULL exactly when `address_erased_at` is set, and only
  a revoked link can be erased.

The downgrade refuses (RuntimeError naming 0914) while any row is blanked: a NOT NULL address
cannot be restored, and the erased numbers must not be invented back.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0914"
down_revision: str | None = "0828"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen here, like migration 0597: an applied migration must not follow a later constant.
E164_PATTERN = r"^\+[1-9][0-9]{6,14}$"
T = "user_channels"
E164 = "ck_user_channels_address_e164"
ERASED = "ck_user_channels_erased_only_when_revoked"


def upgrade() -> None:
    op.add_column(T, sa.Column("address_erased_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column(T, "address", existing_type=sa.String(length=16), nullable=True)
    op.drop_constraint(op.f(E164), T, type_="check")
    op.create_check_constraint(op.f(E164), T, f"address IS NULL OR address ~ '{E164_PATTERN}'")
    op.create_check_constraint(
        op.f(ERASED),
        T,
        "(address IS NULL) = (address_erased_at IS NOT NULL)"
        " AND (address_erased_at IS NULL OR revoked_at IS NOT NULL)",
    )


def downgrade() -> None:
    blanked = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {T} WHERE address IS NULL"))
    if blanked.scalar_one():
        raise RuntimeError(
            "0914 downgrade refused: some user_channels rows were erased (address IS NULL)"
            " and their numbers cannot be restored"
        )
    op.drop_constraint(op.f(ERASED), T, type_="check")
    op.drop_constraint(op.f(E164), T, type_="check")
    op.alter_column(T, "address", existing_type=sa.String(length=16), nullable=False)
    op.create_check_constraint(op.f(E164), T, f"address ~ '{E164_PATTERN}'")
    op.drop_column(T, "address_erased_at")
