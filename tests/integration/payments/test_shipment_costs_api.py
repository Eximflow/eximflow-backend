"""`GET /shipments/{id}/costs` (#216, ADR 0371): costed (the cost sheet of the quotation behind the
order) against actual (service bills allocated to the shipment or its order, goods bills of the
purchase orders behind its lines) per category in the base currency. One test per acceptance
criterion (`test_acN_*`) plus the edge cases: goods bills, FX of the shipment's value, entity scope,
archived shipments and the query count. Synthetic data only.

World: a USD workspace, a CIF quotation with a stored cost sheet, its confirmed sales order of
1000 KGM and two shipments of 600 and 400 KGM (shares 0.6 and 0.4)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core import clock
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from tests.integration.buying.support import import_po, receipt_line, receive
from tests.integration.buying.support import masters as buying_masters
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.orders_support import QT, SO, Master, if_match, line, master, sent_quotation
from tests.integration.sales.support import record_rate
from tests.integration.shipments.conftest import add_line

API = "/api/v1"
SHIP = f"{API}/shipments"
BILLS = f"{API}/vendor-bills"
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
D = Decimal

ELEMENTS: list[dict[str, Any]] = [
    {"code": "inland_origin", "basis": "per_lot", "amount": "200"},
    {"code": "export_clearance", "basis": "per_lot", "amount": "100"},
    {"code": "origin_terminal", "basis": "per_lot", "amount": "150"},
    {"code": "main_freight", "basis": "per_lot", "amount": "1200"},
    {"code": "insurance", "basis": "percent", "rate_pct": "0.2"},
    {"code": "commission", "basis": "percent", "rate_pct": "2"},
]


@pytest.fixture(autouse=True)
def frozen() -> Iterator[None]:
    with clock.frozen_at(NOW):
        yield


def ok(r: httpx.Response, code: int = 200) -> Any:
    assert r.status_code == code, r.text
    return r.json()


def money(x: str | Decimal) -> Decimal:
    return D(x).quantize(D("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class World:
    ws: Workspace
    m: Master
    quotation: dict[str, Any]
    order_id: str
    order_line_id: str
    s1: str  # 600 KGM
    s2: str  # 400 KGM
    forwarder: str
    sheet: dict[str, Any] | None

    def components(self) -> dict[str, Decimal]:
        """Component code -> amount of the cost sheet's selected (CIF) term."""
        assert self.sheet is not None
        cif = next(t for t in self.sheet["result"]["ladder"] if t["selected"])
        return {c["code"]: D(c["amount"]) for c in cif["components"]}


async def party(client: httpx.AsyncClient, ws: Workspace, name: str, roles: list[str]) -> str:
    body = {"legal_name": f"{name} {uuid.uuid4().hex[:6]}", "roles": roles, "country": "IN"}
    r = await client.post(f"{API}/parties", json=body, headers=ws.headers())
    return str(ok(r, 201)["id"])


async def ship(
    client: httpx.AsyncClient, ws: Workspace, order_id: str, order_line_id: str, qty: str
) -> str:
    body = {"pol": "INNSA", "pod": "DEHAM", "origin_country": "IN", "copy_lines": False}
    r = await client.post(f"{SO}/{order_id}/shipments", json=body, headers=ws.headers())
    shipment_id = str(ok(r, 201)["id"])
    await add_line(
        client,
        ws,
        shipment_id,
        sales_order_line_id=order_line_id,
        quantity=qty,
        quantity_unit="KGM",
        net_weight=qty,
        gross_weight=qty,
        weight_unit="KGM",
        value_amount=str(D(qty) * 3),
        value_currency="USD",
    )
    return shipment_id


async def build(
    client: httpx.AsyncClient, ws: Workspace, *, sheet: bool = True, second_qty: str = "400"
) -> World:
    m = await master(client, ws)
    q = await sent_quotation(
        client,
        ws,
        m.customer,
        [line(m.acetone, "1000", "3.0000", unit_cost="0.9500", supplier_id=m.supplier)],
        incoterm="CIF",
        incoterm_place="Hamburg",
        freight_amount="1000",
        insurance_amount="10",
    )
    saved = None
    if sheet:
        body = {
            "margin_pct": "10",
            "lines": [
                {
                    "quotation_line_id": q["lines"][0]["id"],
                    "unit_cost": "1.00",
                    "packing_cost": "0.05",
                }
            ],
            "elements": ELEMENTS,
        }
        saved = ok(
            await client.put(f"{QT}/{q['id']}/cost-sheet", json=body, headers=if_match(ws, 0))
        )
    r = await client.post(
        f"{QT}/{q['id']}/accept", json={"payment_method": "lc_sight"}, headers=ws.headers()
    )
    order_id = str(ok(r, 201)["sales_order"]["id"])
    ok(
        await client.post(
            f"{SO}/{order_id}/transitions", json={"to": "confirmed"}, headers=ws.headers()
        )
    )
    order = ok(await client.get(f"{SO}/{order_id}", headers=ws.headers()))
    assert order["quotation_id"] == q["id"]
    order_line_id = str(order["lines"][0]["id"])
    return World(
        ws=ws,
        m=m,
        quotation=q,
        order_id=order_id,
        order_line_id=order_line_id,
        s1=await ship(client, ws, order_id, order_line_id, "600"),
        s2=await ship(client, ws, order_id, order_line_id, second_qty),
        forwarder=await party(client, ws, "Seaways Forwarding Synthetic", ["freight_forwarder"]),
        sheet=saved,
    )


@pytest.fixture
async def usd(make_workspace: WorkspaceFactory) -> Workspace:
    return await make_workspace(country="IN", currency="USD")


@pytest.fixture
async def w(client: httpx.AsyncClient, usd: Workspace) -> World:
    return await build(client, usd)


def service_line(category: str, amount: str, *allocations: dict[str, Any]) -> dict[str, Any]:
    return {
        "cost_category": category,
        "description": f"Synthetic {category} charge",
        "amount": amount,
        "tax_amount": "0",
        "allocations": list(allocations),
    }


def to(shipment_id: str, amount: str) -> dict[str, Any]:
    return {"shipment_id": shipment_id, "amount": amount}


def to_order(w: World, amount: str) -> dict[str, Any]:
    return {"sales_order_id": w.order_id, "amount": amount}


async def set_status(ws: Workspace, bill_id: str, status: str, settled: str = "0") -> None:
    """Payments out settle bills (#396); the costs read only needs the resulting row."""
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            text(
                "UPDATE vendor_bills SET status = :st, settled_amount = :settled,"
                " outstanding_amount = total_amount - :settled WHERE id = :id"
            ),
            {"st": status, "settled": D(settled), "id": uuid.UUID(bill_id)},
        )


def _ctx(ws: Workspace) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=ActorType.SYSTEM)


async def bill(
    client: httpx.AsyncClient,
    w: World,
    *lines: dict[str, Any],
    currency: str = "USD",
    bill_date: str = "2026-12-01",
    status: str = "approved",
) -> dict[str, Any]:
    """A service bill from the forwarder in `status` (draft, approved, partially_paid, paid or
    cancelled)."""
    ws = w.ws
    body = {
        "kind": "service",
        "supplier_id": w.forwarder,
        "supplier_bill_number": f"SW-{uuid.uuid4().hex[:8]}",
        "bill_date": bill_date,
        "currency": currency,
        "lines": list(lines),
    }
    made = ok(await client.post(BILLS, json=body, headers=ws.headers()), 201)
    if status == "draft":
        return dict(made)
    if status == "cancelled":
        r = await client.post(
            f"{BILLS}/{made['id']}/transitions",
            json={"to": "cancelled", "reason": "Entered twice"},
            headers=ws.headers(),
        )
        return dict(ok(r))
    r = await client.post(
        f"{BILLS}/{made['id']}/transitions", json={"to": "approved"}, headers=ws.headers()
    )
    approved = dict(ok(r))
    if status == "paid":
        await set_status(ws, approved["id"], "paid", approved["total_amount"])
    elif status == "partially_paid":
        await set_status(ws, approved["id"], "partially_paid", "10")
    return approved


async def costs(
    client: httpx.AsyncClient, shipment_id: str, headers: dict[str, str]
) -> dict[str, Any]:
    return dict(ok(await client.get(f"{SHIP}/{shipment_id}/costs", headers=headers)))


def by_category(read: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for item in read["items"]:
        out.setdefault(item["category"], []).append(item)
    return out


def one(read: dict[str, Any], category: str) -> dict[str, Any]:
    [item] = by_category(read)[category]
    return item


# ---------------------------------------------------------------- AC1


async def test_ac1_costed_vs_actual(client: httpx.AsyncClient, w: World) -> None:
    freight = await bill(client, w, service_line("freight", "1700.00", to(w.s1, "1700.00")))
    broker = await bill(client, w, service_line("customs_broker", "90.00", to(w.s1, "90.00")))
    read = await costs(client, w.s1, w.ws.headers())
    assert read["shipment_id"] == w.s1
    assert (read["visible"], read["base_currency"], read["unconverted"]) == (True, "USD", False)
    comp = w.components()
    # The sheet is scaled by the share of the order this shipment carries (600 of 1000).
    share = D("0.6")
    assert [i["category"] for i in read["items"]][:3] == [
        "product_cost",
        "freight",
        "customs_broker",
    ]

    goods = one(read, "product_cost")
    assert goods["id"] == "product_cost"
    assert goods["actual"] is None
    assert goods["vendor_bill_id"] is None
    assert goods["source_ref"] == w.quotation["ref"]
    expected_goods = money((comp["goods"] + comp["packing"]) * share)
    assert goods["costed"] == {"amount": f"{expected_goods}00", "currency": "USD"}

    f = one(read, "freight")
    assert f["id"] == freight["lines"][0]["id"]
    assert f["costed"] == {"amount": f"{money(comp['main_freight'] * share)}00", "currency": "USD"}
    assert f["actual"] == {"amount": "1700.0000", "currency": "USD"}
    assert (f["fx_rate"], f["source_ref"], f["vendor_bill_id"]) == (
        "1",
        freight["ref"],
        freight["id"],
    )
    assert f["party_name"].startswith("Seaways Forwarding Synthetic")
    assert f["category_label"] == "Freight"

    b = one(read, "customs_broker")
    assert b["costed"]["amount"] == f"{money(comp['export_clearance'] * share)}00"
    assert b["actual"] == {"amount": "90.0000", "currency": "USD"}
    assert b["vendor_bill_id"] == broker["id"]

    costed_sum = sum((D(i["costed"]["amount"]) for i in read["items"] if i["costed"]), D(0))
    assert D(read["totals"]["costed_base"]) == costed_sum
    assert read["totals"]["actual_base"] == "1790.0000"
    # Every line of the sheet is listed: the unbilled categories carry no actual.
    assert {"transport", "port", "insurance", "other"} <= set(by_category(read))
    assert one(read, "transport")["actual"] is None
    # The other shipment of the order has none of these bills.
    other = await costs(client, w.s2, w.ws.headers())
    assert other["totals"]["actual_base"] is None


# ---------------------------------------------------------------- AC2


async def test_ac2_an_order_level_bill_is_apportioned_by_shipped_quantity(
    client: httpx.AsyncClient, w: World
) -> None:
    await bill(client, w, service_line("port", "1000.01", to_order(w, "1000.01")))
    first = one(await costs(client, w.s1, w.ws.headers()), "port")
    second = one(await costs(client, w.s2, w.ws.headers()), "port")
    a, b = D(first["actual"]["amount"]), D(second["actual"]["amount"])
    assert a + b == D("1000.01")
    assert (a, b) == (D("600.01"), D("400.00"))  # 600.006 and 400.004: the cent goes to the larger
    assert first["id"] == second["id"]  # the same bill line, each shipment's part


async def test_a_direct_and_an_order_level_allocation_of_one_line_add_up(
    client: httpx.AsyncClient, w: World
) -> None:
    await bill(
        client, w, service_line("port", "1100.00", to(w.s1, "100.00"), to_order(w, "1000.00"))
    )
    item = one(await costs(client, w.s1, w.ws.headers()), "port")
    assert item["actual"]["amount"] == "700.0000"  # 100 direct + 60% of 1000


# ---------------------------------------------------------------- AC3


async def test_ac3_no_cost_sheet_means_costed_null_everywhere(
    client: httpx.AsyncClient, usd: Workspace
) -> None:
    w = await build(client, usd, sheet=False)
    assert (await costs(client, w.s1, usd.headers()))["items"] == []
    await bill(client, w, service_line("freight", "1700.00", to(w.s1, "1700.00")))
    read = await costs(client, w.s1, usd.headers())
    [item] = read["items"]
    assert item["category"] == "freight"
    assert item["costed"] is None
    assert item["actual"]["amount"] == "1700.0000"
    assert read["totals"] == {"costed_base": None, "actual_base": "1700.0000"}


async def test_ac3_nothing_billed_in_a_category_means_actual_null(
    client: httpx.AsyncClient, w: World
) -> None:
    read = await costs(client, w.s1, w.ws.headers())
    assert read["items"]
    assert all(i["actual"] is None for i in read["items"])
    assert all(i["costed"] is not None for i in read["items"])
    assert read["totals"]["actual_base"] is None
    assert read["totals"]["costed_base"] is not None


async def test_a_shipment_without_an_order_has_only_its_own_bills(
    client: httpx.AsyncClient, w: World
) -> None:
    body = {
        "customer_id": w.m.customer,
        "destination_country": "DE",
        "origin_country": "IN",
        "pol": "INNSA",
        "pod": "DEHAM",
        "incoterm": "FOB",
        "incoterm_place": "Nhava Sheva",
        "payment_method": "advance",
    }
    loose = str(ok(await client.post(SHIP, json=body, headers=w.ws.headers()), 201)["id"])
    await bill(client, w, service_line("transport", "75.00", to(loose, "75.00")))
    read = await costs(client, loose, w.ws.headers())
    [item] = read["items"]
    assert (item["category"], item["costed"], item["actual"]["amount"]) == (
        "transport",
        None,
        "75.0000",
    )
    assert read["value_fx_rate"] is None


# ---------------------------------------------------------------- AC4


async def test_ac4_only_approved_partially_paid_and_paid_bills_count(
    client: httpx.AsyncClient, w: World
) -> None:
    for category, amount, status in [
        ("inspection", "100.00", "approved"),
        ("insurance", "200.00", "paid"),
        ("bank_charges", "300.00", "partially_paid"),
        ("transport", "400.00", "draft"),
        ("other", "500.00", "cancelled"),
    ]:
        await bill(client, w, service_line(category, amount, to(w.s1, amount)), status=status)
    read = await costs(client, w.s1, w.ws.headers())

    def actual(category: str) -> str | None:
        return next(
            (i["actual"]["amount"] for i in by_category(read)[category] if i["actual"]), None
        )

    assert actual("inspection") == "100.0000"
    assert actual("insurance") == "200.0000"
    assert actual("bank_charges") == "300.0000"
    assert actual("transport") is None  # draft
    assert actual("other") is None  # cancelled
    assert read["totals"]["actual_base"] == "600.0000"


# ---------------------------------------------------------------- AC5


async def test_ac5_a_bill_without_a_rate_within_30_days_is_listed_but_not_totalled(
    client: httpx.AsyncClient, w: World
) -> None:
    # INR 1 = USD 0.012, recorded 2026-10-27: 12 days before the first bill, 44 before the second.
    await record_rate(client, w.ws, "INR", "USD", "0.012", "2026-10-27")
    fresh = await bill(
        client,
        w,
        service_line("customs_broker", "10000.00", to(w.s1, "10000.00")),
        currency="INR",
        bill_date="2026-11-08",
    )
    stale = await bill(
        client,
        w,
        service_line("port", "10000.00", to(w.s1, "10000.00")),
        currency="INR",
        bill_date="2026-12-10",
    )
    read = await costs(client, w.s1, w.ws.headers())
    items = {i["vendor_bill_id"]: i for i in read["items"] if i["vendor_bill_id"]}
    assert items[fresh["id"]]["fx_rate"] == "0.012"
    assert items[fresh["id"]]["actual"] == {"amount": "10000.0000", "currency": "INR"}
    assert items[stale["id"]]["fx_rate"] is None
    assert items[stale["id"]]["actual"] == {"amount": "10000.0000", "currency": "INR"}
    assert read["unconverted"] is True
    assert read["totals"]["actual_base"] == "120.0000"  # only the converted bill: 10000 x 0.012


async def test_a_rate_inside_the_window_converts_and_the_response_is_not_flagged(
    client: httpx.AsyncClient, w: World
) -> None:
    await record_rate(client, w.ws, "INR", "USD", "0.012", "2026-11-26")
    await bill(
        client,
        w,
        service_line("customs_broker", "8300.00", to(w.s1, "8300.00")),
        currency="INR",
        bill_date="2026-12-08",
    )
    read = await costs(client, w.s1, w.ws.headers())
    assert read["unconverted"] is False
    assert read["totals"]["actual_base"] == "99.6000"


async def test_the_value_currency_is_converted_for_the_margin(
    client: httpx.AsyncClient, w: World
) -> None:
    await record_rate(client, w.ws, "EUR", "USD", "1.0850", "2026-12-09")
    async with tenant_session(_ctx(w.ws), w.ws.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET value_amount = 1800, value_currency = 'EUR' WHERE id = :i"),
            {"i": uuid.UUID(w.s1)},
        )
    assert (await costs(client, w.s1, w.ws.headers()))["value_fx_rate"] == "1.085"
    assert (await costs(client, w.s2, w.ws.headers()))["value_fx_rate"] == "1"


# ---------------------------------------------------------------- goods bills


async def test_goods_bills_of_the_purchase_orders_behind_the_lines_are_apportioned(
    client: httpx.AsyncClient, w: World
) -> None:
    ws = w.ws
    bm = await buying_masters(client, ws)
    po = await import_po(client, ws, bm)
    po_line_id = po["lines"][0]["id"]
    await receive(client, ws, po, [receipt_line(po_line_id, "400")])
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        await s.execute(
            text("UPDATE purchase_order_lines SET sales_order_line_id = :o WHERE id = :p"),
            {"o": uuid.UUID(w.order_line_id), "p": uuid.UUID(po_line_id)},
        )
    body = {
        "purchase_order_id": po["id"],
        "supplier_bill_number": f"INV-{uuid.uuid4().hex[:6]}",
        "bill_date": "2026-12-05",
        "lines": [{"purchase_order_line_id": po_line_id, "quantity": "400", "unit_price": "2.5"}],
    }
    made = ok(await client.post(BILLS, json=body, headers=ws.headers()), 201)
    assert made["total_amount"] == "1000.0000"
    # A draft goods bill costs nothing yet.
    assert one(await costs(client, w.s1, ws.headers()), "product_cost")["actual"] is None
    ok(
        await client.post(
            f"{BILLS}/{made['id']}/transitions", json={"to": "approved"}, headers=ws.headers()
        )
    )
    first = one(await costs(client, w.s1, ws.headers()), "product_cost")
    second = one(await costs(client, w.s2, ws.headers()), "product_cost")
    assert first["actual"] == {"amount": "600.0000", "currency": "USD"}
    assert second["actual"] == {"amount": "400.0000", "currency": "USD"}
    assert first["description"].startswith("Goods (PO/")
    assert (first["source_ref"], first["vendor_bill_id"]) == (made["ref"], made["id"])
    assert first["id"] == made["lines"][0]["id"]
    assert first["costed"] is not None  # same currency as the sheet: one row to compare


# ---------------------------------------------------------------- AC6


async def test_ac6_without_cost_visibility_the_money_is_hidden(
    client: httpx.AsyncClient, w: World
) -> None:
    made = await bill(client, w, service_line("freight", "1700.00", to(w.s1, "1700.00")))
    viewer = await w.ws.add_member(Role.VIEWER)
    r = await client.get(f"{SHIP}/{w.s1}/costs", headers=viewer)
    read = ok(r)
    assert read["visible"] is False
    assert read["items"]
    for item in read["items"]:
        for field in ("costed", "actual", "fx_rate", "party_name", "source_ref", "vendor_bill_id"):
            assert item[field] is None, (item["category"], field)
    assert read["totals"] == {"costed_base": None, "actual_base": None}
    assert read["value_fx_rate"] is None
    assert made["ref"] not in r.text
    assert w.quotation["ref"] not in r.text
    # Members who may see costs do.
    for role in (Role.OPS, Role.FINANCE, Role.PURCHASING, Role.SALES):
        headers = await w.ws.add_member(role)
        shown = await costs(client, w.s1, headers)
        assert shown["visible"] is True, role
        assert shown["totals"]["actual_base"] == "1700.0000", role
    # And without a token there is nothing at all.
    assert (await client.get(f"{SHIP}/{w.s1}/costs")).status_code == 401


# ---------------------------------------------------------------- AC7


async def test_ac7_another_workspaces_shipment_is_404_and_its_bills_never_appear(
    client: httpx.AsyncClient, w: World, other_ws: Workspace
) -> None:
    mine = await bill(client, w, service_line("freight", "1700.00", to(w.s1, "1700.00")))
    theirs = await build(client, other_ws)
    their_bill = await bill(
        client, theirs, service_line("freight", "999.00", to(theirs.s1, "999.00"))
    )
    r = await client.get(f"{SHIP}/{w.s1}/costs", headers=other_ws.headers())
    assert r.status_code == 404
    assert (
        await client.get(f"{SHIP}/{uuid.uuid4()}/costs", headers=w.ws.headers())
    ).status_code == 404
    assert (
        await client.get(f"{SHIP}/{theirs.s1}/costs", headers=w.ws.headers())
    ).status_code == 404
    read = await costs(client, w.s1, w.ws.headers())
    assert {i["vendor_bill_id"] for i in read["items"]} == {None, mine["id"]}
    assert their_bill["id"] not in str(read)
    their_read = await costs(client, theirs.s1, other_ws.headers())
    assert their_bill["id"] in str(their_read)
    assert mine["id"] not in str(their_read)


async def test_an_archived_shipment_is_404(client: httpx.AsyncClient, w: World) -> None:
    async with tenant_session(_ctx(w.ws), w.ws.sessions) as s:
        await s.execute(
            text("UPDATE shipments SET archived_at = now() WHERE id = :i"),
            {"i": uuid.UUID(w.s2)},
        )
    assert (await client.get(f"{SHIP}/{w.s2}/costs", headers=w.ws.headers())).status_code == 404
    assert (await client.get(f"{SHIP}/{w.s1}/costs", headers=w.ws.headers())).status_code == 200


async def test_entity_scope_hides_another_entitys_shipment(
    client: httpx.AsyncClient, w: World
) -> None:
    ws = w.ws
    entities = ok(await client.get(f"{API}/entities", headers=ws.headers()))["items"]
    default = next(e for e in entities if e["is_default"])["id"]
    other = ok(
        await client.post(
            f"{API}/entities",
            json={
                "code": "GUJ",
                "legal_name": f"Synthetic Gujarat Exports {uuid.uuid4().hex[:6]}",
                "country": "IN",
                "base_currency": "INR",
                "timezone": "Asia/Kolkata",
            },
            headers=ws.headers(),
        ),
        201,
    )["id"]
    body = {
        "customer_id": w.m.customer,
        "destination_country": "DE",
        "origin_country": "IN",
        "pol": "INNSA",
        "pod": "DEHAM",
        "incoterm": "FOB",
        "incoterm_place": "Nhava Sheva",
        "payment_method": "advance",
    }
    in_b = ok(
        await client.post(SHIP, json=body, headers={**ws.headers(), "X-Entity-Id": other}), 201
    )["id"]
    member = await ws.add_member(Role.ADMIN)
    me = ok(await client.get(f"{API}/me", headers=member))
    rows = ok(await client.get(f"{API}/workspace/members", headers=ws.headers()))
    row = next(m for m in rows if m["user_id"] == me["user_id"])
    ok(
        await client.put(
            f"{API}/workspace/members/{row['membership_id']}/entities",
            json={"entity_ids": [default]},
            headers=ws.headers(),
        )
    )
    assert (await client.get(f"{SHIP}/{in_b}/costs", headers=member)).status_code == 404
    assert (await client.get(f"{SHIP}/{w.s1}/costs", headers=member)).status_code == 200
    assert (await client.get(f"{SHIP}/{in_b}/costs", headers=ws.headers())).status_code == 200


# ---------------------------------------------------------------- AC8 and cost


def test_ac8_openapi(app: FastAPI) -> None:
    op = app.openapi()["paths"]["/api/v1/shipments/{shipment_id}/costs"]["get"]
    assert op["operationId"] == "get_shipment_costs"
    assert op["tags"] == ["shipments"]
    assert op["x-screens"] == ["CST-01", "SHP-03i"]
    ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/ShipmentCostsRead")


@contextmanager
def counting(engine: AsyncEngine) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)


async def test_the_number_of_queries_does_not_grow_with_the_bills(
    client: httpx.AsyncClient, w: World, api_engine: AsyncEngine
) -> None:
    async def measure() -> int:
        with counting(api_engine) as statements:
            ok(await client.get(f"{SHIP}/{w.s1}/costs", headers=w.ws.headers()))
        return len(statements)

    for _ in range(2):
        await bill(client, w, service_line("freight", "10.00", to(w.s1, "10.00")))
        await bill(client, w, service_line("port", "10.00", to_order(w, "10.00")))
    few = await measure()
    for _ in range(8):
        await bill(client, w, service_line("transport", "10.00", to(w.s1, "10.00")))
        await bill(client, w, service_line("port", "10.00", to_order(w, "10.00")))
    many = await measure()
    assert few == many
