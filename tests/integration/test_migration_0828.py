"""Migration 0828 (#659, ADR 0217): `whatsapp_member` joins the thread channel CHECKs of
`message_threads` and the partitioned `messages`, and `messages.sent_by_user_id` arrives. The
downgrade refuses while a row uses the channel; after the row is removed it restores the CHECKs
(other values intact) and drops the column. On a database of its own (`private_stack`)."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.conftest import PrivateStack, Workspace

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]
CHANNEL = "whatsapp_member"
TABLES = ("message_threads", "messages")


def _config(stack: PrivateStack) -> tuple[Config, str]:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = stack.settings.postgres_migrate_dsn
    script = ScriptDirectory.from_config(cfg).get_revision("0828")
    assert script is not None
    assert isinstance(script.down_revision, str)
    return cfg, script.down_revision


async def _migrate(engine: AsyncEngine, step: Any, cfg: Config, target: str) -> None:
    try:
        await asyncio.to_thread(step, cfg, target)
    finally:
        await engine.dispose()


async def _version(engine: AsyncEngine) -> str:
    async with engine.connect() as conn:
        return str(await conn.scalar(text("SELECT version_num FROM alembic_version")))


async def _values(engine: AsyncEngine, table: str) -> set[str]:
    async with engine.connect() as conn:
        definition = await conn.scalar(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conname = :n AND conrelid = CAST(:t AS regclass)"
            ),
            {"n": f"ck_{table}_channel_valid", "t": table},
        )
    return set(re.findall(r"'([^']+)'", str(definition)))


async def _has_column(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        found = await conn.scalar(
            text(
                "SELECT count(*) FROM information_schema.columns"
                " WHERE table_name = 'messages' AND column_name = 'sent_by_user_id'"
            )
        )
    return bool(found)


async def _owner(engine: AsyncEngine, sql: str, **params: Any) -> None:
    """A statement over every workspace's rows, as the table owner (FORCE RLS lifted for it)."""
    async with engine.begin() as conn:
        for table in TABLES:
            await conn.execute(text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY"))
        await conn.execute(text(sql), params)
        for table in TABLES:
            await conn.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))


async def _member_rows(engine: AsyncEngine, tenant: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    thread = uuid.uuid4()
    await _owner(
        engine,
        "INSERT INTO message_threads (id, tenant_id, channel, provider, external_thread_id,"
        " participants, link_status, risk_flags, risk_details, held, candidate_refs,"
        " message_count, created_at, updated_at)"
        " VALUES (:id, :t, 'whatsapp_member', 'whatsapp', :ext, '{}', 'needs_linking', '{}',"
        " '[]', false, '[]', 1, now(), now())",
        id=thread,
        t=tenant,
        ext=f"member:{user}:wamid.0828",
    )
    await _owner(
        engine,
        "INSERT INTO messages (id, created_at, tenant_id, thread_id, channel, provider,"
        " direction, provider_message_id, is_forwarded, sent_by_user_id, to_addresses,"
        " cc_addresses, preview, headers, risk_flags, attachment_count)"
        " VALUES (:id, now(), :t, :th, 'whatsapp_member', 'whatsapp', 'inbound', 'wamid.0828',"
        " true, :u, '{}', '{}', '', '{}', '{}', 0)",
        id=uuid.uuid4(),
        t=tenant,
        th=thread,
        u=user,
    )
    return thread


async def test_0828_upgrade_downgrade_refusal(
    private_stack: PrivateStack, private_ws: Workspace
) -> None:
    engine = private_stack.owner_engine
    cfg, parent = _config(private_stack)
    before = {t: await _values(engine, t) for t in TABLES}
    # Upgraded (the template is at head): the value and the column are there, and a row is taken.
    for table in TABLES:
        assert CHANNEL in before[table]
        assert {"email", "whatsapp", "a2a"} <= before[table]
    assert await _has_column(engine)
    thread = await _member_rows(engine, private_ws.tenant_id, private_ws.owner_id)
    try:
        # Later migrations may sit on top of 0828: step down to it first.
        await _migrate(engine, command.downgrade, cfg, "0828")
        assert await _version(engine) == "0828"
        with pytest.raises(RuntimeError, match=r"0828 can't be downgraded: 1 row\(s\) in"):
            await _migrate(engine, command.downgrade, cfg, parent)
        assert await _version(engine) == "0828"
        assert await _has_column(engine)

        # Remove the history deliberately; the downgrade then goes through.
        await _owner(engine, "DELETE FROM message_threads WHERE id = :id", id=thread)
        await _migrate(engine, command.downgrade, cfg, parent)
        assert await _version(engine) == parent
        assert not await _has_column(engine)
        for table in TABLES:
            after = await _values(engine, table)
            assert after == before[table] - {CHANNEL}, table
        with pytest.raises(Exception, match="ck_message_threads_channel_valid"):
            await _member_rows(engine, private_ws.tenant_id, private_ws.owner_id)
    finally:
        await _migrate(engine, command.upgrade, cfg, "head")
    assert await _version(engine) != parent
    for table in TABLES:
        assert await _values(engine, table) == before[table]
    assert await _has_column(engine)
