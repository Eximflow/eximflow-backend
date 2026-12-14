"""The LC register report (RPT-10, #295, ADR 0394) on the real database, built through the API:
amount, drawn and balance per LC in its own currency and the base currency, the drawn amount
equal to the LC utilisation endpoint, filters, groups with totals, the XLSX export, cancelled
LCs only on request, tenant isolation and a statement count that doesn't grow with the rows."""

from __future__ import annotations

import io
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from tests.integration.conftest import Workspace
from tests.integration.customs.conftest import (
    LC_URL,
    bank,
    create_lc,
    create_submission,
    make_shipment,
    match,
    move,
    today,
)
from tests.integration.reports.support import (
    EXPORTS,
    NOW,
    counting,
    every_row,
    export_file,
    fx,
    ok,
    order,
    party,
    product,
    report,
    run_export,
    so_line,
    total,
)

pytestmark = pytest.mark.asyncio
AMOUNTS = {"amount", "utilised", "balance", "balance_base"}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@dataclass(frozen=True)
class Book:
    buyer_id: str
    buyer_name: str
    usd: dict[str, Any]
    eur: dict[str, Any]
    gbp: dict[str, Any]
    cancelled: dict[str, Any]


async def _draw(
    client: httpx.AsyncClient,
    ws: Workspace,
    lc: dict[str, Any],
    amount: str,
    bank_id: str,
    currency: str = "USD",
) -> None:
    ship = await make_shipment(client, ws)
    sub = await create_submission(
        client,
        ws,
        bank_id,
        [ship["id"]],
        route="lc",
        lc_id=lc["id"],
        amount=amount,
        currency=currency,
    )
    await ok(await move(client, ws, sub, "submitted", date=today().isoformat()))


async def _book(client: httpx.AsyncClient, ws: Workspace) -> Book:
    """100,000 USD with 40,000 drawn (applicant = the customer of its linked order), 50,000 EUR
    undrawn (free-text applicant), 20,000 GBP part drawn, and a cancelled LC."""
    h = ws.headers()
    await fx(client, ws, "USD", "INR", "84.00", "2026-11-30")
    await fx(client, ws, "EUR", "INR", "90.00", "2026-11-30")
    await fx(client, ws, "GBP", "INR", "105.00", "2026-11-30")
    buyer = await party(client, ws, "Aurora Textiles Synthetic", ["customer"])
    so = await order(client, ws, buyer, [so_line(await product(client, ws), "1000", "100.0000")])
    buyer_name = (await ok(await client.get(f"/api/v1/parties/{buyer}", headers=h)))["legal_name"]
    bank_id = await bank(client, ws)
    usd = await create_lc(
        client,
        ws,
        lc_number="SYNLC-USD",
        amount="100000",
        tolerance_plus_pct="0",
        tolerance_minus_pct="0",
        issuing_bank="HDFC BANK SYNTHETIC\nMUMBAI",
        sales_order_id=so["id"],
        expiry_date=(today() + timedelta(days=30)).isoformat(),
        latest_shipment_date=(today() + timedelta(days=10)).isoformat(),
        presentation_days=14,
    )
    await _draw(client, ws, usd, "40000", bank_id)
    eur = await create_lc(
        client,
        ws,
        lc_number="SYNLC-EUR",
        currency="EUR",
        amount="50000",
        applicant="BERLIN TRADERS SYNTHETIC GMBH\nHAUPTSTRASSE 1\nBERLIN",
        issuing_bank="SYNTHETIC BANK AG\nHAMBURG",
        expiry_date=(today() + timedelta(days=60)).isoformat(),
        latest_shipment_date=(today() + timedelta(days=40)).isoformat(),
    )
    gbp = await create_lc(
        client,
        ws,
        lc_number="SYNLC-GBP",
        currency="GBP",
        amount="20000",
        issuing_bank="HDFC BANK SYNTHETIC\nDELHI",
        expiry_date=(today() + timedelta(days=90)).isoformat(),
        latest_shipment_date=(today() + timedelta(days=50)).isoformat(),
    )
    await _draw(client, ws, gbp, "5000.50", bank_id, "GBP")
    cancelled = await create_lc(
        client,
        ws,
        lc_number="SYNLC-CXL",
        expiry_date=(today() + timedelta(days=5)).isoformat(),
        latest_shipment_date=(today() + timedelta(days=2)).isoformat(),
    )
    r = await client.post(
        f"{LC_URL}/{cancelled['id']}/transitions",
        json={"to": "cancelled", "reason": "Buyer withdrew"},
        headers={**h, **match(1)},
    )
    await ok(r)
    return Book(buyer, buyer_name, usd, eur, gbp, cancelled)


def _by_lc(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["values"]["lc"]: r["values"] for r in data["rows"]}


async def test_ac1_catalogue_and_access(client: httpx.AsyncClient, ws: Workspace) -> None:
    h = ws.headers()
    items = {
        i["key"]: i for i in (await ok(await client.get("/api/v1/reports", headers=h)))["items"]
    }
    lc = items["lc"]
    assert lc["screen"] == "RPT-10"
    cols = [c["key"] for c in lc["columns"]]
    assert cols[:3] == ["lc", "buyer", "bank"]
    assert {
        "amount",
        "utilised",
        "balance",
        "balance_base",
        "latest_shipment",
        "expiry",
        "presentation_days",
        "status",
    } <= set(cols)
    assert {f["key"] for f in lc["filters"]} >= {"status", "expiry", "buyer", "currency"}
    assert {g["key"] for g in lc["group_by"]} >= {
        "buyer",
        "bank",
        "currency",
        "status",
        "expiry_month",
    }
    assert lc["default_sort"] == "expiry"
    # Trade readers without finance read see the LCs but no amounts, like the other money reports.
    viewer = await ws.add_member(Role.VIEWER)
    seen = {
        i["key"]: i
        for i in (await ok(await client.get("/api/v1/reports", headers=viewer)))["items"]
    }
    assert not AMOUNTS & {c["key"] for c in seen["lc"]["columns"]}


async def test_ac2_balances_and_base(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await _book(client, ws)
    data = await report(client, ws.headers(), "lc")
    rows = _by_lc(data)
    usd, eur = rows["SYNLC-USD"], rows["SYNLC-EUR"]
    assert usd["amount"] == "100000.0000"
    assert (usd["utilised"], usd["balance"]) == ("40000.0000", "60000.0000")
    assert usd["buyer"] == b.buyer_name
    assert usd["bank"] == "HDFC BANK SYNTHETIC"
    assert (usd["latest_shipment"], usd["expiry"], usd["status"]) == (
        (today() + timedelta(days=10)).isoformat(),
        (today() + timedelta(days=30)).isoformat(),
        "received",
    )
    assert usd["presentation_days"] == 14
    assert (eur["utilised"], eur["balance"]) == ("0.0000", "50000.0000")
    assert eur["buyer"] == "BERLIN TRADERS SYNTHETIC GMBH"
    assert eur["bank"] == "SYNTHETIC BANK AG"
    assert rows["SYNLC-GBP"]["balance"] == "14999.5000"
    assert usd["balance_base"] == "5040000.00"
    assert eur["balance_base"] == "4500000.00"
    assert rows["SYNLC-GBP"]["balance_base"] == "1574947.50"
    by_ccy = await report(client, ws.headers(), "lc", group_by="currency")
    totals = {g["key"]: g for g in by_ccy["groups"]}
    assert totals["USD"]["count"] == 1
    assert total(totals["USD"], "balance") == [("USD", "60000.0000")]
    assert total(totals["EUR"], "balance") == [("EUR", "50000.0000")]
    assert total(by_ccy["totals"], "balance_base") == [("INR", "11114947.50")]
    # Default order: expiry ascending.
    assert [r["values"]["lc"] for r in data["rows"]] == ["SYNLC-USD", "SYNLC-EUR", "SYNLC-GBP"]


async def test_ac3_utilised_matches_lc_endpoint(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await _book(client, ws)
    # Part of the drawing happened before the workspace started, a second one is still a draft.
    extra = await create_lc(
        client,
        ws,
        lc_number="SYNLC-OPEN",
        amount="80000",
    )
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as session:
        await session.execute(
            text("UPDATE letters_of_credit SET opening_drawn_amount = 10000 WHERE id = :id"),
            {"id": extra["id"]},
        )
    ship = await make_shipment(client, ws)
    await create_submission(
        client,
        ws,
        await bank(client, ws),
        [ship["id"]],
        route="lc",
        lc_id=extra["id"],
        amount="900",
    )
    rows = _by_lc(await report(client, ws.headers(), "lc"))
    for lc in (b.usd, b.eur, b.gbp, extra):
        u = await ok(await client.get(f"{LC_URL}/{lc['id']}/utilisation", headers=ws.headers()))
        assert rows[lc["lc_number"]]["utilised"] == u["drawn_amount"], lc["lc_number"]
    assert rows["SYNLC-OPEN"]["utilised"] == "10000.0000"
    assert rows["SYNLC-GBP"]["utilised"] == "5000.5000"
    # Balance is amount less drawn; the tolerance is not added.
    assert rows["SYNLC-OPEN"]["balance"] == "70000.0000"


async def test_ac4_filters_and_groups(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await _book(client, ws)
    h = ws.headers()
    rows = lambda d: [r["values"]["lc"] for r in d["rows"]]  # noqa: E731
    assert rows(await report(client, h, "lc", filters={"q": "synlc-usd"})) == ["SYNLC-USD"]
    got = await report(client, h, "lc", filters={"status": ["received"]})
    assert rows(got) == ["SYNLC-USD", "SYNLC-EUR", "SYNLC-GBP"]
    window = {
        "from": (today() + timedelta(days=45)).isoformat(),
        "to": (today() + timedelta(days=70)).isoformat(),
    }
    got = await report(client, h, "lc", filters={"expiry": window})
    assert rows(got) == ["SYNLC-EUR"]
    got = await report(client, h, "lc", filters={"buyer": b.buyer_id})
    assert rows(got) == ["SYNLC-USD"]
    got = await report(client, h, "lc", filters={"currency": "EUR"})
    assert rows(got) == ["SYNLC-EUR"]
    by_bank = await report(client, h, "lc", group_by="bank")
    blocks = {g["key"]: g for g in by_bank["groups"]}
    assert set(blocks) == {"HDFC BANK SYNTHETIC", "SYNTHETIC BANK AG"}
    assert blocks["HDFC BANK SYNTHETIC"]["count"] == 2
    assert total(blocks["HDFC BANK SYNTHETIC"], "balance_base") == [("INR", "6614947.50")]
    assert total(blocks["SYNTHETIC BANK AG"], "balance_base") == [("INR", "4500000.00")]
    by_buyer = await report(client, h, "lc", group_by="buyer")
    assert len(by_buyer["groups"]) == 3
    assert b.buyer_id in {g["key"] for g in by_buyer["groups"]}
    assert {g["label"] for g in by_buyer["groups"]} >= {
        b.buyer_name,
        "BERLIN TRADERS SYNTHETIC GMBH",
    }
    by_status = await report(client, h, "lc", group_by="status")
    assert [g["key"] for g in by_status["groups"]] == ["received"]
    by_month = await report(client, h, "lc", group_by="expiry_month")
    assert [g["key"] for g in by_month["groups"]] == sorted(g["key"] for g in by_month["groups"])
    assert sum(g["count"] for g in by_month["groups"]) == 3
    by_ccy = await report(client, h, "lc", group_by="currency")
    assert [g["key"] for g in by_ccy["groups"]] == ["EUR", "GBP", "USD"]


async def test_ac5_export(
    client: httpx.AsyncClient, ws: Workspace, storage: Any, queue: Any
) -> None:
    await _book(client, ws)
    h = ws.headers()
    job = await ok(
        await client.post(EXPORTS, json={"report": "lc", "format": "xlsx"}, headers=h), 202
    )
    assert await run_export(ws, storage, job["id"]) == "ready"
    sheet = load_workbook(io.BytesIO(await export_file(ws, storage, job["id"], ".xlsx")))
    rows = [list(r) for r in sheet.worksheets[0].iter_rows(values_only=True)]
    visible = [c["label"] for c in (await report(client, h, "lc"))["columns"]]
    assert rows[0] == visible
    assert "Applicant" in visible
    assert [r[0] for r in rows[1:] if r[0] and str(r[0]).startswith("SYNLC")] == [
        "SYNLC-USD",
        "SYNLC-EUR",
        "SYNLC-GBP",
    ]


async def test_ac6_archived_and_cancelled(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await _book(client, ws)
    h = ws.headers()
    # Cancelled LCs are out unless the status filter asks for them.
    assert "SYNLC-CXL" not in _by_lc(await report(client, h, "lc"))
    assert "SYNLC-CXL" not in _by_lc(
        await report(client, h, "lc", filters={"status": ["received"]})
    )
    both = _by_lc(await report(client, h, "lc", filters={"status": ["received", "cancelled"]}))
    assert {"SYNLC-USD", "SYNLC-CXL"} <= set(both)
    only = _by_lc(await report(client, h, "lc", filters={"status": ["cancelled"]}))
    assert set(only) == {"SYNLC-CXL"}
    assert only["SYNLC-CXL"]["status"] == "cancelled"
    # An LC has no archive (a cancelled LC is the removed one), so nothing archived can leak.
    detail = await ok(await client.get(f"{LC_URL}/{b.usd['id']}", headers=h))
    assert "archived_at" not in detail


async def test_ac7_isolation(client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace) -> None:
    await _book(client, ws)
    assert (await report(client, other_ws.headers(), "lc"))["rows"] == []
    await create_lc(client, other_ws, lc_number="OTHER-TENANT-LC")
    mine = _by_lc(await report(client, ws.headers(), "lc"))
    assert "OTHER-TENANT-LC" not in mine
    theirs = _by_lc(await report(client, other_ws.headers(), "lc"))
    assert set(theirs) == {"OTHER-TENANT-LC"}
    assert len(await every_row(client, ws.headers(), "lc", limit=2)) == 3


async def test_ac8_constant_queries(
    client: httpx.AsyncClient, ws: Workspace, api_engine: AsyncEngine
) -> None:
    bank_id = await bank(client, ws)
    buyer = await party(client, ws, "Query Count Textiles", ["customer"])
    prod = await product(client, ws)

    async def add_lc() -> None:
        so = await order(client, ws, buyer, [so_line(prod, "10", "100.0000")])
        lc = await create_lc(client, ws, sales_order_id=so["id"])
        await _draw(client, ws, lc, "100", bank_id)

    await add_lc()
    with counting(api_engine) as few:
        small = await report(client, ws.headers(), "lc", group_by="bank")
    for _ in range(4):
        await add_lc()
    with counting(api_engine) as many:
        large = await report(client, ws.headers(), "lc", group_by="bank")
    assert large["totals"]["count"] > small["totals"]["count"]
    assert len(many) == len(few)
