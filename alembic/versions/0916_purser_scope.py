"""Separate Purser histories by legal entity access."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0916"
down_revision = "0909"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "purser_conversations", sa.Column("entity_access", ARRAY(sa.Uuid()), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("purser_conversations", "entity_access")
