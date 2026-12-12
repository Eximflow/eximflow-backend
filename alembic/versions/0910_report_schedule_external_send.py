"""report schedule runs to outside recipients: the REPORT_EXPORT document type and the run's file

Revision ID: 0910
Revises: 0909
Create Date: 2026-12-12

Written by hand (ticket #891, ADR 0393 "Outside recipients", ADR 0076 amendment 3).

A report schedule run sent to an outside address goes through the workspace's connected mailbox,
which attaches documents (ADR 0108), so the run's file becomes a document of the new global type
`REPORT_EXPORT` ("Scheduled report"; not a compose type, so no compose CHECK list changes), and
`report_schedule_runs.document_id` points at it (`ON DELETE RESTRICT`, indexed). The table already
has row-level security; `document_types` is a global reference table. No cycle: `documents` has
no foreign key to runs.

The downgrade drops the index, the foreign key and the column, then removes the type unless a
document still uses it (the foreign key decides; forced RLS hides tenant rows from the owner).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0910"
down_revision: str | None = "0909"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "report_schedule_runs"
COLUMN = "document_id"
FK = "fk_report_schedule_runs_document_id_documents"
INDEX = "ix_report_schedule_runs_document_id"
DOC_TYPE = "REPORT_EXPORT"

REPORT_EXPORT_TYPE = """
INSERT INTO document_types
  (code, name, category, default_issuer_role, we_generate, directions, expected_fields,
   pack_code, description, sort_order, is_active)
SELECT
  'REPORT_EXPORT', 'Scheduled report', 'internal', NULL, true,
  ARRAY['export', 'import']::varchar[], ARRAY['document.date']::varchar[],
  '_global', 'A report file a report schedule sent to outside recipients',
  COALESCE((SELECT max(sort_order) FROM document_types), 0) + 10, true
ON CONFLICT (code) DO NOTHING
"""


def upgrade() -> None:
    op.execute(REPORT_EXPORT_TYPE)
    op.add_column(TABLE, sa.Column(COLUMN, sa.Uuid(), nullable=True))
    op.create_foreign_key(FK, TABLE, "documents", [COLUMN], ["id"], ondelete="RESTRICT")
    op.create_index(INDEX, TABLE, [COLUMN])


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE)
    op.drop_constraint(FK, TABLE, type_="foreignkey")
    op.drop_column(TABLE, COLUMN)
    # Kept while documents of the type exist (forced RLS hides them, so the foreign key decides).
    op.execute(
        f"DO $$ BEGIN DELETE FROM document_types WHERE code = '{DOC_TYPE}'; "
        "EXCEPTION WHEN foreign_key_violation THEN NULL; END $$"
    )
