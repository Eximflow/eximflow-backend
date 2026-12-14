"""job work: the tools goods class and the JOB_WORK_CHALLAN document type

Revision ID: 0913
Revises: 0907
Create Date: 2026-12-12

Written by hand (#485, ADR 0414 Amendment 1). `job_work_issues.goods_class` gains `tools`
("Moulds, dies, jigs, fixtures and tools"): a pack may give that class no return period (India's
CGST Act s.143(1) excludes them from the one- and three-year limits). The CHECK keeps its name
`ck_job_work_issues_goods_class_valid` (0530, `enum_check` in `app/db/base.py`).

`JOB_WORK_CHALLAN` ("Job work challan", India's delivery challan under CGST Rules r.45 and r.55)
is a received/kept document (`we_generate = false`), so the generated-document
`document_type_code` CHECK lists (0441/0716) are not extended. `documents.document_type_code` is a
foreign key to `document_types.code`, so the row alone lets uploads use the type.

Reversible, not refused: the downgrade turns every tenant's `tools` issues into `capital_goods`
(rows and files stay, the class is coarser), recreates the CHECK with the two old values, retypes
stored `JOB_WORK_CHALLAN` documents to `OTHER` (as 0585 does), then deletes exactly this row.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0913"
down_revision: str | None = "0908"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "job_work_issues"
CHECK = "ck_job_work_issues_goods_class_valid"
OLD_CLASSES = ("input", "capital_goods")
NEW_CLASSES = ("input", "capital_goods", "tools")
DOC_TYPE = "JOB_WORK_CHALLAN"

CHALLAN_TYPE = """
INSERT INTO document_types
  (code, name, category, default_issuer_role, we_generate, directions, expected_fields,
   pack_code, description, sort_order, is_active)
VALUES
  ('JOB_WORK_CHALLAN', 'Job work challan', 'transport', NULL, false,
   ARRAY['export', 'import']::varchar[],
   ARRAY['document.date', 'shipper.name', 'consignee.text', 'goods.description']::varchar[],
   'IN',
   'Delivery challan for goods sent to or returned from a job worker without a tax invoice',
   700, true)
ON CONFLICT (code) DO NOTHING
"""


def _in(values: Sequence[str]) -> str:
    return "goods_class IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _check(values: Sequence[str]) -> None:
    op.drop_constraint(op.f(CHECK), TABLE, type_="check")
    op.create_check_constraint(op.f(CHECK), TABLE, _in(values))


def _unforced(table: str, statement: str) -> None:
    """A statement over every tenant's rows: FORCE RLS hides them even from the owner, so it is
    lifted for this one statement, inside the migration's transaction."""
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(statement)
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    _check(NEW_CLASSES)
    op.execute(CHALLAN_TYPE)


def downgrade() -> None:
    _unforced(
        TABLE, f"UPDATE {TABLE} SET goods_class = 'capital_goods' WHERE goods_class = 'tools'"
    )
    _check(OLD_CLASSES)
    # As 0585: stored challans become `OTHER` documents (deleting them would lose customer files).
    _unforced(
        "documents",
        f"UPDATE documents SET document_type_code = 'OTHER' WHERE document_type_code = '{DOC_TYPE}'",
    )
    op.execute(f"DELETE FROM document_types WHERE code = '{DOC_TYPE}'")
