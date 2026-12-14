"""Customs invoice (CUSTOMS_INV) and shipper's letter of instruction (SLI) as generated documents
(#646, ADR 0710, screens DOC-03 / DOC-04 / TPL-01). Synthetic data."""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import update

from app.core.constants import Role
from app.db.session import tenant_session
from app.models.orders import SalesOrder, SalesOrderLine
from tests.integration.compose.support import (
    GEN,
    GENERATED,
    TEMPLATES,
    generate,
    get,
    post,
    world,
)
from tests.integration.conftest import Workspace, WorkspaceFactory
from tests.integration.documents.conftest import ctx_for
from tests.integration.shipments.conftest import add_line, make_party, make_shipment

API = "/api/v1"
URL = f"{API}/document-sets"
HOME_COUNTRIES = [("IN", "INR"), ("AE", "AED"), ("DE", "EUR")]


async def html_of(client: httpx.AsyncClient, ws: Workspace, gen: dict[str, Any]) -> str:
    r = await client.get(f"{GENERATED}/{gen['id']}/html", headers=ws.headers())
    assert r.status_code == 200, r.text
    return r.text


async def order_charges(ws: Workspace, sales_order_id: str, freight: str, insurance: str) -> None:
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        await s.execute(
            update(SalesOrder)
            .where(SalesOrder.id == uuid.UUID(sales_order_id))
            .values(freight_amount=Decimal(freight), insurance_total=Decimal(insurance))
        )


async def order_values(
    ws: Workspace,
    sales_order_id: str,
    *,
    freight: str,
    insurance: str,
    discount: str,
    line_total: str | None = None,
) -> None:
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        await s.execute(
            update(SalesOrder)
            .where(SalesOrder.id == uuid.UUID(sales_order_id))
            .values(
                freight_amount=Decimal(freight),
                insurance_total=Decimal(insurance),
                discount_total=Decimal(discount),
            )
        )
        if line_total is not None:
            await s.execute(
                update(SalesOrderLine)
                .where(SalesOrderLine.sales_order_id == uuid.UUID(sales_order_id))
                .values(line_total=Decimal(line_total))
            )


async def party_name(client: httpx.AsyncClient, ws: Workspace, party_id: str) -> str:
    return str((await get(client, ws, f"{API}/parties/{party_id}"))["legal_name"])


@pytest.mark.parametrize(("country", "currency"), HOME_COUNTRIES)
async def test_customs_invoice_from_a_shipment(
    client: httpx.AsyncClient, make_workspace: WorkspaceFactory, country: str, currency: str
) -> None:
    ws = await make_workspace(country=country, currency=currency)
    w = await world(client, ws)
    sid = w.shipment["id"]
    await order_charges(ws, w.sales_order["id"], "1200.00", "286.54")
    ci = await generate(client, ws, "CI", shipment_id=sid)
    gen = await generate(client, ws, "CUSTOMS_INV", shipment_id=sid)
    assert gen["document_type_code"] == "CUSTOMS_INV"
    assert gen["document_type_name"] == "Customs invoice"
    assert gen["status"] == "proposed"
    assert re.fullmatch(r"CUI/[^/]+/0001", gen["doc_number"]), gen["doc_number"]
    assert gen["doc_number"] != ci["doc_number"]
    assert gen["template_ref"].startswith("builtin:CUSTOMS_INV:")
    html = await html_of(client, ws, gen)
    line = w.lines[0]
    row = next(r for r in re.findall(r"<tr>.*?</tr>", html, re.S) if line["description"] in r)
    assert line["hs_code"] in row
    assert "India" in row  # the line's origin
    assert "20,000.00" in row
    assert "20,000.00" in html
    assert "USD" in html
    assert "1,200.00" in html
    assert "286.54" in html  # freight and insurance, apart
    assert "21,486.54" in html  # lines plus charges
    assert ci["doc_number"] in html  # the commercial invoice reference
    assert "Exporter" in html
    assert "declare" in html


async def test_customs_invoice_without_charges_or_invoice_prints_neither(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)  # FOB, no freight or insurance on the order, no CI yet
    gen = await generate(client, ws, "CUSTOMS_INV", shipment_id=w.shipment["id"])
    html = await html_of(client, ws, gen)
    assert "Freight" not in html
    assert "Insurance" not in html
    assert "Commercial invoice no." not in html
    assert "20,000.00" in html


@pytest.mark.parametrize(("country", "currency"), HOME_COUNTRIES)
async def test_sli_from_a_shipment(
    client: httpx.AsyncClient, make_workspace: WorkspaceFactory, country: str, currency: str
) -> None:
    ws = await make_workspace(country=country, currency=currency)
    customer = await make_party(client, ws, name="Synthetic Buyer GmbH")
    notify = await make_party(client, ws, name="Synthetic Notify Ltd", roles=["notify_party"])
    forwarder = await make_party(
        client, ws, name="Shipment Forwarder Synthetic", roles=["freight_forwarder"], country="IN"
    )
    shipment = await make_shipment(
        client, ws, customer, forwarder_id=forwarder, notify_party_id=notify, incoterm="CIF"
    )
    await add_line(client, ws, shipment["id"], marks_and_numbers="SYN/HAM/1-800")
    gen = await generate(client, ws, "SLI", shipment_id=shipment["id"])
    assert gen["document_type_code"] == "SLI"
    assert re.fullmatch(r"SLI/[^/]+/0001", gen["doc_number"]), gen["doc_number"]
    html = await html_of(client, ws, gen)
    assert "Shipment Forwarder Synthetic" in html  # the addressee
    assert "Synthetic Buyer GmbH" in html  # the consignee
    assert "Synthetic Notify Ltd" in html
    assert "INNSA" in html
    assert "DEHAM" in html
    assert "CIF" in html
    assert "Shipper (prepaid)" in html
    assert "800" in html  # packages
    assert "20,400" in html or "20400" in html  # gross weight
    assert "SYN/HAM/1-800" in html  # marks


async def test_sli_uses_the_booking_carrier_and_needs_no_si(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)  # a booking with a forwarder, no SI draft, FOB
    gen = await generate(client, ws, "SLI", shipment_id=w.shipment["id"])
    html = await html_of(client, ws, gen)
    assert await party_name(client, ws, w.forwarder) in html
    assert "Consignee (collect)" in html  # FOB: the buyer pays the main carriage
    assert "BKG-" in html


async def test_sli_without_forwarder_is_409(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await make_shipment(client, ws)
    await add_line(client, ws, shipment["id"])
    r = await client.post(
        GEN, json={"type": "SLI", "shipment_id": shipment["id"]}, headers=ws.headers()
    )
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["details"]["code"] == "forwarder_required"
    listed = await get(client, ws, f"{GENERATED}?shipment_id={shipment['id']}&type=SLI")
    assert listed["items"] == []  # nothing stored


async def test_customs_invoice_needs_values(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await make_shipment(client, ws)
    await add_line(client, ws, shipment["id"], value_amount=None, value_currency=None)
    r = await client.post(
        GEN, json={"type": "CUSTOMS_INV", "shipment_id": shipment["id"]}, headers=ws.headers()
    )
    assert r.status_code == 409, r.text
    assert "Give every line of the shipment a value first." in r.text
    assert r.json()["details"]["code"] == "unvalued_lines"


async def test_a_sales_order_alone_is_refused(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await world(client, ws)
    for doc_type in ("CUSTOMS_INV", "SLI"):
        r = await client.post(
            GEN,
            json={"type": doc_type, "sales_order_id": w.sales_order["id"]},
            headers=ws.headers(),
        )
        assert r.status_code == 409, r.text


async def test_versions_templates_and_document_sets(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)
    sid = w.shipment["id"]
    builtins = await get(client, ws, f"{TEMPLATES}/builtin")
    sli_source = next(b["source"] for b in builtins if b["document_type_code"] == "SLI")
    assert {"CUSTOMS_INV", "SLI"} <= {b["document_type_code"] for b in builtins}
    # A second customs invoice is a new version of the same lineage.
    first = await generate(client, ws, "CUSTOMS_INV", shipment_id=sid, doc_date="2026-12-01")
    second = await generate(client, ws, "CUSTOMS_INV", shipment_id=sid, doc_date="2026-12-02")
    assert second["id"] != first["id"]
    assert second["lineage_id"] == first["lineage_id"]
    assert second["document_version"] == 2
    assert second["doc_number"] == first["doc_number"]
    assert (await get(client, ws, f"{GENERATED}/{first['id']}"))["status"] == "superseded"
    # A workspace template for SLI is used for the next one.
    template = await post(
        client,
        ws,
        TEMPLATES,
        {
            "document_type_code": "SLI",
            "name": "Our SLI",
            "source": sli_source.replace("{{ t.sli.heading }}", "OUR LETTER OF INSTRUCTION"),
            "is_default": True,
        },
    )
    sli = await generate(client, ws, "SLI", shipment_id=sid)
    assert sli["template_id"] == template["id"]
    assert "OUR LETTER OF INSTRUCTION" in await html_of(client, ws, sli)
    # Both can go into a document set.
    made = await post(
        client,
        ws,
        URL,
        {
            "name": "Forwarder pack",
            "shipment_id": sid,
            "purpose": "other",
            "items": [
                {"document_id": second["document_id"], "originals": 1, "copies": 1},
                {"document_id": sli["document_id"], "originals": 1, "copies": 0},
            ],
        },
    )
    assert len(made["items"]) == 2


async def test_other_tenant_gets_404(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    w = await world(client, ws)
    gen = await generate(client, ws, "CUSTOMS_INV", shipment_id=w.shipment["id"])
    for path in (f"{GENERATED}/{gen['id']}", f"{GENERATED}/{gen['id']}/html"):
        r = await client.get(path, headers=other_ws.headers())
        assert r.status_code == 404, r.text
    r = await client.post(
        GEN,
        json={"type": "CUSTOMS_INV", "shipment_id": w.shipment["id"]},
        headers=other_ws.headers(),
    )
    assert r.status_code in (404, 409, 422), r.text
    assert (await get(client, other_ws, GENERATED))["items"] == []


async def test_generate_needs_documents_write(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await world(client, ws)
    viewer = await ws.add_member(Role.VIEWER)
    body = {"type": "SLI", "shipment_id": w.shipment["id"]}
    assert (await client.post(GEN, json=body, headers=viewer)).status_code == 403
    gen = await generate(client, ws, "SLI", shipment_id=w.shipment["id"])
    assert (await client.get(f"{GENERATED}/{gen['id']}", headers=viewer)).status_code == 200


async def test_customs_invoice_charges_of_a_full_shipment_are_the_orders(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await world(client, ws)  # the shipment's line is the whole order (20,000.00)
    await order_values(
        ws, w.sales_order["id"], freight="1200.00", insurance="286.55", discount="500.00"
    )
    gen = await generate(client, ws, "CUSTOMS_INV", shipment_id=w.shipment["id"])
    html = await html_of(client, ws, gen)
    for text in ("1,200.00", "286.55", "500.00", "20,986.55"):
        assert text in html


@pytest.mark.parametrize("document_type", ["CI", "CUSTOMS_INV"])
async def test_invoice_charges_of_a_partial_shipment_are_pro_rated(
    client: httpx.AsyncClient, ws: Workspace, document_type: str
) -> None:
    w = await world(client, ws)
    # The order is worth twice the shipment: half of each amount, rounded once (143.275 -> 143.28).
    await order_values(
        ws,
        w.sales_order["id"],
        freight="1201.00",
        insurance="286.55",
        discount="500.00",
        line_total="40000.00",
    )
    gen = await generate(client, ws, document_type, shipment_id=w.shipment["id"])
    html = await html_of(client, ws, gen)
    for text in ("600.50", "143.28", "250.00", "20,493.78"):
        assert text in html
    assert "1,201.00" not in html


async def test_sli_prints_the_si_draft(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await world(client, ws)
    sid = w.shipment["id"]
    url = f"{API}/shipments/{sid}/shipping-instructions"
    read = await client.get(url, headers=ws.headers())
    assert read.status_code == 200, read.text
    put = await client.put(
        url,
        json={
            "shipper": "Edited Shipper Synthetic\nDock 9, Vapi",
            "shipping_marks": "SI/MARKS/1-9",
            "special_instructions": "Keep upright",
            "lc_clauses": "Invoice in 3 originals",
        },
        headers={**ws.headers(), "If-Match": read.headers["ETag"]},
    )
    assert put.status_code == 200, put.text
    gen = await generate(client, ws, "SLI", shipment_id=sid)
    html = await html_of(client, ws, gen)
    for text in (
        "Edited Shipper Synthetic",
        "SI/MARKS/1-9",
        "Keep upright",
        "Invoice in 3 originals",  # documents to prepare
    ):
        assert text in html
    assert "Documents to prepare" in html
