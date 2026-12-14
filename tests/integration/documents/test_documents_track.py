"""Documents move the shipment's documents track (ADR 0071, 0072): uploading a required document
starts it, approving or waiving the last mandatory one approves it, without other shipment
changes; documents that move nothing write nothing on the shipment."""

from __future__ import annotations

import httpx

from tests.integration.conftest import Workspace
from tests.integration.documents.conftest import uploaded
from tests.integration.shipments.conftest import URL, make_shipment


async def _shipment(client: httpx.AsyncClient, ws: Workspace, sid: str) -> dict[str, object]:
    r = await client.get(f"{URL}/{sid}", headers=ws.headers())
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_uploads_and_reviews_move_the_documents_track(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    s = await make_shipment(client, ws)
    sid = s["id"]
    ci = await uploaded(client, ws, document_type_code="CI", shipment_id=sid)
    d = await _shipment(client, ws, sid)
    assert d["tracks"]["documents"]["state"] == "in_progress"  # type: ignore[index]
    assert d["version"] == 2
    history = (await client.get(f"{URL}/{sid}/track-changes", headers=ws.headers())).json()
    assert history["items"][0]["evidence"] == ["documents_started"]
    assert history["items"][0]["proposal"] == "tracks_refresh"

    # A second upload moves nothing: the shipment isn't touched.
    await uploaded(client, ws, document_type_code="PL", shipment_id=sid)
    assert (await _shipment(client, ws, sid))["version"] == 2

    reqs = (await client.get(f"{URL}/{sid}/requirements", headers=ws.headers())).json()
    for doc in reqs["documents"]:
        if doc["level"] == "mandatory" and doc["document_type_code"] not in ("CI", "PL"):
            w = await client.post(
                f"{URL}/{sid}/requirements/{doc['document_type_code']}/waive",
                json={"reason": "Synthetic"},
                headers=ws.headers(),
            )
            assert w.status_code == 200, w.text
    assert (await _shipment(client, ws, sid))["tracks"]["documents"]["state"] == "in_progress"  # type: ignore[index]

    for doc_id in (ci["id"],):
        r = await client.post(
            f"/api/v1/documents/{doc_id}/review",
            json={"decision": "approve"},
            headers=ws.headers(),
        )
        assert r.status_code == 200, r.text
    pl = next(
        d["current_document_id"]
        for d in (await client.get(f"{URL}/{sid}/requirements", headers=ws.headers())).json()[
            "documents"
        ]
        if d["document_type_code"] == "PL"
    )
    r = await client.post(
        f"/api/v1/documents/{pl}/review", json={"decision": "approve"}, headers=ws.headers()
    )
    assert r.status_code == 200, r.text
    assert (await _shipment(client, ws, sid))["tracks"]["documents"]["state"] == "approved"  # type: ignore[index]


async def test_timeline_links_only_own_document_versions_and_reviews(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    from tests.synthetic_documents import pdf

    sid = (await make_shipment(client, ws))["id"]
    other = (await make_shipment(client, ws))["id"]
    await uploaded(client, ws, document_type_code="BL_DRAFT", shipment_id=other)
    await uploaded(client, ws, document_type_code="BL_DRAFT", shipment_id=sid)
    doc = await uploaded(client, ws, pdf([["v2"]]), document_type_code="BL_DRAFT", shipment_id=sid)
    response = await client.post(
        f"/api/v1/documents/{doc['id']}/review", json={"decision": "approve"}, headers=ws.headers()
    )
    assert response.status_code == 200, response.text
    result = await client.get(f"{URL}/{sid}/timeline", headers=ws.headers())
    assert result.status_code == 200, result.text
    events = [i for i in result.json()["items"] if i["type"].startswith("document.")]
    assert sorted(i["type"] for i in events) == [
        "document.approved",
        "document.uploaded",
        "document.version_added",
    ]
    assert {i["type"]: i["label"] for i in events} == {
        "document.uploaded": "Document uploaded",
        "document.version_added": "Document version uploaded",
        "document.approved": "Document approved",
    }
    assert all(i["payload"] == {"document_type_code": "BL_DRAFT"} for i in events)
