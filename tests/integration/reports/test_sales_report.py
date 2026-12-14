"""The sales analysis report (RPT-11, #299, ADR 0394) on the real database, built through the API:
one row per product, category, buyer country, buyer, salesperson, month or quarter with orders,
quantity, base value, the period compared with, change and share; cancelled lines, cancelled and
archived orders out; amended orders on their current lines; local confirmation dates; the XLSX
export; tenant isolation and a statement count that doesn't grow with the rows."""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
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
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.masters.support import dubai_entity, member_headers
from tests.integration.reports.support import (
    API,
    EXPORTS,
    SO,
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

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
QUARTER = {"from": "2026-10-01", "to": "2026-12-31"}


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
async def sws(make_workspace: WorkspaceFactory, client: httpx.AsyncClient) -> Workspace:
    """A workspace with USD as its base currency, in India's time zone."""
    ws = await make_workspace(currency="USD")
    await _zone(ws, "Asia/Kolkata")
    return ws


async def _zone(ws: Workspace, zone: str) -> None:
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        await s.execute(
            text("UPDATE tenants SET timezone = :z WHERE id = :id"), {"z": zone, "id": ws.tenant_id}
        )


async def _confirmed_at(ws: Workspace, so_id: str, when: str) -> None:
    ctx = TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, ws.sessions) as s:
        await s.execute(
            text("UPDATE sales_orders SET confirmed_at = :at WHERE id = :id"),
            {"at": datetime.fromisoformat(when), "id": so_id},
        )


def at(iso: str) -> datetime:
    return datetime.fromisoformat(iso).replace(tzinfo=UTC)


async def sold(
    client: httpx.AsyncClient,
    ws: Workspace,
    buyer: str,
    lines: list[dict[str, Any]],
    when: str,
    **kw: Any,
) -> dict[str, Any]:
    """An order confirmed at `when` (UTC)."""
    with clock.frozen_at(at(when)):
        return await order(client, ws, buyer, lines, **kw)


async def user_id(client: httpx.AsyncClient, headers: dict[str, str]) -> str:
    return str((await ok(await client.get(f"{API}/me", headers=headers)))["user_id"])


async def assign(client: httpx.AsyncClient, ws: Workspace, party_id: str, user: str | None) -> None:
    """Set the buyer's salesperson."""
    h = ws.headers()
    current = await ok(await client.get(f"{API}/parties/{party_id}", headers=h))
    await ok(
        await client.patch(
            f"{API}/parties/{party_id}",
            json={"salesperson_user_id": user},
            headers={**h, "If-Match": f'"{current["version"]}"'},
        )
    )


def rows_by(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["values"]["dimension"]: r["values"] for r in data["rows"]}


@dataclass(frozen=True)
class Sales:
    a: str
    b: str
    a_name: str
    b_name: str
    buyer: str


async def _named_product(client: httpx.AsyncClient, ws: Workspace, name: str) -> tuple[str, str]:
    pid = await product(client, ws, name)
    got = await ok(await client.get(f"{API}/products/{pid}", headers=ws.headers()))
    return pid, str(got["name"])


async def _sales(client: httpx.AsyncClient, ws: Workspace) -> Sales:
    """This quarter: A 3 orders (30,000), B 1 order (10,000); last quarter: A 20,000."""
    buyer = await party(client, ws, "Aurora Textiles Synthetic", ["customer"])
    a, a_name = await _named_product(client, ws, "Acetone synthetic A")
    b, b_name = await _named_product(client, ws, "Benzene synthetic B")
    for when in ("2026-10-05T06:00:00", "2026-11-10T06:00:00", "2026-11-20T06:00:00"):
        await sold(client, ws, buyer, [so_line(a, "1000", "10.0000")], when)
    await sold(client, ws, buyer, [so_line(b, "100", "100.0000")], "2026-11-15T06:00:00")
    await sold(client, ws, buyer, [so_line(a, "2000", "10.0000")], "2026-08-10T06:00:00")
    return Sales(a, b, a_name, b_name, buyer)


async def test_ac1_by_product_with_change_and_share(
    client: httpx.AsyncClient, sws: Workspace
) -> None:
    s = await _sales(client, sws)
    data = await report(
        client,
        sws.headers(),
        "sales",
        filters={"period": QUARTER, "compare": "previous_period"},
        group_by="product",
    )
    assert data["group_by"] == "product"
    assert data["base_currency"] == "USD"
    rows = rows_by(data)
    a, b = rows[s.a_name], rows[s.b_name]
    assert (a["orders"], a["value_base"], a["previous_base"]) == (3, "30000.00", "20000.00")
    assert (a["change"], a["share"]) == ("50.00", "75.00")
    assert (a["quantity"], a["unit"]) == ("3000.0000", "KGM")
    assert (b["orders"], b["value_base"], b["previous_base"]) == (1, "10000.00", "0.00")
    assert (b["change"], b["share"]) == (None, "25.00")
    assert a["last_order"] == "2026-11-20"
    # Default order: value, largest first. Rows are flat: no group blocks.
    assert [r["values"]["dimension"] for r in data["rows"]] == [s.a_name, s.b_name]
    assert data["groups"] == []
    assert total(data["totals"], "value_base") == [("USD", "40000.00")]
    assert total(data["totals"], "previous_base") == [("USD", "20000.00")]
    assert data["filters"]["dimension"] == ["product"]
    # The catalogue entry.
    items = {
        i["key"]: i
        for i in (await ok(await client.get(f"{API}/reports", headers=sws.headers())))["items"]
    }
    sales = items["sales"]
    assert sales["screen"] == "RPT-11"
    assert sales["default_sort"] == "-value_base"
    assert {g["key"] for g in sales["group_by"]} == {
        "product",
        "category",
        "country",
        "buyer",
        "salesperson",
        "month",
        "quarter",
    }


async def test_ac1_default_period_and_group(client: httpx.AsyncClient, sws: Workspace) -> None:
    s = await _sales(client, sws)
    # No filters: product rows, this quarter to date (1 Oct to 1 Dec) against as many days
    # before (31 Jul to 30 Sep), which still holds the August order.
    data = await report(client, sws.headers(), "sales")
    assert data["group_by"] == "product"
    rows = rows_by(data)
    assert rows[s.a_name]["value_base"] == "30000.00"
    assert rows[s.a_name]["previous_base"] == "20000.00"
    found = await report(client, sws.headers(), "sales", filters={"q": s.a_name})
    assert list(rows_by(found)) == [s.a_name]
    # The dimension can also be sent as the filter (an export or a saved view keeps it).
    by_filter = await report(client, sws.headers(), "sales", filters={"dimension": "buyer"})
    assert by_filter["group_by"] == "buyer"
    assert len(by_filter["rows"]) == 1


async def test_ac1_base_value_at_confirmation_rate(
    client: httpx.AsyncClient, sws: Workspace
) -> None:
    buyer = await party(client, sws, "Euro Buyer Synthetic", ["customer"])
    eur, eur_name = await _named_product(client, sws, "Euro product synthetic")
    gbp, gbp_name = await _named_product(client, sws, "Sterling product synthetic")
    await fx(client, sws, "EUR", "USD", "1.10", "2026-10-04")
    await fx(client, sws, "EUR", "USD", "1.25", "2026-11-30")
    # The inverse of a USD/GBP rate is not dated before the GBP order: no rate.
    await fx(client, sws, "USD", "GBP", "0.80", "2026-11-30")
    await sold(
        client, sws, buyer, [so_line(eur, "100", "10.0000")], "2026-10-05T06:00:00", currency="EUR"
    )
    await sold(
        client, sws, buyer, [so_line(gbp, "100", "10.0000")], "2026-10-05T06:00:00", currency="GBP"
    )
    data = await report(client, sws.headers(), "sales", filters={"period": QUARTER})
    rows = rows_by(data)
    # 1,000 EUR at the 4 October rate, not today's.
    assert rows[eur_name]["value_base"] == "1100.00"
    assert rows[gbp_name]["value_base"] is None
    # Without every row's value, shares and the total stay blank.
    assert rows[eur_name]["share"] is None
    assert total(data["totals"], "value_base") == [("USD", None)]
    # A GBP order confirmed after the USD/GBP rate converts with its inverse.
    await sold(
        client, sws, buyer, [so_line(gbp, "80", "10.0000")], "2026-12-01T06:00:00", currency="GBP"
    )
    later = rows_by(
        await report(
            client,
            sws.headers(),
            "sales",
            filters={"period": {"from": "2026-12-01", "to": "2026-12-31"}},
        )
    )
    assert later[gbp_name]["value_base"] == "1000.00"


async def test_ac2_compare_modes(client: httpx.AsyncClient, sws: Workspace) -> None:
    s = await _sales(client, sws)
    # Confirmed a year ago (moved there in the database: the order numbers of a past fiscal year
    # are not what this test is about).
    last_year = await sold(
        client, sws, s.buyer, [so_line(s.a, "500", "10.0000")], NOW.isoformat()[:19]
    )
    await _confirmed_at(sws, last_year["id"], "2025-11-01T06:00:00+00:00")
    h = sws.headers()
    year = rows_by(
        await report(
            client,
            h,
            "sales",
            filters={"period": QUARTER, "compare": "previous_year"},
            group_by="product",
        )
    )
    assert (year[s.a_name]["previous_base"], year[s.a_name]["change"]) == ("5000.00", "500.00")
    assert year[s.b_name]["previous_base"] == "0.00"
    none = await report(
        client, h, "sales", filters={"period": QUARTER, "compare": "none"}, group_by="product"
    )
    for row in none["rows"]:
        assert row["values"]["previous_base"] is None
        assert row["values"]["change"] is None
    assert rows_by(none)[s.a_name]["share"] == "75.00"
    # A product sold only in the previous period shows with nothing now.
    gone, gone_name = await _named_product(client, sws, "Discontinued synthetic")
    await sold(client, sws, s.buyer, [so_line(gone, "10", "100.0000")], "2026-09-01T06:00:00")
    rows = rows_by(await report(client, h, "sales", filters={"period": QUARTER}))
    g = rows[gone_name]
    assert (g["orders"], g["value_base"], g["previous_base"], g["change"]) == (
        0,
        "0.00",
        "1000.00",
        "-100.00",
    )
    assert g["share"] == "0.00"


async def test_ac3_cancelled_and_amended(client: httpx.AsyncClient, sws: Workspace) -> None:
    h = sws.headers()
    buyer = await party(client, sws, "Cancel Buyer Synthetic", ["customer"])
    p, name = await _named_product(client, sws, "Toluene synthetic")
    when = "2026-10-10T06:00:00"
    # Two lines: one cancelled in full, one half cancelled.
    so = await sold(
        client, sws, buyer, [so_line(p, "100", "10.0000"), so_line(p, "200", "10.0000")], when
    )
    first, second = so["lines"]
    for line, qty in ((first, "100"), (second, "100")):
        await ok(
            await client.post(
                f"{SO}/{so['id']}/lines/{line['id']}/cancel",
                json={"qty": qty, "reason": "Buyer reduced the order"},
                headers=h,
            )
        )
    # A cancelled order and an archived one don't count.
    cancelled = await sold(client, sws, buyer, [so_line(p, "999", "10.0000")], when)
    await ok(
        await client.post(
            f"{SO}/{cancelled['id']}/transitions",
            json={"to": "cancelled", "reason": "Buyer withdrew"},
            headers=h,
        )
    )
    archived = await sold(client, sws, buyer, [so_line(p, "777", "10.0000")], when)
    ctx = TenantContext(tenant_id=sws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, sws.sessions) as session:
        await session.execute(
            text("UPDATE sales_orders SET archived_at = now() WHERE id = :id"),
            {"id": archived["id"]},
        )
    # An amended order counts with its current lines.
    amended = await sold(client, sws, buyer, [so_line(p, "50", "10.0000")], when)
    current = await ok(await client.get(f"{SO}/{amended['id']}", headers=h))
    line = current["lines"][0]
    await ok(
        await client.post(
            f"{SO}/{amended['id']}/amend",
            json={
                "reason": "Buyer increased the quantity",
                "changes": {
                    "lines": [
                        {
                            "id": line["id"],
                            "product_id": p,
                            "description": line["description"],
                            "quantity": "150",
                            "unit": "KGM",
                            "unit_price": "10.0000",
                        }
                    ]
                },
            },
            headers={**h, "If-Match": f'"{current["version"]}"'},
        )
    )
    row = rows_by(await report(client, h, "sales", filters={"period": QUARTER}))[name]
    # 100 KGM still ordered on the half-cancelled line + 150 KGM on the amended order.
    assert (row["orders"], row["quantity"], row["value_base"]) == (2, "250.0000", "2500.00")


async def test_ac4_dimensions_and_local_dates(client: httpx.AsyncClient, sws: Workspace) -> None:
    h = sws.headers()
    seller = await sws.add_member(Role.SALES, name="Sana Synthetic Seller")
    seller_id = await user_id(client, seller)
    de = await party(client, sws, "Berlin Buyer Synthetic", ["customer"], country="DE")
    kr = await party(client, sws, "Busan Buyer Synthetic", ["customer"], country="KR")
    await assign(client, sws, de, seller_id)
    p, _ = await _named_product(client, sws, "Xylene synthetic")
    # 23:30 UTC on 30 September is 05:00 on 1 October in India: this quarter, October.
    await sold(client, sws, de, [so_line(p, "100", "10.0000")], "2026-09-30T23:30:00")
    await sold(client, sws, kr, [so_line(p, "300", "10.0000")], "2026-11-02T06:00:00")
    # 18:00 UTC on 30 September is still 30 September in India: the previous quarter.
    await sold(client, sws, kr, [so_line(p, "50", "10.0000")], "2026-09-30T18:00:00")
    f = {"period": QUARTER}
    by_country = rows_by(await report(client, h, "sales", filters=f, group_by="country"))
    assert by_country["Germany"]["value_base"] == "1000.00"
    [korea_name] = [k for k in by_country if k != "Germany"]
    assert "Korea" in korea_name
    assert by_country[korea_name]["value_base"] == "3000.00"
    by_person = rows_by(await report(client, h, "sales", filters=f, group_by="salesperson"))
    assert by_person["Sana Synthetic Seller"]["value_base"] == "1000.00"
    assert by_person["Unassigned"]["value_base"] == "3000.00"
    by_month = rows_by(await report(client, h, "sales", filters=f, group_by="month"))
    assert by_month["2026-10"]["value_base"] == "1000.00"
    assert by_month["2026-11"]["value_base"] == "3000.00"
    # The previous quarter's September lines up with this quarter's months (+3 months: December).
    assert by_month["2026-12"]["previous_base"] == "500.00"
    by_quarter = rows_by(await report(client, h, "sales", filters=f, group_by="quarter"))
    assert by_quarter["2026-Q4"]["value_base"] == "4000.00"
    assert by_quarter["2026-Q4"]["previous_base"] == "500.00"
    by_buyer = await report(client, h, "sales", filters=f, group_by="buyer")
    assert len(by_buyer["rows"]) == 2
    by_category = rows_by(await report(client, h, "sales", filters=f, group_by="category"))
    assert by_category["Chemicals"]["value_base"] == "4000.00"
    # Filters: salesperson, buyer country, product category.
    mine = await report(
        client, h, "sales", filters={**f, "salesperson": seller_id}, group_by="buyer"
    )
    assert [r["values"]["value_base"] for r in mine["rows"]] == ["1000.00"]
    korea = await report(client, h, "sales", filters={**f, "country": "KR"}, group_by="product")
    assert [r["values"]["value_base"] for r in korea["rows"]] == ["3000.00"]
    other = await report(client, h, "sales", filters={**f, "category": ["textiles"]})
    assert other["rows"] == []
    # In UTC the 23:30 order falls in September instead.
    await _zone(sws, "UTC")
    utc = rows_by(await report(client, h, "sales", filters=f, group_by="month"))
    assert "2026-10" not in utc


async def test_ac5_mixed_units(client: httpx.AsyncClient, sws: Workspace) -> None:
    h = sws.headers()
    buyer = await party(client, sws, "Units Buyer Synthetic", ["customer"])
    mixed, mixed_name = await _named_product(client, sws, "Mixed units synthetic")
    single, single_name = await _named_product(client, sws, "Single unit synthetic")
    when = "2026-10-20T06:00:00"
    await sold(client, sws, buyer, [so_line(mixed, "500", "1.0000")], when)
    await sold(client, sws, buyer, [so_line(mixed, "2", "500.0000", unit="TNE")], when)
    await sold(client, sws, buyer, [so_line(single, "40", "1.0000")], when)
    rows = rows_by(await report(client, h, "sales", filters={"period": QUARTER}))
    assert (rows[mixed_name]["quantity"], rows[mixed_name]["unit"]) == (None, None)
    assert rows[mixed_name]["value_base"] == "1500.00"
    assert (rows[single_name]["quantity"], rows[single_name]["unit"]) == ("40.0000", "KGM")
    by_buyer = await report(client, h, "sales", filters={"period": QUARTER}, group_by="buyer")
    assert by_buyer["rows"][0]["values"]["quantity"] is None
    # Totals add quantities per unit, never across units.
    data = await report(client, h, "sales", filters={"period": QUARTER})
    assert total(data["totals"], "quantity") == [("KGM", "40.0000")]


async def test_ac6_export(
    client: httpx.AsyncClient, sws: Workspace, storage: Any, queue: Any
) -> None:
    await _sales(client, sws)
    h = sws.headers()
    filters = {"period": QUARTER, "compare": "previous_period"}
    job = await ok(
        await client.post(
            EXPORTS,
            json={"report": "sales", "format": "xlsx", "filters": filters, "group_by": "buyer"},
            headers=h,
        ),
        202,
    )
    assert job["filters"]["dimension"] == ["buyer"]
    assert await run_export(sws, storage, job["id"]) == "ready"
    sheet = load_workbook(io.BytesIO(await export_file(sws, storage, job["id"], ".xlsx")))
    rows = [list(r) for r in sheet.worksheets[0].iter_rows(values_only=True)]
    screen = await report(client, h, "sales", filters=filters, group_by="buyer")
    assert rows[0] == [c["label"] for c in screen["columns"]]
    keys = [c["key"] for c in screen["columns"]]
    body = rows[1 : 1 + len(screen["rows"])]
    assert len(body) == len(screen["rows"]) == 1
    for got, want in zip(body, screen["rows"], strict=True):
        # Every column of the row, the money and percentages included, is the screen's value.
        for i, key in enumerate(keys):
            assert _cell(got[i]) == _cell(want["values"][key]), key
    assert screen["rows"][0]["values"]["previous_base"] == "20000.00"
    assert (screen["rows"][0]["values"]["change"], screen["rows"][0]["values"]["share"]) == (
        "100.00",
        "100.00",
    )
    # The same report by product.
    job = await ok(
        await client.post(
            EXPORTS,
            json={"report": "sales", "format": "xlsx", "filters": filters},
            headers=h,
        ),
        202,
    )
    await run_export(sws, storage, job["id"])
    sheet = load_workbook(io.BytesIO(await export_file(sws, storage, job["id"], ".xlsx")))
    names = [r[0] for r in list(sheet.worksheets[0].iter_rows(values_only=True))[1:3]]
    by_product = await report(client, h, "sales", filters=filters)
    assert names == [r["values"]["dimension"] for r in by_product["rows"]]


def _cell(value: Any) -> Any:
    """A screen value (JSON) or an XLSX cell, compared as a number, date or text."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return Decimal(str(value))
    if isinstance(value, str):
        try:
            return Decimal(value)
        except ArithmeticError:
            pass
        try:
            return date.fromisoformat(value)
        except ValueError:
            return value
    return value


async def test_month_rows_line_up_by_whole_months(
    client: httpx.AsyncClient, sws: Workspace
) -> None:
    h = sws.headers()
    buyer = await party(client, sws, "Month Buyer Synthetic", ["customer"])
    p, name = await _named_product(client, sws, "Month product synthetic")
    # Last quarter: 1 July, 31 August (92 days on is 1 December), 30 September.
    await sold(client, sws, buyer, [so_line(p, "10", "10.0000")], "2026-07-01T06:00:00")
    await sold(client, sws, buyer, [so_line(p, "20", "10.0000")], "2026-08-31T06:00:00")
    await sold(client, sws, buyer, [so_line(p, "40", "10.0000")], "2026-09-30T06:00:00")
    await sold(client, sws, buyer, [so_line(p, "5", "10.0000")], "2026-11-05T06:00:00")
    f = {"period": QUARTER, "compare": "previous_period"}
    months = rows_by(await report(client, h, "sales", filters=f, group_by="month"))
    # A whole quarter against the one before: 3 months, so August is beside November.
    assert months["2026-10"]["previous_base"] == "100.00"
    assert months["2026-11"]["previous_base"] == "200.00"
    assert (months["2026-11"]["value_base"], months["2026-11"]["change"]) == ("50.00", "-75.00")
    assert months["2026-12"]["previous_base"] == "400.00"
    quarters = rows_by(await report(client, h, "sales", filters=f, group_by="quarter"))
    assert quarters["2026-Q4"]["previous_base"] == "700.00"
    # The default quarter to date (1 October to 1 December against 31 July to 30 September)
    # can't line months up: month rows have no previous value; other rows compare as usual.
    default = await report(client, h, "sales", group_by="month")
    assert [r["values"]["dimension"] for r in default["rows"]] == ["2026-11"]
    assert default["rows"][0]["values"]["previous_base"] is None
    assert default["rows"][0]["values"]["change"] is None
    by_product = rows_by(await report(client, h, "sales"))
    assert by_product[name]["previous_base"] == "600.00"
    # A previous-year period longer than a year overlaps its own comparison (July to September
    # 2026 are in both): month rows have no previous value, and current sales stay in their
    # own month.
    long = {"period": {"from": "2026-07-01", "to": "2027-09-30"}, "compare": "previous_year"}
    overlap = rows_by(await report(client, h, "sales", filters=long, group_by="month"))
    assert set(overlap) == {"2026-07", "2026-08", "2026-09", "2026-11"}
    assert overlap["2026-08"]["value_base"] == "200.00"
    assert all(r["previous_base"] is None for r in overlap.values())
    year = rows_by(await report(client, h, "sales", filters=long, group_by="product"))
    assert (year[name]["value_base"], year[name]["previous_base"]) == ("750.00", "700.00")


async def test_several_categories(client: httpx.AsyncClient, sws: Workspace) -> None:
    h = sws.headers()
    buyer = await party(client, sws, "Category Buyer Synthetic", ["customer"])
    chem, _ = await _named_product(client, sws, "Chemical synthetic")
    ids: dict[str, str] = {}
    for category in ("textiles", "food"):
        body = {
            "sku": f"SYN-{uuid.uuid4().hex[:6]}",
            "name": f"{category.title()} synthetic",
            "category": category,
            "unit": "KGM",
            "hs_code": "52081100",
        }
        ids[category] = (await ok(await client.post(f"{API}/products", json=body, headers=h), 201))[
            "id"
        ]
    when = "2026-10-15T06:00:00"
    await sold(client, sws, buyer, [so_line(chem, "1", "100.0000")], when)
    await sold(client, sws, buyer, [so_line(ids["textiles"], "1", "20.0000")], when)
    await sold(client, sws, buyer, [so_line(ids["food"], "1", "3.0000")], when)
    two = await report(
        client,
        h,
        "sales",
        filters={"period": QUARTER, "category": ["chemicals", "textiles"]},
        group_by="category",
    )
    assert sorted(r["values"]["value_base"] for r in two["rows"]) == ["100.00", "20.00"]
    assert two["filters"]["category"] == ["chemicals", "textiles"]
    assert total(two["totals"], "value_base") == [("USD", "120.00")]
    # The catalogue says the category filter takes several values; the others take one.
    items = {
        i["key"]: i for i in (await ok(await client.get(f"{API}/reports", headers=h)))["items"]
    }
    multiple = {f["key"]: f["multiple"] for f in items["sales"]["filters"]}
    assert multiple["category"] is True
    assert multiple["compare"] is False
    assert multiple["dimension"] is False
    await report(client, h, "sales", filters={"compare": ["previous_year", "none"]}, status=422)


async def test_restricted_member_sees_their_entities(
    client: httpx.AsyncClient, sws: Workspace
) -> None:
    s = await _sales(client, sws)
    dxb = await dubai_entity(client, sws)
    # The B order moves to the Dubai entity.
    ctx = TenantContext(tenant_id=sws.tenant_id, actor_type=ActorType.SYSTEM)
    async with tenant_session(ctx, sws.sessions) as session:
        await session.execute(
            text(
                "UPDATE sales_orders SET entity_id = :e WHERE id IN (SELECT sales_order_id"
                " FROM sales_order_lines WHERE product_id = :p)"
            ),
            {"e": dxb["id"], "p": s.b},
        )
    finance, member_id = await member_headers(client, sws, Role.FINANCE)
    await ok(
        await client.put(
            f"{API}/workspace/members/{member_id}/entities",
            json={"entity_ids": [dxb["id"]]},
            headers=sws.headers(),
        )
    )
    mine = await report(client, finance, "sales", filters={"period": QUARTER})
    assert [r["values"]["dimension"] for r in mine["rows"]] == [s.b_name]
    # The share is of what the member sees.
    assert (mine["rows"][0]["values"]["value_base"], mine["rows"][0]["values"]["share"]) == (
        "10000.00",
        "100.00",
    )
    assert total(mine["totals"], "value_base") == [("USD", "10000.00")]
    every = rows_by(await report(client, sws.headers(), "sales", filters={"period": QUARTER}))
    assert every[s.b_name]["share"] == "25.00"


async def test_ac7_isolation_and_queries(
    client: httpx.AsyncClient,
    sws: Workspace,
    other_ws: Workspace,
    api_engine: AsyncEngine,
) -> None:
    s = await _sales(client, sws)
    assert (await report(client, other_ws.headers(), "sales"))["rows"] == []
    theirs = await party(client, other_ws, "Other Tenant Buyer", ["customer"])
    other_product = await product(client, other_ws, "Other tenant product")
    with clock.frozen_at(at("2026-11-01T06:00:00")):
        await order(client, other_ws, theirs, [so_line(other_product, "1", "1.0000")])
    mine = rows_by(await report(client, sws.headers(), "sales", filters={"period": QUARTER}))
    assert set(mine) == {s.a_name, s.b_name}
    # Paging walks every row once.
    walked = await every_row(client, sws.headers(), "sales", filters={"period": QUARTER}, limit=1)
    assert [r["values"]["dimension"] for r in walked] == [s.a_name, s.b_name]
    # A page link from another grouping is refused.
    first = await report(client, sws.headers(), "sales", filters={"period": QUARTER}, limit=1)
    assert first["next_cursor"] is not None
    await report(
        client,
        sws.headers(),
        "sales",
        filters={"period": QUARTER},
        group_by="buyer",
        cursor=first["next_cursor"],
        status=400,
    )
    # A constant number of statements, whatever the number of rows.
    with counting(api_engine) as few:
        small = await report(client, sws.headers(), "sales", filters={"period": QUARTER})
    for n in range(4):
        p = await product(client, sws, f"More product {n}")
        await sold(client, sws, s.buyer, [so_line(p, "1", "1.0000")], "2026-11-25T06:00:00")
    with counting(api_engine) as many:
        large = await report(client, sws.headers(), "sales", filters={"period": QUARTER})
    assert len(large["rows"]) > len(small["rows"])
    assert len(many) == len(few)


async def test_permissions_trade_reader_sees_no_money(
    client: httpx.AsyncClient, sws: Workspace
) -> None:
    await _sales(client, sws)
    viewer = await sws.add_member(Role.VIEWER)
    data = await report(client, viewer, "sales", filters={"period": QUARTER})
    keys = {c["key"] for c in data["columns"]}
    assert keys == {"dimension", "orders", "last_order", "quantity", "unit"}
    assert data["sort"] == "dimension"
    # A salesperson that is not a user id is a 422.
    await report(client, sws.headers(), "sales", filters={"salesperson": "nobody"}, status=422)
