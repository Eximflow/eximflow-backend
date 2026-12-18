"""Separate conversation histories by effective access policy."""

import sqlalchemy as sa
from alembic import op

revision = "0917"
down_revision = "0916"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("purser_conversations", sa.Column("access_key", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("purser_conversations", "access_key")
