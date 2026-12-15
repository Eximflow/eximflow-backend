"""Sending the shipping instructions to the forwarder (SHP-13): POST /messages underneath, the
forwarder and its contact from master data, the current SI document attached (ADR 0096)."""

from __future__ import annotations

from typing import Any

import httpx

from app.core.constants import Role
from tests.integration.conftest import Workspace
from tests.integration.execution.conftest import URL, booked, call, make_party

GEN = "/api/v1/documents/generate"


async def forwarder_with_contact(client: httpx.AsyncClient, ws: Workspace) -> tuple[str, str]:
    party = await make_party(client, ws, name="Synthetic Forwarding", roles=["freight_forwarder"])
    contact = await call(
        client,
        ws,
        "POST",
        f"/api/v1/parties/{party}/contacts",
        {"name": "Ravi Docs", "email": "docs@forwarder-synth.example", "is_primary": True},
        code=201,
    )
    return party, str(contact["id"])


async def test_send_the_si_to_the_forwarder(client: httpx.AsyncClient, ws: Workspace) -> None:
    forwarder, contact = await forwarder_with_contact(client, ws)
    w = await booked(client, ws, forwarder_id=forwarder)
    sid = w["id"]
    url = f"{URL}/{sid}/send-shipping-instructions"
    r = await client.post(url, json={}, headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "si_not_drafted"
    si = await call(client, ws, "POST", GEN, {"type": "SI", "shipment_id": sid}, code=201)
    # A first message to this contact needs the person's confirmation (hard rule 2).
    r = await client.post(url, json={}, headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "first_contact_unconfirmed"
    sent: dict[str, Any] = await call(
        client, ws, "POST", url, {"confirm_first_contact": True}, code=201
    )
    assert sent["party_id"] == forwarder
    assert [c["id"] for c in sent["contacts"]] == [contact]
    assert [a["document_id"] for a in sent["attachments"]] == [si["document_id"]]
    assert sent["subject"].startswith(f"Shipping instructions {w['shipment']['ref']}")
    assert "BKG-SYN-1" in sent["subject"]
    assert sent["approval_id"]
    assert sent["undo_until"]
    log = await call(client, ws, "GET", f"/api/v1/messages?subject_type=shipment&subject_id={sid}")
    assert log["items"]


async def test_si_send_guards(client: httpx.AsyncClient, ws: Workspace) -> None:
    w = await booked(client, ws)
    sid = w["id"]
    url = f"{URL}/{sid}/send-shipping-instructions"
    # The booking was made with a carrier only, and the shipment names no forwarder.
    r = await client.post(url, json={}, headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "no_forwarder"
    bare = await make_party(
        client, ws, name="Synthetic Fwd No Contact", roles=["freight_forwarder"]
    )
    s = await call(client, ws, "GET", f"{URL}/{sid}")
    await client.patch(
        f"{URL}/{sid}",
        json={"forwarder_id": bare},
        headers={**ws.headers(), "If-Match": f'W/"{s["version"]}"'},
    )
    r = await client.post(url, json={}, headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "no_forwarder_contact"
    other = await booked(client, ws)
    pl = await call(client, ws, "POST", GEN, {"type": "SI", "shipment_id": other["id"]}, code=201)
    r = await client.post(
        url,
        json={"document_id": pl["document_id"], "contact_ids": [bare]},
        headers=ws.headers(),
    )
    assert r.status_code == 422  # another shipment's SI
    assert r.json()["details"]["code"] == "si_document_wrong"
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.post(url, json={}, headers=viewer)).status_code == 403
    missing = f"{URL}/01936f1e-0000-7000-8000-000000000000/send-shipping-instructions"
    assert (await client.post(missing, json={}, headers=ws.headers())).status_code == 404


async def test_regenerate_si_if_forwarder_changes_before_dispatch(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    sid = (await booked(client, ws))["id"]
    old = await call(client, ws, "POST", GEN, {"type": "SI", "shipment_id": sid}, code=201)
    forwarder, _ = await forwarder_with_contact(client, ws)
    shipment = await call(client, ws, "GET", f"{URL}/{sid}")
    changed = await client.patch(
        f"{URL}/{sid}",
        json={"forwarder_id": forwarder},
        headers={**ws.headers(), "If-Match": f'W/"{shipment["version"]}"'},
    )
    assert changed.status_code == 200, changed.text
    url = f"{URL}/{sid}/send-shipping-instructions"
    response = await client.post(url, json={"confirm_first_contact": True}, headers=ws.headers())
    assert response.status_code == 409, response.text
    assert response.json()["details"]["code"] == "si_forwarder_changed"
    messages = await call(
        client, ws, "GET", f"/api/v1/messages?subject_type=shipment&subject_id={sid}"
    )
    assert messages["items"] == []
    new = await call(client, ws, "POST", GEN, {"type": "SI", "shipment_id": sid}, code=201)
    assert old["document_id"] != new["document_id"]
    sent = await call(client, ws, "POST", url, {"confirm_first_contact": True}, code=201)
    assert sent["party_id"] == forwarder
    assert [a["document_id"] for a in sent["attachments"]] == [new["document_id"]]


async def test_si_container_gross_from_assigned_packages(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    from tests.integration.execution.conftest import container, stuff
    from tests.integration.execution.test_packing_list_api import NUM_A, rows

    w = await booked(client, ws)
    sid, line = w["id"], w["line"]["id"]
    box = await container(client, ws, sid, NUM_A, seal_numbers=["QA-SEAL-04"])
    await stuff(client, ws, sid, box["id"], line, 800)
    await call(
        client,
        ws,
        "PUT",
        f"{URL}/{sid}/packing-list",
        {"packages": rows(line, box["id"], box["id"])},
    )
    await call(client, ws, "POST", f"{URL}/{sid}/packing-list/finalize")
    si = await call(client, ws, "POST", GEN, {"type": "SI", "shipment_id": sid}, code=201)
    url = f"/api/v1/generated-documents/{si['id']}/html"
    html = await client.get(url, headers=ws.headers())
    assert html.status_code == 200
    assert "QA-SEAL-04" in html.text
    summary = html.text.split("QA-SEAL-04")[-1].split("</tr>")[0]
    for cell in ("800", "20400", "KGM"):
        assert f">{cell}<" in summary
    assert html.text == (await client.get(url, headers=ws.headers())).text
    draft = await client.get(f"{URL}/{sid}/shipping-instructions", headers=ws.headers())
    assert draft.status_code == 200
    [container_row] = draft.json()["containers"]
    assert (container_row["gross_weight"], container_row["weight_unit"]) == ("20400.0000", "KGM")
