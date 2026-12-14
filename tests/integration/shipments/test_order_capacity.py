"""An order reserves cargo once across concurrent and partial shipments."""

import asyncio
from decimal import Decimal

from tests.integration.orders_support import SO, master
from tests.integration.sales.support import confirmed_order, ok
from tests.integration.shipments.conftest import URL

LANE = {"pol": "INNSA", "pod": "DEHAM", "origin_country": "IN"}


async def test_copy_remainder_and_reject_excess(client, ws):
    so = await confirmed_order(client, ws, await master(client, ws), qty="20000")
    path = f"{SO}/{so['id']}/shipments"
    first = await ok(await client.post(path, json=LANE, headers=ws.headers()), 201)
    lines = f"{URL}/{first['id']}/lines"
    [row] = (await client.get(lines, headers=ws.headers())).json()
    item = f"{lines}/{row['id']}"
    await ok(
        await client.patch(
            item,
            json={"quantity": "10", "quantity_unit": "TNE", "value_amount": "12500"},
            headers=ws.headers(),
        )
    )
    second = await ok(await client.post(path, json=LANE, headers=ws.headers()), 201)
    [last] = (await client.get(f"{URL}/{second['id']}/lines", headers=ws.headers())).json()
    assert Decimal(last["quantity"]) == 10000
    assert Decimal(last["value_amount"]) == 12500
    assert last["quantity_unit"] == "KGM"
    excess = await client.patch(item, json={"quantity": "10.0001"}, headers=ws.headers())
    assert excess.status_code == 409
    assert excess.json()["details"]["code"] == "sales_order_over_allocated"
    body = {
        "sales_order_line_id": row["sales_order_line_id"],
        "description": "Extra",
        "quantity": "1",
        "quantity_unit": "KGM",
    }
    assert (await client.post(lines, json=body, headers=ws.headers())).status_code == 409
    assert (await client.post(path, json=LANE, headers=ws.headers())).status_code == 409
    [f] = (await client.get(f"{SO}/{so['id']}/fulfilment", headers=ws.headers())).json()["lines"]
    assert Decimal(f["allocated"]) == 20000
    assert len(f["shipments"]) == 2
    await ok(
        await client.post(
            f"{URL}/{second['id']}/transitions",
            json={"track": "shipment", "to": "cancelled", "reason": "Replace"},
            headers=ws.headers(),
        )
    )
    replacement = await ok(await client.post(path, json=LANE, headers=ws.headers()), 201)
    assert Decimal(replacement["value_amount"]) == 12500


async def test_cancelled_quantity_and_concurrent_shipments(client, ws):
    so = await confirmed_order(client, ws, await master(client, ws))
    root = f"{SO}/{so['id']}"
    await ok(
        await client.post(
            f"{root}/lines/{so['lines'][0]['id']}/cancel",
            json={"qty": "250", "reason": "Reduced"},
            headers=ws.headers(),
        )
    )
    results = await asyncio.gather(
        *(
            client.post(
                f"{root}/shipments",
                json=LANE,
                headers={**ws.headers(), "Idempotency-Key": f"race-{i}"},
            )
            for i in range(2)
        )
    )
    assert sorted(r.status_code for r in results) == [201, 409]
    [f] = (await client.get(f"{root}/fulfilment", headers=ws.headers())).json()["lines"]
    assert Decimal(f["allocated"]) == 750


async def test_hamburg_cif_explicit_half_then_default(client, ws):
    from tests.integration.orders_support import QT, line, sent_quotation, transition

    m = await master(client, ws)
    q = await sent_quotation(
        client,
        ws,
        m.customer,
        [line(m.acetone, "20000", "1.4300", unit_cost="0.95", supplier_id=m.supplier)],
        incoterm="CIF",
        incoterm_place="Hamburg",
        freight_amount="1100",
        insurance_amount="100",
    )
    accepted = await ok(
        await client.post(
            f"{QT}/{q['id']}/accept", json={"payment_method": "advance"}, headers=ws.headers()
        ),
        201,
    )
    root = f"{SO}/{accepted['sales_order']['id']}"
    so = await ok(await transition(client, ws, root, "confirmed"))
    assert Decimal(so["total_amount"]) == 29800
    path = f"{root}/shipments"
    first = await ok(
        await client.post(path, json={**LANE, "copy_lines": False}, headers=ws.headers()), 201
    )
    source = so["lines"][0]
    body = {
        "description": source["description"],
        "product_id": source["product_id"],
        "sales_order_line_id": source["id"],
        "quantity": "10000",
        "quantity_unit": "KGM",
        "value_amount": "14300",
        "value_currency": "USD",
    }
    lines = f"{URL}/{first['id']}/lines"
    bad = await client.post(lines, json={**body, "quantity_unit": "LTR"}, headers=ws.headers())
    assert bad.status_code == 409
    assert bad.json()["details"]["code"] == "sales_order_unit_mismatch"
    await ok(await client.post(lines, json=body, headers=ws.headers()), 201)
    second = await ok(await client.post(path, json=LANE, headers=ws.headers()), 201)
    for shipment in [first, second]:
        [cargo] = (await client.get(f"{URL}/{shipment['id']}/lines", headers=ws.headers())).json()
        assert Decimal(cargo["quantity"]) == 10000
        assert Decimal(cargo["value_amount"]) == 14300
    [f] = (await client.get(root + "/fulfilment", headers=ws.headers())).json()["lines"]
    assert Decimal(f["allocated"]) == 20000
    assert Decimal(f["unallocated"]) == 0
