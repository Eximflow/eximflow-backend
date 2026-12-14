"""Migration 0909 (report schedule alerts, #893): widens the `notifications.kind` CHECK by exactly
`report_schedule_problem`; the downgrade deletes those notifications and restores the CHECK."""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.test_migrations import ROOT, empty_db

__all__ = ["empty_db"]

PARENT = str(
    ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    .get_revision("0909")
    .down_revision
)
KIND = "report_schedule_problem"


async def _run(dsn: str, sql: str, **params: Any) -> list[Any]:
    engine = create_async_engine(dsn)
    tenant = params.pop("_tenant", uuid.uuid4())
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"SET LOCAL app.tenant_id = '{tenant}'"))
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


def _query(url: str, sql: str, **params: Any) -> list[Any]:
    return asyncio.run(_run(url, sql, **params))


_FILL = {
    "uuid": "gen_random_uuid()",
    "text": "'x'",
    "character varying": "'x'",
    "integer": "0",
    "bigint": "0",
    "smallint": "0",
    "numeric": "0",
    "boolean": "false",
    "jsonb": "'{}'::jsonb",
    "timestamp with time zone": "now()",
    "date": "current_date",
    "ARRAY": "'{}'",
    "bytea": "'\\x00'::bytea",
}


def _insert(url: str, table: str, tenant: uuid.UUID, **given: Any) -> None:
    """Insert one synthetic row; `given` holds the columns a CHECK or FK cares about, every other
    NOT NULL column without a default is filled generically."""
    cols = _query(
        url,
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = :t"
        " AND is_nullable = 'NO' AND column_default IS NULL AND is_generated = 'NEVER'",
        t=table,
    )
    values = {c: (f":{c}" if c in given else _FILL[str(d)]) for c, d in cols}
    for c in given:
        values.setdefault(c, f":{c}")
    names = ", ".join(values)
    _query(
        url,
        f"INSERT INTO {table} ({names}) VALUES ({', '.join(values.values())})",
        _tenant=tenant,
        **given,
    )


def _allowed(url: str) -> set[str]:
    [(definition,)] = _query(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conname = 'ck_notifications_kind_valid'",
    )
    return set(re.findall(r"'([^']+)'", str(definition)))


def test_round_trip(empty_db: Config) -> None:
    dsn = empty_db.attributes["dsn"]
    assert isinstance(dsn, SecretStr)
    url = dsn.get_secret_value()

    command.upgrade(empty_db, PARENT)
    tenant = uuid.uuid4()
    user_id = uuid.uuid4()
    _insert(url, "tenants", tenant, id=tenant, fiscal_year_start_month=1, status="active")
    _insert(url, "users", tenant, id=user_id)
    before = _allowed(url)
    assert KIND not in before

    command.upgrade(empty_db, "0909")
    assert _allowed(url) == before | {KIND}
    notification_id = uuid.uuid4()
    _insert(
        url,
        "notifications",
        tenant,
        id=notification_id,
        tenant_id=tenant,
        recipient_id=user_id,
        kind=KIND,
    )

    command.downgrade(empty_db, PARENT)
    assert _allowed(url) == before
    assert not _query(
        url, "SELECT 1 FROM notifications WHERE id = :i", i=notification_id, _tenant=tenant
    )
    command.upgrade(empty_db, "head")
    assert _allowed(url) == before | {KIND}
