"""Record legal entity access at export request time."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0918"
down_revision = "0917"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("exports", sa.Column("entity_access", ARRAY(sa.Uuid()), nullable=True))


def downgrade() -> None:
    op.drop_column("exports", "entity_access")
