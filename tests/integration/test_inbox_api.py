"""Inbox API: list filters and pagination, thread detail, body, linking, permissions, isolation."""

from __future__ import annotations

import uuid

import httpx
import pytest

from app.clients.storage.factory import get_storage
from app.clients.storage.fake import FakeStorage
from app.core.constants import Role
from app.core.integration_constants import IntegrationProvider
from app.services.intake.normalize import normalize
from tests.integration.conftest import Workspace
from tests.integration.inbox_support import ctx_of, gmail_data, intake, make_connection, make_party
from tests.integration.links_support import new_sales_order, new_shipment

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

URL = "/api/v1/inbox/threads"


def storage() -> FakeStorage:
    s = get_storage()
    assert isinstance(s, FakeStorage)
    return s


async def seed(ws: Workspace) -> dict[str, uuid.UUID]:
    """Three threads: a clean one, a held fraud one, and a WhatsApp one."""
    conn_id, account = await make_connection(ws)
    wa_id, wa_account = await make_connection(ws, provider=IntegrationProvider.WHATSAPP, ref="pn")
    await make_party(ws, "Jeddah Home Decor Synthetic", ["jeddahhomedecor.example"])
    service = intake(ws, storage())
    clean = await service.ingest(
        ctx_of(ws),
        normalize(IntegrationProvider.GMAIL, gmail_data(message_id="m-clean", thread_id="t-clean")),
        connection_id=conn_id,
        account_id=account,
    )
    fraud = await service.ingest(
        ctx_of(ws),
        normalize(
            IntegrationProvider.GMAIL,
            gmail_data(
                message_id="m-fraud",
                thread_id="t-fraud",
                sender="accounts@jeddah-homedecor.example",
                subject="New bank account",
                text="Kindly remit to our new bank account.",
                attachments=[
                    {"filename": "letter.pdf", "mimeType": "application/pdf", "attachmentId": "a"}
                ],
            ),
        ),
        connection_id=conn_id,
        account_id=account,
    )
    wa = await service.ingest(
        ctx_of(ws),
        normalize(
            IntegrationProvider.WHATSAPP,
            {
                "messages": [
                    {
                        "from": "971501234567",
                        "id": "wamid.1",
                        "timestamp": "1796030100",
                        "type": "text",
                        "text": {"body": "Loaded"},
                    }
                ]
            },
        ),
        connection_id=wa_id,
        account_id=wa_account,
    )
    assert clean.thread_id is not None
    assert fraud.thread_id is not None
    assert wa.thread_id is not None
    return {"clean": clean.thread_id, "fraud": fraud.thread_id, "wa": wa.thread_id}


async def test_list_filters_and_channels(client: httpx.AsyncClient, ws: Workspace) -> None:
    ids = await seed(ws)
    h = ws.headers()
    all_ = (await client.get(URL, headers=h)).json()["items"]
    assert {t["id"] for t in all_} == {str(v) for v in ids.values()}
    risk = (await client.get(URL, params={"filter": "risk"}, headers=h)).json()["items"]
    assert [t["id"] for t in risk] == [str(ids["fraud"])]
    assert risk[0]["held"] is True
    assert risk[0]["risk_flags"] == ["lookalike_domain", "bank_detail_change"]
    wa = (await client.get(URL, params={"channel": "whatsapp"}, headers=h)).json()["items"]
    assert [t["id"] for t in wa] == [str(ids["wa"])]
    linking = (await client.get(URL, params={"filter": "needs_linking"}, headers=h)).json()["items"]
    assert len(linking) == 3


async def test_list_pagination(client: httpx.AsyncClient, ws: Workspace) -> None:
    await seed(ws)
    h = ws.headers()
    page1 = (await client.get(URL, params={"limit": 2}, headers=h)).json()
    assert len(page1["items"]) == 2
    page2 = (
        await client.get(URL, params={"limit": 2, "cursor": page1["next_cursor"]}, headers=h)
    ).json()
    assert len(page2["items"]) == 1
    assert page2["next_cursor"] is None
    ids = [t["id"] for t in page1["items"] + page2["items"]]
    assert len(set(ids)) == 3


@pytest.mark.parametrize(
    "params", [{"filter": "spam"}, {"channel": "fax"}, {"limit": 0}, {"cursor": "garbage"}]
)
async def test_list_rejects_bad_params(
    client: httpx.AsyncClient, ws: Workspace, params: dict[str, object]
) -> None:
    r = await client.get(URL, params=params, headers=ws.headers())
    assert r.status_code in (400, 422)


async def test_thread_detail_and_body(client: httpx.AsyncClient, ws: Workspace) -> None:
    ids = await seed(ws)
    r = await client.get(f"{URL}/{ids['fraud']}", headers=ws.headers())
    assert r.status_code == 200
    detail = r.json()
    assert detail["held"] is True
    assert detail["hold_reason"] == "lookalike_domain"
    flags = {d["flag"]: d for d in detail["risk_details"]}
    assert flags["lookalike_domain"]["label"].startswith("Sender's address looks like")
    assert "jeddahhomedecor.example" in flags["lookalike_domain"]["detail"]
    (message,) = detail["messages"]
    assert message["preview"] == "Kindly remit to our new bank account."
    assert message["attachments"][0]["filename"] == "letter.pdf"
    assert message["attachments"][0]["stored"] is False
    body = await client.get(f"/api/v1/inbox/messages/{message['id']}/body", headers=ws.headers())
    assert body.json() == {
        "message_id": message["id"],
        "text": "Kindly remit to our new bank account.",
    }
    clean = (await client.get(f"{URL}/{ids['clean']}", headers=ws.headers())).json()
    assert {(c["kind"], c["value"]) for c in clean["candidate_refs"]} >= {
        ("container", "CSQU3054383")
    }


async def test_link_to_shipment_order_or_ignore(client: httpx.AsyncClient, ws: Workspace) -> None:
    ids = await seed(ws)
    shipment, order = await new_shipment(client, ws), await new_sales_order(client, ws)
    # Links must point at real records of this workspace (ADR 0040).
    r = await client.post(
        f"{URL}/{ids['clean']}/link", json={"shipment_id": str(uuid.uuid4())}, headers=ws.headers()
    )
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "link_target_missing"
    r = await client.post(
        f"{URL}/{ids['clean']}/link", json={"shipment_id": str(shipment)}, headers=ws.headers()
    )
    assert r.status_code == 200
    assert (r.json()["link_status"], r.json()["shipment_id"]) == ("linked", str(shipment))
    r = await client.post(
        f"{URL}/{ids['clean']}/link", json={"order_id": str(order)}, headers=ws.headers()
    )
    assert (r.json()["shipment_id"], r.json()["order_id"]) == (None, str(order))
    r = await client.post(f"{URL}/{ids['wa']}/link", json={"ignore": True}, headers=ws.headers())
    assert r.json()["link_status"] == "ignored"
    linking = (
        await client.get(URL, params={"filter": "needs_linking"}, headers=ws.headers())
    ).json()["items"]
    assert [t["id"] for t in linking] == [str(ids["fraud"])]
    activity = await client.get(
        "/api/v1/activity", params={"subject_id": str(ids["clean"])}, headers=ws.headers()
    )
    if activity.status_code == 200:
        assert any(e["type"] == "inbox.thread_linked" for e in activity.json()["items"])


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"shipment_id": str(uuid.uuid4()), "order_id": str(uuid.uuid4())},
        {"ignore": False},
        {"shipment_id": "x"},
        {"party": "x"},
    ],
)
async def test_link_validation(
    client: httpx.AsyncClient, ws: Workspace, body: dict[str, object]
) -> None:
    ids = await seed(ws)
    r = await client.post(f"{URL}/{ids['clean']}/link", json=body, headers=ws.headers())
    assert r.status_code == 422


async def test_permissions(client: httpx.AsyncClient, ws: Workspace) -> None:
    ids = await seed(ws)
    viewer = await ws.add_member(Role.VIEWER)
    assert (await client.get(URL, headers=viewer)).status_code == 200
    r = await client.post(f"{URL}/{ids['clean']}/link", json={"ignore": True}, headers=viewer)
    assert r.status_code == 403
    ops = await ws.add_member(Role.OPS)
    r = await client.post(f"{URL}/{ids['clean']}/link", json={"ignore": True}, headers=ops)
    assert r.status_code == 200


async def test_other_tenants_threads_are_invisible(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    ids = await seed(ws)
    h = other_ws.headers()
    assert (await client.get(URL, headers=h)).json()["items"] == []
    assert (await client.get(f"{URL}/{ids['clean']}", headers=h)).status_code == 404
    r = await client.post(f"{URL}/{ids['clean']}/link", json={"ignore": True}, headers=h)
    assert r.status_code == 404
    detail = (await client.get(f"{URL}/{ids['clean']}", headers=ws.headers())).json()
    msg_id = detail["messages"][0]["id"]
    assert (await client.get(f"/api/v1/inbox/messages/{msg_id}/body", headers=h)).status_code == 404


async def test_unknown_ids_are_404(client: httpx.AsyncClient, ws: Workspace) -> None:
    assert (await client.get(f"{URL}/{uuid.uuid4()}", headers=ws.headers())).status_code == 404
    r = await client.get(f"/api/v1/inbox/messages/{uuid.uuid4()}/body", headers=ws.headers())
    assert r.status_code == 404
