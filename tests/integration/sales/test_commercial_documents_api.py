"""Quotations, proforma invoices and supplier purchase orders are generated documents through the
one document engine (ADR 0089): numbering by the record, agreement-checked templates, finalize
proposals, cost visibility for supplier POs, and PO acknowledgement on PATCH."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.core.constants import Role
from tests.integration.buying.support import warehouse
from tests.integration.conftest import Workspace
from tests.integration.orders_support import (
    PO,
    QT,
    SO,
    Master,
    create_quotation,
    if_match,
    line,
    master,
    sent_quotation,
    transition,
)
from tests.integration.sales.support import GENERATE, GENERATED, confirmed_order, ok, problem


@pytest.fixture
async def m(client: httpx.AsyncClient, ws: Workspace) -> Master:
    return await master(client, ws)


async def _generate(
    client: httpx.AsyncClient, headers: dict[str, str], **body: Any
) -> httpx.Response:
    return await client.post(GENERATE, json=body, headers=headers)


async def _supplier_po(client: httpx.AsyncClient, ws: Workspace, m: Master) -> dict[str, Any]:
    so = await confirmed_order(client, ws, m)
    split = await ok(
        await client.post(f"{SO}/{so['id']}/purchase-orders", headers=ws.headers()), 201
    )
    po: dict[str, Any] = split["purchase_orders"][0]
    return po


# ---------------------------------------------------------------- quotations (QUO-04)


async def test_quotation_document_is_drafted_from_the_quotation(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    q = await create_quotation(
        client, ws, m.customer, [line(m.acetone, "1000", "1.2500")], valid_until="2027-01-31"
    )
    doc = await ok(
        await _generate(client, ws.headers(), type="QUOTATION", quotation_id=q["id"]), 201
    )
    assert (doc["document_type_code"], doc["doc_number"]) == ("QUOTATION", q["ref"])
    assert doc["quotation_id"] == q["id"]
    assert doc["sales_order_id"] is None
    assert doc["status"] in ("proposed", "blocked")
    assert doc["approval_id"] is not None
    html = (await client.get(f"{GENERATED}/{doc['id']}/html", headers=ws.headers())).text
    assert "QUOTATION" in html
    assert 'data-field="invoice.amount">1,250.00<' in html
    assert "2027-01-31" in html
    detail = await ok(await client.get(f"{QT}/{q['id']}", headers=ws.headers()))
    assert detail["document"]["generated_document_id"] == doc["id"]
    listed = await ok(
        await client.get(GENERATED, params={"quotation_id": q["id"]}, headers=ws.headers())
    )
    assert [d["id"] for d in listed["items"]] == [doc["id"]]
    # The same data again: the same document, no new version.
    again = await ok(
        await _generate(client, ws.headers(), type="QUOTATION", quotation_id=q["id"]), 201
    )
    assert again["id"] == doc["id"]


async def test_a_revision_has_its_own_numbered_document(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    v1 = await sent_quotation(client, ws, m.customer, [line(m.acetone)])
    v2 = await ok(await client.post(f"{QT}/{v1['id']}/revise", headers=ws.headers()), 201)
    doc = await ok(
        await _generate(client, ws.headers(), type="QUOTATION", quotation_id=v2["id"]), 201
    )
    assert doc["doc_number"] == f"{v1['ref']}-R2"


async def test_quotation_document_refusals(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, m: Master
) -> None:
    unpriced = await create_quotation(client, ws, m.customer, [line(m.acetone, price=None)])
    problem(
        await _generate(client, ws.headers(), type="QUOTATION", quotation_id=unpriced["id"]), 409
    )
    q = await create_quotation(client, ws, m.customer, [line(m.acetone)])
    problem(await _generate(client, ws.headers(), type="PI", quotation_id=q["id"]), 409)
    problem(
        await _generate(
            client, ws.headers(), type="QUOTATION", quotation_id=q["id"], sales_order_id=q["id"]
        ),
        422,
    )
    problem(
        await _generate(client, other_ws.headers(), type="QUOTATION", quotation_id=q["id"]), 404
    )
    r = await client.delete(f"{QT}/{q['id']}", headers=if_match(ws, q["version"]))
    assert r.status_code == 204
    problem(
        await _generate(client, ws.headers(), type="QUOTATION", quotation_id=q["id"]),
        409,
        "subject_archived",
    )


# ---------------------------------------------------------------- proforma invoice (PI-01/02)


async def test_issuing_the_proforma_drafts_its_document(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    body = {
        "customer_id": m.customer,
        "currency": "USD",
        "incoterm": "FOB",
        "incoterm_place": "Nhava Sheva",
        "lines": [line(m.acetone, "1000", "1.2500")],
    }
    so = await ok(await client.post(SO, json=body, headers=ws.headers()), 201)
    assert so["proforma_document"] is None
    issued = await ok(
        await client.post(
            f"{SO}/{so['id']}/issue-proforma", json={"pi_date": "2026-11-30"}, headers=ws.headers()
        )
    )
    pi = issued["proforma_document"]
    assert (pi["document_type_code"], pi["doc_number"]) == ("PI", issued["pi_number"])
    generated = await ok(
        await client.get(f"{GENERATED}/{pi['generated_document_id']}", headers=ws.headers())
    )
    assert generated["doc_date"] == "2026-11-30"
    assert generated["sales_order_id"] == so["id"]


# ---------------------------------------------------------------- supplier purchase orders (PO-03)


async def test_supplier_po_prints_only_the_selected_warehouse(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    po = await _supplier_po(client, ws, m)
    await warehouse(client, ws, "WH-OTHER")
    location_id = await warehouse(client, ws, "WH-DELIVERY")
    await ok(
        await client.patch(
            f"{PO}/{po['id']}",
            json={"ship_to_location_id": location_id},
            headers=if_match(ws, po["version"]),
        )
    )
    doc = await ok(
        await _generate(client, ws.headers(), type="SUPPLIER_PO", purchase_order_id=po["id"]), 201
    )
    html = (await client.get(f"{GENERATED}/{doc['id']}/html", headers=ws.headers())).text
    assert "Place of delivery" in html
    assert "Synthetic warehouse WH-DELIVERY" in html
    assert "Plot 9, Synthetic Logistics Park" in html
    assert "Navi Mumbai" in html
    assert "WH-OTHER" not in html
    assert "Rhein Chemie Synthetic" not in html


async def test_supplier_po_document_hides_our_customer_and_needs_cost_access(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    po = await _supplier_po(client, ws, m)
    doc = await ok(
        await _generate(client, ws.headers(), type="SUPPLIER_PO", purchase_order_id=po["id"]), 201
    )
    assert (doc["doc_number"], doc["purchase_order_id"]) == (po["ref"], po["id"])
    html = (await client.get(f"{GENERATED}/{doc['id']}/html", headers=ws.headers())).text
    assert "PURCHASE ORDER" in html
    assert "Place of delivery" not in html
    assert "Gujarat Solvents Synthetic" in html
    assert "Rhein Chemie Synthetic" not in html
    detail = await ok(await client.get(f"{PO}/{po['id']}", headers=ws.headers()))
    assert detail["document"]["generated_document_id"] == doc["id"]

    viewer = await ws.add_member(Role.VIEWER)
    problem(await client.get(f"{GENERATED}/{doc['id']}", headers=viewer), 403)
    problem(await client.get(f"{GENERATED}/{doc['id']}/html", headers=viewer), 403)
    hidden = await ok(
        await client.get(GENERATED, params={"purchase_order_id": po["id"]}, headers=viewer)
    )
    assert hidden["items"] == []
    preview = await client.post(
        f"{GENERATE}/preview",
        json={"type": "SUPPLIER_PO", "purchase_order_id": po["id"]},
        headers=viewer,
    )
    problem(preview, 403)
    finance = await ws.add_member(Role.FINANCE)
    await ok(await client.get(f"{GENERATED}/{doc['id']}", headers=finance))


async def test_quotation_documents_stay_visible_to_viewers(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    q = await create_quotation(client, ws, m.customer, [line(m.acetone)])
    doc = await ok(
        await _generate(client, ws.headers(), type="QUOTATION", quotation_id=q["id"]), 201
    )
    viewer = await ws.add_member(Role.VIEWER)
    await ok(await client.get(f"{GENERATED}/{doc['id']}", headers=viewer))


# ---------------------------------------------------------------- acknowledgement (PO-04)


async def test_recording_the_acknowledgement_moves_an_issued_order(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    po = await _supplier_po(client, ws, m)
    early = await client.patch(
        f"{PO}/{po['id']}",
        json={"acknowledged_on": "2026-12-02"},
        headers=if_match(ws, po["version"]),
    )
    problem(early, 409, "ack_status")
    po = await ok(await transition(client, ws, f"{PO}/{po['id']}", "issued"))
    acked = await ok(
        await client.patch(
            f"{PO}/{po['id']}",
            json={"acknowledged_on": "2026-12-02", "cargo_ready_date": "2026-12-20"},
            headers=if_match(ws, po["version"]),
        )
    )
    assert (acked["status"], acked["acknowledged_on"], acked["cargo_ready_date"]) == (
        "acknowledged",
        "2026-12-02",
        "2026-12-20",
    )
    later = await ok(
        await client.patch(
            f"{PO}/{po['id']}",
            json={"cargo_ready_date": "2026-12-27"},
            headers=if_match(ws, acked["version"]),
        )
    )
    assert (later["status"], later["cargo_ready_date"]) == ("acknowledged", "2026-12-27")
    history = await ok(
        await client.get(
            "/api/v1/audit",
            params={"subject_type": "purchase_order", "subject_id": po["id"]},
            headers=ws.headers(),
        )
    )
    changes = [e["changes"] for e in history["items"] if "status" in (e["changes"] or {})]
    assert {"from": "issued", "to": "acknowledged"} in [c["status"] for c in changes]


async def test_accepting_with_issue_pi_drafts_the_pi_like_issue_proforma(
    client: httpx.AsyncClient, ws: Workspace, m: Master
) -> None:
    q = await sent_quotation(client, ws, m.customer, [line(m.acetone, "1000", "1.2500")])
    accepted = await ok(await client.post(f"{QT}/{q['id']}/accept", headers=ws.headers()), 201)
    so = accepted["sales_order"]
    assert so["status"] == "pi_issued"
    pi = so["proforma_document"]
    assert (pi["document_type_code"], pi["doc_number"]) == ("PI", so["pi_number"])
    history = await ok(
        await client.get(
            "/api/v1/audit",
            params={"subject_type": "sales_order", "subject_id": so["id"]},
            headers=ws.headers(),
        )
    )
    issued = [
        e for e in history["items"] if e["summary"] == f"Issued proforma invoice {so['pi_number']}"
    ]
    assert len(issued) == 1
    assert issued[0]["changes"]["pi_number"] == {"from": None, "to": so["pi_number"]}
    # Issuing again is refused, whichever way it was issued.
    problem(await client.post(f"{SO}/{so['id']}/issue-proforma", headers=ws.headers()), 409)
