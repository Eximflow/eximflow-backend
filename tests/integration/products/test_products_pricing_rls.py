"""Row-level security for every tenant table of migrations 0050 and 0920: another workspace can't read,
change or delete them even with direct SQL as the app role, nor insert rows into this one; the
reference table `tariff_lines` is read-only for the app; the record subject CHECKs take
`price_list`."""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.products.hs_support import hs_decision, hs_run
from tests.integration.products.support import (
    PRODUCTS,
    line,
    match,
    ok,
    packing,
    party,
    price_list,
    product,
    save_lines,
)

pytestmark = pytest.mark.asyncio

TABLES = (
    "product_classifications",
    "product_units",
    "product_packings",
    "price_lists",
    "price_list_buyers",
    "price_list_lines",
    "price_list_breaks",
    "hs_classification_runs",
    "hs_classification_decisions",
)


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


@pytest.fixture
async def filled(client: httpx.AsyncClient, ws: Workspace) -> Workspace:
    """A row in every new table for `ws`."""
    h = ws.headers()
    p = await product(client, ws)
    await ok(
        await client.put(
            f"{PRODUCTS}/{p['id']}/classifications/IN", json={"export_code": "29141100"}, headers=h
        ),
        201,
    )
    await ok(
        await client.put(
            f"{PRODUCTS}/{p['id']}/units",
            json={"conversions": [{"unit": "TNE"}]},
            headers={**h, **match(1)},
        )
    )
    d = await packing(client, ws, p["id"])
    buyer = await party(client, ws)
    pl = await price_list(client, ws, buyer_ids=[buyer["id"]])
    await save_lines(
        client,
        ws,
        pl,
        [line(p["id"], packing_id=d["id"], breaks=[{"min_quantity": "10", "unit_price": "1"}])],
    )
    await hs_run(ws, p["id"], "29141100")
    await hs_decision(ws, p["id"], code="29141100")
    return ws


@pytest.mark.parametrize("table", TABLES)
async def test_tenant_sees_and_touches_only_its_rows(
    filled: Workspace, other_ws: Workspace, table: str
) -> None:
    async with tenant_session(_ctx(filled), filled.sessions) as s:
        mine = (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
    async with tenant_session(_ctx(other_ws), other_ws.sessions) as s:
        theirs = (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
        updated = (
            await s.execute(text(f"UPDATE {table} SET created_at = now() RETURNING id"))
        ).all()
        deleted = (await s.execute(text(f"DELETE FROM {table} RETURNING id"))).all()
    assert mine >= 1
    assert (theirs, updated, deleted) == (0, [], [])
    async with tenant_session(_ctx(filled), filled.sessions) as s:
        assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == mine


async def test_cannot_write_a_row_for_another_tenant(
    filled: Workspace, other_ws: Workspace
) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(_ctx(other_ws), other_ws.sessions) as s:
            await s.execute(
                text(
                    "INSERT INTO price_lists (id, tenant_id, ref, name, status, currency, countries,"
                    " version, created_at, updated_at)"
                    " VALUES (:id, :tenant, 'PRL-X', 'x', 'draft', 'USD', '{}', 1, now(), now())"
                ),
                {"id": uuid.uuid4(), "tenant": filled.tenant_id},
            )


async def test_tariff_lines_are_read_only_reference_data(app_engine: AsyncEngine) -> None:
    async with app_engine.connect() as conn:
        count = (await conn.execute(text("SELECT count(*) FROM tariff_lines"))).scalar_one()
        assert count >= 30
    with pytest.raises(DBAPIError, match="permission denied"):
        async with app_engine.begin() as conn:
            await conn.execute(text("DELETE FROM tariff_lines"))


async def test_subject_checks_accept_price_list(owner_engine: AsyncEngine) -> None:
    async with owner_engine.connect() as conn:
        for table in ("comments", "file_links", "interactions"):
            definition = (
                await conn.execute(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = CAST(:t AS regclass) AND conname = :n"
                    ),
                    {"t": table, "n": f"ck_{table}_subject_type_valid"},
                )
            ).scalar_one()
            assert "'price_list'" in definition
            assert "'company_registration'" in definition
