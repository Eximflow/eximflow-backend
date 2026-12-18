"""The inbox by hand over HTTP (ADR 0097): assign / archive / read with If-Match, reply by hand
through the composer, save an attachment as a document on a record."""

from __future__ import annotations

import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.clients.messaging.fake import FakeMessagingSender
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.message import MessageThread
from app.models.outbox import OutboxItem
from app.services.outbox_dispatcher import OutboxDispatcher
from tests.integration.conftest import Workspace
from tests.integration.messages.support import API, buyer, ok, shipment, system, thread
from tests.synthetic_documents import pdf

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

INBOX = f"{API}/inbox"


async def patch(
    client: httpx.AsyncClient,
    ws: Workspace,
    thread_id: object,
    body: dict[str, object],
    tag: str = 'W/"1"',
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await client.patch(
        f"{INBOX}/threads/{thread_id}",
        json=body,
        headers={**(headers or ws.headers()), "If-Match": tag},
    )


async def test_assign_archive_and_read(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await buyer(client, ws)
    tid, _, _ = await thread(ws, party_id=b.party)
    listed = await ok(await client.get(f"{INBOX}/threads?filter=unread", headers=ws.headers()))
    assert [t["id"] for t in listed["items"]] == [str(tid)]
    assert listed["items"][0]["unread"] is True

    r = await patch(client, ws, tid, {"assigned_to": str(ws.owner_id), "read": True})
    body = await ok(r)
    assert r.headers["etag"] == 'W/"2"'
    assert body["assigned_to"] == str(ws.owner_id)
    assert body["unread"] is False
    mine = await ok(await client.get(f"{INBOX}/threads?filter=mine", headers=ws.headers()))
    assert [t["id"] for t in mine["items"]] == [str(tid)]
    unread = await ok(await client.get(f"{INBOX}/threads?filter=unread", headers=ws.headers()))
    assert unread["items"] == []

    archived = await ok(await patch(client, ws, tid, {"archived": True}, tag='W/"2"'))
    assert archived["archived"] is True
    assert (await ok(await client.get(f"{INBOX}/threads", headers=ws.headers())))["items"] == []
    shown = await ok(await client.get(f"{INBOX}/threads?filter=archived", headers=ws.headers()))
    assert [t["id"] for t in shown["items"]] == [str(tid)]

    # A newer message brings it back, unread.
    async with tenant_session(system(ws), ws.sessions) as s:
        await s.execute(
            update(MessageThread)
            .where(MessageThread.id == tid)
            .values(last_message_at=clock.now() + timedelta(minutes=1))
        )
    back = await ok(await client.get(f"{INBOX}/threads", headers=ws.headers()))
    assert [t["id"] for t in back["items"]] == [str(tid)]
    assert back["items"][0]["unread"] is True

    # Unassign and history.
    cleared = await ok(await patch(client, ws, tid, {"assigned_to": None}, tag='W/"3"'))
    assert cleared["assigned_to"] is None
    audit = await ok(
        await client.get(
            f"{API}/audit?subject_type=message_thread&subject_id={tid}", headers=ws.headers()
        )
    )
    assert len([e for e in audit["items"] if e["action"] == "update"]) == 3


async def test_thread_update_refusals(
    client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace
) -> None:
    tid, _, _ = await thread(ws, party_id=None)
    assert (await patch(client, ws, tid, {})).status_code == 422
    assert (await patch(client, ws, tid, {"archived": None})).status_code == 422
    r = await patch(client, ws, tid, {"assigned_to": str(uuid.uuid4())})
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "assignee_not_member"
    assert (await patch(client, ws, tid, {"read": True}, tag='W/"7"')).status_code == 412
    r = await client.patch(f"{INBOX}/threads/{tid}", json={"read": True}, headers=ws.headers())
    assert r.status_code == 428
    viewer = await ws.add_member(Role.VIEWER)
    assert (await patch(client, ws, tid, {"read": True}, headers=viewer)).status_code == 403
    assert (
        await patch(client, ws, tid, {"read": True}, headers=other_ws.headers())
    ).status_code == 404


async def test_reply_by_hand_goes_to_the_party_contact_inside_the_thread(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    b = await buyer(client, ws)
    contacts = await ok(await client.get(f"{API}/parties/{b.party}/contacts", headers=ws.headers()))
    anna = next(c for c in contacts if c["id"] == b.email_contact)
    tid, _, _ = await thread(ws, party_id=b.party, from_address=anna["email"], storage=storage)
    r = await client.post(
        f"{INBOX}/threads/{tid}/replies",
        json={"body": "Thank you, the documents follow today."},
        headers=ws.headers(),
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "first_contact_unconfirmed"
    sent = await ok(
        await client.post(
            f"{INBOX}/threads/{tid}/replies",
            json={"body": "Thank you, the documents follow today.", "confirm_first_contact": True},
            headers=ws.headers(),
        ),
        201,
    )
    assert sent["subject"] == "Re: Shipping documents"
    assert [c["id"] for c in sent["contacts"]] == [b.email_contact]
    assert sent["thread_id"] == str(tid)
    async with tenant_session(system(ws), ws.sessions) as s:
        item = (await s.execute(select(OutboxItem))).scalar_one()
        t = (await s.execute(select(MessageThread).where(MessageThread.id == tid))).scalar_one()
    assert item.payload["message"]["in_thread"]["external_thread_id"] == t.external_thread_id
    assert t.read_at is not None
    log = await ok(
        await client.get(
            f"{API}/messages?subject_type=message_thread&subject_id={tid}", headers=ws.headers()
        )
    )
    assert [e["direction"] for e in log["items"]] == ["outbound", "inbound"]
    # The dispatcher carries the conversation along to the sender.
    sender = FakeMessagingSender()
    with clock.frozen_at(clock.now() + timedelta(minutes=2)):
        report = await OutboxDispatcher.on_sessions(
            ws.sessions, sender, MemoryRateLimiter()
        ).dispatch_tenant(ws.tenant_id)
    assert report.sent == 1
    [delivered] = sender.delivered.values()
    assert delivered.reply_thread_id == t.external_thread_id
    assert delivered.to == (anna["email"],)


async def test_reply_refusals(client: httpx.AsyncClient, ws: Workspace) -> None:
    tid, _, _ = await thread(ws, party_id=None)
    r = await client.post(
        f"{INBOX}/threads/{tid}/replies", json={"body": "Hello"}, headers=ws.headers()
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "no_party"
    b = await buyer(client, ws, roles=["supplier"])
    tid2, _, _ = await thread(ws, party_id=b.party, channel="whatsapp", from_address="+4900000")
    finance = await ws.add_member(Role.FINANCE)
    r = await client.post(
        f"{INBOX}/threads/{tid2}/replies", json={"body": "Hello"}, headers=finance
    )
    assert r.status_code == 403
    r = await client.post(f"{INBOX}/threads/{tid2}/replies", json={}, headers=ws.headers())
    assert r.status_code == 422
    assert (
        await client.post(
            f"{INBOX}/threads/{uuid.uuid4()}/replies", json={"body": "x"}, headers=ws.headers()
        )
    ).status_code == 404


async def test_save_an_attachment_on_a_record(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    _tid, mid, aid = await thread(
        ws,
        party_id=b.party,
        storage=storage,
        attachment=("bl-draft.pdf", "application/pdf", pdf()),
    )
    url = f"{INBOX}/messages/{mid}/attachments/{aid}/save"
    doc = await ok(
        await client.post(
            url,
            json={
                "subject_type": "shipment",
                "subject_id": s["id"],
                "document_type_code": "bl_draft",
            },
            headers=ws.headers(),
        ),
        201,
    )
    assert doc["shipment_id"] == s["id"]
    assert doc["document_type_code"] == "BL_DRAFT"
    assert doc["received_via_message_id"] == str(mid)
    again = await client.post(
        url,
        json={"subject_type": "shipment", "subject_id": s["id"], "document_type_code": "BL_DRAFT"},
        headers=ws.headers(),
    )
    assert again.status_code == 200
    # On a party, it becomes one of the party's files.
    on_party = await ok(
        await client.post(
            url, json={"subject_type": "party", "subject_id": b.party}, headers=ws.headers()
        ),
        201,
    )
    files = await ok(
        await client.get(
            f"{API}/files?subject_type=party&subject_id={b.party}", headers=ws.headers()
        )
    )
    assert on_party["id"] in [f["document_id"] for f in files["items"]]


async def test_save_attachment_refusals(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    b = await buyer(client, ws)
    target = {"subject_type": "party", "subject_id": b.party}
    _, mid, risky = await thread(
        ws,
        party_id=b.party,
        storage=storage,
        attachment=("invoice.pdf.exe", "application/octet-stream", b"MZ..."),
        attachment_risk="executable",
    )
    r = await client.post(
        f"{INBOX}/messages/{mid}/attachments/{risky}/save", json=target, headers=ws.headers()
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "attachment_risky"
    _, mid2, pending = await thread(
        ws, party_id=b.party, attachment=("later.pdf", "application/pdf", b"")
    )
    r = await client.post(
        f"{INBOX}/messages/{mid2}/attachments/{pending}/save", json=target, headers=ws.headers()
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "attachment_not_stored"
    _, mid3, text = await thread(
        ws, party_id=b.party, storage=storage, attachment=("notes.txt", "text/plain", b"hello")
    )
    r = await client.post(
        f"{INBOX}/messages/{mid3}/attachments/{text}/save", json=target, headers=ws.headers()
    )
    assert r.status_code == 415
    # The attachment of another message, an unknown message, a viewer.
    r = await client.post(
        f"{INBOX}/messages/{mid}/attachments/{text}/save", json=target, headers=ws.headers()
    )
    assert r.status_code == 404
    r = await client.post(
        f"{INBOX}/messages/{uuid.uuid4()}/attachments/{text}/save",
        json=target,
        headers=ws.headers(),
    )
    assert r.status_code == 404
    viewer = await ws.add_member(Role.VIEWER)
    r = await client.post(
        f"{INBOX}/messages/{mid3}/attachments/{text}/save", json=target, headers=viewer
    )
    assert r.status_code == 403


async def test_repeated_inbox_save_dedupes_other_on_the_same_trade_record(
    client: httpx.AsyncClient, ws: Workspace, storage: FakeStorage
) -> None:
    b = await buyer(client, ws)
    a = await shipment(client, ws, b.party)
    other = await shipment(client, ws, b.party)
    _, mid, aid = await thread(
        ws, party_id=b.party, storage=storage, attachment=("po.pdf", "application/pdf", pdf())
    )
    url = f"{INBOX}/messages/{mid}/attachments/{aid}/save"

    async def save(sid: str, status: int) -> str:
        response = await client.post(
            url, json={"subject_type": "shipment", "subject_id": sid}, headers=ws.headers()
        )
        doc = await ok(response, status)
        assert doc["document_type_code"] == "OTHER"
        return str(doc["id"])

    first = await save(a["id"], 201)
    assert await save(other["id"], 201) != first
    assert await save(a["id"], 200) == first
