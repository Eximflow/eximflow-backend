"""Freight cost (RPT-13, #313, ADR 0394): per shipment the lane, carrier and forwarder, TEU, the
actual freight and local charges of the shipment's costs (`GET /shipments/{id}/costs`), cost per
TEU, transit days and whether it arrived on time. Synthetic data only.

World: the #216 world (a USD workspace; the order's two shipments of 600 and 400 KGM) plus a third
shipment without an order.
- shipment 1: booked with carrier A and the forwarder, two 40' containers, sailed 2 November and
  arrived 18 November against a baseline ETA of 20 November; billed 3000.00 freight and 400.00
  customs broker (a local charge);
- shipment 2: carrier B and the forwarder, one 20' container, part container, arrived 25 November
  (5 days late); billed 500.00 freight;
- shipment 3: no booking, no container, no milestones."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.shipment import Milestone
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.payments.money_support import ctx
from tests.integration.payments.test_shipment_costs_api import (
    NOW,
    World,
    bill,
    build,
    service_line,
    to,
)
from tests.integration.payments.test_shipment_costs_api import ok as ok_json
from tests.integration.reports.support import (
    EXPORTS,
    counting,
    every_row,
    export_file,
    ok,
    party,
    report,
    run_export,
    shipment,
    total,
)
from tests.integration.shipments.conftest import add_booking

pytestmark = pytest.mark.asyncio
API = "/api/v1"
SHIP = f"{API}/shipments"
KEY = "freight"
D = Decimal
COSTS = {"freight_base", "local_base", "per_teu_base"}


def at(day: str) -> datetime:
    return datetime.fromisoformat(f"{day}T06:00:00").replace(tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
async def usd(make_workspace: WorkspaceFactory) -> Workspace:
    return await make_workspace(country="IN", currency="USD")


@dataclass
class Fleet:
    w: World
    s3: str
    carrier_a: str
    carrier_b: str
    refs: dict[str, str]


async def _milestone(ws: Workspace, shipment_id: str, code: str, day: str) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add(
            Milestone(
                tenant_id=ws.tenant_id,
                shipment_id=uuid.UUID(shipment_id),
                code=code,
                actual_at=at(day),
            )
        )


async def _dates(ws: Workspace, shipment_id: str, etd: str, baseline: str, *, fcl: bool) -> None:
    """The planned dates and the baseline ETA tracking recorded (ADR 0056), and FCL or not."""
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            text(
                "UPDATE shipments SET etd = :etd, baseline_eta = :b, is_fcl = :fcl WHERE id = :id"
            ),
            {"etd": at(etd), "b": at(baseline), "fcl": fcl, "id": uuid.UUID(shipment_id)},
        )


async def _container(client: httpx.AsyncClient, ws: Workspace, sid: str, size: str) -> None:
    r = await client.post(
        f"{SHIP}/{sid}/containers", json={"size_type": size}, headers=ws.headers()
    )
    assert r.status_code == 201, r.text


@pytest.fixture
async def f(client: httpx.AsyncClient, usd: Workspace) -> Fleet:
    w = await build(client, usd)
    s3 = await shipment(client, usd, w.m.customer)
    carrier_a = await party(client, usd, "Alpha Line Synthetic", ["shipping_line"], country="DK")
    carrier_b = await party(client, usd, "Beta Line Synthetic", ["shipping_line"], country="DK")
    await add_booking(client, usd, w.s1, carrier_a, forwarder_id=w.forwarder)
    await add_booking(client, usd, w.s2, carrier_b, forwarder_id=w.forwarder)
    await _container(client, usd, w.s1, "45G1")
    await _container(client, usd, w.s1, "45G1")
    await _container(client, usd, w.s2, "22G1")
    await _dates(usd, w.s1, "2026-11-01", "2026-11-20", fcl=True)
    await _dates(usd, w.s2, "2026-11-05", "2026-11-20", fcl=False)
    for sid, sailed, arrived in (
        (w.s1, "2026-11-02", "2026-11-18"),
        (w.s2, "2026-11-06", "2026-11-25"),
    ):
        await _milestone(usd, sid, "SAILED", sailed)
        await _milestone(usd, sid, "ARRIVED", arrived)
    await bill(
        client,
        w,
        service_line("freight", "3000.00", to(w.s1, "3000.00")),
        service_line("customs_broker", "400.00", to(w.s1, "400.00")),
        service_line("freight", "500.00", to(w.s2, "500.00")),
    )
    refs = {}
    for name, sid in (("s1", w.s1), ("s2", w.s2), ("s3", s3)):
        read = ok_json(await client.get(f"{SHIP}/{sid}", headers=usd.headers()))
        refs[name] = str(read["ref"])
    return Fleet(w, s3, carrier_a, carrier_b, refs)


def by_ref(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["values"]["shipment"]: r["values"] for r in data["rows"]}


async def test_ac3_teu_transit_on_time(client: httpx.AsyncClient, usd: Workspace, f: Fleet) -> None:
    rows = by_ref(await report(client, usd.headers(), KEY))
    first = rows[f.refs["s1"]]
    assert first["lane"] == "INNSA \u2192 DEHAM"
    assert first["teu"] == 4
    assert first["freight_base"] == "3000.00"
    assert first["local_base"] == "400.00"
    assert first["per_teu_base"] == "750.00"
    assert first["transit_days"] == 16
    assert first["on_time"] is True
    assert first["carrier"].startswith("Alpha Line Synthetic")
    assert first["forwarder"].startswith("Seaways Forwarding Synthetic")
    # Arrived 5 days after the baseline ETA.
    second = rows[f.refs["s2"]]
    assert (second["teu"], second["per_teu_base"], second["transit_days"]) == (1, "500.00", 19)
    assert second["on_time"] is False
    assert second["local_base"] is None
    # No booking, container or arrival: nothing to divide or compare.
    third = rows[f.refs["s3"]]
    assert third["teu"] == 0
    assert third["per_teu_base"] is None
    assert third["transit_days"] is None
    assert third["on_time"] is None
    assert third["carrier"] is None
    # The costs equal the endpoint's.
    costs = ok_json(await client.get(f"{SHIP}/{f.w.s1}/costs", headers=usd.headers()))
    actual = sum(
        (
            D(i["actual"]["amount"])
            for i in costs["items"]
            if i["category"] == "freight" and i["actual"]
        ),
        D(0),
    )
    assert D(first["freight_base"]) == actual


async def test_filters(client: httpx.AsyncClient, usd: Workspace, f: Fleet) -> None:
    h = usd.headers()

    async def refs(**filters: Any) -> set[str]:
        return {
            r["values"]["shipment"] for r in (await report(client, h, KEY, filters=filters))["rows"]
        }

    ref = f.refs["s1"]
    found = await report(client, h, KEY, filters={"q": ref.lower()})
    assert list(by_ref(found)) == [ref]
    assert total(found["totals"], "freight_base") == [("USD", "3000.00")]
    assert await refs(q=ref, mode=["sea_lcl"]) == set()
    assert await refs(q="missing-shipment") == set()
    assert await refs(q="DEHAM") == set(f.refs.values())
    assert await refs(mode=["sea_lcl"]) == {f.refs["s2"]}
    assert await refs(mode=["sea_fcl"]) == {f.refs["s1"], f.refs["s3"]}
    assert await refs(mode=["sea_fcl", "sea_lcl"]) == set(f.refs.values())
    assert await refs(carrier="beta") == {f.refs["s2"]}
    assert await refs(forwarder="seaways") == {f.refs["s1"], f.refs["s2"]}
    assert await refs(etd={"from": "2026-11-03", "to": "2026-11-30"}) == {f.refs["s2"]}
    r = await client.get(
        f"{API}/reports/{KEY}", params={"filters": '{"mode": ["rail"]}'}, headers=h
    )
    assert r.status_code == 422


async def test_ac4_cost_hiding(client: httpx.AsyncClient, usd: Workspace, f: Fleet) -> None:
    viewer = await usd.add_member(Role.VIEWER)
    data = await report(client, viewer, KEY)
    keys = {c["key"] for c in data["columns"]}
    assert keys == {
        "shipment",
        "lane",
        "carrier",
        "forwarder",
        "teu",
        "transit_days",
        "on_time",
        "etd",
    }
    assert data["costs_visible"] is False
    for row in data["rows"]:
        assert not set(row["values"]) & COSTS
    assert not set(data["totals"]["values"]) & COSTS
    # Hidden columns can't be sorted by; the rest still works.
    r = await client.get(f"{API}/reports/{KEY}", params={"sort": "freight_base"}, headers=viewer)
    assert r.status_code == 422
    assert by_ref(data)[f.refs["s1"]]["teu"] == 4
    full = await report(client, usd.headers(), KEY)
    assert {c["key"] for c in full["columns"]} >= COSTS


async def test_ac5_groups(client: httpx.AsyncClient, usd: Workspace, f: Fleet) -> None:
    h = usd.headers()

    def counts(data: dict[str, Any]) -> dict[str | None, int]:
        return {g["key"]: g["count"] for g in data["groups"]}

    by_lane = await report(client, h, KEY, group_by="lane")
    assert counts(by_lane) == {"INNSA \u2192 DEHAM": 3}
    [lane] = by_lane["groups"]
    assert [D(a["amount"]) for a in lane["values"]["teu"]] == [D(5)]
    assert total(lane, "freight_base") == [("USD", "3500.00")]
    assert total(lane, "local_base") == [("USD", "400.00")]
    assert total(lane, "freight_base") == total(by_lane["totals"], "freight_base")
    by_carrier = await report(client, h, KEY, group_by="carrier")
    assert sorted(counts(by_carrier).values()) == [1, 1, 1]
    assert None in counts(by_carrier)
    by_forwarder = await report(client, h, KEY, group_by="forwarder")
    assert sorted(counts(by_forwarder).values()) == [1, 2]
    by_month = await report(client, h, KEY, group_by="etd_month")
    assert counts(by_month) == {"2026-11": 2, None: 1}
    block = next(g for g in by_month["groups"] if g["key"] == "2026-11")
    assert total(block, "freight_base") == [("USD", "3500.00")]
    # Paging by one walks each shipment once, even with the group order.
    walked = await every_row(client, h, KEY, group_by="carrier", limit=1)
    assert len(walked) == 3


async def test_report_too_large(
    client: httpx.AsyncClient, usd: Workspace, f: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.services.report_service.REPORT_MARGIN_MAX_SHIPMENTS", 2)
    r = await client.get(f"{API}/reports/{KEY}", headers=usd.headers())
    assert r.status_code == 422, r.text
    assert r.json()["details"]["code"] == "report_too_large"


async def test_ac6_export_isolation_queries(
    client: httpx.AsyncClient,
    usd: Workspace,
    f: Fleet,
    other_ws: Workspace,
    api_engine: AsyncEngine,
    storage: FakeStorage,
    queue: FakeTaskQueue,
) -> None:
    h = usd.headers()
    job = await ok(
        await client.post(
            EXPORTS,
            json={"report": KEY, "format": "xlsx", "filters": {"mode": ["sea_fcl"]}},
            headers=h,
        ),
        202,
    )
    assert await run_export(usd, storage, job["id"]) == "ready"
    got = await ok(await client.get(f"{EXPORTS}/{job['id']}", headers=h))
    assert got["row_count"] == 2
    sheet = load_workbook(BytesIO(await export_file(usd, storage, job["id"], ".xlsx"))).worksheets[
        0
    ]
    rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    header = rows[0]
    assert "Cost per TEU (base)" in header
    cells = {r[header.index("Shipment")]: r for r in rows[1:] if r[0]}
    assert D(str(cells[f.refs["s1"]][header.index("Cost per TEU (base)")])) == D("750.00")
    # Another workspace sees none of it.
    assert (await report(client, other_ws.headers(), KEY))["rows"] == []
    # The statements grow with the shipments worked out, within a fixed budget for each.
    with counting(api_engine) as few:
        await report(client, h, KEY)
    for _ in range(2):
        await shipment(client, usd, f.w.m.customer)
    with counting(api_engine) as many:
        data = await report(client, h, KEY)
    assert len(data["rows"]) == 5
    assert (len(many) - len(few)) / 2 <= 40
