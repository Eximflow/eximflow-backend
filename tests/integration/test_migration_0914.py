"""Migration 0914 (#1076): `user_channels.address` becomes nullable with `address_erased_at`, and
two CHECKs tie them to a revoked link. The downgrade refuses while any number is blanked. Runs on
a database of its own (`private_stack`)."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from tests.integration.conftest import PrivateStack, provision_workspace

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
REVISION = "0914"


async def _insert(
    engine: AsyncEngine,
    user_id: uuid.UUID,
    *,
    address: str | None,
    erased: bool = False,
    revoked: bool = False,
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO user_channels (id, user_id, channel, address, address_erased_at,"
                " revoked_at) VALUES (gen_random_uuid(), :u, 'whatsapp', :a, :e, :r)"
            ),
            {
                "u": user_id,
                "a": address,
                "e": clock.now() if erased else None,
                "r": clock.now() if revoked else None,
            },
        )


async def _nullable(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        value: Any = await conn.scalar(
            text(
                "SELECT is_nullable = 'YES' FROM information_schema.columns"
                " WHERE table_name = 'user_channels' AND column_name = 'address'"
            )
        )
    return bool(value)


async def _has_erased_column(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        found = await conn.scalar(
            text(
                "SELECT count(*) FROM information_schema.columns"
                " WHERE table_name = 'user_channels' AND column_name = 'address_erased_at'"
            )
        )
    return bool(found)


async def test_ac1_0914_upgrade_downgrade_refusal(private_stack: PrivateStack) -> None:
    engine = private_stack.owner_engine
    ws = await provision_workspace(private_stack.api_sessions)
    assert await _nullable(engine)
    assert await _has_erased_column(engine)

    # The CHECKs: a number or a blanked revoked row are fine; the rest are refused.
    await _insert(engine, ws.owner_id, address="+971501234567", revoked=True)
    await _insert(engine, ws.owner_id, address=None, erased=True, revoked=True)
    for bad in (
        {"address": None},  # NULL address without the erased stamp
        {"address": "+971501234568", "erased": True, "revoked": True},  # stamp with a number
        {"address": None, "erased": True},  # erased but live
        {"address": "12345"},  # not E.164
    ):
        with pytest.raises(DBAPIError):
            await _insert(engine, ws.owner_id, **bad)  # type: ignore[arg-type]

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = private_stack.settings.postgres_migrate_dsn
    script = ScriptDirectory.from_config(cfg).get_revision(REVISION)
    assert script is not None
    below = script.down_revision
    assert isinstance(below, str)  # re-chained at each train: never a literal id
    try:
        # Refused while a number is blanked, naming the migration.
        with pytest.raises(RuntimeError, match=REVISION):
            await asyncio.to_thread(command.downgrade, cfg, below)
        await engine.dispose()
        assert await _nullable(engine)
        # Without blanked rows it goes down and restores the old column and CHECK.
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM user_channels WHERE address IS NULL"))
        await asyncio.to_thread(command.downgrade, cfg, below)
        await engine.dispose()
        assert not await _nullable(engine)
        assert not await _has_erased_column(engine)
        with pytest.raises(DBAPIError):
            await _insert(engine, ws.owner_id, address=None)
    finally:
        await asyncio.to_thread(command.upgrade, cfg, "head")
        await engine.dispose()
    assert await _nullable(engine)
    assert await _has_erased_column(engine)
    await _insert(engine, ws.owner_id, address=None, erased=True, revoked=True)
