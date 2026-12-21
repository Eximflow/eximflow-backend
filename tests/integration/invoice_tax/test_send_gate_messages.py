"""The e-invoice send gate on a person's send (#496, ADR 0453, G1): `POST /messages` and the
document-set send refuse the commercial invoice of an invoice whose snapshot requires its
e-invoice reference until it is recorded; nothing is written on a refusal; what isn't gated still
sends; tenants stay isolated and the gate reads across a member's entity scope. Synthetic data."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, text

from app.api.deps import get_document_renderer, get_pdf
from app.clients.pdf.base import RenderedFile
from app.clients.rendering.pdfium import PdfiumRenderer
from app.core.constants import ActorType, Role
from app.core.tenancy import TenantContext
from app.db.session import tenant_session
from app.models.payments import Invoice
from app.services.invoice_tax.send_gate import EInvoiceSendGate
from tests.integration.conftest import Workspace
from tests.integration.invoice_tax.send_gate_support import (
    API,
    MESSAGES,
    World,
    app,
    assert_refusal,
    footprint,
    gated_world,
    message,
    ok,
    open_whatsapp_window,
    record_irn,
    snapshot_e_invoice,
    upload,
    whatsapp,
)
from tests.integration.masters.support import dubai_entity
from tests.integration.messages import support as msg
from tests.integration.payments.money_support import ctx
from tests.synthetic_documents import pdf

SETS = f"{API}/document-sets"
__all__ = ["app"]  # the fakes fixture (send_gate_support)


async def send(client: httpx.AsyncClient, ws: Workspace, data: dict[str, Any]) -> httpx.Response:
    return await client.post(MESSAGES, json=data, headers=ws.headers())


# ---------------------------------------------------------------- AC2


async def test_ac2_email_with_the_ci_is_refused_until_the_irn_is_recorded(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await gated_world(client, ws)
    e_invoice = await snapshot_e_invoice(ws, w.invoice["id"])
    assert e_invoice is not None
    assert e_invoice["required"] is True
    assert w.invoice["status"] == "open"
    assert w.invoice["e_invoice_reference"] is None

    before = await footprint(ws)
    r = await send(client, ws, message(w, [w.ci["id"]]))
    details = assert_refusal(r, w, [w.ci["id"]])
    assert details["label"] == e_invoice["label"]
    assert await footprint(ws) == before

    ok(await record_irn(client, ws, w.invoice["id"]))
    sent = ok(await send(client, ws, message(w, [w.ci["id"]])), 201)
    assert [a["document_id"] for a in sent["attachments"]] == [w.ci["id"]]
    assert sent["outbox_item_id"]


@pytest.mark.usefixtures("whatsapp_feature_enabled")
async def test_ac2_whatsapp_with_the_ci_is_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await gated_world(client, ws)
    await open_whatsapp_window(client, ws, w.recipient)
    before = await footprint(ws)
    assert_refusal(await send(client, ws, whatsapp(w, [w.ci["id"]])), w, [w.ci["id"]])
    assert await footprint(ws) == before
    ok(await record_irn(client, ws, w.invoice["id"]))
    ok(await send(client, ws, whatsapp(w, [w.ci["id"]])), 201)


async def test_two_gated_invoices_on_one_shipment_are_both_named(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await gated_world(client, ws, amount="10000.00")
    second = ok(
        await client.post(
            f"{API}/invoices",
            json={
                "sales_order_id": w.so["id"],
                "shipment_id": w.shipment["id"],
                "amount": "100.00",
            },
            headers=ws.headers(),
        ),
        201,
    )
    r = await send(client, ws, message(w, [w.ci["id"]]))
    assert r.status_code == 409, r.text
    details = r.json()["details"]
    expected = sorted([w.invoice, second], key=lambda i: (i["ref"], i["id"]))
    assert [i["invoice_id"] for i in details["invoices"]] == [i["id"] for i in expected]
    assert all(i["ref"] in r.json()["detail"] for i in expected)
    # One recorded, the other still holds it.
    ok(await record_irn(client, ws, w.invoice["id"]))
    r = await send(client, ws, message(w, [w.ci["id"]]))
    assert [i["invoice_id"] for i in r.json()["details"]["invoices"]] == [second["id"]]


async def test_a_reference_under_another_scheme_does_not_count(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    w = await gated_world(client, ws)
    async with tenant_session(ctx(ws), ws.sessions) as s:
        await s.execute(
            text(
                "UPDATE invoices SET e_invoice_scheme = 'SDI', e_invoice_reference = 'SDI-1'"
                " WHERE id = :id"
            ),
            {"id": uuid.UUID(w.invoice["id"])},
        )
    assert_refusal(await send(client, ws, message(w, [w.ci["id"]])), w, [w.ci["id"]])


# ---------------------------------------------------------------- AC3


async def _out_of_scope(client: httpx.AsyncClient, ws: Workspace) -> tuple[World, list[str]]:
    w = await gated_world(client, ws, in_scope=False)
    assert await snapshot_e_invoice(ws, w.invoice["id"]) is None
    return w, [w.ci["id"]]


async def _draft_only(client: httpx.AsyncClient, ws: Workspace) -> tuple[World, list[str]]:
    w = await gated_world(client, ws, draft=True)
    assert w.invoice["status"] == "draft"
    return w, [w.ci["id"]]


async def _pi_and_proforma(client: httpx.AsyncClient, ws: Workspace) -> tuple[World, list[str]]:
    gated = await gated_world(client, ws)
    pi = await upload(client, ws, gated.shipment["id"], "PI")
    ok(await send(client, ws, message(gated, [pi["id"]])), 201)
    # A proforma in scope on a shipment of its own, with a CI document there.
    w = await gated_world(client, ws, kind="proforma", scope=False)
    assert w.invoice["kind"] == "proforma"
    assert await snapshot_e_invoice(ws, w.invoice["id"]) is None
    return w, [w.ci["id"]]


async def _bl(client: httpx.AsyncClient, ws: Workspace) -> tuple[World, list[str]]:
    w = await gated_world(client, ws)
    bl = await upload(client, ws, w.shipment["id"], "BL")
    return w, [bl["id"]]


async def _no_attachments(client: httpx.AsyncClient, ws: Workspace) -> tuple[World, list[str]]:
    return await gated_world(client, ws), []


Case = Callable[[httpx.AsyncClient, Workspace], Awaitable[tuple[World, list[str]]]]


@pytest.mark.parametrize(
    "case",
    [_out_of_scope, _draft_only, _pi_and_proforma, _bl, _no_attachments],
    ids=["a_out_of_scope", "b_draft_invoice", "c_pi_and_proforma", "d_bl", "e_no_attachments"],
)
async def test_ac3_not_gated(client: httpx.AsyncClient, ws: Workspace, case: Case) -> None:
    w, docs = await case(client, ws)
    data = message(w, docs, subject=f"Invoice {w.invoice.get('ref') or ''} for you")
    sent = ok(await send(client, ws, data), 201)
    assert [a["document_id"] for a in sent["attachments"]] == docs


# ---------------------------------------------------------------- AC4


class _CoverPdf:
    """A one-page PDF for the set's cover page (WeasyPrint isn't assumed on test machines, and the
    HTML-only renderer is refused by the merge), as in the document-set tests."""

    async def render(self, html: str) -> RenderedFile:
        return RenderedFile(
            data=pdf([["Document set cover"]]), mime_type="application/pdf", extension=".pdf"
        )


async def _merged_set(ws: Workspace, w: World, client: httpx.AsyncClient) -> dict[str, Any]:
    """A document set with the CI, merged by the real `POST /document-sets/{id}/merge` (PDFium
    merge, stored as the set's DOCUMENT_SET document), as in `test_document_sets_api.py`."""
    created = ok(
        await client.post(
            SETS,
            json={
                "name": "Buyer set",
                "shipment_id": w.shipment["id"],
                "purpose": "buyer",
                "items": [{"document_id": w.ci["id"], "originals": 1, "copies": 0}],
            },
            headers=ws.headers(),
        ),
        201,
    )
    merged = ok(
        await client.post(
            f"{SETS}/{created['id']}/merge",
            headers={**ws.headers(), "If-Match": f'W/"{created["version"]}"'},
        )
    )
    assert merged["status"] == "merged"
    assert merged["merged_document_id"]
    doc = ok(
        await client.get(f"{API}/documents/{merged['merged_document_id']}", headers=ws.headers())
    )
    assert doc["document_type_code"] == "DOCUMENT_SET"
    return merged


async def test_ac4_document_set_with_the_ci(
    app: FastAPI, client: httpx.AsyncClient, ws: Workspace
) -> None:
    app.dependency_overrides[get_pdf] = lambda: _CoverPdf()
    app.dependency_overrides[get_document_renderer] = lambda: PdfiumRenderer()
    w = await gated_world(client, ws)
    s = await _merged_set(ws, w, client)
    url = f"{SETS}/{s['id']}/send"
    data = {
        "recipient_party_id": w.recipient.party,
        "recipient_contact_ids": [w.recipient.email_contact],
        "confirm_first_contact": True,
    }
    before = await footprint(ws)
    r = await client.post(url, json=data, headers=ws.headers())
    assert_refusal(r, w, [s["merged_document_id"]])
    assert await footprint(ws) == before
    read = ok(await client.get(f"{SETS}/{s['id']}", headers=ws.headers()))
    assert read["status"] == "merged"

    ok(await record_irn(client, ws, w.invoice["id"]))
    sent = ok(await client.post(url, json=data, headers=ws.headers()), 202)
    assert [a["document_id"] for a in sent["attachments"]] == [s["merged_document_id"]]


# ---------------------------------------------------------------- AC8


async def test_ac8_other_tenant_is_unaffected_and_cannot_probe(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    w = await gated_world(client, ws)
    # other_ws sends its own CI.
    b = await msg.buyer(client, other_ws)
    shp = await msg.shipment(client, other_ws, b.party)
    ci = await upload(client, other_ws, shp["id"], "CI")
    data = {
        **message(w, [ci["id"]]),
        "subject_id": shp["id"],
        "party_id": b.party,
        "contact_ids": [b.email_contact],
    }
    ok(await client.post(MESSAGES, json=data, headers=other_ws.headers()), 201)
    # An other_ws member naming ws's gated CI gets "missing", never the gate's 409.
    member = await other_ws.add_member(Role.OPS)
    probe = {**data, "document_ids": [w.ci["id"]]}
    r = await client.post(MESSAGES, json=probe, headers=member)
    assert r.status_code == 422, r.text
    assert r.json()["details"]["document_id"] == w.ci["id"]
    assert "e_invoice" not in r.text


async def test_ac8_gate_reads_across_entity_scope(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await gated_world(client, ws)
    dubai = await dubai_entity(client, ws)
    scoped = TenantContext(
        tenant_id=ws.tenant_id,
        actor_type=ActorType.HUMAN,
        actor_id=ws.owner_id,
        entity_scope=frozenset({uuid.UUID(dubai["id"])}),
    )
    async with tenant_session(scoped, ws.sessions) as s:
        # The member's scope is in force: the invoice (default entity) is out of their sight.
        seen = await s.execute(select(Invoice.id).where(Invoice.id == uuid.UUID(w.invoice["id"])))
        assert seen.first() is None
        refusal = await EInvoiceSendGate(s).documents_problem([uuid.UUID(w.ci["id"])])
    assert refusal is not None
    assert [i["invoice_id"] for i in refusal.invoices] == [w.invoice["id"]]
    assert refusal.document_ids == [w.ci["id"]]
