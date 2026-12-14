"""Rows a refusing downgrade would block on.

Some migrations refuse to downgrade while rows use the values they added (0610, 0612, 0614, 0890):
the refusals are by design. Earlier tests in the same shard leave such rows in the SHARED test database,
so a test that round-trips that database (downgrade, then upgrade back) calls
`clear_downgrade_blockers` first, or the downgrade raises midway and leaves the database at a
mid-chain revision for every later test.

The conditions come from the migration files themselves (loaded by path), so they cannot drift.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _migration(prefix: str) -> ModuleType:
    (path,) = VERSIONS.glob(f"{prefix}_*.py")
    spec = importlib.util.spec_from_file_location(f"downgrade_blocker_{prefix}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _literal(prefix: str, snippet: str) -> str:
    """A condition the migration hard-codes inside its downgrade check (no constant to import):
    fail loudly if the migration stops containing it, so the helper cannot silently drift."""
    (path,) = VERSIONS.glob(f"{prefix}_*.py")
    assert snippet in path.read_text(), (
        f"{path.name} no longer checks `{snippet}`: update the helper"
    )
    return snippet


def clear_downgrade_blockers_sync(conn: Connection) -> None:
    """Delete, as the table owner, the rows 0460, 0491, 0498, 0610, 0612, 0614 and 0828 refuse to
    downgrade over (children that reference them with RESTRICT keys first); 0890's custom
    package-type codes on packings are rewritten to a Rec 21 code instead (keys stay intact)."""
    m0491, m0610, m0612, m0614 = (_migration(p) for p in ("0491", "0610", "0612", "0614"))
    m0890 = _migration("0890")
    approvals = f"({m0612.IN_USE['approvals']}) OR action_type = '{m0614.ACTION}'"
    applicant = _literal("0498", "role = 'applicant'")
    service = _literal("0460", "kind = 'service'")
    lcs = f"(SELECT id FROM letters_of_credit WHERE {applicant})"
    bills = f"(SELECT id FROM vendor_bills WHERE {service})"
    # (table, statement, kind): "delete" or "update" statements, in dependency order.
    steps: list[tuple[str, str]] = [
        (m0614.TABLE, f"DELETE FROM {m0614.TABLE}"),
        (
            "outbound_messages",
            f"DELETE FROM outbound_messages WHERE approval_id IN "
            f"(SELECT id FROM approvals WHERE {approvals})",
        ),
        ("approvals", f"DELETE FROM approvals WHERE {approvals}"),
        (m0610.TABLE, f"DELETE FROM {m0610.TABLE} WHERE {m0610.COLUMN} = '{m0610.VALUE}'"),
        *((t, f"DELETE FROM {t} WHERE {c}") for t, c in m0612.IN_USE.items() if t != "approvals"),
        # --- #659 member WhatsApp: threads and messages on `whatsapp_member` (0828).
        *((t, f"DELETE FROM {t} WHERE {c}") for t, c in _migration("0828").IN_USE.items()),
        ("tasks", f"DELETE FROM tasks WHERE source = '{m0491.ADDED}'"),
        (
            "job_work_order_bills",
            f"DELETE FROM job_work_order_bills WHERE vendor_bill_id IN {bills}",
        ),
        (
            "outgoing_payments",
            f"UPDATE outgoing_payments SET vendor_bill_id = NULL WHERE vendor_bill_id IN {bills}",
        ),
        ("vendor_bills", f"DELETE FROM vendor_bills WHERE {service}"),
        ("bank_submissions", f"DELETE FROM bank_submissions WHERE lc_id IN {lcs}"),
        ("bank_guarantees", f"DELETE FROM bank_guarantees WHERE lc_id IN {lcs}"),
        ("shipments", f"UPDATE shipments SET lc_id = NULL WHERE lc_id IN {lcs}"),
        ("letters_of_credit", f"DELETE FROM letters_of_credit WHERE {applicant}"),
        *(
            (
                m0890.TABLE,
                f"UPDATE {m0890.TABLE} SET {column} = 'CT' "
                f"WHERE {column} IS NOT NULL AND {column} !~ '{m0890.OLD_PATTERN}'",
            )
            for column in m0890.COLUMNS
        ),
    ]
    tables = list(dict.fromkeys(table for table, _ in steps))
    for table in tables:
        conn.execute(text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY"))
    # One transaction: a failing statement rolls the NO FORCE back with it.
    for _, statement in steps:
        conn.execute(text(statement))
    for table in tables:
        conn.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))


async def clear_downgrade_blockers(owner_engine: AsyncEngine) -> None:
    async with owner_engine.begin() as conn:
        await conn.run_sync(clear_downgrade_blockers_sync)
