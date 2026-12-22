"""National tariff lines carry the dates they are in force (ADR 0084 amendment).

`valid_from` joins the primary key, so a code that is withdrawn and later comes back keeps both
periods. Existing rows take their dates from the edition text the seed wrote ("w.e.f. <date>",
"omitted from <date>"); a row whose edition names no date starts today, the first day we can vouch
for it. The next `python -m app.seed reference` loads the same dates from the file.
"""

import sqlalchemy as sa
from alembic import op

revision = "0919"
down_revision = "0918"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tariff_lines", sa.Column("valid_from", sa.Date(), nullable=True))
    op.add_column("tariff_lines", sa.Column("valid_to", sa.Date(), nullable=True))
    op.execute(
        r"""
        UPDATE tariff_lines SET
          valid_from = COALESCE(
            substring(edition from 'w\.e\.f\. (\d{4}-\d{2}-\d{2})')::date, CURRENT_DATE),
          valid_to = substring(edition from 'omitted from (\d{4}-\d{2}-\d{2})')::date - 1
        """
    )
    op.alter_column("tariff_lines", "valid_from", nullable=False)
    op.drop_constraint(op.f("pk_tariff_lines"), "tariff_lines", type_="primary")
    op.create_primary_key(
        op.f("pk_tariff_lines"), "tariff_lines", ["country", "code", "valid_from"]
    )
    op.create_check_constraint(
        op.f("ck_tariff_lines_valid_period"),
        "tariff_lines",
        "valid_to IS NULL OR valid_to >= valid_from",
    )


def downgrade() -> None:
    # The old key holds one row per code: keep each code's latest period.
    op.execute(
        """
        DELETE FROM tariff_lines t USING tariff_lines later
        WHERE later.country = t.country AND later.code = t.code
          AND later.valid_from > t.valid_from
        """
    )
    op.drop_constraint(op.f("ck_tariff_lines_valid_period"), "tariff_lines", type_="check")
    op.drop_constraint(op.f("pk_tariff_lines"), "tariff_lines", type_="primary")
    op.create_primary_key(op.f("pk_tariff_lines"), "tariff_lines", ["country", "code"])
    op.drop_column("tariff_lines", "valid_to")
    op.drop_column("tariff_lines", "valid_from")
