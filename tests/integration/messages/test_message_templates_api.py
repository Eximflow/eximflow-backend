"""Message templates over HTTP (ADR 0097): CRUD with If-Match and archive, the merge-field
catalogue, sandboxed rendering that reports missing fields instead of inventing them."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from app.core.constants import Role
from tests.integration.conftest import Workspace
from tests.integration.messages.support import API, buyer, ok, shipment

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

TEMPLATES = f"{API}/message-templates"


def template(**kw: Any) -> dict[str, Any]:
    return {
        "name": f"Shipment advice {uuid.uuid4().hex[:6]}",
        "purpose": "shipment_advice",
        "channel": "email",
        "subject_type": "shipment",
        "subject_template": "Shipment {{ shipment.ref }}",
        "body_template": (
            "Dear {{ contact.name }},\n{% if shipment.vessel %}Vessel {{ shipment.vessel }}."
            "{% endif %} ETD {{ shipment.etd }}.\nRegards, {{ sender.name }}, {{ company.name }}"
        ),
        **kw,
    }


async def create(client: httpx.AsyncClient, ws: Workspace, **kw: Any) -> httpx.Response:
    return await client.post(TEMPLATES, json=template(**kw), headers=ws.headers())


async def test_crud_with_if_match_and_archive(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await create(client, ws)
    created = await ok(r, 201)
    assert r.headers["etag"] == 'W/"1"'
    assert created["purpose_label"] == "Shipment advice"
    got = await client.get(f"{TEMPLATES}/{created['id']}", headers=ws.headers())
    assert got.headers["etag"] == 'W/"1"'
    r = await client.patch(
        f"{TEMPLATES}/{created['id']}",
        json={"body_template": "Hello {{ contact.name }}"},
        headers={**ws.headers(), "If-Match": 'W/"1"'},
    )
    updated = await ok(r)
    assert updated["version"] == 2
    assert updated["body_template"] == "Hello {{ contact.name }}"
    stale = await client.patch(
        f"{TEMPLATES}/{created['id']}",
        json={"name": "x"},
        headers={**ws.headers(), "If-Match": 'W/"1"'},
    )
    assert stale.status_code == 412
    missing = await client.patch(
        f"{TEMPLATES}/{created['id']}", json={"name": "x"}, headers=ws.headers()
    )
    assert missing.status_code == 428
    listed = await ok(
        await client.get(f"{TEMPLATES}?purpose=shipment_advice", headers=ws.headers())
    )
    assert [t["id"] for t in listed["items"]] == [created["id"]]
    r = await client.delete(
        f"{TEMPLATES}/{created['id']}", headers={**ws.headers(), "If-Match": 'W/"2"'}
    )
    assert r.status_code == 204
    assert (await ok(await client.get(TEMPLATES, headers=ws.headers())))["items"] == []
    archived = await ok(
        await client.get(f"{TEMPLATES}?include_archived=true", headers=ws.headers())
    )
    assert archived["items"][0]["archived_at"] is not None
    r = await client.patch(
        f"{TEMPLATES}/{created['id']}",
        json={"name": "x"},
        headers={**ws.headers(), "If-Match": 'W/"3"'},
    )
    assert r.status_code == 409
    # The name is free again once archived.
    assert (await create(client, ws, name=created["name"])).status_code == 201


async def test_validation_on_save(client: httpx.AsyncClient, ws: Workspace) -> None:
    r = await create(client, ws, body_template="Hi {{ shipment.secret_price }} {{ bogus }}")
    assert r.status_code == 422
    assert r.json()["details"]["fields"] == ["bogus", "shipment.secret_price"]
    r = await create(client, ws, body_template="{{ shipment.__class__ }}")
    assert r.status_code == 422
    r = await create(client, ws, body_template="{% if %}")
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "syntax"
    r = await create(client, ws, channel="whatsapp")
    assert r.status_code == 422  # WhatsApp templates have no subject
    r = await create(
        client, ws, channel="whatsapp", subject_template=None, whatsapp_template_name="x_y"
    )
    assert r.status_code == 422  # name without its language
    r = await create(
        client,
        ws,
        channel="whatsapp",
        subject_template=None,
        whatsapp_template_name="shipment_booked",
        whatsapp_language="en",
        whatsapp_parameters=["shipment.nope"],
    )
    assert r.status_code == 422
    first = await ok(await create(client, ws), 201)
    assert (await create(client, ws, name=first["name"].upper())).status_code == 409


async def test_permissions_and_isolation(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    created = await ok(await create(client, ws), 201)
    sales = await ws.add_member(Role.SALES)
    assert (await client.post(TEMPLATES, json=template(), headers=sales)).status_code == 403
    assert (await client.get(f"{TEMPLATES}/{created['id']}", headers=sales)).status_code == 200
    assert (
        await client.get(f"{TEMPLATES}/{created['id']}", headers=other_ws.headers())
    ).status_code == 404
    assert (await ok(await client.get(TEMPLATES, headers=other_ws.headers())))["items"] == []
    r = await client.get(f"{TEMPLATES}?include_archived=true", headers=sales)
    assert r.status_code == 403


async def test_merge_field_catalogue(client: httpx.AsyncClient, ws: Workspace) -> None:
    groups = await ok(await client.get(f"{TEMPLATES}/merge-fields", headers=ws.headers()))
    by_group = {g["group"]: g["fields"] for g in groups}
    assert "vessel" in by_group["shipment"]
    assert "outstanding" in by_group["invoice"]


async def test_render_fills_master_data_and_reports_what_is_missing(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    created = await ok(await create(client, ws), 201)
    rendered = await ok(
        await client.post(
            f"{TEMPLATES}/{created['id']}/render",
            json={"subject_type": "shipment", "subject_id": s["id"], "contact_id": b.email_contact},
            headers=ws.headers(),
        )
    )
    assert rendered["subject"] == f"Shipment {s['ref']}"
    assert rendered["body"].startswith("Dear Anna Buyer,")
    # No booking yet: the vessel line is left out by the template, the ETD is missing.
    assert "Vessel" not in rendered["body"]
    assert "[missing: shipment.etd]" in rendered["body"]
    assert rendered["missing"] == ["shipment.etd"]
    # The wrong kind of record, a record of another workspace.
    r = await client.post(
        f"{TEMPLATES}/{created['id']}/render",
        json={"subject_type": "party", "subject_id": b.party},
        headers=ws.headers(),
    )
    assert r.status_code == 422
    r = await client.post(
        f"{TEMPLATES}/{created['id']}/render",
        json={"subject_type": "shipment", "subject_id": s["id"]},
        headers=other_ws.headers(),
    )
    assert r.status_code == 404


async def test_a_message_with_missing_fields_is_not_sent(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    created = await ok(await create(client, ws), 201)
    r = await client.post(
        f"{API}/messages",
        json={
            "subject_type": "shipment",
            "subject_id": s["id"],
            "channel": "email",
            "party_id": b.party,
            "contact_ids": [b.email_contact],
            "template_id": created["id"],
            "confirm_first_contact": True,
        },
        headers=ws.headers(),
    )
    assert r.status_code == 422
    assert r.json()["details"] == {"code": "missing_merge_fields", "fields": ["shipment.etd"]}
    # Written out by hand with the marker left in: refused as well.
    r = await client.post(
        f"{API}/messages",
        json={
            "subject_type": "shipment",
            "subject_id": s["id"],
            "channel": "email",
            "party_id": b.party,
            "contact_ids": [b.email_contact],
            "body": "ETD [missing: shipment.etd]",
            "confirm_first_contact": True,
        },
        headers=ws.headers(),
    )
    assert r.status_code == 422
