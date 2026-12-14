"""Margin by shipment (RPT-12, #313, ADR 0394): per shipment the revenue, the costed and the actual
cost and margin, the variance and the cost group that drives it. The figures are the ones of
`GET /shipments/{id}/costs` and `/margin` (one definition of margin, ADR 0371), so each test reads
the same shipment from the endpoint and compares. Synthetic data only.

World: the #216 world (a USD workspace, an order of 1000 KGM at 3.00 USD with a stored cost sheet,
two shipments of 600 and 400 KGM). Shipment 1 is invoiced 1800.00 and billed 2000.00 of freight
(costed 720.00) and 100.00 of customs broker; shipment 2 has no invoice and no bill."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.payments.money_support import ctx
from tests.integration.payments.support import invoice
from tests.integration.payments.test_shipment_costs_api import (
    NOW,
    World,
    bill,
    build,
    service_line,
    to,
)
from tests.integration.payments.test_shipment_costs_api import ok as ok_json
from tests.integration.platform_access.support import create_role, member_with_role
from tests.integration.reports.support import (
    EXPORTS,
    counting,
    every_row,
    export_file,
    ok,
    report,
    run_export,
    shipment,
    total,
)

pytestmark = pytest.mark.asyncio
API = "/api/v1"
SHIP = f"{API}/shipments"
KEY = "margin"
D = Decimal
COSTS = {
    "costed_cost_base",
    "costed_margin",
    "actual_cost_base",
    "actual_margin",
    "variance_base",
    "variance_driver",
}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
async def usd(make_workspace: WorkspaceFactory) -> Workspace:
    return await make_workspace(country="IN", currency="USD")


@pytest.fixture
async def w(client: httpx.AsyncClient, usd: Workspace) -> World:
    world = await build(client, usd)
    await invoice(
        client, usd, world.order_id, shipment_id=world.s1, amount="1800.00", issue_date="2026-12-01"
    )
    await bill(
        client,
        world,
        service_line("freight", "2000.00", to(world.s1, "2000.00")),
        service_line("customs_broker", "100.00", to(world.s1, "100.00")),
    )
    return world


async def ref_of(client: httpx.AsyncClient, ws: Workspace, shipment_id: str) -> str:
    read = ok_json(await client.get(f"{SHIP}/{shipment_id}", headers=ws.headers()))
    return str(read["ref"])


async def endpoint(client: httpx.AsyncClient, ws: Workspace, shipment_id: str) -> dict[str, Any]:
    return dict(ok_json(await client.get(f"{SHIP}/{shipment_id}/margin", headers=ws.headers())))


def line(read: dict[str, Any], key: str) -> dict[str, Any]:
    return next(x for x in read["lines"] if x["key"] == key)


def by_ref(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["values"]["shipment"]: r["values"] for r in data["rows"]}


async def test_ac1_matches_margin_endpoint(
    client: httpx.AsyncClient, usd: Workspace, w: World
) -> None:
    h = usd.headers()
    row = by_ref(await report(client, h, KEY))[await ref_of(client, usd, w.s1)]
    read = await endpoint(client, usd, w.s1)
    # The margins are the endpoint's own.
    assert row["costed_margin"] == read["costed_margin_pct"]
    assert row["actual_margin"] == read["actual_margin_pct"]
    assert D(row["actual_margin"]) < D(row["costed_margin"])
    # Revenue: the invoice; costs: the cost lines of each side (`fx` excluded).
    assert abs(D(row["revenue_base"]) - D(line(read, "revenue")["actual"])) < D("0.01")
    cost_keys = [x["key"] for x in read["lines"] if x["kind"] == "cost" and x["key"] != "fx"]
    costed = sum((D(line(read, k)["costed"] or 0) for k in cost_keys), D(0))
    actual = sum((D(line(read, k)["actual"] or 0) for k in cost_keys), D(0))
    cent = D("0.01")
    assert abs(D(row["costed_cost_base"]) - costed) < cent
    assert abs(D(row["actual_cost_base"]) - actual) < cent
    assert actual == D("2100.00")
    # Variance is costed less actual (negative: the shipment cost more); freight is the cause
    # (2000.00 billed against 720.00 costed).
    assert abs(D(row["variance_base"]) - (costed - actual)) < cent
    assert D(row["variance_base"]) < 0
    assert row["variance_driver"] == "freight"
    # Amounts are exact, in the base currency, two decimals.
    assert row["actual_cost_base"] == "2100.00"
    # A shipment with nothing invoiced or billed has no margin and no variance to explain.
    quiet = by_ref(await report(client, h, KEY))[await ref_of(client, usd, w.s2)]
    assert quiet["actual_margin"] is None
    assert quiet["variance_base"] is None
    assert quiet["variance_driver"] is None


async def test_ac2_below_costed(client: httpx.AsyncClient, usd: Workspace, w: World) -> None:
    h = usd.headers()
    everything = await report(client, h, KEY)
    assert len(everything["rows"]) == 2
    only = await report(client, h, KEY, filters={"below_costed": True})
    assert [r["values"]["shipment"] for r in only["rows"]] == [await ref_of(client, usd, w.s1)]
    assert only["totals"]["count"] == 1
    # `false` is no filter.
    assert len((await report(client, h, KEY, filters={"below_costed": False}))["rows"]) == 2
    # The filter applies before paging: a page of one still finds it.
    paged = await every_row(client, h, KEY, filters={"below_costed": True}, limit=1)
    assert len(paged) == 1


async def test_ac4_cost_hiding(client: httpx.AsyncClient, usd: Workspace, w: World) -> None:
    viewer = await usd.add_member(Role.VIEWER)
    data = await report(client, viewer, KEY)
    keys = {c["key"] for c in data["columns"]}
    assert keys == {"shipment", "buyer", "etd"}
    assert data["costs_visible"] is False
    for row in data["rows"]:
        assert not set(row["values"]) & (COSTS | {"revenue_base"})
    assert not set(data["totals"]["values"]) & (COSTS | {"revenue_base"})
    # Hidden columns can't be filtered, grouped or sorted by either.
    for params in (
        {"filters": '{"below_costed": true}'},
        {"group_by": "variance_driver"},
        {"sort": "actual_margin"},
    ):
        r = await client.get(f"{API}/reports/{KEY}", params=params, headers=viewer)
        assert r.status_code == 422, (params, r.text)
    catalogue = await client.get(f"{API}/reports", headers=viewer)
    item = next(i for i in catalogue.json()["items"] if i["key"] == KEY)
    assert not {c["key"] for c in item["columns"]} & COSTS
    assert "variance_driver" not in {g["key"] for g in item["group_by"]}
    assert "below_costed" not in {f["key"] for f in item["filters"]}
    # The owner sees every column.
    full = await report(client, usd.headers(), KEY)
    assert {c["key"] for c in full["columns"]} >= COSTS | {"revenue_base"}


async def test_ac5_groups(client: httpx.AsyncClient, usd: Workspace, w: World) -> None:
    h = usd.headers()
    plain = await report(client, h, KEY)
    revenue = total(plain["totals"], "revenue_base")
    # The invoiced shipment 1800.00, the other its costed revenue (400 kg at 3.00).
    assert revenue == [("USD", "3000.00")]
    by_driver = await report(client, h, KEY, group_by="variance_driver")
    blocks = {g["key"]: g for g in by_driver["groups"]}
    assert {k: g["count"] for k, g in blocks.items()} == {"freight": 1, None: 1}
    assert blocks["freight"]["label"] == "Freight"
    assert total(blocks["freight"], "revenue_base") == [("USD", "1800.00")]
    assert total(blocks["freight"], "actual_cost_base") == [("USD", "2100.00")]
    by_buyer = await report(client, h, KEY, group_by="buyer")
    [only] = by_buyer["groups"]
    assert only["count"] == 2
    assert total(only, "revenue_base") == revenue
    assert total(only, "actual_cost_base") == total(plain["totals"], "actual_cost_base")
    by_month = await report(client, h, KEY, group_by="etd_month")
    assert sum(g["count"] for g in by_month["groups"]) == 2
    # Sorting by a computed column, then walking every page, keeps every row once.
    walked = await every_row(client, h, KEY, sort="-actual_cost_base", limit=1)
    assert [r["values"]["actual_cost_base"] for r in walked] == ["2100.00", None]
    ref = plain["rows"][0]["values"]["shipment"]
    found = await report(client, h, KEY, filters={"q": ref.lower()})
    assert [r["values"]["shipment"] for r in found["rows"]] == [ref]
    # Filters on the shipment: one buyer; an ETD range that excludes (no ETD is outside it).
    buyer_id = ok_json(await client.get(f"{SHIP}/{w.s1}", headers=h))["customer_id"]
    assert len((await report(client, h, KEY, filters={"buyer": buyer_id}))["rows"]) == 2
    other = "00000000-0000-0000-0000-000000000001"
    assert (await report(client, h, KEY, filters={"buyer": other}))["rows"] == []
    outside = {"etd": {"from": "2030-01-01"}}
    assert (await report(client, h, KEY, filters=outside))["rows"] == []


async def test_report_too_large(
    client: httpx.AsyncClient,
    usd: Workspace,
    w: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.services.report_service.REPORT_MARGIN_MAX_SHIPMENTS", 1)
    r = await client.get(f"{API}/reports/{KEY}", headers=usd.headers())
    assert r.status_code == 422, r.text
    assert r.json()["details"]["code"] == "report_too_large"
    # The refusal names what to do and is the same for the export.
    assert "Narrow" in r.json()["detail"]


async def test_ac6_export_isolation_queries(
    client: httpx.AsyncClient,
    usd: Workspace,
    w: World,
    other_ws: Workspace,
    api_engine: AsyncEngine,
    storage: FakeStorage,
    queue: FakeTaskQueue,
) -> None:
    h = usd.headers()
    # Exports to XLSX: the same columns and rows.
    job = await ok(
        await client.post(
            EXPORTS,
            json={"report": KEY, "format": "xlsx", "filters": {"below_costed": True}},
            headers=h,
        ),
        202,
    )
    assert await run_export(usd, storage, job["id"]) == "ready"
    got = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=h))
    assert got["status"] == "ready"
    assert got["row_count"] == 1
    from io import BytesIO

    from openpyxl import load_workbook

    sheet = load_workbook(BytesIO(await export_file(usd, storage, job["id"], ".xlsx"))).worksheets[
        0
    ]
    rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    header = rows[0]
    assert "Actual margin %" in header
    assert rows[1][header.index("Main driver")] in ("Freight", "freight")
    # Another workspace sees none of it.
    assert (await report(client, other_ws.headers(), KEY))["rows"] == []
    # The statements grow with the shipments worked out, within a fixed budget for each.
    with counting(api_engine) as few:
        await report(client, h, KEY)
    for _ in range(2):
        await shipment(client, usd, w.m.customer)
    with counting(api_engine) as many:
        data = await report(client, h, KEY)
    assert len(data["rows"]) == 4
    assert (len(many) - len(few)) / 2 <= 40


def at(day: str) -> datetime:
    return datetime.fromisoformat(f"{day}T06:00:00").replace(tzinfo=UTC)


async def set_etd(ws: Workspace, shipment_id: str, day: str | None) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET etd = CAST(:d AS timestamptz) WHERE id = CAST(:id AS uuid)"),
            {"d": None if day is None else at(day), "id": shipment_id},
        )


async def test_default_window_is_the_last_90_days_and_an_etd_filter_replaces_it(
    client: httpx.AsyncClient,
    usd: Workspace,
    w: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = usd.headers()
    # Today is 2026-12-10: shipment 1 is inside the window; shipment 2 and two more are older.
    old = [await shipment(client, usd, w.m.customer) for _ in range(2)]
    await set_etd(usd, w.s1, "2026-12-01")
    for sid in (w.s2, *old):
        await set_etd(usd, sid, "2026-03-01")
    monkeypatch.setattr("app.services.report_service.REPORT_MARGIN_MAX_SHIPMENTS", 2)
    # More shipments outside the window than the cap: the default view is still fine, and it
    # shows the window it applied.
    data = await report(client, h, KEY)
    assert [r["values"]["shipment"] for r in data["rows"]] == [await ref_of(client, usd, w.s1)]
    assert data["filters"]["etd"] == {"from": "2026-09-11", "to": "2026-12-10"}
    # An ETD filter replaces the default: the three old ones are over the cap of 2 (422); with
    # room for them the response shows that filter and not the default.
    wide = {"etd": {"from": "2026-01-01", "to": "2026-04-01"}}
    r = await client.get(f"{API}/reports/{KEY}", params={"filters": json.dumps(wide)}, headers=h)
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "report_too_large"
    monkeypatch.setattr("app.services.report_service.REPORT_MARGIN_MAX_SHIPMENTS", 5)
    older = await report(client, h, KEY, filters=wide)
    assert len(older["rows"]) == 3
    assert older["filters"]["etd"] == wide["etd"]
    # A shipment with no ETD yet belongs to no window and stays in the default view.
    await set_etd(usd, old[0], "2026-12-02")
    await set_etd(usd, old[1], None)
    refs = {r["values"]["shipment"] for r in (await report(client, h, KEY))["rows"]}
    assert refs == {await ref_of(client, usd, x) for x in (w.s1, old[0], old[1])}


async def test_each_column_follows_its_own_policy(
    client: httpx.AsyncClient, usd: Workspace, w: World
) -> None:
    ref = await ref_of(client, usd, w.s1)
    owner = by_ref(await report(client, usd.headers(), KEY))[ref]
    base = ["tenant:read", "master:read", "trade:read", "finance:read"]
    # May see costs, not margins: costs and revenue with the owner's figures; the margin columns
    # and the filter on them are removed, not blanked.
    no_margin = await create_role(
        client,
        usd,
        {
            "name": "Costs without margins",
            "permissions": base,
            "hidden_fields": [{"field_class": "margin"}],
        },
    )
    blind = await member_with_role(client, usd, no_margin)
    data = await report(client, blind, KEY)
    keys = {c["key"] for c in data["columns"]}
    kept = {"revenue_base", "costed_cost_base", "actual_cost_base", "variance_base"} | {
        "variance_driver"
    }
    assert keys == {"shipment", "buyer", "etd"} | kept
    seen = by_ref(data)[ref]
    for column in kept:
        assert seen[column] == owner[column], column
    assert seen["variance_driver"] == "freight"
    item = next(
        x
        for x in (await client.get(f"{API}/reports", headers=blind)).json()["items"]
        if x["key"] == KEY
    )
    assert "below_costed" not in {f["key"] for f in item["filters"]}
    # May see margins, not costs: the margins and revenue only.
    no_costs = await create_role(
        client,
        usd,
        {
            "name": "Margins without costs",
            "permissions": base,
            "hidden_fields": [{"field_class": "cost"}],
        },
    )
    data = await report(client, await member_with_role(client, usd, no_costs), KEY)
    keys = {c["key"] for c in data["columns"]}
    assert keys == {"shipment", "buyer", "etd", "revenue_base", "costed_margin", "actual_margin"}
    seen = by_ref(data)[ref]
    for column in ("actual_margin", "costed_margin", "revenue_base"):
        assert seen[column] == owner[column], column
