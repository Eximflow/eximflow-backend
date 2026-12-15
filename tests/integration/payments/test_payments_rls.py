"""Row-level security for every payments table: tenant B can't read, change, delete or move tenant
A's rows, even with direct SQL as the app role. Plus model/migration parity for migration 0021."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from app.core.constants import ActorType
from app.core.tenancy import TenantContext
from app.db.base import Base
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.payments.support import (
    FX,
    INCENTIVES,
    INVOICES,
    NOW,
    PAYMENTS,
    REALISATION,
    customer,
    invoice,
    ok,
    party,
    payment,
    post,
    sales_order,
    shipment,
)

TABLES = (
    "invoices",
    "payments_received",
    "payment_allocations",
    "fx_rates",
    "payment_settings",
    "payment_reminders",
    "realisation_records",
    "incentive_claims",
)


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


@pytest.fixture
async def filled(client: httpx.AsyncClient, ws: Workspace) -> Workspace:
    """At least one row in every payments table for `ws` (an IN workspace)."""
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    ship = await shipment(client, ws, cust, so["id"])
    inv = await invoice(client, ws, so["id"], shipment_id=ship["id"], amount="100.00")
    late = await invoice(
        client, ws, so["id"], amount="100.00", issue_date="2026-10-01", payment_terms_days=30
    )
    await post(client, f"{INVOICES}/{late['id']}/reminders", {}, ws.headers())
    p = await payment(client, ws, "100.00")
    await post(
        client,
        f"{PAYMENTS}/{p['id']}/allocate",
        {"lines": [{"invoice_id": inv["id"], "amount": "100.00"}]},
        ws.headers(),
        200,
    )
    await post(
        client,
        FX,
        {"base": "EUR", "quote": "USD", "rate_date": "2026-12-01", "rate": "1.08"},
        ws.headers(),
    )
    ok(await client.get(f"{PAYMENTS}/settings", headers=ws.headers()))
    broker = await party(client, ws, "Synthetic CHA", ["customs_broker"], country="IN")
    await post(
        client,
        INCENTIVES,
        {"shipment_id": ship["id"], "programme_code": "DRAWBACK", "broker_party_id": broker},
        ws.headers(),
    )
    assert ok(await client.get(REALISATION, headers=ws.headers()))["items"]
    return ws


@pytest.mark.parametrize("table", TABLES)
async def test_tenant_sees_only_its_rows(
    filled: Workspace, other_ws: Workspace, table: str
) -> None:
    async with tenant_session(_ctx(filled), filled.sessions) as s:
        mine = (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
    async with tenant_session(_ctx(other_ws), other_ws.sessions) as s:
        theirs = (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
        updated = (
            await s.execute(text(f"UPDATE {table} SET updated_at = now() RETURNING id"))
        ).all()
        deleted = (await s.execute(text(f"DELETE FROM {table} RETURNING id"))).all()
    assert mine >= 1
    assert theirs == 0
    assert updated == []
    assert deleted == []
    async with tenant_session(_ctx(filled), filled.sessions) as s:
        assert (await s.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == mine


@pytest.mark.parametrize("table", TABLES)
async def test_cannot_move_rows_into_another_tenant(filled: Workspace, table: str) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(_ctx(filled), filled.sessions) as s:
            await s.execute(text(f"UPDATE {table} SET tenant_id = :other"), {"other": uuid.uuid4()})


async def test_cannot_insert_for_another_tenant(filled: Workspace, other_ws: Workspace) -> None:
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(_ctx(other_ws), other_ws.sessions) as s:
            await s.execute(
                text(
                    "INSERT INTO fx_rates (id, tenant_id, base, quote, rate_date, rate, source)"
                    " VALUES (:id, :t, 'EUR', 'USD', '2026-12-01', 1.1, 'manual')"
                ),
                {"id": uuid.uuid4(), "t": filled.tenant_id},
            )


@pytest.mark.parametrize("table", TABLES)
async def test_app_role_sees_nothing_without_a_tenant(
    filled: Workspace, app_engine: AsyncEngine, table: str
) -> None:
    async with app_engine.connect() as conn:
        assert (await conn.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one() == 0


async def test_other_tenant_gets_404_through_the_api(
    client: httpx.AsyncClient, filled: Workspace, other_ws: Workspace
) -> None:
    (inv, *_) = ok(await client.get(INVOICES, headers=filled.headers()))["items"]
    (pay, *_) = ok(await client.get(PAYMENTS, headers=filled.headers()))["items"]
    (claim,) = ok(await client.get(INCENTIVES, headers=filled.headers()))["items"]
    for url in (
        f"{INVOICES}/{inv['id']}",
        f"{PAYMENTS}/{pay['id']}",
        f"{PAYMENTS}/{pay['id']}/suggestions",
        f"{INCENTIVES}/{claim['id']}",
    ):
        assert (await client.get(url, headers=other_ws.headers())).status_code == 404, url
    assert ok(await client.get(INVOICES, headers=other_ws.headers()))["items"] == []
    assert ok(await client.get(REALISATION, headers=other_ws.headers()))["items"] == []
    (rec, *_) = ok(await client.get(REALISATION, headers=filled.headers()))["items"]
    target = f"{REALISATION}?realisation_id={rec['id']}"
    assert ok(await client.get(target, headers=filled.headers()))["items"] == [rec]
    assert ok(await client.get(target, headers=other_ws.headers()))["items"] == []
    wrong = f"{REALISATION}?realisation_id={pay['id']}"
    assert ok(await client.get(wrong, headers=filled.headers()))["items"] == []
    assert (await client.get(f"{target}&status=cancelled", headers=filled.headers())).json()[
        "items"
    ] == []


def _diff(conn: Connection) -> list[object]:
    ctx = MigrationContext.configure(conn, opts={"compare_type": True})
    tables = set(TABLES)

    def touches(d: object) -> bool:
        items = d if isinstance(d, list) else [d]
        for item in items:
            for part in item if isinstance(item, tuple) else (item,):
                if isinstance(part, str) and part in tables:
                    return True
                name = getattr(part, "name", None)
                table = getattr(getattr(part, "table", None), "name", None)
                if name in tables or table in tables:
                    return True
        return False

    return [d for d in compare_metadata(ctx, Base.metadata) if touches(d)]


async def test_migration_matches_the_models(owner_engine: AsyncEngine) -> None:
    async with owner_engine.connect() as conn:
        assert await conn.run_sync(_diff) == []
