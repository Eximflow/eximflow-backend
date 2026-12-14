"""Uploads, content addressing, versions, listing, downloads and page images through the API."""

from __future__ import annotations

import uuid
from urllib.parse import unquote

import httpx
import pytest

from app.clients.queue.fake import FakeTaskQueue
from app.clients.rendering.fake import BROKEN_MARKER
from app.clients.scanning.fake import MARKER
from app.clients.storage.fake import FakeStorage
from app.core.config import get_settings
from app.core.constants import Role, TaskQueueName
from app.services.document_render_service import RenderOutcome
from app.services.document_service import RENDER_TASK, object_key
from tests.integration.conftest import Workspace
from tests.integration.documents.conftest import URL, render, upload, uploaded
from tests.integration.links_support import new_purchase_order, new_sales_order, new_shipment
from tests.synthetic_documents import BL_LINES, image, pdf


def stored_documents(storage: FakeStorage) -> list[str]:
    return [k for k in storage.objects if "/documents/sha256/" in k]


# ---------------------------------------------------------------- upload


async def test_upload_stores_the_file_and_queues_rendering(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, queue: FakeTaskQueue
) -> None:
    shipment = await new_shipment(client, ws)
    body = await uploaded(
        client, ws, document_type_code="BL_DRAFT", shipment_id=shipment, doc_number="MEDU1234567"
    )
    assert body["version"] == 1
    assert body["is_current"] is True
    assert body["lineage_id"] == body["id"]
    assert body["document_type_code"] == "BL_DRAFT"
    assert body["source"] == "received"
    assert body["status"] == "in_review"
    assert body["shipment_id"] == str(shipment)
    assert body["mime_type"] == "application/pdf"
    assert body["original_filename"] == "bl-draft.pdf"
    assert body["render_status"] == "pending"
    assert body["received_at"] is not None
    key = f"tenants/{ws.tenant_id}/{object_key(body['sha256'])}"
    assert storage.objects[key] == (pdf(), "application/pdf")
    (task,) = queue.enqueued
    assert task.task == RENDER_TASK
    assert task.queue is TaskQueueName.INGEST
    assert task.payload == {"document_id": body["id"]}
    assert task.ctx.tenant_id == ws.tenant_id


async def test_manual_upload_starts_as_draft(client: httpx.AsyncClient, ws: Workspace) -> None:
    body = await uploaded(client, ws, document_type_code="CI", source="manual")
    assert body["status"] == "draft"
    assert body["received_at"] is None


async def test_type_defaults_to_other(client: httpx.AsyncClient, ws: Workspace) -> None:
    assert (await uploaded(client, ws))["document_type_code"] == "OTHER"


async def test_images_are_accepted(client: httpx.AsyncClient, ws: Workspace) -> None:
    for fmt, mime in (("PNG", "image/png"), ("JPEG", "image/jpeg"), ("TIFF", "image/tiff")):
        body = await uploaded(client, ws, image(fmt), document_type_code="PHYTO")
        assert body["mime_type"] == mime


async def test_same_file_same_subject_returns_the_existing_document(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, queue: FakeTaskQueue
) -> None:
    shipment = await new_shipment(client, ws)
    first = await uploaded(client, ws, document_type_code="BL_DRAFT", shipment_id=shipment)
    again = await upload(client, ws, document_type_code="BL_DRAFT", shipment_id=shipment)
    assert again.status_code == 200
    assert again.json()["id"] == first["id"]
    assert len(stored_documents(storage)) == 1
    assert len(queue.enqueued) == 1


async def test_same_file_on_another_subject_is_a_new_document_on_the_same_object(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    a = await uploaded(
        client, ws, document_type_code="COA", shipment_id=await new_shipment(client, ws)
    )
    b = await uploaded(
        client, ws, document_type_code="COA", shipment_id=await new_shipment(client, ws)
    )
    assert a["id"] != b["id"]
    assert a["sha256"] == b["sha256"]
    assert b["version"] == 1
    assert len(stored_documents(storage)) == 1


async def test_same_unattached_file_is_deduplicated(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    first = await uploaded(client, ws, document_type_code="MSDS")
    again = await upload(client, ws, document_type_code="MSDS")
    assert again.status_code == 200
    assert again.json()["id"] == first["id"]


async def test_new_file_for_the_same_subject_and_type_is_the_next_version(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    shipment = await new_shipment(client, ws)
    v1 = await uploaded(client, ws, document_type_code="BL_DRAFT", shipment_id=shipment)
    v2 = await uploaded(
        client,
        ws,
        pdf([[*BL_LINES, "Amended"]]),
        document_type_code="BL_DRAFT",
        shipment_id=shipment,
    )
    assert v2["version"] == 2
    assert v2["lineage_id"] == v1["id"]
    assert v2["supersedes_id"] == v1["id"]
    old = (await client.get(f"{URL}/{v1['id']}", headers=ws.headers())).json()
    assert old["is_current"] is False
    assert old["current_version_id"] == v2["id"]
    assert [v["version"] for v in old["versions"]] == [2, 1]


async def test_re_uploading_an_older_file_becomes_a_new_version(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    shipment = await new_shipment(client, ws)
    await uploaded(client, ws, document_type_code="CI", shipment_id=shipment)
    await uploaded(client, ws, pdf([["v2"]]), document_type_code="CI", shipment_id=shipment)
    v3 = await uploaded(client, ws, document_type_code="CI", shipment_id=shipment)
    assert v3["version"] == 3


async def test_orders_are_subjects_too(client: httpx.AsyncClient, ws: Workspace) -> None:
    order = await new_sales_order(client, ws)
    await uploaded(client, ws, document_type_code="PO", sales_order_id=order)
    v2 = await uploaded(
        client, ws, pdf([["PO rev"]]), document_type_code="PO", sales_order_id=order
    )
    assert v2["version"] == 2
    po = await new_purchase_order(client, ws)
    other = await uploaded(client, ws, document_type_code="PO", purchase_order_id=po)
    assert other["version"] == 1


async def test_other_type_never_supersedes(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await new_shipment(client, ws)
    a = await uploaded(client, ws, shipment_id=shipment)
    b = await uploaded(client, ws, pdf([["another"]]), shipment_id=shipment)
    assert (a["version"], b["version"]) == (1, 1)
    assert a["lineage_id"] != b["lineage_id"]


async def test_replaces_document_id_makes_a_new_version_on_the_same_subject(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    shipment = await new_shipment(client, ws)
    v1 = await uploaded(client, ws, document_type_code="INS", shipment_id=shipment)
    v2 = await uploaded(client, ws, pdf([["Endorsed"]]), replaces_document_id=v1["id"])
    assert v2["version"] == 2
    assert v2["document_type_code"] == "INS"
    assert v2["shipment_id"] == str(shipment)
    same = await upload(client, ws, pdf([["Endorsed"]]), replaces_document_id=v2["id"])
    assert same.status_code == 200
    assert same.json()["id"] == v2["id"]


async def test_replacing_a_superseded_version_is_a_conflict(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    v1 = await uploaded(client, ws, document_type_code="CI")
    await uploaded(client, ws, pdf([["v2"]]), replaces_document_id=v1["id"])
    r = await upload(client, ws, pdf([["v3"]]), replaces_document_id=v1["id"])
    assert r.status_code == 409


@pytest.mark.parametrize(
    "form", [{"document_type_code": "PL"}, {"shipment_id": "00000000-0000-7000-8000-000000000001"}]
)
async def test_a_new_version_keeps_type_and_subject(
    client: httpx.AsyncClient, ws: Workspace, form: dict[str, str]
) -> None:
    v1 = await uploaded(
        client, ws, document_type_code="CI", shipment_id=await new_shipment(client, ws)
    )
    r = await upload(client, ws, pdf([["v2"]]), replaces_document_id=v1["id"], **form)
    assert r.status_code == 422


async def test_replacing_an_unknown_document_is_404(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    r = await upload(client, ws, replaces_document_id=uuid.uuid4())
    assert r.status_code == 404


async def test_unknown_type_is_422(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await upload(client, ws, document_type_code="SHIPPING_BILL")
    assert r.status_code == 422
    assert "SHIPPING_BILL" in r.json()["detail"]


async def test_unsupported_file_is_415(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await upload(client, ws, b"<html>not a pdf</html>", filename="invoice.pdf")
    assert r.status_code == 415
    assert r.headers["content-type"] == "application/problem+json"


async def test_empty_file_is_400(client: httpx.AsyncClient, ws: Workspace) -> None:
    assert (await upload(client, ws, b"")).status_code == 400


async def test_oversized_file_is_413_and_nothing_is_stored(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "document_max_bytes", 1000)
    r = await upload(client, ws, b"%PDF-1.4 " + b"0" * 5000)
    assert r.status_code == 413
    assert stored_documents(storage) == []


async def test_infected_file_is_rejected_and_not_stored(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, queue: FakeTaskQueue
) -> None:
    r = await upload(client, ws, pdf() + MARKER)
    assert r.status_code == 422
    assert r.json()["type"].endswith("/file-rejected")
    assert stored_documents(storage) == []
    assert queue.enqueued == []
    listing = (await client.get(URL, headers=ws.headers())).json()
    assert listing["items"] == []


async def test_filename_is_sanitised(client: httpx.AsyncClient, ws: Workspace) -> None:
    body = await uploaded(client, ws, filename="../../etc/Invoice 42.pdf")
    assert body["original_filename"] == "Invoice 42.pdf"


async def test_upload_is_audited_and_announced(client: httpx.AsyncClient, ws: Workspace) -> None:
    shipment = await new_shipment(client, ws)
    v1 = await uploaded(client, ws, document_type_code="BL_DRAFT", shipment_id=shipment)
    v2 = await uploaded(
        client, ws, pdf([["v2"]]), document_type_code="BL_DRAFT", shipment_id=shipment
    )
    audit = (
        await client.get(
            "/api/v1/audit",
            params={"subject_type": "document", "subject_id": v2["id"]},
            headers=ws.headers(),
        )
    ).json()["items"]
    assert [a["summary"] for a in audit] == ["Uploaded version 2 of bl-draft.pdf"]
    assert audit[0]["changes"] == {"supersedes_id": {"from": None, "to": v1["id"]}}
    feed = (
        await client.get(
            "/api/v1/activity", params={"subject_type": "document"}, headers=ws.headers()
        )
    ).json()["items"]
    assert {e["type"] for e in feed} >= {"document.uploaded", "document.version_added"}


# ---------------------------------------------------------------- read


async def test_list_filters_by_subject_and_type_and_hides_superseded(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    shipment = await new_shipment(client, ws)
    await uploaded(client, ws, document_type_code="BL_DRAFT", shipment_id=shipment)
    v2 = await uploaded(
        client, ws, pdf([["v2"]]), document_type_code="BL_DRAFT", shipment_id=shipment
    )
    ci = await uploaded(client, ws, pdf([["ci"]]), document_type_code="CI", shipment_id=shipment)
    await uploaded(
        client,
        ws,
        pdf([["elsewhere"]]),
        document_type_code="CI",
        shipment_id=await new_shipment(client, ws),
    )

    def ids(r: httpx.Response) -> set[str]:
        assert r.status_code == 200, r.text
        return {d["id"] for d in r.json()["items"]}

    by_shipment = await client.get(URL, params={"shipment_id": str(shipment)}, headers=ws.headers())
    assert ids(by_shipment) == {v2["id"], ci["id"]}
    everything = await client.get(
        URL,
        params={"shipment_id": str(shipment), "include_superseded": "true"},
        headers=ws.headers(),
    )
    assert len(ids(everything)) == 3
    by_type = await client.get(
        URL, params={"shipment_id": str(shipment), "document_type_code": "ci"}, headers=ws.headers()
    )
    assert ids(by_type) == {ci["id"]}
    by_status = await client.get(URL, params={"status": "draft"}, headers=ws.headers())
    assert ids(by_status) == set()


async def test_list_pages_newest_first(client: httpx.AsyncClient, ws: Workspace) -> None:
    made = [
        (await uploaded(client, ws, pdf([[f"doc {n}"]]), document_type_code="COA"))["id"]
        for n in range(5)
    ]
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params = {"limit": "2", **({"cursor": cursor} if cursor else {})}
        page = (await client.get(URL, params=params, headers=ws.headers())).json()
        seen += [d["id"] for d in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == list(reversed(made))


async def test_get_unknown_document_is_404(client: httpx.AsyncClient, ws: Workspace) -> None:
    assert (await client.get(f"{URL}/{uuid.uuid4()}", headers=ws.headers())).status_code == 404


async def test_download_is_a_short_lived_url_with_the_original_name(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    body = await uploaded(client, ws, filename="Commercial Invoice 42.pdf")
    r = await client.get(f"{URL}/{body['id']}/download", headers=ws.headers())
    assert r.status_code == 200
    url = r.json()["url"]
    assert url.startswith(f"fake://tenants/{ws.tenant_id}/documents/sha256/")
    assert "expires=300" in url
    assert 'filename="Commercial Invoice 42.pdf"' in unquote(url)


async def test_page_image_before_and_after_rendering(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    body = await uploaded(client, ws, pdf([BL_LINES, ["page two"]]), document_type_code="BL_DRAFT")
    early = await client.get(f"{URL}/{body['id']}/pages/1.png", headers=ws.headers())
    assert early.status_code == 404
    assert "isn't ready" in early.json()["detail"]

    assert await render(ws, storage, body["id"]) is RenderOutcome.RENDERED
    detail = (await client.get(f"{URL}/{body['id']}", headers=ws.headers())).json()
    assert detail["render_status"] == "ready"
    assert detail["page_count"] == 2
    assert detail["has_text_layer"] is True
    assert [p["page_number"] for p in detail["pages"]] == [1, 2]
    assert detail["pages"][0]["image_url"] == f"/api/v1/documents/{body['id']}/pages/1.png"

    r = await client.get(detail["pages"][1]["image_url"], headers=ws.headers())
    assert r.status_code == 307
    location = r.headers["location"]
    assert location.startswith(f"fake://tenants/{ws.tenant_id}/documents/pages/{body['sha256']}/")
    key = location.removeprefix("fake://").split("?")[0]
    assert storage.objects[key][1] == "image/png"
    direct = await client.get(f"{URL}/{body['id']}?signed_pages=true", headers=ws.headers())
    assert direct.status_code == 200
    assert direct.headers["cache-control"] == "no-store"
    pages = direct.json()["pages"]
    assert [p["page_number"] for p in pages] == [1, 2]
    assert pages[1]["image_url"] == location
    assert "expires=300" in pages[0]["image_url"]
    assert pages[0]["image_url"] != pages[1]["image_url"]
    denied = await client.get(f"{URL}/{body['id']}?signed_pages=true")
    assert denied.status_code == 401
    missing = await client.get(f"{URL}/{body['id']}/pages/3.png", headers=ws.headers())
    assert missing.status_code == 404
    assert "doesn't exist" in missing.json()["detail"]


async def test_render_again_after_a_failure(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, queue: FakeTaskQueue
) -> None:
    body = await uploaded(client, ws, b"%PDF-1.7 " + BROKEN_MARKER)
    assert await render(ws, storage, body["id"]) is RenderOutcome.FAILED
    failed = (await client.get(f"{URL}/{body['id']}", headers=ws.headers())).json()
    assert failed["render_status"] == "failed"
    assert "couldn't read" in failed["render_error"]

    r = await client.post(f"{URL}/{body['id']}/render", headers=ws.headers())
    assert r.status_code == 202
    assert r.json()["render_status"] == "pending"
    assert r.json()["render_error"] is None
    assert [t.payload["document_id"] for t in queue.enqueued] == [body["id"], body["id"]]


async def test_render_again_leaves_a_ready_document_alone(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage, queue: FakeTaskQueue
) -> None:
    body = await uploaded(client, ws)
    await render(ws, storage, body["id"])
    r = await client.post(f"{URL}/{body['id']}/render", headers=ws.headers())
    assert r.json()["render_status"] == "ready"
    assert len(queue.enqueued) == 1


# ---------------------------------------------------------------- registry


async def test_document_types_catalogue(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await client.get("/api/v1/document-types", headers=ws.headers())
    assert r.status_code == 200
    types = {t["code"]: t for t in r.json()}
    for code in (
        "PI",
        "CI",
        "PL",
        "BL_DRAFT",
        "BL",
        "AWB",
        "SI",
        "VGM",
        "COO",
        "COO_PREF",
        "PHYTO",
        "HEALTH",
        "COA",
        "DGD",
        "MSDS",
        "INS",
        "LC",
        "BKG",
        "CUSTOMS_DEC",
        "PAYMENT_ADVICE",
        "OTHER",
    ):
        assert code in types
    assert types["ARRIVAL_NOTICE"]["directions"] == ["import"]
    assert "consignee.text" in types["BL_DRAFT"]["expected_fields"]
    # Pack documents (ADR 0710, #679) carry their pack's code; every other type is core.
    from app.packs.compose_forms import pack_only_types
    from app.packs.registry import has_deep_pack

    pack_types = pack_only_types()
    # A generated type outside the pack documents is core; received pack-scoped types (#179:
    # BOE_IN, CUSTOMS_DRAFT_AE...) carry their pack without a PackDocument, which is for drafting.
    for c, t in types.items():
        if t["pack_code"] != "_global":
            assert c in pack_types or not t["we_generate"], c
            assert has_deep_pack(t["pack_code"]), c
    for code in pack_types & set(types):
        assert types[code]["pack_code"] != "_global"
        assert has_deep_pack(types[code]["pack_code"]), code
    assert types["EVD"]["pack_code"] == "IN"


async def test_canonical_fields_registry(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await client.get("/api/v1/canonical-fields", headers=ws.headers())
    fields = {f["key"]: f for f in r.json()}
    assert fields["goods.gross_weight_kg"]["normalizer"] == "unit_to_kg"
    assert fields["goods.gross_weight_kg"]["is_high_stakes"] is True
    assert fields["line.quantity"]["is_row_field"] is True
    assert fields["payment.beneficiary_account"]["is_sensitive"] is True


# ---------------------------------------------------------------- permissions and tenants


async def test_viewer_reads_but_cannot_upload(client: httpx.AsyncClient, ws: Workspace) -> None:
    body = await uploaded(client, ws)
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(f"{URL}/{body['id']}", headers=viewer)).status_code == 200
    assert (await upload(client, ws, pdf([["x"]]), headers=viewer)).status_code == 403
    assert (await client.post(f"{URL}/{body['id']}/render", headers=viewer)).status_code == 403


async def test_ops_member_can_upload(client: httpx.AsyncClient, ws: Workspace) -> None:
    ops = await ws.add_member(Role.OPS)
    r = await upload(client, ws, headers=ops)
    assert r.status_code == 201
    assert r.json()["created_by"] is not None


async def test_other_tenants_documents_are_invisible(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace, storage: FakeStorage
) -> None:
    mine = await uploaded(client, ws, document_type_code="CI")
    for path in ("", "?signed_pages=true", "/download", "/fields", "/pages/1.png"):
        r = await client.get(f"{URL}/{mine['id']}{path}", headers=other_ws.headers())
        assert r.status_code == 404, path
    assert (await client.get(URL, headers=other_ws.headers())).json()["items"] == []
    r = await upload(client, other_ws, replaces_document_id=mine["id"])
    assert r.status_code == 404
    # The same bytes uploaded by another tenant are stored again, under that tenant's prefix.
    theirs = await uploaded(client, other_ws, document_type_code="CI")
    assert theirs["sha256"] == mine["sha256"]
    prefixes = {k.split("/documents/")[0] for k in stored_documents(storage)}
    assert prefixes == {f"tenants/{ws.tenant_id}", f"tenants/{other_ws.tenant_id}"}
