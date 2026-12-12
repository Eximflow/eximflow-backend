"""Migration 0910 (#891, ADR 0393 "Outside recipients"): the global `REPORT_EXPORT` document type
and `report_schedule_runs.document_id` (FK to documents, ON DELETE RESTRICT, indexed) arrive on
upgrade and are gone after the downgrade; the type stays while a document still uses it.
Runs on its own fresh database (never the shared one); rows are seeded as the superuser."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from tests.integration.lc.test_migration_0498 import run, scalar
from tests.integration.test_migrations import ROOT, _admin, _with_db

PARENT = str(
    ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    .get_revision("0910")
    .down_revision
)
TENANT = uuid.uuid4()
FK = "fk_report_schedule_runs_document_id_documents"
INDEX = "ix_report_schedule_runs_document_id"


@pytest.fixture(scope="module")
def db(stack_settings: Settings) -> Iterator[tuple[Config, str]]:
    name = f"mig0910_{uuid.uuid4().hex[:8]}"
    superuser = _with_db(
        stack_settings.postgres_migrate_dsn,
        user="postgres",
        password="postgres",
        database="postgres",
    )
    asyncio.run(_admin(superuser, f"CREATE DATABASE {name} OWNER eximflow_owner"))
    target_super = _with_db(
        stack_settings.postgres_migrate_dsn, user="postgres", password="postgres", database=name
    )
    asyncio.run(
        _admin(
            target_super,
            "ALTER SCHEMA public OWNER TO eximflow_owner",
            "GRANT USAGE ON SCHEMA public TO eximflow_app",
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        )
    )
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["dsn"] = SecretStr(
        _with_db(
            stack_settings.postgres_migrate_dsn,
            user="eximflow_owner",
            password="eximflow_owner",
            database=name,
        )
    )
    yield cfg, target_super
    asyncio.run(_admin(superuser, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))


def enforced(dsn: str, sql: str, **params: Any) -> None:
    """One statement with foreign keys enforced (`run` seeds in replica mode, which skips them)."""

    async def go() -> None:
        engine = create_async_engine(dsn)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(sql), params)
        finally:
            await engine.dispose()

    asyncio.run(go())


def has_column(dsn: str) -> bool:
    return bool(
        scalar(
            dsn,
            "SELECT count(*) FROM information_schema.columns WHERE table_name ="
            " 'report_schedule_runs' AND column_name = 'document_id'",
        )
    )


def fk_def(dsn: str) -> str | None:
    rows = run(
        dsn,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n",
        n=FK,
    )
    return str(rows[0][0]) if rows else None


def has_index(dsn: str) -> bool:
    return bool(scalar(dsn, "SELECT count(*) FROM pg_indexes WHERE indexname = :i", i=INDEX))


def doc_type(dsn: str) -> list[Any]:
    return run(
        dsn,
        "SELECT name, category, pack_code, we_generate, directions, is_active FROM document_types"
        " WHERE code = 'REPORT_EXPORT'",
    )


def insert_document(dsn: str) -> uuid.UUID:
    doc = uuid.uuid4()
    run(
        dsn,
        "INSERT INTO documents (id, tenant_id, lineage_id, document_type_code, source, status,"
        " storage_key, sha256, mime_type, size_bytes, original_filename, version, is_current,"
        " render_status) VALUES (:id, :t, :id, 'REPORT_EXPORT', 'received', 'issued', :key, :sha,"
        " 'text/csv', 10, 'order-book.csv', 1, true, 'pending')",
        id=doc,
        t=TENANT,
        key=f"documents/{doc}",
        sha="0" * 64,
    )
    return doc


def insert_run(dsn: str, document: uuid.UUID | None) -> uuid.UUID:
    schedule = uuid.uuid4()
    run(
        dsn,
        "INSERT INTO report_schedules (id, tenant_id, name, target, cadence, format, recipients,"
        " status, created_by, version) VALUES (:id, :t, 'Daily book', CAST(:target AS jsonb),"
        " CAST(:cadence AS jsonb), 'csv', CAST('[]' AS jsonb), 'active', :by, 1)",
        id=schedule,
        t=TENANT,
        by=uuid.uuid4(),
        target=json.dumps({"kind": "report", "report_key": "order-book"}),
        cadence=json.dumps({"frequency": "daily", "time": "09:00", "timezone": "UTC"}),
    )
    run_id = uuid.uuid4()
    run(
        dsn,
        "INSERT INTO report_schedule_runs (id, tenant_id, schedule_id, ran_at, status,"
        " recipient_count, trigger, document_id) VALUES (:id, :t, :s, now(), 'sent', 1,"
        " 'manual', :d)",
        id=run_id,
        t=TENANT,
        s=schedule,
        d=document,
    )
    return run_id


def test_round_trip(db: tuple[Config, str]) -> None:
    cfg, su = db
    command.upgrade(cfg, PARENT)
    assert not has_column(su)
    assert fk_def(su) is None
    assert not has_index(su)
    assert doc_type(su) == []

    command.upgrade(cfg, "0910")
    assert has_column(su)
    definition = fk_def(su)
    assert definition is not None
    assert "FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE RESTRICT" in definition
    assert has_index(su)
    [(name, category, pack, we_generate, directions, active)] = doc_type(su)
    assert (name, category, pack, we_generate, active) == (
        "Scheduled report",
        "internal",
        "_global",
        True,
        True,
    )
    assert sorted(directions) == ["export", "import"]
    # It sorts after every type that existed before.
    assert scalar(
        su,
        "SELECT sort_order > (SELECT max(sort_order) FROM document_types"
        " WHERE code <> 'REPORT_EXPORT') FROM document_types WHERE code = 'REPORT_EXPORT'",
    )

    document = insert_document(su)
    run_id = insert_run(su, document)
    # A run's file can't be deleted from under it.
    with pytest.raises(IntegrityError, match=FK):
        enforced(su, "DELETE FROM documents WHERE id = :d", d=document)
    insert_run(su, None)

    # Downgrade with a REPORT_EXPORT document still stored: the column goes, the type stays.
    command.downgrade(cfg, PARENT)
    assert not has_column(su)
    assert fk_def(su) is None
    assert not has_index(su)
    assert len(doc_type(su)) == 1
    assert scalar(su, "SELECT count(*) FROM report_schedule_runs WHERE id = :i", i=run_id) == 1

    # Upgrade again (the insert is idempotent), then downgrade with no document using the type.
    command.upgrade(cfg, "0910")
    assert has_column(su)
    assert has_index(su)
    assert len(doc_type(su)) == 1
    run(su, "DELETE FROM documents WHERE id = :d", d=document)
    command.downgrade(cfg, PARENT)
    assert doc_type(su) == []

    command.upgrade(cfg, "head")
    assert has_column(su)
    assert fk_def(su) is not None
    assert len(doc_type(su)) == 1
