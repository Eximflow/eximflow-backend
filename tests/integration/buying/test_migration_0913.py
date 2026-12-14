"""Migration 0913 (#485): the `tools` job-work goods class and the `JOB_WORK_CHALLAN` document type.

The row is seeded with the agreed values, the documents API accepts and lists uploads of the type,
the goods-class CHECK accepts `tools` and still refuses anything else, and the migration
downgrades to its parent (a tenant's `tools` issue becomes `capital_goods`, its stored challan
`OTHER`, the row gone) and upgrades again.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import make_url, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db.session import tenant_session
from tests.integration.buying.support import ctx
from tests.integration.buying.test_job_work_api import World, sent, w
from tests.integration.conftest import Workspace

# The documents module's fakes (storage, queue, scanner) for the upload test.
from tests.integration.documents.conftest import URL, app, queue, scanner, storage, uploaded
from tests.integration.links_support import new_shipment
from tests.integration.test_migrations import ROOT, empty_db

__all__ = ["app", "empty_db", "queue", "scanner", "storage", "w"]

CODE = "JOB_WORK_CHALLAN"
REVISION = "0913"
# 0913's parent wherever the chain puts it (the orchestrator may re-chain it at merge).
PARENT = (
    ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    .get_revision(REVISION)
    .down_revision
)
ROW_SQL = (
    "SELECT code, name, category, default_issuer_role, we_generate, directions, expected_fields,"
    " pack_code, description, sort_order, is_active FROM document_types WHERE code = :code"
)


async def test_ac5_row_seeded(owner_engine: AsyncEngine) -> None:
    async with owner_engine.connect() as conn:
        row = (await conn.execute(text(ROW_SQL), {"code": CODE})).mappings().one()
    assert dict(row) == {
        "code": CODE,
        "name": "Job work challan",
        "category": "transport",
        "default_issuer_role": None,
        "we_generate": False,
        "directions": ["export", "import"],
        "expected_fields": [
            "document.date",
            "shipper.name",
            "consignee.text",
            "goods.description",
        ],
        "pack_code": "IN",
        "description": (
            "Delivery challan for goods sent to or returned from a job worker without a tax invoice"
        ),
        "sort_order": 700,
        "is_active": True,
    }


async def test_ac5_upload_by_type(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await new_shipment(client, ws)
    body = await uploaded(
        client,
        ws,
        filename="job-work-challan.pdf",
        document_type_code=CODE,
        shipment_id=shipment,
        doc_number="JWC/26/0007",
    )
    assert body["document_type_code"] == CODE
    assert body["source"] == "received"

    listed = await client.get(
        URL,
        params={"shipment_id": str(shipment), "document_type_code": CODE},
        headers=ws.headers(),
    )
    assert listed.status_code == 200, listed.text
    assert [d["id"] for d in listed.json()["items"]] == [body["id"]]


async def test_ac5_check_widened(client: httpx.AsyncClient, ws: Workspace, w: World) -> None:
    _, iss, _ = await sent(client, ws, w, "10")
    update = text("UPDATE job_work_issues SET goods_class = :g WHERE id = :i")
    issue_id = uuid.UUID(iss["id"])
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(update, {"g": "tools", "i": issue_id})
        got = await s.execute(
            text("SELECT goods_class FROM job_work_issues WHERE id = :i"), {"i": issue_id}
        )
        assert got.scalar_one() == "tools"
    with pytest.raises(IntegrityError, match="ck_job_work_issues_goods_class_valid"):
        async with tenant_session(ctx(ws), ws.sessions) as s:
            await s.execute(update, {"g": "moulds", "i": issue_id})


async def _run(dsn: str, *statements: tuple[str, dict[str, Any]]) -> list[Any]:
    engine = create_async_engine(dsn)
    try:
        async with engine.begin() as conn:
            rows: list[Any] = []
            for sql, params in statements:
                result = await conn.execute(text(sql), params)
                rows = list(result.all()) if result.returns_rows else []
            return rows
    finally:
        await engine.dispose()


def _one(dsn: str, sql: str, **params: Any) -> list[Any]:
    return asyncio.run(_run(dsn, (sql, params)))


def _codes(url: str) -> list[Any]:
    return _one(url, "SELECT code FROM document_types WHERE code = :c", c=CODE)


TENANT = "00000000000000000000000000000913"
DOCUMENT = "000000000000000000000000000009d3"
ISSUE = "000000000000000000000000000009a3"
SEED_TENANT = (
    "INSERT INTO tenants (id, name, slug, status, home_cell, country, base_currency, timezone,"
    " locale, fiscal_year_start_month, trade_roles, signatories) VALUES"
    " (:t, 'syn', 'syn-0913', 'active', 'it-1', 'DE', 'EUR', 'UTC', 'en', 1,"
    " ARRAY['exporter'], '[]'::jsonb)"
)
SEED_DOCUMENT = (
    "INSERT INTO documents (id, tenant_id, lineage_id, version, is_current, document_type_code,"
    " source, status, storage_key, sha256, mime_type, size_bytes, original_filename,"
    " render_status) VALUES (:d, :t, :d, 1, true, :c, 'received', 'issued', 'syn/0913.pdf',"
    " repeat('a', 64), 'application/pdf', 1, 'job-work-challan.pdf', 'ready')"
)
# Only the issue row matters here: the foreign keys (order, product) are skipped for this one
# transaction (replica role, superuser only), the CHECKs still apply.
SEED_ISSUE = (
    "INSERT INTO job_work_issues (id, tenant_id, order_id, product_id, quantity, unit,"
    " goods_class, issued_on) VALUES (:i, :t, gen_random_uuid(), gen_random_uuid(), 1, 'PCE',"
    " 'tools', DATE '2026-12-01')"
)


def test_ac5_downgrade_and_upgrade(empty_db: Config) -> None:
    dsn = empty_db.attributes["dsn"]
    assert isinstance(dsn, SecretStr)
    url = dsn.get_secret_value()
    assert isinstance(PARENT, str)
    command.upgrade(empty_db, PARENT)
    assert _codes(url) == []

    command.upgrade(empty_db, REVISION)
    assert _codes(url) == [(CODE,)]

    # A tenant's `tools` issue and stored challan, written past RLS as the cluster superuser.
    superuser = make_url(url).set(username="postgres", password="postgres")
    admin = superuser.render_as_string(hide_password=False)
    _one(admin, SEED_TENANT, t=TENANT)
    _one(admin, SEED_DOCUMENT, d=DOCUMENT, t=TENANT, c=CODE)
    asyncio.run(
        _run(
            admin,
            ("SET LOCAL session_replication_role = replica", {}),
            (SEED_ISSUE, {"i": ISSUE, "t": TENANT}),
        )
    )

    command.downgrade(empty_db, PARENT)
    assert _codes(url) == []
    issue_sql = "SELECT goods_class FROM job_work_issues WHERE id = :i"
    assert _one(admin, issue_sql, i=ISSUE) == [("capital_goods",)]
    doc_sql = "SELECT document_type_code FROM documents WHERE id = :d"
    assert _one(admin, doc_sql, d=DOCUMENT) == [("OTHER",)]
    forced = _one(
        url,
        "SELECT relname, relforcerowsecurity FROM pg_class"
        " WHERE relname IN ('documents', 'job_work_issues') ORDER BY relname",
    )
    assert forced == [("documents", True), ("job_work_issues", True)]
    check = _one(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conname = 'ck_job_work_issues_goods_class_valid'",
    )
    assert len(check) == 1
    assert "tools" not in check[0][0]

    command.upgrade(empty_db, REVISION)
    assert _codes(url) == [(CODE,)]
    check = _one(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
        " WHERE conname = 'ck_job_work_issues_goods_class_valid'",
    )
    assert len(check) == 1
    assert "'tools'" in check[0][0]
    command.upgrade(empty_db, "head")
