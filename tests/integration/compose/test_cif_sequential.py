"""DATA-003 through the public API, issuing the first CI before the second shipment exists."""

from decimal import Decimal

import httpx

from app.core import clock
from app.services.compose.agreement import extract_fields
from tests.integration.compose.support import generate, get, party, post
from tests.integration.conftest import Workspace
from tests.integration.orders_support import QT, SO, sent_quotation
from tests.integration.payments.support import live_lut

API = "/api/v1"


async def test_sequential_cif_shipments(client: httpx.AsyncClient, ws: Workspace) -> None:
    await live_lut(ws)
    buyer = await party(
        client,
        ws,
        "Synthetic CIF Buyer",
        ["customer"],
        "DE",
        address={"line1": "Synthetic Dock 1", "city": "Hamburg"},
    )
    product = await post(
        client,
        ws,
        f"{API}/products",
        {"sku": "SYN-CIF-1214", "name": "Synthetic cargo", "category": "chemicals", "unit": "KGM"},
    )
    quote = await sent_quotation(
        client,
        ws,
        buyer,
        [
            {
                "product_id": product["id"],
                "description": "Synthetic cargo",
                "quantity": "20000",
                "unit": "KGM",
                "unit_price": "1.43",
            }
        ],
        incoterm="CIF",
        incoterm_place="Hamburg",
        freight_amount="1100",
        insurance_amount="100",
        payment_terms="30% advance",
    )
    accepted = await post(
        client, ws, f"{QT}/{quote['id']}/accept", {"customer_po_number": "CIF-1214"}
    )
    order = accepted["sales_order"]
    assert Decimal(order["total_amount"]) == 29800
    assert order["pi_number"]
    await post(client, ws, f"{SO}/{order['id']}/transitions", {"to": "confirmed"}, code=200)
    payment = {
        "currency": "USD",
        "payer_party_id": buyer,
        "value_date": clock.now().date().isoformat(),
    }
    receipt = await post(
        client, ws, f"{API}/payments", {**payment, "amount": "8940", "sales_order_id": order["id"]}
    )
    advance = receipt["advances"][0]
    invoices = set()
    for i in range(2):
        shipment = await post(
            client,
            ws,
            f"{API}/shipments",
            {
                "customer_id": buyer,
                "origin_country": "IN",
                "destination_country": "DE",
                "pol": "INNSA",
                "pod": "DEHAM",
                "incoterm": "CIF",
                "incoterm_place": "Hamburg",
                "payment_method": "advance",
                "sales_order_id": order["id"],
            },
        )
        sid = shipment["id"]
        await post(
            client,
            ws,
            f"{API}/shipments/{sid}/lines",
            {
                "sales_order_line_id": order["lines"][0]["id"],
                "product_id": product["id"],
                "description": "Synthetic cargo",
                "quantity": "10000",
                "quantity_unit": "KGM",
                "packages_count": 400,
                "package_type": "BG",
                "net_weight": "10000",
                "gross_weight": "10100",
                "weight_unit": "KGM",
                "value_amount": "14300",
                "value_currency": "USD",
                "origin_country": "IN",
            },
        )
        ci = await generate(client, ws, "CI", shipment_id=sid)
        response = await client.get(
            f"{API}/generated-documents/{ci['id']}/html", headers=ws.headers()
        )
        assert response.status_code == 200
        fields = extract_fields(response.text)
        for key, value in {
            "invoice.amount": "14,900.00",
            "totals.freight": "550.00",
            "totals.insurance": "50.00",
            "totals.advance_received": "4,470.00",
            "totals.amount_due": "10,430.00",
        }.items():
            assert fields[key] == [value]
        invoice = await post(
            client,
            ws,
            f"{API}/invoices",
            {"sales_order_id": order["id"], "shipment_id": sid, "amount": "14900"},
        )
        invoices.add(invoice["id"])
        applied = await post(
            client,
            ws,
            f"{API}/advances/{advance['id']}/apply",
            {"lines": [{"invoice_id": invoice["id"], "amount": "4470"}]},
            code=200,
        )
        assert Decimal(applied["invoices"][0]["outstanding_amount"]) == 10430
        if i == 1:
            assert applied["advance"]["status"] == "applied"
        balance = await post(
            client,
            ws,
            f"{API}/payments",
            {**payment, "amount": "10430", "bank_reference": f"SYN-CIF-{i}"},
        )
        await post(
            client,
            ws,
            f"{API}/payments/{balance['id']}/allocate",
            {"lines": [{"invoice_id": invoice["id"], "amount": "10430"}]},
            code=200,
        )
        paid = await get(client, ws, f"{API}/invoices/{invoice['id']}")
        assert paid["status"] == "paid"
        assert Decimal(paid["outstanding_amount"]) == 0
    assert len(invoices) == 2
