"""Migration 0908 (#867): `tax_refund_claims` and `tax_refund_claim_events` with forced RLS, the
tenant policy, the entity trigger, their checks and indexes, and a clean downgrade and upgrade
again (on a database of its own)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.conftest import PrivateStack

ROOT = Path(__file__).resolve().parents[3]
TABLES = ("tax_refund_claims", "tax_refund_claim_events")
IN_TABLES = "('tax_refund_claims', 'tax_refund_claim_events')"


async def _flags(engine: AsyncEngine) -> dict[str, tuple[bool, bool]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
                " WHERE relname = ANY(:t) AND relkind = 'r'"
            ),
            {"t": list(TABLES)},
        )
        return {name: (bool(r), bool(f)) for name, r, f in rows.all()}


async def _names(engine: AsyncEngine, sql: str) -> set[str]:
    async with engine.connect() as conn:
        return set((await conn.execute(text(sql))).scalars())


async def _assert_created(engine: AsyncEngine) -> None:
    assert await _flags(engine) == {t: (True, True) for t in TABLES}
    policies = await _names(
        engine,
        "SELECT tablename FROM pg_policies WHERE policyname = 'tenant_isolation'"
        f" AND tablename IN {IN_TABLES}",
    )
    assert policies == set(TABLES)
    triggers = await _names(
        engine,
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'tax_refund_claims'::regclass"
        " AND NOT tgisinternal",
    )
    assert "trg_tax_refund_claims_entity" in triggers
    checks = await _names(
        engine,
        "SELECT conname FROM pg_constraint WHERE contype = 'c' AND conrelid IN"
        " ('tax_refund_claims'::regclass, 'tax_refund_claim_events'::regclass)",
    )
    assert {
        "ck_tax_refund_claims_status_valid",
        "ck_tax_refund_claims_scheme_code_format",
        "ck_tax_refund_claims_currency_format",
        "ck_tax_refund_claims_period_order",
        "ck_tax_refund_claims_calculated_not_negative",
        "ck_tax_refund_claims_claimed_amount_not_negative",
        "ck_tax_refund_claims_provisional_amount_not_negative",
        "ck_tax_refund_claims_sanctioned_amount_not_negative",
        "ck_tax_refund_claims_received_not_negative",
        "ck_tax_refund_claim_events_kind_valid",
        "ck_tax_refund_claim_events_amount_positive",
        "ck_tax_refund_claim_events_reversal_has_reason",
    } <= checks
    indexes = await _names(
        engine, f"SELECT indexname FROM pg_indexes WHERE tablename IN {IN_TABLES}"
    )
    assert {
        "uq_tax_refund_claims_period",
        "ix_tax_refund_claims_status",
        "ix_tax_refund_claims_recent",
        "ix_tax_refund_claims_entity_id",
        "ix_tax_refund_claim_events_claim",
        "ix_tax_refund_claim_events_claim_id",
    } <= indexes


async def test_round_trip(private_stack: PrivateStack) -> None:
    # On a database of its own: a downgrade on the shared one would empty later tables. The
    # upgrade itself ran into the template (one migration run per container).
    engine = private_stack.owner_engine
    await _assert_created(engine)

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = private_stack.settings.postgres_migrate_dsn
    script = ScriptDirectory.from_config(cfg).get_revision("0908")
    assert script is not None
    below = script.down_revision
    assert isinstance(below, str)
    try:
        # Step down to 0908 first: later migrations re-chained on top of it go before it.
        await asyncio.to_thread(command.downgrade, cfg, "0908")
        await asyncio.to_thread(command.downgrade, cfg, below)
        assert await _flags(engine) == {}
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
    await _assert_created(engine)
