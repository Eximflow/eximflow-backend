"""Document sets over HTTP (ADR 0357, DOC-10): creating a set from the shipment's documents, the
item rules, merging into one stored PDF with the real PDFium renderer (cover page + items in
order), staleness, the bank presentation rule, sending through messages with master-data
recipients, If-Match / Idempotency-Key, permissions, entity scope and tenant isolation (RLS on
both tables). Synthetic data; the cover page is a one-page PDF from a stand-in for WeasyPrint."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pypdfium2 as pdfium
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, update

from app.api.deps import get_document_renderer, get_pdf
from app.clients.pdf.base import RenderedFile
from app.clients.rendering.pdfium import PdfiumRenderer
from app.clients.storage.fake import FakeStorage
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.audit import DomainEvent
from app.models.document import Document
from app.models.document_set import DocumentSet, DocumentSetItem
from tests.integration.conftest import Workspace
from tests.integration.documents.conftest import ctx_for, render, uploaded
from tests.integration.masters.support import dubai_entity, member_headers
from tests.integration.shipments.conftest import make_party, make_shipment, shipment_body
from tests.synthetic_documents import pdf

API = "/api/v1"
URL = f"{API}/document-sets"
COVER_TEXT = "Document set cover"


class CoverRenderer:
    """WeasyPrint stand-in (Pango isn't assumed on test machines): any HTML becomes a one-page
    PDF, so the merged file's pages can be counted and read."""

    def __init__(self) -> None:
        self.html: list[str] = []

    async def render(self, html: str) -> RenderedFile:
        self.html.append(html)
        return RenderedFile(data=pdf([[COVER_TEXT]]), mime_type="application/pdf", extension=".pdf")


@pytest.fixture
def cover() -> CoverRenderer:
    return CoverRenderer()


@pytest.fixture
def app(app: FastAPI, cover: CoverRenderer) -> FastAPI:
    app.dependency_overrides[get_pdf] = lambda: cover
    app.dependency_overrides[get_document_renderer] = lambda: PdfiumRenderer()
    return app


# ---------------------------------------------------------------- helpers


def if_match(headers: dict[str, str], version: int) -> dict[str, str]:
    return {**headers, "If-Match": f'W/"{version}"'}


def problem(r: httpx.Response, status: int, code: str | None = None) -> dict[str, Any]:
    assert r.status_code == status, r.text
    body: dict[str, Any] = r.json()
    if code is not None:
        assert (body.get("details") or {}).get("code") == code, body
    return body


async def ok(r: httpx.Response, status: int = 200) -> dict[str, Any]:
    assert r.status_code == status, r.text
    body: dict[str, Any] = r.json()
    return body


async def shipment_docs(
    client: httpx.AsyncClient,
    ws: Workspace,
    storage: FakeStorage,
    shipment_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """A shipment with a commercial invoice (2 pages), packing list (1) and BL (3), rendered so
    their page counts are known."""
    sid = shipment_id or str((await make_shipment(client, ws))["id"])
    docs = []
    for code, pages in (("CI", 2), ("PL", 1), ("BL", 3)):
        body = pdf([[f"{code} {sid[-6:]} page {n}"] for n in range(1, pages + 1)])
        doc = await uploaded(
            client,
            ws,
            body,
            filename=f"{code.lower()}.pdf",
            shipment_id=sid,
            document_type_code=code,
            doc_number=f"{code}-SYN-{sid[-4:]}",
        )
        await render(ws, storage, doc["id"])
        docs.append(doc)
    return sid, docs


def set_body(sid: str, docs: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    return {
        "name": "LC presentation",
        "shipment_id": sid,
        "purpose": "buyer",
        "items": [{"document_id": d["id"], "originals": 3, "copies": 2} for d in docs],
        **kw,
    }


async def create(
    client: httpx.AsyncClient, ws: Workspace, body: dict[str, Any], **headers: str
) -> dict[str, Any]:
    return await ok(await client.post(URL, json=body, headers={**ws.headers(), **headers}), 201)


async def merge(client: httpx.AsyncClient, ws: Workspace, s: dict[str, Any]) -> dict[str, Any]:
    return await ok(
        await client.post(f"{URL}/{s['id']}/merge", headers=if_match(ws.headers(), s["version"]))
    )


async def stored_bytes(ws: Workspace, storage: FakeStorage, document_id: str) -> bytes:
    ctx = ctx_for(ws)
    async with tenant_session(ctx, ws.sessions) as s:
        doc = await s.get(Document, uuid.UUID(document_id))
        assert doc is not None
        assert doc.document_type_code == "DOCUMENT_SET"
        key = doc.storage_key
    return await storage.get(ctx, key)


def page_texts(data: bytes) -> list[str]:
    doc = pdfium.PdfDocument(data)
    try:
        out = []
        for i in range(len(doc)):
            page = doc[i]
            text = page.get_textpage()
            out.append(text.get_text_range().strip())
            text.close()
            page.close()
        return out
    finally:
        doc.close()


async def bank_with_contact(client: httpx.AsyncClient, ws: Workspace) -> tuple[str, str]:
    party = await make_party(client, ws, name="Synthetic Negotiating Bank", roles=["bank"])
    contact = await ok(
        await client.post(
            f"{API}/parties/{party}/contacts",
            json={"name": "Trade Desk", "email": "trade-desk@bank-synth.example"},
            headers=ws.headers(),
        ),
        201,
    )
    return party, str(contact["id"])


# ---------------------------------------------------------------- AC1


async def test_ac1_create(client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage) -> None:
    sid, (ci, pl, bl) = await shipment_docs(client, ws, storage)
    body = set_body(sid, [bl, ci, pl])
    r = await client.post(URL, json=body, headers={**ws.headers(), "Idempotency-Key": "set-1"})
    created = await ok(r, 201)
    assert r.headers["ETag"] == 'W/"1"'
    assert created["status"] == "draft"
    assert created["name"] == "LC presentation"
    assert created["shipment_id"] == sid
    assert created["shipment_ref"]
    assert created["merged_document_id"] is None
    assert [
        (i["position"], i["document_type_code"], i["doc_number"], i["page_count"], i["final"])
        for i in created["items"]
    ] == [
        (1, "BL", bl["doc_number"], 3, False),
        (2, "CI", ci["doc_number"], 2, False),
        (3, "PL", pl["doc_number"], 1, False),
    ]
    assert {(i["originals"], i["copies"]) for i in created["items"]} == {(3, 2)}
    # The same Idempotency-Key replays the first answer; nothing new is made.
    again = await ok(
        await client.post(URL, json=body, headers={**ws.headers(), "Idempotency-Key": "set-1"}),
        201,
    )
    assert again["id"] == created["id"]
    listed = await ok(await client.get(f"{URL}?shipment_id={sid}", headers=ws.headers()))
    assert [s["id"] for s in listed["items"]] == [created["id"]]
    got = await client.get(f"{URL}/{created['id']}", headers=ws.headers())
    assert (await ok(got))["items"] == created["items"]
    assert got.headers["ETag"] == 'W/"1"'
    other_sid = str((await make_shipment(client, ws))["id"])
    assert (await ok(await client.get(f"{URL}?shipment_id={other_sid}", headers=ws.headers())))[
        "items"
    ] == []
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        events = (
            (
                await s.execute(
                    select(DomainEvent.type).where(
                        DomainEvent.subject_id == uuid.UUID(created["id"])
                    )
                )
            )
            .scalars()
            .all()
        )
    assert list(events) == ["document_set.created"]


# ---------------------------------------------------------------- AC2


async def test_ac2_validation(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    sid, (ci, pl, _) = await shipment_docs(client, ws, storage)
    _, (foreign, *_) = await shipment_docs(client, ws, storage)
    r = await client.post(URL, json=set_body(sid, [ci, foreign]), headers=ws.headers())
    body = problem(r, 422, "set_document_foreign")
    assert body["details"]["document_ids"] == [foreign["id"]]
    r = await client.post(URL, json=set_body(sid, [ci, pl, ci]), headers=ws.headers())
    problem(r, 422, "set_item_duplicate")
    r = await client.post(
        URL, json=set_body(sid, [ci], recipient_party_id=str(uuid.uuid4())), headers=ws.headers()
    )
    problem(r, 422, "recipient_not_found")
    r = await client.post(URL, json=set_body(str(uuid.uuid4()), [ci]), headers=ws.headers())
    problem(r, 422, "shipment_not_found")
    # A PATCH that brings in another shipment's document is refused the same way.
    s = await create(client, ws, set_body(sid, [ci]))
    r = await client.patch(
        f"{URL}/{s['id']}",
        json={"items": [{"document_id": foreign["id"]}]},
        headers=if_match(ws.headers(), 1),
    )
    problem(r, 422, "set_document_foreign")
    r = await client.post(URL, json=set_body(sid, []), headers=ws.headers())
    assert r.status_code == 422


# ---------------------------------------------------------------- AC3


async def test_ac3_merge_and_stale(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, cover: CoverRenderer
) -> None:
    sid, (ci, pl, bl) = await shipment_docs(client, ws, storage)
    s = await create(client, ws, set_body(sid, [ci, pl, bl]))
    problem(await client.post(f"{URL}/{s['id']}/merge", headers=ws.headers()), 428)
    r = await client.post(f"{URL}/{s['id']}/merge", headers=if_match(ws.headers(), 1))
    merged = await ok(r)
    assert r.headers["ETag"] == 'W/"2"'
    assert merged["status"] == "merged"
    assert merged["merged_at"]
    assert merged["merged_document_id"]
    # One PDF: the cover page, then every item's pages in order (1 + 2 + 1 + 3).
    data = await stored_bytes(ws, storage, merged["merged_document_id"])
    texts = page_texts(data)
    assert len(texts) == 1 + 2 + 1 + 3
    assert texts[0] == COVER_TEXT
    tag = sid[-6:]
    assert texts[1:] == [
        f"CI {tag} page 1",
        f"CI {tag} page 2",
        f"PL {tag} page 1",
        f"BL {tag} page 1",
        f"BL {tag} page 2",
        f"BL {tag} page 3",
    ]
    # The cover lists the items with originals and copies.
    (html,) = cover.html
    assert ci["doc_number"] in html
    assert html.count('<td class="n">3</td><td class="n">2</td>') == 3
    assert html.index("Commercial invoice") < html.index("Packing list") < html.index("Bill of")
    # Rendering the stored file counts the same pages.
    await render(ws, storage, merged["merged_document_id"])
    doc = await ok(
        await client.get(f"{API}/documents/{merged['merged_document_id']}", headers=ws.headers())
    )
    assert doc["document_type_code"] == "DOCUMENT_SET"
    assert doc["shipment_id"] == sid
    assert doc["page_count"] == 7

    # A later change to the items puts the set back to draft; the merged file stays recorded.
    r = await client.patch(
        f"{URL}/{s['id']}",
        json={"items": [{"document_id": bl["id"]}, {"document_id": ci["id"]}]},
        headers=if_match(ws.headers(), 2),
    )
    changed = await ok(r)
    assert changed["status"] == "draft"
    assert changed["merged_document_id"] == merged["merged_document_id"]
    assert [(i["position"], i["document_type_code"]) for i in changed["items"]] == [
        (1, "BL"),
        (2, "CI"),
    ]
    # Merging again makes the next version of the set's merged document.
    again = await merge(client, ws, changed)
    assert again["merged_document_id"] != merged["merged_document_id"]
    assert len(page_texts(await stored_bytes(ws, storage, again["merged_document_id"]))) == 6
    r = await client.get(
        f"{API}/documents/{again['merged_document_id']}/versions", headers=ws.headers()
    )
    assert r.status_code == 200, r.text
    versions: list[dict[str, Any]] = r.json()
    assert {v["id"] for v in versions} >= {
        merged["merged_document_id"],
        again["merged_document_id"],
    }


# ---------------------------------------------------------------- AC4


async def test_ac4_bank_presentation_needs_finals(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    sid, docs = await shipment_docs(client, ws, storage)
    s = await create(client, ws, set_body(sid, docs, purpose="bank_presentation"))
    await ok(await client.post(f"{API}/documents/{docs[0]['id']}/finalize", headers=ws.headers()))
    r = await client.post(f"{URL}/{s['id']}/merge", headers=if_match(ws.headers(), 1))
    body = problem(r, 409, "set_has_drafts")
    assert body["details"]["document_ids"] == [docs[1]["id"], docs[2]["id"]]
    for d in docs[1:]:
        await ok(await client.post(f"{API}/documents/{d['id']}/finalize", headers=ws.headers()))
    read = await ok(await client.get(f"{URL}/{s['id']}", headers=ws.headers()))
    assert [i["final"] for i in read["items"]] == [True, True, True]
    assert (await merge(client, ws, read))["status"] == "merged"


# ---------------------------------------------------------------- AC5


async def test_ac5_send_through_messages(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    sid, docs = await shipment_docs(client, ws, storage)
    bank, contact = await bank_with_contact(client, ws)
    s = await create(client, ws, set_body(sid, docs, recipient_party_id=bank))
    assert s["recipient_name"] == "Synthetic Negotiating Bank"
    send = {"recipient_party_id": bank, "recipient_contact_ids": [contact]}
    url = f"{URL}/{s['id']}/send"
    problem(await client.post(url, json=send, headers=ws.headers()), 409, "set_not_merged")
    merged = await merge(client, ws, s)
    problem(
        await client.post(url, json={**send, "channel": "portal"}, headers=ws.headers()),
        422,
        "channel_unavailable",
    )
    # First contact with this person is never automatic (hard rule 2).
    problem(
        await client.post(url, json=send, headers=ws.headers()), 409, "first_contact_unconfirmed"
    )
    body = {**send, "confirm_first_contact": True, "note": "Originals follow by courier."}
    headers = {**ws.headers(), "Idempotency-Key": "send-set-1"}
    sent = await ok(await client.post(url, json=body, headers=headers), 202)
    assert sent["party_id"] == bank
    assert [c["id"] for c in sent["contacts"]] == [contact]
    assert [a["document_id"] for a in sent["attachments"]] == [merged["merged_document_id"]]
    assert sent["subject_type"] == "shipment"
    assert sent["subject_id"] == sid
    assert sent["channel"] == "email"
    assert sent["approval_id"]
    assert sent["outbox_item_id"]
    assert "Originals follow by courier." in sent["body"]
    # The same key replays the answer: still one message on the shipment.
    again = await ok(await client.post(url, json=body, headers=headers), 202)
    assert again["id"] == sent["id"]
    log = await ok(
        await client.get(
            f"{API}/messages?subject_type=shipment&subject_id={sid}", headers=ws.headers()
        )
    )
    assert [m["id"] for m in log["items"]] == [sent["id"]]
    read = await ok(await client.get(f"{URL}/{s['id']}", headers=ws.headers()))
    assert read["status"] == "sent"
    assert read["approval_id"] == sent["approval_id"]
    # A recipient that isn't in master data is refused by the message path.
    stranger = {"recipient_party_id": bank, "recipient_contact_ids": [str(uuid.uuid4())]}
    problem(await client.post(url, json=stranger, headers=ws.headers()), 422, "recipient_not_found")
    # Stale after a change: send refuses until merged again.
    r = await client.patch(
        f"{URL}/{s['id']}",
        json={"name": "Second set"},
        headers=if_match(ws.headers(), read["version"]),
    )
    assert (await ok(r))["status"] == "draft"
    problem(await client.post(url, json=body, headers=ws.headers()), 409, "set_not_merged")
    # Merged again, then an item is archived: the merged file shows a document that is gone.
    remerged = await merge(
        client, ws, await ok(await client.get(f"{URL}/{s['id']}", headers=ws.headers()))
    )
    assert remerged["status"] == "merged"
    r = await client.delete(f"{API}/documents/{docs[1]['id']}", headers=ws.headers())
    assert r.status_code == 204, r.text
    problem(await client.post(url, json=body, headers=ws.headers()), 409, "set_not_merged")


# ---------------------------------------------------------------- supplier costs (ADR 0025)


async def make_cost_bearing(ws: Workspace, document_id: str) -> None:
    """Stands in for a document that starts showing supplier costs (a supplier PO; the same rule
    covers a PO's own documents and files attached to a PO or a supplier bill)."""
    async with tenant_session(ctx_for(ws), ws.sessions) as s:
        await s.execute(
            update(Document)
            .where(Document.id == uuid.UUID(document_id))
            .values(document_type_code="SUPPLIER_PO")
        )


async def test_documents_with_supplier_costs_never_reach_a_set_or_a_viewer(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    sid, (ci, pl, bl) = await shipment_docs(client, ws, storage)
    s = await create(client, ws, set_body(sid, [ci, pl]))
    merged = await merge(client, ws, s)
    viewer = await ws.add_member(Role.VIEWER)
    # The merged file has no supplier costs: a viewer may read it.
    await ok(await client.get(f"{API}/documents/{merged['merged_document_id']}", headers=viewer))

    await make_cost_bearing(ws, bl["id"])
    problem(await client.get(f"{API}/documents/{bl['id']}", headers=viewer), 403, "costs_hidden")
    r = await client.post(URL, json=set_body(sid, [ci, bl]), headers=ws.headers())
    body = problem(r, 422, "set_document_cost_bearing")
    assert body["details"]["document_ids"] == [bl["id"]]
    r = await client.patch(
        f"{URL}/{s['id']}",
        json={"items": [{"document_id": ci["id"]}, {"document_id": bl["id"]}]},
        headers=if_match(ws.headers(), merged["version"]),
    )
    problem(r, 422, "set_document_cost_bearing")

    # An item that starts showing costs after it was added: no merge, no send, and a viewer
    # doesn't see it in the set (nor its type or number).
    await make_cost_bearing(ws, pl["id"])
    r = await client.post(
        f"{URL}/{s['id']}/merge", headers=if_match(ws.headers(), merged["version"])
    )
    problem(r, 422, "set_document_cost_bearing")
    bank, contact = await bank_with_contact(client, ws)
    send = {
        "recipient_party_id": bank,
        "recipient_contact_ids": [contact],
        "confirm_first_contact": True,
    }
    problem(
        await client.post(f"{URL}/{s['id']}/send", json=send, headers=ws.headers()),
        422,
        "set_document_cost_bearing",
    )
    owner_view = await ok(await client.get(f"{URL}/{s['id']}", headers=ws.headers()))
    assert [i["document_id"] for i in owner_view["items"]] == [ci["id"], pl["id"]]
    for read in (
        await ok(await client.get(f"{URL}/{s['id']}", headers=viewer)),
        (await ok(await client.get(f"{URL}?shipment_id={sid}", headers=viewer)))["items"][0],
    ):
        assert [i["document_id"] for i in read["items"]] == [ci["id"]]
        assert "SUPPLIER_PO" not in {i["document_type_code"] for i in read["items"]}


# ---------------------------------------------------------------- AC7


async def test_ac7_concurrency_tenant_permissions(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    sid, docs = await shipment_docs(client, ws, storage)
    s = await create(client, ws, set_body(sid, docs))
    one = f"{URL}/{s['id']}"
    patch = {"note": "Courier Monday"}
    # If-Match: required (428) and checked (412) on PATCH, merge and DELETE.
    problem(await client.patch(one, json=patch, headers=ws.headers()), 428)
    problem(await client.patch(one, json=patch, headers=if_match(ws.headers(), 9)), 412)
    problem(await client.post(f"{one}/merge", headers=if_match(ws.headers(), 9)), 412)
    problem(await client.delete(one, headers=ws.headers()), 428)
    problem(await client.delete(one, headers=if_match(ws.headers(), 9)), 412)
    updated = await ok(await client.patch(one, json=patch, headers=if_match(ws.headers(), 1)))
    assert updated["version"] == 2
    assert updated["note"] == "Courier Monday"

    # Viewers read, never write.
    viewer = await ws.add_member(Role.VIEWER)
    await ok(await client.get(one, headers=viewer))
    await ok(await client.get(URL, headers=viewer))
    problem(await client.post(URL, json=set_body(sid, docs), headers=viewer), 403)
    problem(await client.patch(one, json=patch, headers=if_match(viewer, 2)), 403)
    problem(await client.post(f"{one}/merge", headers=if_match(viewer, 2)), 403)
    problem(
        await client.post(
            f"{one}/send",
            json={"recipient_party_id": sid, "recipient_contact_ids": [sid]},
            headers=viewer,
        ),
        403,
    )
    problem(await client.delete(one, headers=if_match(viewer, 2)), 403)

    # Another workspace sees nothing and can't touch it.
    problem(await client.get(one, headers=other_ws.headers()), 404)
    problem(await client.patch(one, json=patch, headers=if_match(other_ws.headers(), 2)), 404)
    problem(await client.post(f"{one}/merge", headers=if_match(other_ws.headers(), 2)), 404)
    problem(await client.delete(one, headers=if_match(other_ws.headers(), 2)), 404)
    assert (await ok(await client.get(URL, headers=other_ws.headers())))["items"] == []
    # Nor can it build a set from this workspace's shipment or documents.
    their_sid = str((await make_shipment(client, other_ws))["id"])
    problem(
        await client.post(URL, json=set_body(their_sid, docs), headers=other_ws.headers()),
        422,
        "set_document_foreign",
    )
    # RLS on both tables: the other tenant's session counts no rows.
    for tenant, expected in ((ws, 1), (other_ws, 0)):
        async with tenant_session(ctx_for(tenant), tenant.sessions) as session:
            sets = await session.scalar(
                select(func.count())
                .select_from(DocumentSet)
                .where(DocumentSet.id == uuid.UUID(s["id"]))
            )
            items = await session.scalar(
                select(func.count())
                .select_from(DocumentSetItem)
                .where(DocumentSetItem.set_id == uuid.UUID(s["id"]))
            )
        assert (sets, items) == (expected, 3 * expected)

    # Archive: 204, then 409 `set_archived` for writes (before the version), gone from lists.
    assert (await client.delete(one, headers=if_match(ws.headers(), 2))).status_code == 204
    archived = await ok(await client.get(one, headers=ws.headers()))
    assert archived["archived_at"]
    assert archived["version"] == 3
    problem(
        await client.patch(one, json=patch, headers=if_match(ws.headers(), 2)), 409, "set_archived"
    )
    problem(
        await client.post(f"{one}/merge", headers=if_match(ws.headers(), 3)), 409, "set_archived"
    )
    problem(await client.delete(one, headers=if_match(ws.headers(), 3)), 409, "set_archived")
    assert (await ok(await client.get(f"{URL}?shipment_id={sid}", headers=ws.headers())))[
        "items"
    ] == []


async def test_list_pages_and_a_member_limited_to_an_entity_sees_only_its_sets(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    sid, docs = await shipment_docs(client, ws, storage)
    dxb = await dubai_entity(client, ws)
    customer = await make_party(client, ws)
    r = await client.post(
        f"{API}/shipments",
        json=shipment_body(customer),
        headers={**ws.headers(), "X-Entity-Id": dxb["id"]},
    )
    dubai_sid = str((await ok(r, 201))["id"])
    _, dubai_docs = await shipment_docs(client, ws, storage, dubai_sid)
    home = await create(client, ws, set_body(sid, docs))
    second = await create(client, ws, set_body(sid, docs[:1], name="Insurer copy"))
    dubai = await create(client, ws, set_body(dubai_sid, dubai_docs))
    # Newest first, keyset pages.
    first_page = await ok(await client.get(f"{URL}?limit=2", headers=ws.headers()))
    assert [s["id"] for s in first_page["items"]] == [dubai["id"], second["id"]]
    rest = await ok(
        await client.get(f"{URL}?limit=2&cursor={first_page['next_cursor']}", headers=ws.headers())
    )
    assert [s["id"] for s in rest["items"]] == [home["id"]]
    assert rest["next_cursor"] is None

    ops, member_id = await member_headers(client, ws, Role.OPS)
    await ok(
        await client.put(
            f"{API}/workspace/members/{member_id}/entities",
            json={"entity_ids": [dxb["id"]]},
            headers=ws.headers(),
        )
    )
    listed = await ok(await client.get(URL, headers=ops))
    assert [s["id"] for s in listed["items"]] == [dubai["id"]]
    problem(await client.get(f"{URL}/{home['id']}", headers=ops), 404)
    await ok(await client.get(f"{URL}/{dubai['id']}", headers=ops))


async def test_merge_counts_pages_while_preview_is_pending(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, cover: CoverRenderer
) -> None:
    sid = (await make_shipment(client, ws))["id"]
    si = await uploaded(
        client,
        ws,
        pdf([["SI page 1"], ["SI page 2"], ["SI page 3"], ["SI page 4"]]),
        shipment_id=sid,
        document_type_code="SI",
    )
    assert si["page_count"] is None
    draft = await create(client, ws, set_body(sid, [si]))
    merged = await merge(client, ws, draft)
    assert '<td class="n">4</td></tr>' in cover.html[0]
    data = await stored_bytes(ws, storage, merged["merged_document_id"])
    assert page_texts(data) == [COVER_TEXT, "SI page 1", "SI page 2", "SI page 3", "SI page 4"]
