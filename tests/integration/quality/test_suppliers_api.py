"""Approved suppliers of a product (PRD-03g; ADR 0134): approval and date, one preferred
supplier, last price hidden from roles that may not see costs (a newer purchase order wins), units
that convert, archive, concurrency, tenants."""

from __future__ import annotations

import uuid

import httpx
import pytest

from app.core import clock
from app.core.constants import Role
from tests.integration.conftest import Workspace
from tests.integration.quality.support import (
    PRODUCTS,
    code,
    match,
    ok,
    party,
    product,
    purchase_order,
)

pytestmark = pytest.mark.asyncio


async def supplier(client: httpx.AsyncClient, ws: Workspace) -> str:
    return str((await party(client, ws, ["supplier"]))["id"])


async def add(
    client: httpx.AsyncClient, ws: Workspace, product_id: str, supplier_id: str, **kw: object
) -> httpx.Response:
    return await client.post(
        f"{PRODUCTS}/{product_id}/suppliers",
        json={"supplier_id": supplier_id, **kw},
        headers=ws.headers(),
    )


async def test_add_a_supplier_with_price_lead_time_and_moq(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await supplier(client, ws)
    r = await add(
        client,
        ws,
        p["id"],
        s,
        supplier_product_code="GS-ACE-995",
        last_price="0.9400",
        last_price_currency="usd",
        lead_time_days=21,
        moq="16",
        moq_unit="TNE",
    )
    row = ok(r, 201)
    assert r.headers["etag"] == 'W/"1"'
    assert row["supplier_name"].startswith("Synthetic Party")
    assert (row["last_price"], row["last_price_currency"], row["last_price_unit"]) == (
        "0.9400",
        "USD",
        "KGM",
    )
    assert row["last_price_on"] == clock.now().date().isoformat()
    assert row["last_price_source"] == "manual"
    assert (row["moq"], row["moq_unit"], row["lead_time_days"]) == ("16.0000", "TNE", 21)
    assert (row["approval_status"], row["approval_label"], row["approved_on"]) == (
        "pending",
        "Awaiting approval",
        None,
    )
    assert (await add(client, ws, p["id"], s)).status_code == 409


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"last_price": "1.0"}, "price_currency"),
        ({"last_price_currency": "USD"}, "price_currency"),
        ({"moq_unit": "KGM"}, "moq_unit"),
        ({"moq": "10", "moq_unit": "MTR"}, "unit_not_convertible"),
        (
            {"last_price": "1", "last_price_currency": "USD", "last_price_unit": "LTR"},
            "unit_not_convertible",
        ),
        ({"preferred": True}, "supplier_not_approved"),
    ],
)
async def test_supplier_rules(
    client: httpx.AsyncClient, ws: Workspace, body: dict[str, object], error: str
) -> None:
    p = await product(client, ws)
    r = await add(client, ws, p["id"], await supplier(client, ws), **body)
    assert r.status_code in (409, 422), r.text
    assert code(r) == error


async def test_the_party_must_be_a_supplier(client: httpx.AsyncClient, ws: Workspace) -> None:
    p = await product(client, ws)
    buyer = await party(client, ws, ["customer"])
    r = await add(client, ws, p["id"], str(buyer["id"]))
    assert (r.status_code, code(r)) == (422, "supplier_role")
    r = await add(client, ws, p["id"], str(uuid.uuid4()))
    assert (r.status_code, code(r)) == (422, "supplier_not_found")
    r = await add(client, ws, p["id"], await supplier(client, ws), last_price=0.5)
    assert r.status_code == 422


async def test_approval_date_and_one_preferred_supplier(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    a = ok(await add(client, ws, p["id"], await supplier(client, ws)), 201)
    url = f"{PRODUCTS}/{p['id']}/suppliers/{a['id']}"
    approved = ok(
        await client.patch(
            url,
            json={"approval_status": "approved", "preferred": True},
            headers={**ws.headers(), **match(a["version"])},
        )
    )
    assert approved["approved_on"] == clock.now().date().isoformat()
    assert approved["approved_by"] is not None
    assert approved["preferred"] is True
    b = ok(
        await add(
            client,
            ws,
            p["id"],
            await supplier(client, ws),
            approval_status="conditional",
            approved_on="2026-10-01",
            preferred=True,
        ),
        201,
    )
    assert (b["approved_on"], b["preferred"]) == ("2026-10-01", True)
    first = ok(await client.get(url, headers=ws.headers()))
    assert first["preferred"] is False
    assert first["version"] == approved["version"] + 1
    stale = await client.patch(
        url,
        json={"lead_time_days": 12, "preferred": True},
        headers={**ws.headers(), **match(approved["version"])},
    )
    assert stale.status_code == 412
    # Suspending the preferred supplier clears the flag.
    suspended = ok(
        await client.patch(
            f"{PRODUCTS}/{p['id']}/suppliers/{b['id']}",
            json={"approval_status": "suspended"},
            headers={**ws.headers(), **match(b["version"])},
        )
    )
    assert (suspended["approval_status"], suspended["preferred"]) == ("suspended", False)
    r = await client.patch(
        f"{PRODUCTS}/{p['id']}/suppliers/{b['id']}",
        json={"preferred": True},
        headers={**ws.headers(), **match(suspended["version"])},
    )
    assert (r.status_code, code(r)) == (409, "supplier_not_approved")
    page = ok(
        await client.get(
            f"{PRODUCTS}/{p['id']}/suppliers?approval_status=approved", headers=ws.headers()
        )
    )
    assert [x["id"] for x in page["items"]] == [a["id"]]


async def test_a_newer_purchase_order_is_the_last_price(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await supplier(client, ws)
    row = ok(
        await add(
            client,
            ws,
            p["id"],
            s,
            last_price="0.9000",
            last_price_currency="USD",
            last_price_on="2026-01-01",
        ),
        201,
    )
    po = await purchase_order(client, ws, s, p["id"], price="0.9750")
    await purchase_order(client, ws, s, p["id"], price="0.1000", issue=False)  # a draft
    got = ok(await client.get(f"{PRODUCTS}/{p['id']}/suppliers/{row['id']}", headers=ws.headers()))
    assert (got["last_price"], got["last_price_source"], got["last_purchase_order_id"]) == (
        "0.9750",
        "purchase_order",
        po["id"],
    )
    assert got["last_purchase_order_ref"] == po["ref"]


async def test_roles_without_cost_visibility_see_no_price(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    row = ok(
        await add(
            client,
            ws,
            p["id"],
            await supplier(client, ws),
            last_price="0.9400",
            last_price_currency="USD",
        ),
        201,
    )
    viewer = await ws.add_member(Role.VIEWER)
    seen = ok(await client.get(f"{PRODUCTS}/{p['id']}/suppliers", headers=viewer))["items"][0]
    assert seen["costs_visible"] is False
    assert (seen["last_price"], seen["last_price_currency"], seen["last_price_source"]) == (
        None,
        None,
        None,
    )
    assert seen["supplier_id"] == row["supplier_id"]
    finance = await ws.add_member(Role.FINANCE)
    by_finance = ok(await client.get(f"{PRODUCTS}/{p['id']}/suppliers", headers=finance))
    assert by_finance["items"][0]["last_price"] == "0.9400"
    # Viewers and finance don't write master data.
    r = await client.patch(
        f"{PRODUCTS}/{p['id']}/suppliers/{row['id']}",
        json={"lead_time_days": 5},
        headers={**finance, **match(1)},
    )
    assert r.status_code == 403
    # Events reach the activity feed: never a price.
    activity = ok(await client.get("/api/v1/activity", headers=ws.headers()))
    assert "0.9400" not in str(activity)


async def test_clearing_the_price_and_updating_fields(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    p = await product(client, ws)
    row = ok(
        await add(
            client,
            ws,
            p["id"],
            await supplier(client, ws),
            last_price="1.0000",
            last_price_currency="EUR",
            moq="500",
        ),
        201,
    )
    url = f"{PRODUCTS}/{p['id']}/suppliers/{row['id']}"
    assert (await client.patch(url, json={"notes": "x"}, headers=ws.headers())).status_code == 428
    stale = await client.patch(url, json={"notes": "x"}, headers={**ws.headers(), **match(5)})
    assert stale.status_code == 412
    cleared = ok(
        await client.patch(
            url,
            json={"last_price": None, "moq": None, "lead_time_days": 30},
            headers={**ws.headers(), **match(row["version"])},
        )
    )
    assert (cleared["last_price"], cleared["last_price_currency"], cleared["moq"]) == (
        None,
        None,
        None,
    )
    assert cleared["lead_time_days"] == 30


async def test_archive_and_tenants(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    p = await product(client, ws)
    s = await supplier(client, ws)
    row = ok(await add(client, ws, p["id"], s, approval_status="approved", preferred=True), 201)
    url = f"{PRODUCTS}/{p['id']}/suppliers/{row['id']}"
    assert (await client.get(url, headers=other_ws.headers())).status_code == 404
    assert (
        await client.get(f"{PRODUCTS}/{p['id']}/suppliers/{uuid.uuid4()}", headers=ws.headers())
    ).status_code == 404
    r = await client.delete(url, headers={**ws.headers(), **match(row["version"])})
    assert r.status_code == 204
    archived = ok(await client.get(url, headers=ws.headers()))
    assert (archived["archived_at"] is not None, archived["preferred"]) == (True, False)
    # The same supplier can be added again once the old row is archived.
    assert (await add(client, ws, p["id"], s)).status_code == 201
    all_rows = ok(
        await client.get(
            f"{PRODUCTS}/{p['id']}/suppliers?include_archived=true", headers=ws.headers()
        )
    )
    assert len(all_rows["items"]) == 2
