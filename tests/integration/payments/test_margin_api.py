"""`GET /shipments/{id}/margin` and `GET /orders/sales-orders/{id}/margin` (#223, ADR 0371
"Profit"): revenue (invoices less credit notes), the cost categories of the shipment-costs read,
the receipts' bank charges, realised FX and incentives, costed against actual. One test per
acceptance criterion (`test_acN_*`) plus the edge cases. Synthetic data only.

World: the #216 world (a USD workspace, an order of 1000 KGM at 3.00 USD, two shipments of 600 and
400 KGM); the realised-FX tests use the default workspace (INR base) with USD invoices."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.payments import IncentiveClaim
from tests.integration.buying.support import import_po, receipt_line, receive
from tests.integration.buying.support import masters as buying_masters
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.money.support import REALISED_FX, fx_rate
from tests.integration.payments.money_support import allocate, ctx, note
from tests.integration.payments.support import (
    PAYMENTS,
    customer,
    invoice,
    payment,
    sales_order,
    shipment,
)
from tests.integration.payments.test_shipment_costs_api import (
    BILLS,
    NOW,
    World,
    bill,
    build,
    counting,
    service_line,
    ship,
    to,
    to_order,
)
from tests.integration.payments.test_shipment_costs_api import ok as ok_json
from tests.integration.platform_access.support import create_role, member_with_role

API = "/api/v1"
SHIP = f"{API}/shipments"
ORDERS = f"{API}/orders/sales-orders"
D = Decimal


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


@pytest.fixture
async def usd(make_workspace: WorkspaceFactory) -> Workspace:
    return await make_workspace(country="IN", currency="USD")


@pytest.fixture
async def w(client: httpx.AsyncClient, usd: Workspace) -> World:
    return await build(client, usd)


async def margin(
    client: httpx.AsyncClient, shipment_id: str, headers: dict[str, str]
) -> dict[str, Any]:
    return dict(ok_json(await client.get(f"{SHIP}/{shipment_id}/margin", headers=headers)))


async def order_margin(
    client: httpx.AsyncClient, order_id: str, headers: dict[str, str]
) -> dict[str, Any]:
    return dict(ok_json(await client.get(f"{ORDERS}/{order_id}/margin", headers=headers)))


def line(read: dict[str, Any], key: str) -> dict[str, Any]:
    return next(x for x in read["lines"] if x["key"] == key)


def amount(read: dict[str, Any], key: str, side: str = "actual") -> str | None:
    value = line(read, key)[side]
    assert value is None or isinstance(value, str)
    return value


async def goods_bill(client: httpx.AsyncClient, w: World, *, quantity: str = "400") -> None:
    """An approved goods bill of 2.50 a kg on a purchase order serving the order's line."""
    ws = w.ws
    bm = await buying_masters(client, ws)
    po = await import_po(client, ws, bm)
    po_line_id = po["lines"][0]["id"]
    await receive(client, ws, po, [receipt_line(po_line_id, quantity)])
    from sqlalchemy import text

    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            text("UPDATE purchase_order_lines SET sales_order_line_id = :o WHERE id = :p"),
            {"o": uuid.UUID(w.order_line_id), "p": uuid.UUID(po_line_id)},
        )
    body = {
        "purchase_order_id": po["id"],
        "supplier_bill_number": f"INV-{uuid.uuid4().hex[:6]}",
        "bill_date": "2026-12-05",
        "lines": [
            {"purchase_order_line_id": po_line_id, "quantity": quantity, "unit_price": "2.5"}
        ],
    }
    made = ok_json(await client.post(BILLS, json=body, headers=ws.headers()), 201)
    ok_json(
        await client.post(
            f"{BILLS}/{made['id']}/transitions", json={"to": "approved"}, headers=ws.headers()
        )
    )


async def claim(
    ws: Workspace, shipment_id: str, status: str, *, amount: str | None = None, code: str = "RODTEP"
) -> None:
    async with tenant_session(ctx(ws), ws.sessions) as s:
        s.add(
            IncentiveClaim(
                id=uuid.uuid4(),
                tenant_id=ws.tenant_id,
                pack_code="IN",
                programme_code=code,
                shipment_id=uuid.UUID(shipment_id),
                declaration_data={},
                currency="USD",
                received_amount=D(amount) if amount else None,
                status=status,
                blockers=[],
                version=1,
            )
        )


# ---------------------------------------------------------------- AC1


async def test_ac1_full_margin(client: httpx.AsyncClient, w: World) -> None:
    ws = w.ws
    inv = await invoice(
        client, ws, w.order_id, shipment_id=w.s1, amount="1800.00", issue_date="2026-12-01"
    )
    await note(client, ws, inv["id"], "credit", "100.00")
    await bill(client, w, service_line("freight", "300.00", to(w.s1, "300.00")))
    await bill(
        client,
        w,
        service_line("customs_broker", "100.00", to(w.s1, "100.00")),
        service_line("bank_charges", "5.00", to(w.s1, "5.00")),
    )
    await goods_bill(client, w)
    receipt = await payment(client, ws, "1700.00", bank_charges="20.00", value_date="2026-12-02")
    await allocate(client, ws, receipt["id"], inv["id"], "1700.00")
    await claim(ws, w.s1, "received", amount="46.00")

    read = await margin(client, w.s1, ws.headers())
    assert read["subject_type"] == "shipment"
    assert read["subject_id"] == read["shipment_id"] == w.s1
    assert read["currency"] == "USD"
    assert read["amounts_visible"] is True
    assert [x["key"] for x in read["lines"]] == [
        "revenue",
        "product_cost",
        "freight",
        "customs_broker",
        "inland",
        "insurance",
        "inspection",
        "bank_charges",
        "fx",
        "incentives",
        "other",
    ]
    # Revenue: the invoice less the credit note; costed: 600 of the order's 1000 kg at 3.00.
    assert amount(read, "revenue") == "1700.0000"
    assert amount(read, "revenue", "costed") == "1800.0000"
    assert amount(read, "product_cost") == "600.0000"
    assert amount(read, "freight") == "300.0000"
    assert amount(read, "customs_broker") == "100.0000"
    # Bank charges: the billed 5.00 plus the receipt's 20.00.
    assert amount(read, "bank_charges") == "25.0000"
    assert amount(read, "fx") is None
    assert amount(read, "incentives") == "46.0000"
    assert line(read, "incentives")["kind"] == "income"
    # Costed comes from the cost sheet (the costs read), scaled to the shipment.
    sheet = ok_json(await client.get(f"{SHIP}/{w.s1}/costs", headers=ws.headers()))
    for category, key in (
        ("freight", "freight"),
        ("customs_broker", "customs_broker"),
        ("transport", "inland"),
        ("insurance", "insurance"),
    ):
        costed = [
            i["costed"]["amount"]
            for i in sheet["items"]
            if i["category"] == category and i["costed"]
        ]
        assert amount(read, key, "costed") == (costed[0] if costed else None), key
    # Margin = income - costs per column, % of revenue to two decimals half up.
    actual_costs = D("600") + D("300") + D("100") + D("25")
    assert D(read["actual_margin"]) == D("1700") + D("46") - actual_costs == D("721")
    assert read["actual_margin_pct"] == "42.41"
    costed_costs = sum(
        (D(x["costed"]) for x in read["lines"] if x["kind"] == "cost" and x["costed"]), D(0)
    )
    assert D(read["costed_margin"]) == D("1800") - costed_costs
    assert read["costed_margin_pct"] == str(
        (D(read["costed_margin"]) * 100 / D("1800")).quantize(D("0.01"), rounding=ROUND_HALF_UP)
    )
    assert "invoice_unpaid" not in read["provisional_reasons"]
    assert "incentive_not_credited" not in read["provisional_reasons"]
    assert read["unconverted"] is False


async def test_draft_invoices_never_count(client: httpx.AsyncClient, w: World) -> None:
    ws = w.ws
    await invoice(client, ws, w.order_id, shipment_id=w.s1, amount="500.00", draft=True)
    read = await margin(client, w.s1, ws.headers())
    assert amount(read, "revenue") is None
    assert read["actual_margin"] is None
    assert read["actual_margin_pct"] is None


# ---------------------------------------------------------------- AC2


async def test_ac2_unpaid_invoices_and_uncredited_incentives_make_it_provisional(
    client: httpx.AsyncClient, w: World
) -> None:
    ws = w.ws
    inv = await invoice(
        client, ws, w.order_id, shipment_id=w.s2, amount="1200.00", issue_date="2026-12-01"
    )
    await claim(ws, w.s2, "claimed")
    read = await margin(client, w.s2, ws.headers())
    assert read["provisional"] is True
    assert {"invoice_unpaid", "incentive_not_credited", "money_track_open"} <= set(
        read["provisional_reasons"]
    )
    # Partly paid is still unpaid.
    receipt = await payment(client, ws, "500.00", value_date="2026-12-02")
    await allocate(client, ws, receipt["id"], inv["id"], "500.00")
    assert "invoice_unpaid" in (await margin(client, w.s2, ws.headers()))["provisional_reasons"]
    # A costed category without a bill yet.
    assert "actual_missing" in (await margin(client, w.s2, ws.headers()))["provisional_reasons"]


# ---------------------------------------------------------------- AC3


async def test_ac3_a_receipts_bank_charges_split_between_two_shipments(
    client: httpx.AsyncClient, w: World
) -> None:
    ws = w.ws
    first = await invoice(
        client, ws, w.order_id, shipment_id=w.s1, amount="100.00", issue_date="2026-12-01"
    )
    second = await invoice(
        client, ws, w.order_id, shipment_id=w.s2, amount="200.00", issue_date="2026-12-01"
    )
    receipt = await payment(client, ws, "300.00", bank_charges="10.00", value_date="2026-12-02")
    lines = [
        {"invoice_id": first["id"], "amount": "100.00", "bank_charges": "0"},
        {"invoice_id": second["id"], "amount": "200.00", "bank_charges": "0"},
    ]
    r = await client.post(
        f"{PAYMENTS}/{receipt['id']}/allocate", json={"lines": lines}, headers=ws.headers()
    )
    assert r.status_code == 200, r.text
    one = await margin(client, w.s1, ws.headers())
    two = await margin(client, w.s2, ws.headers())
    assert amount(one, "bank_charges") == "3.3300"
    assert amount(two, "bank_charges") == "6.6700"
    assert D(amount(one, "bank_charges") or 0) + D(amount(two, "bank_charges") or 0) == D("10")


# ---------------------------------------------------------------- AC4


async def test_ac4_realised_fx_is_income_for_a_gain_and_cost_for_a_loss(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    await fx_rate(client, ws, "USD", "INR", "83.10", "2026-11-01", source="bank")
    await fx_rate(client, ws, "USD", "INR", "84.25", "2026-11-20")
    cust = await customer(client, ws)
    so = await sales_order(client, ws, cust)
    ship = await shipment(client, ws, cust, so["id"])
    inv = await invoice(
        client, ws, so["id"], shipment_id=ship["id"], amount="10000.00", issue_date="2026-11-01"
    )
    gained = await payment(client, ws, "4000.00", value_date="2026-11-20")
    await allocate(client, ws, gained["id"], inv["id"], "4000.00")
    window = {"date_from": "2026-11-01", "date_to": "2026-11-30", "group_by": "shipment"}

    async def report_net(shipment_id: str) -> D:
        report = ok_json(await client.get(REALISED_FX, params=window, headers=ws.headers()))
        group = next(g for g in report["groups"] if g["key"] == shipment_id)
        return D(group["totals"]["net"])

    read = await margin(client, ship["id"], ws.headers())
    assert read["currency"] == "INR"
    assert amount(read, "revenue") == "831000.0000"  # 10,000 USD at the rate booked on the invoice
    assert (line(read, "fx")["kind"], amount(read, "fx")) == ("income", "4600.0000")
    assert D(amount(read, "fx") or 0) == await report_net(ship["id"])
    # The bank converted the next receipt at a worse rate than the invoice's: a loss.
    lost = await payment(
        client,
        ws,
        "3000.00",
        value_date="2026-11-25",
        converted_amount="249000.00",
        converted_currency="INR",
        fx_rate="83.00",
        fx_rate_date="2026-11-25",
    )
    await allocate(client, ws, lost["id"], inv["id"], "3000.00")
    read = await margin(client, ship["id"], ws.headers())
    assert D(amount(read, "fx") or 0) == abs(await report_net(ship["id"]))  # 4600 - 300 = 4300
    assert (line(read, "fx")["kind"], amount(read, "fx")) == ("income", "4300.0000")
    only_loss = await payment(
        client,
        ws,
        "1000.00",
        value_date="2026-11-26",
        converted_amount="82000.00",
        converted_currency="INR",
        fx_rate="82.00",
        fx_rate_date="2026-11-26",
    )
    # A second shipment whose only receipt lost: income -> cost by sign.
    so2 = await sales_order(client, ws, cust)
    ship2 = await shipment(client, ws, cust, so2["id"])
    inv2 = await invoice(
        client, ws, so2["id"], shipment_id=ship2["id"], amount="1000.00", issue_date="2026-11-01"
    )
    await allocate(client, ws, only_loss["id"], inv2["id"], "1000.00")
    loss = await margin(client, ship2["id"], ws.headers())
    assert (line(loss, "fx")["kind"], amount(loss, "fx")) == ("cost", "1100.0000")
    assert D(amount(loss, "fx") or 0) == abs(await report_net(ship2["id"]))


# ---------------------------------------------------------------- AC5


async def test_ac5_the_order_margin_is_its_shipments_plus_what_no_shipment_carries(
    client: httpx.AsyncClient, w: World
) -> None:
    ws = w.ws
    await invoice(
        client, ws, w.order_id, shipment_id=w.s1, amount="1500.00", issue_date="2026-12-01"
    )
    await invoice(
        client, ws, w.order_id, shipment_id=w.s2, amount="1000.00", issue_date="2026-12-01"
    )
    # An invoice of the order alone, tied to no shipment.
    await invoice(client, ws, w.order_id, amount="100.00", issue_date="2026-12-01")
    await bill(
        client, w, service_line("freight", "1000.00", to(w.s1, "300.00"), to_order(w, "700.00"))
    )
    one = await margin(client, w.s1, ws.headers())
    two = await margin(client, w.s2, ws.headers())
    order = await order_margin(client, w.order_id, ws.headers())
    assert order["subject_type"] == "sales_order"
    assert order["subject_id"] == w.order_id
    assert order["shipment_id"] is None
    for key in ("revenue", "freight"):
        for side in ("costed", "actual"):
            parts = [amount(r, key, side) for r in (one, two)]
            if key == "revenue" and side == "actual":
                parts.append("100.0000")  # the order-level invoice
            got = amount(order, key, side)
            present = [D(p) for p in parts if p is not None]
            assert (None if got is None else D(got)) == (sum(present, D(0)) if present else None), (
                key,
                side,
            )
    assert amount(order, "freight") == "1000.0000"
    assert amount(order, "revenue") == "2600.0000"
    assert D(order["actual_margin"]) == D(one["actual_margin"]) + D(two["actual_margin"]) + D("100")
    assert order["actual_margin_pct"] == str(
        (D(order["actual_margin"]) * 100 / D("2600")).quantize(D("0.01"), rounding=ROUND_HALF_UP)
    )


async def test_an_orders_own_bills_count_while_nothing_is_shipped(
    client: httpx.AsyncClient, usd: Workspace
) -> None:
    from sqlalchemy import text

    w = await build(client, usd)
    async with tenant_session(ctx(usd), usd.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET archived_at = now() WHERE sales_order_id = :o"),
            {"o": uuid.UUID(w.order_id)},
        )
    await bill(client, w, service_line("freight", "250.00", to_order(w, "250.00")))
    order = await order_margin(client, w.order_id, usd.headers())
    assert amount(order, "freight") == "250.0000"
    assert order["actual_margin"] is None  # no revenue, so no margin


# ---------------------------------------------------------------- AC6


async def test_ac6_without_margin_visibility_the_money_is_null(
    client: httpx.AsyncClient, w: World
) -> None:
    ws = w.ws
    await invoice(client, ws, w.order_id, shipment_id=w.s1, amount="1000.00")
    await bill(client, w, service_line("freight", "300.00", to(w.s1, "300.00")))
    blind = await create_role(
        client,
        ws,
        {
            "name": "Seller without margins",
            "permissions": ["tenant:read", "master:read", "trade:read", "finance:read"],
            "hidden_fields": [{"field_class": "margin"}],
        },
    )
    members = [
        await ws.add_member(Role.VIEWER),
        await member_with_role(client, ws, blind),
    ]
    for headers in members:
        for read in (
            await margin(client, w.s1, headers),
            await order_margin(client, w.order_id, headers),
        ):
            assert read["amounts_visible"] is False
            assert all(x["costed"] is None and x["actual"] is None for x in read["lines"])
            for field in (
                "costed_margin",
                "actual_margin",
                "costed_margin_pct",
                "actual_margin_pct",
            ):
                assert read[field] is None, field
            assert read["provisional"] is False
            assert read["provisional_reasons"] == []
    for role in (Role.FINANCE, Role.SALES, Role.OPS, Role.PURCHASING):
        headers = await ws.add_member(role)
        assert (await margin(client, w.s1, headers))["amounts_visible"] is True, role


async def test_an_order_without_shipments_hides_costs_without_cost_visibility(
    client: httpx.AsyncClient, usd: Workspace
) -> None:
    from sqlalchemy import text

    w = await build(client, usd)
    async with tenant_session(ctx(usd), usd.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET archived_at = now() WHERE sales_order_id = :o"),
            {"o": uuid.UUID(w.order_id)},
        )
    await bill(client, w, service_line("freight", "250.00", to_order(w, "250.00")))
    role = await create_role(
        client,
        usd,
        {
            "name": "Margins without costs",
            "permissions": ["tenant:read", "master:read", "trade:read", "finance:read"],
            "hidden_fields": [{"field_class": "cost", "resource": "vendor_bill"}],
        },
    )
    who = await member_with_role(client, usd, role)
    read = await order_margin(client, w.order_id, who)
    assert read["amounts_visible"] is False
    assert all(x["costed"] is None and x["actual"] is None for x in read["lines"])
    assert Decimal("250") not in _amount_leaves(read)  # not a substring test: ids can contain "250"


async def test_the_order_margin_queries_grow_by_a_constant_per_shipment(
    client: httpx.AsyncClient,
    usd: Workspace,
    make_workspace: WorkspaceFactory,
    api_engine: AsyncEngine,
) -> None:
    # Reserve 100 KGM of the 1000 KGM order for the third shipment.
    w = await build(client, usd, second_qty="300")
    third = await ship(client, usd, w.order_id, w.order_line_id, "100")

    async def measure(order_id: str, headers: dict[str, str]) -> list[str]:
        with counting(api_engine) as statements:
            ok_json(await client.get(f"{ORDERS}/{order_id}/margin", headers=headers))
        return statements

    other = await make_workspace(country="IN", currency="USD")
    one = await build(client, other)
    from sqlalchemy import text

    async with tenant_session(ctx(other), other.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET archived_at = now() WHERE id = :i"), {"i": uuid.UUID(one.s2)}
        )
    single = await measure(one.order_id, other.headers())  # one live shipment
    triple = await measure(w.order_id, usd.headers())  # three live shipments
    # Order-level reads happen once for the margin itself; each further shipment adds the same
    # fixed number of reads, so 1 -> 3 shipments is exactly twice the 1 -> 2 step.
    async with tenant_session(ctx(usd), usd.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET archived_at = now() WHERE id = :i"), {"i": uuid.UUID(third)}
        )
    double = await measure(w.order_id, usd.headers())
    assert len(triple) - len(double) == len(double) - len(single)
    assert len(triple) > len(double) > len(single)


# ---------------------------------------------------------------- AC7


async def test_ac7_other_workspaces_are_404_and_permissions_are_required(
    client: httpx.AsyncClient, w: World, other_ws: Workspace
) -> None:
    theirs = await build(client, other_ws)
    for url in (
        f"{SHIP}/{w.s1}/margin",
        f"{ORDERS}/{w.order_id}/margin",
    ):
        assert (await client.get(url, headers=other_ws.headers())).status_code == 404, url
    for url in (
        f"{SHIP}/{theirs.s1}/margin",
        f"{ORDERS}/{theirs.order_id}/margin",
        f"{SHIP}/{uuid.uuid4()}/margin",
        f"{ORDERS}/{uuid.uuid4()}/margin",
    ):
        assert (await client.get(url, headers=w.ws.headers())).status_code == 404, url
    nothing = await create_role(
        client, w.ws, {"name": "Tenant only", "permissions": ["tenant:read"], "hidden_fields": []}
    )
    who = await member_with_role(client, w.ws, nothing)
    for url in (f"{SHIP}/{w.s1}/margin", f"{ORDERS}/{w.order_id}/margin"):
        assert (await client.get(url, headers=who)).status_code == 403, url
        assert (await client.get(url)).status_code == 401, url
    # Finance alone may read it too.
    finance_only = await create_role(
        client,
        w.ws,
        {
            "name": "Finance only",
            "permissions": ["tenant:read", "finance:read"],
            "hidden_fields": [],
        },
    )
    who = await member_with_role(client, w.ws, finance_only)
    assert (await client.get(f"{SHIP}/{w.s1}/margin", headers=who)).status_code == 200


async def test_an_archived_shipment_is_404(client: httpx.AsyncClient, w: World) -> None:
    from sqlalchemy import text

    async with tenant_session(ctx(w.ws), w.ws.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET archived_at = now() WHERE id = :i"), {"i": uuid.UUID(w.s2)}
        )
    assert (await client.get(f"{SHIP}/{w.s2}/margin", headers=w.ws.headers())).status_code == 404
    assert (await client.get(f"{SHIP}/{w.s1}/margin", headers=w.ws.headers())).status_code == 200


# ---------------------------------------------------------------- AC8


def test_ac8_openapi(app: FastAPI) -> None:
    paths = app.openapi()["paths"]
    ship = paths["/api/v1/shipments/{shipment_id}/margin"]["get"]
    assert ship["operationId"] == "get_shipment_margin"
    assert ship["x-screens"] == ["MRG-01", "SHP-03i"]
    order = paths["/api/v1/orders/sales-orders/{sales_order_id}/margin"]["get"]
    assert order["operationId"] == "get_sales_order_margin"
    assert order["x-screens"] == ["MRG-01", "SO-02f"]
    for op in (ship, order):
        ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("/MarginRead")
    assert date(2026, 12, 10) == NOW.date()


def _amount_leaves(value: object) -> set[Decimal]:
    """Every leaf of a JSON body that parses as a number (ids, dates and words are skipped)."""
    if isinstance(value, dict):
        return set().union(*(_amount_leaves(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_amount_leaves(v) for v in value))
    if isinstance(value, bool) or value is None:
        return set()
    try:
        return {Decimal(str(value))}
    except ArithmeticError:
        return set()
