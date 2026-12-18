"""`POST /messages` and the communication log over HTTP (ADR 0096): recipients from master data
only, the person's send recorded as their approval, first contact, the outbound scanner, the undo
window, scheduling, WhatsApp's 24-hour window, attachments and idempotency."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.clients.messaging.fake import FakeMessagingSender
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.core import clock
from app.core.constants import Role
from app.db.session import tenant_session
from app.models.approval import AutonomyPolicy
from app.models.outbox import OutboxItem
from app.services.outbox_dispatcher import OutboxDispatcher
from tests.integration.conftest import Workspace
from tests.integration.messages.support import API, Buyer, buyer, ok, shipment, system, thread
from tests.synthetic_documents import pdf

pytestmark = pytest.mark.usefixtures("whatsapp_feature_enabled")

MESSAGES = f"{API}/messages"


def body(b: Buyer, record: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {
        "subject_type": record.get("type", "shipment"),
        "subject_id": record["id"],
        "channel": "email",
        "party_id": b.party,
        "contact_ids": [b.email_contact],
        "subject": "Documents for your order",
        "body": "Dear Anna, please find the documents for your order. Regards",
        "confirm_first_contact": True,
        **kw,
    }


async def send(
    client: httpx.AsyncClient, ws: Workspace, data: dict[str, Any], **headers: str
) -> httpx.Response:
    return await client.post(MESSAGES, json=data, headers={**ws.headers(), **headers})


async def outbox_items(ws: Workspace) -> list[OutboxItem]:
    async with tenant_session(system(ws), ws.sessions) as s:
        return list((await s.execute(select(OutboxItem))).scalars())


# ---------------------------------------------------------------- the happy path


async def test_a_person_sends_from_a_shipment_and_their_send_is_the_approval(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    sent = await ok(await send(client, ws, body(b, s)), 201)
    assert sent["status"] == "queued"
    assert sent["undo_until"] is not None
    assert [c["id"] for c in sent["contacts"]] == [b.email_contact]
    approval = await ok(
        await client.get(f"{API}/approvals/{sent['approval_id']}", headers=ws.headers())
    )
    assert approval["status"] == "approved"
    assert approval["sent_by_person"] is True
    assert approval["automation"] is None
    assert approval["route"] == "sent_by_person"
    assert approval["decided_by"] == str(ws.owner_id)
    assert approval["recipient"]["first_contact"] is True
    assert approval["outbox_item_id"] == sent["outbox_item_id"]
    [item] = await outbox_items(ws)
    assert item.kind == "message.send"
    assert item.approval_id == uuid.UUID(sent["approval_id"])
    assert item.payload["recipient"]["contact_ids"] == [b.email_contact]
    assert item.payload["respect_quiet_hours"] is False
    assert item.not_before is not None
    # It shows in the shipment's log and history.
    log = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}", headers=ws.headers()
        )
    )
    assert [e["id"] for e in log["items"]] == [sent["id"]]
    assert log["items"][0]["direction"] == "outbound"
    audit = await ok(
        await client.get(
            f"{API}/audit?subject_type=shipment&subject_id={s['id']}", headers=ws.headers()
        )
    )
    assert any(e["action"] == "send" for e in audit["items"])


async def test_the_dispatcher_sends_it_after_the_undo_window(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    sent = await ok(await send(client, ws, body(b, s)), 201)
    sender = FakeMessagingSender()
    dispatcher = OutboxDispatcher.on_sessions(ws.sessions, sender, MemoryRateLimiter())
    assert (await dispatcher.dispatch_tenant(ws.tenant_id)).claimed == 0  # still in its window
    with clock.frozen_at(clock.now() + timedelta(minutes=2)):
        report = await dispatcher.dispatch_tenant(ws.tenant_id)
    assert report.sent == 1
    [message] = sender.delivered.values()
    assert message.subject == "Documents for your order"
    assert message.to[0].startswith("anna.")
    log = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}", headers=ws.headers()
        )
    )
    assert log["items"][0]["status"] == "sent"
    # The next message to the same contact is no longer a first contact.
    again = await ok(await send(client, ws, body(b, s, confirm_first_contact=False)), 201)
    assert again["status"] == "queued"
    assert sent["id"] != again["id"]


async def test_undo_cancels_it_and_teaches_no_automation(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    sent = await ok(await send(client, ws, body(b, s)), 201)
    r = await client.post(f"{API}/outbox/{sent['outbox_item_id']}/undo", headers=ws.headers())
    assert r.status_code == 200, r.text
    assert r.json()["approval_status"] == "cancelled"
    log = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}", headers=ws.headers()
        )
    )
    assert log["items"][0]["status"] == "cancelled"
    async with tenant_session(system(ws), ws.sessions) as session:
        assert list((await session.execute(select(AutonomyPolicy))).scalars()) == []


async def test_a_scheduled_message_waits_for_its_time(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    at = clock.now() + timedelta(days=2)
    sent = await ok(await send(client, ws, body(b, s, send_at=at.isoformat())), 201)
    assert sent["status"] == "scheduled"
    [item] = await outbox_items(ws)
    assert item.not_before == at
    for when in (clock.now() - timedelta(minutes=1), clock.now() + timedelta(days=40)):
        r = await send(client, ws, body(b, s, send_at=when.isoformat()))
        assert r.status_code == 422


# ---------------------------------------------------------------- recipients


async def test_recipients_come_only_from_master_data(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    other = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    # A contact of another party.
    r = await send(client, ws, body(b, s, contact_ids=[other.email_contact]))
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "recipient_not_found"
    # A contact that doesn't exist, a party that doesn't exist.
    r = await send(client, ws, body(b, s, contact_ids=[str(uuid.uuid4())]))
    assert r.status_code == 422
    r = await send(client, ws, body(b, s, party_id=str(uuid.uuid4())))
    assert r.status_code == 422
    # An address in the request is refused by the schema itself.
    r = await send(client, ws, body(b, s, to=["someone@else.example"]))
    assert r.status_code == 422
    # A contact without an email address.
    r = await send(client, ws, body(b, s, contact_ids=[b.no_email_contact]))
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "recipient_no_address"
    assert await outbox_items(ws) == []


async def test_a_first_contact_needs_confirmation(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    r = await send(client, ws, body(b, s, confirm_first_contact=False))
    assert r.status_code == 409
    details = r.json()["details"]
    assert details["code"] == "first_contact_unconfirmed"
    assert details["contacts"] == [{"id": b.email_contact, "name": "Anna Buyer"}]
    assert await outbox_items(ws) == []


async def test_the_outbound_scanner_refuses_bank_details_to_a_customer(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    r = await send(
        client,
        ws,
        body(b, s, body="Please pay to IBAN DE89 3704 0044 0532 0130 00 from now on."),
    )
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "scan_blocked"
    assert await outbox_items(ws) == []


# ---------------------------------------------------------------- permissions and access


async def test_who_may_send(client: httpx.AsyncClient, ws: Workspace, other_ws: Workspace) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    viewer = await ws.add_member(Role.VIEWER)
    assert (await send(client, ws, body(b, s), **viewer)).status_code == 403
    # Finance may approve, but not write to shipments.
    finance = await ws.add_member(Role.FINANCE)
    assert (await send(client, ws, body(b, s), **finance)).status_code == 403
    ops = await ws.add_member(Role.OPERATIONS)
    assert (await send(client, ws, body(b, s), **ops)).status_code == 201
    # Another workspace's record is not found.
    r = await client.post(MESSAGES, json=body(b, s), headers=other_ws.headers())
    assert r.status_code == 404
    r = await client.get(
        f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}", headers=other_ws.headers()
    )
    assert r.status_code == 404


async def test_idempotency_key_sends_once(client: httpx.AsyncClient, ws: Workspace) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    key = {"Idempotency-Key": f"compose-{uuid.uuid4().hex}"}
    first = await ok(await send(client, ws, body(b, s), **key), 201)
    second = await ok(await send(client, ws, body(b, s), **key), 201)
    assert first["id"] == second["id"]
    assert len(await outbox_items(ws)) == 1


# ---------------------------------------------------------------- attachments


async def test_attachments_must_be_current_readable_documents(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)

    async def upload(text: str) -> dict[str, Any]:
        return await ok(
            await client.post(
                f"{API}/documents",
                files={"file": ("bl.pdf", pdf(((text,),)), "application/pdf")},
                data={"document_type_code": "BL", "shipment_id": s["id"]},
                headers=ws.headers(),
            ),
            201,
        )

    v1 = await upload("version one")
    v2 = await upload("version two")
    r = await send(client, ws, body(b, s, document_ids=[v1["id"]]))
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "attachment_superseded"
    r = await send(client, ws, body(b, s, document_ids=[str(uuid.uuid4())]))
    assert r.status_code == 422
    sent = await ok(await send(client, ws, body(b, s, document_ids=[v2["id"]])), 201)
    assert [a["document_id"] for a in sent["attachments"]] == [v2["id"]]
    approval = await ok(
        await client.get(f"{API}/approvals/{sent['approval_id']}", headers=ws.headers())
    )
    assert approval["action_type"] == "send_document"
    # A document a waiting message sends can't be archived.
    r = await client.delete(f"{API}/documents/{v2['id']}", headers=ws.headers())
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "has_dependents"


# ---------------------------------------------------------------- WhatsApp


def wa(b: Buyer, s: dict[str, Any], **kw: Any) -> dict[str, Any]:
    data = body(b, s, channel="whatsapp", **{"contact_ids": [b.whatsapp_contact], **kw})
    if "subject" not in kw:
        data.pop("subject")
    return data


async def test_whatsapp_outside_the_24_hour_window_needs_an_approved_template(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    r = await send(client, ws, wa(b, s))
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "whatsapp_window_closed"
    template = await ok(
        await client.post(
            f"{API}/message-templates",
            json={
                "name": f"Shipment update {uuid.uuid4().hex[:4]}",
                "purpose": "shipment_advice",
                "channel": "whatsapp",
                "body_template": "Your shipment {{ shipment.ref }} is booked.",
                "whatsapp_template_name": "shipment_booked",
                "whatsapp_language": "en",
            },
            headers=ws.headers(),
        ),
        201,
    )
    data = wa(b, s, template_id=template["id"])
    data.pop("body")
    sent = await ok(await send(client, ws, data), 201)
    assert sent["whatsapp_template_name"] == "shipment_booked"
    assert sent["body"] == f"Your shipment {s['ref']} is booked."
    [item] = await outbox_items(ws)
    assert item.payload["message"]["whatsapp_template"]["name"] == "shipment_booked"


async def test_whatsapp_inside_the_window_sends_free_text(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    contacts = await ok(await client.get(f"{API}/parties/{b.party}/contacts", headers=ws.headers()))
    number = next(c["whatsapp"] for c in contacts if c["id"] == b.whatsapp_contact)
    await thread(ws, party_id=b.party, channel="whatsapp", from_address=number, text="Hi, update?")
    sent = await ok(await send(client, ws, wa(b, s)), 201)
    assert sent["whatsapp_template_name"] is None
    # One contact per message, no files, no subject.
    r = await send(client, ws, wa(b, s, contact_ids=[b.whatsapp_contact, b.email_contact]))
    assert r.status_code == 422
    r = await send(client, ws, wa(b, s, subject="Hello"))
    assert r.status_code == 422


async def upload_pdf(
    client: httpx.AsyncClient, ws: Workspace, s: dict[str, Any], code: str = "BL"
) -> dict[str, Any]:
    return await ok(
        await client.post(
            f"{API}/documents",
            files={"file": (f"{code}.pdf", pdf(((code,),)), "application/pdf")},
            data={"document_type_code": code, "shipment_id": s["id"]},
            headers=ws.headers(),
        ),
        201,
    )


async def test_whatsapp_carries_one_file_inside_the_window(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    bl = await upload_pdf(client, ws, s, "BL")
    invoice = await upload_pdf(client, ws, s, "CI")
    # Outside the window a file can't go, even with an approved template.
    r = await send(client, ws, wa(b, s, document_ids=[bl["id"]]))
    assert r.status_code == 409
    assert r.json()["details"]["code"] == "whatsapp_window_closed"

    contacts = await ok(await client.get(f"{API}/parties/{b.party}/contacts", headers=ws.headers()))
    number = next(c["whatsapp"] for c in contacts if c["id"] == b.whatsapp_contact)
    await thread(ws, party_id=b.party, channel="whatsapp", from_address=number, text="Send the BL")
    r = await send(client, ws, wa(b, s, document_ids=[bl["id"], invoice["id"]]))
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "whatsapp_one_file"
    r = await send(client, ws, wa(b, s, document_ids=[bl["id"]], body="x" * 1025))
    assert r.status_code == 422
    assert r.json()["details"]["code"] == "whatsapp_caption_too_long"

    sent = await ok(await send(client, ws, wa(b, s, document_ids=[bl["id"]])), 201)
    assert [a["document_id"] for a in sent["attachments"]] == [bl["id"]]
    [item] = await outbox_items(ws)
    assert item.payload["message"]["attachments"] == [bl["id"]]
    assert "whatsapp_template" not in item.payload["message"]


# ---------------------------------------------------------------- the communication log


async def test_the_log_merges_sent_and_received_newest_first_with_paging(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    await thread(
        ws,
        party_id=b.party,
        shipment_id=s["id"],
        at=clock.now() - timedelta(hours=1),
        text="Where are the documents?",
    )
    sent = await ok(await send(client, ws, body(b, s)), 201)
    log = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}", headers=ws.headers()
        )
    )
    assert [e["direction"] for e in log["items"]] == ["outbound", "inbound"]
    assert log["items"][1]["preview"] == "Where are the documents?"
    page = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}&limit=1", headers=ws.headers()
        )
    )
    assert [e["id"] for e in page["items"]] == [sent["id"]]
    rest = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}&limit=1&cursor={page['next_cursor']}",
            headers=ws.headers(),
        )
    )
    assert [e["direction"] for e in rest["items"]] == ["inbound"]
    assert rest["next_cursor"] is None
    # The party's log has both too (sent to it, received from it).
    party_log = await ok(
        await client.get(
            f"{MESSAGES}?subject_type=party&subject_id={b.party}", headers=ws.headers()
        )
    )
    assert {e["direction"] for e in party_log["items"]} == {"outbound", "inbound"}
    # A bad cursor and an unknown subject kind.
    r = await client.get(
        f"{MESSAGES}?subject_type=shipment&subject_id={s['id']}&cursor=nope", headers=ws.headers()
    )
    assert r.status_code == 400
    r = await client.get(
        f"{MESSAGES}?subject_type=spaceship&subject_id={s['id']}", headers=ws.headers()
    )
    assert r.status_code == 422
