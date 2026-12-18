"""Member WhatsApp forwards (#659, ADR 0217) on the real database: what a linked member sends the
EximFlow number lands in their active workspace's inbox on the channel `whatsapp_member`, assigned
to them; forwards are untrusted (no sender, no party from the sender); media is fetched once and
stored with hash and limits; 60-second grouping and idempotency; Smart inbox off; every refusal
stores nothing; and isolation between workspaces."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.clients.owner_whatsapp.base import InboundMedia
from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.clients.queue.fake import FakeTaskQueue
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.constants import Role
from app.core.intake_constants import INTAKE_TASK
from app.core.owner_whatsapp_constants import InboundKind
from app.core.platform_ops_constants import PlatformHold
from app.db.session import tenant_session
from app.services.intake_service import MAX_ATTACHMENT_BYTES
from app.services.member_whatsapp import forwards
from app.services.member_whatsapp.forwards import MEMBER_FORWARD_TASK, ForwardRefusal
from app.services.provisioning_service import ProvisioningService
from app.services.workspace_hold_service import WorkspaceHoldService
from app.workers.member_whatsapp import member_forward_body
from tests.integration.conftest import Workspace
from tests.integration.member_whatsapp.support import (
    API,
    HOOK,
    LINK,
    RecordingLog,
    ctx_of,
    event,
    forward_service,
    global_exec,
    global_rows,
    link,
    phone,
    rows,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_feature_enabled")]

THREADS = f"{API}/inbox/threads"
CONTAINER = "CSQU3054383"


def _intake_tasks(queue: FakeTaskQueue, message_id: uuid.UUID | None) -> list[Any]:
    return [
        t
        for t in queue.enqueued
        if t.task == INTAKE_TASK and t.payload == {"message_id": str(message_id)}
    ]


async def _stored_counts(ws: Workspace, provider_message_id: str) -> tuple[int, int, int]:
    [(keys,)] = await rows(
        ws,
        "SELECT count(*) FROM message_keys WHERE provider_message_id = :p",
        p=provider_message_id,
    )
    [(messages,)] = await rows(
        ws, "SELECT count(*) FROM messages WHERE provider_message_id = :p", p=provider_message_id
    )
    [(threads,)] = await rows(
        ws,
        "SELECT count(*) FROM message_threads WHERE external_thread_id LIKE :p",
        p=f"%{provider_message_id}",
    )
    return int(keys), int(messages), int(threads)


# ---------------------------------------------------------------------------------------- AC2


async def test_ac2_own_text_lands_in_inbox(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    number, user_id = await link(client, ws, owner_whatsapp)
    raw = {
        "id": f"wamid.{uuid.uuid4().hex}",
        "from": number,
        "type": "text",
        "text": f"Container {CONTAINER} for EXP-0107 is at the port",
        "timestamp": clock.now().isoformat(),
    }
    body = json.dumps({"messages": [raw]}).encode()
    # Through #124's webhook: acknowledged and queued for the member channel task.
    r = await client.post(HOOK, content=body, headers=owner_whatsapp.signed_headers(body))
    assert (r.status_code, r.json()) == (200, {"status": "processed"})
    [task] = [t for t in queue.enqueued if t.task == MEMBER_FORWARD_TASK]
    assert task.ctx.tenant_id == ws.tenant_id
    assert await rows(ws, "SELECT id FROM messages") == []  # nothing stored before the task runs

    service = forward_service(ws, owner_whatsapp, queue, storage)
    payload = task.payload["event"]
    assert isinstance(payload, dict)
    assert await member_forward_body(service, payload) == "stored"

    [message] = await rows(
        ws,
        "SELECT id, channel, provider, direction, sent_by_user_id, from_address, is_forwarded,"
        " forwarded_by, thread_id, connection_id FROM messages WHERE provider_message_id = :p",
        p=raw["id"],
    )
    assert tuple(message)[1:8] == (
        "whatsapp_member",
        "whatsapp",
        "inbound",
        user_id,
        number,
        False,
        None,
    )
    assert message[9] is None
    [thread] = await rows(
        ws,
        "SELECT channel, assigned_to, link_status, candidate_refs, party_id, external_thread_id,"
        " assigned_at FROM message_threads WHERE id = :t",
        t=message[8],
    )
    assert thread[:3] == ("whatsapp_member", user_id, "needs_linking")
    values = {ref["value"] for ref in thread[3]}
    assert {"EXP-0107", CONTAINER} <= values
    assert thread[4] is None
    assert thread[5] == f"member:{user_id}:{raw['id']}"
    assert thread[6] is not None
    received = await rows(
        ws,
        "SELECT payload FROM domain_events WHERE type = 'inbox.message_received'"
        " AND subject_id = :t",
        t=message[8],
    )
    assert [p[0]["channel"] for p in received] == ["whatsapp_member"]
    assert len(_intake_tasks(queue, message[0])) == 1

    # The API shows who sent it, and the thread under "Mine" for the member.
    detail = (await client.get(f"{THREADS}/{message[8]}", headers=ws.headers())).json()
    assert detail["channel"] == "whatsapp_member"
    assert detail["assigned_to"] == str(user_id)
    assert detail["messages"][0]["sent_by_user_id"] == str(user_id)


# ---------------------------------------------------------------------------------------- AC3


async def test_ac3_forward_never_sets_party_from_sender(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    number, user_id = await link(client, ws, owner_whatsapp)
    # A party contact has the member's own number: it must never become the thread's party.
    p = await client.post(
        f"{API}/parties",
        json={"legal_name": "Gulf Synthetic Trading LLC", "roles": ["customer"], "country": "AE"},
        headers=ws.headers(),
    )
    assert p.status_code == 201, p.text
    c = await client.post(
        f"{API}/parties/{p.json()['id']}/contacts",
        json={"name": "Synthetic Buyer", "whatsapp": number},
        headers=ws.headers(),
    )
    assert c.status_code == 201, c.text
    service = forward_service(ws, owner_whatsapp, queue, storage)
    forwarded = event(number, forwarded=True, text="Payment sent, please ship")
    outcome = await service.receive(forwarded)
    assert outcome.stored
    [msg] = await rows(
        ws,
        "SELECT from_address, from_name, is_forwarded, forwarded_by, original_from,"
        " sent_by_user_id FROM messages WHERE id = :m",
        m=outcome.message_id,
    )
    assert tuple(msg) == (None, None, True, number, None, user_id)
    # The member's own text in the same thread: still no party from the sender.
    own = await service.receive(event(number, text="that was from the buyer"))
    assert own.thread_id == outcome.thread_id
    [thread] = await rows(
        ws, "SELECT party_id, message_count FROM message_threads WHERE id = :t", t=own.thread_id
    )
    assert tuple(thread) == (None, 2)


# ---------------------------------------------------------------------------------------- AC4


async def test_ac4_media_stored_with_hash_and_limits(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    number, _ = await link(client, ws, owner_whatsapp)
    service = forward_service(ws, owner_whatsapp, queue, storage)
    files: dict[str, tuple[str, str | None, bytes]] = {
        "document": ("application/pdf", f"BL_DRAFT_{CONTAINER}.pdf", b"%PDF-1.4 synthetic"),
        "image": ("image/jpeg", None, b"\xff\xd8\xff synthetic jpeg"),
        "voice": ("audio/ogg", None, b"OggS synthetic voice"),
        "chat": (
            "text/plain",
            "WhatsApp Chat with Synthetic Buyer.txt",
            b"12/11/26, 09:14 - A: hi",
        ),
        "export": ("application/zip", "WhatsApp Chat - Synthetic.zip", b"PK\x03\x04 synthetic"),
        "program": ("application/octet-stream", "invoice.pdf.exe", b"MZ synthetic"),
        "large": ("application/pdf", "large.pdf", b"0" * (MAX_ATTACHMENT_BYTES + 1)),
    }
    expected: dict[str, tuple[str, bytes | None]] = {}
    for label, (mime, filename, data) in files.items():
        media_id = f"media-{label}-{uuid.uuid4().hex[:6]}"
        owner_whatsapp.add_media(media_id, data, mime)
        e = event(
            number,
            kind=InboundKind.MEDIA,
            text=None,
            caption=f"{label} for EXP-0107",
            forwarded=label == "document",
            media=InboundMedia(media_id=media_id, mime_type=mime, filename=filename),
        )
        outcome = await service.receive(e)
        assert outcome.stored, label
        expected[str(outcome.message_id)] = (label, data)
    # The port has nothing for this id: listed, not stored, the message still stored.
    gone = event(
        number,
        kind=InboundKind.MEDIA,
        text=None,
        media=InboundMedia(media_id="media-gone", mime_type="audio/ogg"),
    )
    outcome = await service.receive(gone)
    assert outcome.stored
    expected[str(outcome.message_id)] = ("gone", None)

    found = await rows(
        ws,
        "SELECT message_id, filename, mime_type, sha256, storage_key, size_bytes, risk_reason"
        " FROM message_attachments",
    )
    by_label = {expected[str(r[0])][0]: r for r in found if str(r[0]) in expected}
    assert set(by_label) == {*files, "gone"}
    for label, content in expected.values():
        row = by_label[label]
        if label in {"large", "gone"}:
            assert (row[3], row[4]) == (None, None), label
            continue
        assert content is not None
        assert row[3] == hashlib.sha256(content).hexdigest(), label
        assert row[4] is not None, label
        assert row[5] == len(content), label
        assert await storage.get(ctx_of(ws), row[4]) == content, label
    assert by_label["large"][5] == MAX_ATTACHMENT_BYTES + 1
    assert by_label["document"][1] == f"BL_DRAFT_{CONTAINER}.pdf"
    assert by_label["voice"][1].startswith("whatsapp-")
    assert by_label["voice"][1].endswith(".ogg")
    assert by_label["gone"][1].endswith(".ogg")
    assert by_label["image"][1].endswith(".jpg")
    assert by_label["program"][6] is not None  # the existing screen
    assert by_label["export"][6] is not None
    assert by_label["document"][6] is None


# ---------------------------------------------------------------------------------------- AC5


async def test_ac5_grouping_60s_and_duplicate(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    number, _ = await link(client, ws, owner_whatsapp)
    service = forward_service(ws, owner_whatsapp, queue, storage)
    start = clock.now()
    first = event(number, at=start, text="BL draft attached")
    one = await service.receive(first)
    two = await service.receive(event(number, at=start + timedelta(seconds=20), text="EXP-0107"))
    assert one.thread_id is not None
    assert two.thread_id == one.thread_id
    [(count,)] = await rows(
        ws, "SELECT message_count FROM message_threads WHERE id = :t", t=one.thread_id
    )
    assert count == 2
    # 61 s after the last message: a new thread.
    three = await service.receive(event(number, at=start + timedelta(seconds=81), text="later"))
    assert three.thread_id not in {None, one.thread_id}
    # The same provider message id again: one message, still queued for analysis.
    again = await service.receive(first)
    assert (again.stored, again.duplicate, again.message_id) == (True, True, one.message_id)
    assert again.analysed
    assert await _stored_counts(ws, first.provider_message_id) == (1, 1, 1)
    assert len(_intake_tasks(queue, one.message_id)) == 2


async def test_a_redelivered_media_event_is_not_downloaded_again(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    number, _ = await link(client, ws, owner_whatsapp)
    owner_whatsapp.add_media("media-redelivered", b"%PDF-1.4 synthetic", "application/pdf")
    downloads: list[str] = []
    original = owner_whatsapp.download_media

    async def counting(media_id: str) -> Any:
        downloads.append(media_id)
        return await original(media_id)

    monkeypatch.setattr(owner_whatsapp, "download_media", counting)
    service = forward_service(ws, owner_whatsapp, queue, storage)
    e = event(
        number,
        kind=InboundKind.MEDIA,
        text=None,
        media=InboundMedia(media_id="media-redelivered", mime_type="application/pdf"),
    )
    first = await service.receive(e)
    again = await service.receive(e)
    assert (first.duplicate, again.duplicate) == (False, True)
    assert again.message_id == first.message_id
    assert downloads == ["media-redelivered"]
    [(count,)] = await rows(
        ws, "SELECT count(*) FROM message_attachments WHERE message_id = :m", m=first.message_id
    )
    assert count == 1


# ---------------------------------------------------------------------------------------- AC6


async def test_ac6_ai_off_stored_not_analysed(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    headers = await ws.add_member(Role.SALES)
    number, user_id = await link(client, ws, owner_whatsapp, headers)
    off = await client.put(
        f"{API}/ai/features/smart_inbox", json={"enabled": False}, headers=ws.headers()
    )
    assert off.status_code == 200, off.text
    outcome = await forward_service(ws, owner_whatsapp, queue, storage).receive(event(number))
    assert outcome.stored
    assert not outcome.analysed
    assert _intake_tasks(queue, outcome.message_id) == []
    mine = (await client.get(THREADS, params={"filter": "mine"}, headers=headers)).json()
    assert [t["id"] for t in mine["items"]] == [str(outcome.thread_id)]
    assert mine["items"][0]["assigned_to"] == str(user_id)
    # Not the owner's.
    owners = (await client.get(THREADS, params={"filter": "mine"}, headers=ws.headers())).json()
    assert owners["items"] == []


# ---------------------------------------------------------------------------------------- AC7

Setup = Callable[[httpx.AsyncClient, Workspace, FakeOwnerWhatsApp], Awaitable[str]]


async def _unknown(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    return phone()


async def _revoked(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    """A verified link that was revoked: no longer live."""
    number, _ = await link(client, ws, fake, await ws.add_member(Role.SALES))
    await global_exec(
        ws, "UPDATE user_channels SET revoked_at = now() WHERE address = :a", a=number
    )
    return number


async def _unverified(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    """Linking started (code sent) but never verified."""
    number = phone()
    r = await client.post(LINK, json={"phone": number}, headers=await ws.add_member(Role.SALES))
    assert r.status_code == 202, r.text
    [(verified_at,)] = await global_rows(
        ws, "SELECT verified_at FROM user_channels WHERE address = :a", a=number
    )
    assert verified_at is None
    return number


async def _suspended(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    number, _ = await link(client, ws, fake)
    await global_exec(
        ws,
        "UPDATE user_channels SET suspended_until = now() + interval '1 day' WHERE address = :a",
        a=number,
    )
    return number


async def _no_workspace(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    number, _ = await link(client, ws, fake)
    await global_exec(
        ws, "UPDATE user_channels SET active_tenant_id = NULL WHERE address = :a", a=number
    )
    return number


async def _not_member(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    number, user_id = await link(client, ws, fake, await ws.add_member(Role.SALES))
    async with tenant_session(ctx_of(ws), ws.sessions) as s:
        await s.execute(
            text("UPDATE memberships SET status = 'disabled' WHERE user_id = :u"), {"u": user_id}
        )
    return number


async def _viewer(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    number, _ = await link(client, ws, fake, await ws.add_member(Role.VIEWER))
    return number


async def _held(client: httpx.AsyncClient, ws: Workspace, fake: FakeOwnerWhatsApp) -> str:
    number, _ = await link(client, ws, fake)
    await WorkspaceHoldService(ws.sessions).hold(
        ws.tenant_id, PlatformHold.SUSPENDED, reason="synthetic", actor_label="ops:test"
    )
    return number


SETUPS: dict[ForwardRefusal, tuple[Setup, ...]] = {
    ForwardRefusal.UNKNOWN_NUMBER: (_unknown, _revoked, _unverified),
    ForwardRefusal.SUSPENDED: (_suspended,),
    ForwardRefusal.NO_ACTIVE_WORKSPACE: (_no_workspace,),
    ForwardRefusal.NOT_A_MEMBER: (_not_member,),
    ForwardRefusal.NOT_ALLOWED: (_viewer,),
    ForwardRefusal.WORKSPACE_HELD: (_held,),
    ForwardRefusal.UNSUPPORTED: (_viewer,),  # any number: the event kind decides first
}


@pytest.mark.parametrize("reason", list(ForwardRefusal), ids=[r.value for r in ForwardRefusal])
async def test_ac7_refusals(
    reason: ForwardRefusal,
    client: httpx.AsyncClient,
    ws: Workspace,
    other_ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for setup in SETUPS[reason]:
        number = await setup(client, ws, owner_whatsapp)
        recorder = RecordingLog()
        monkeypatch.setattr(forwards, "log", recorder)
        if reason is ForwardRefusal.UNSUPPORTED:
            e = event(number, kind=InboundKind.BUTTON, text=None, button_id="opaque-token")
        else:
            e = event(number)
        outcome = await forward_service(ws, owner_whatsapp, queue, storage).receive(e)
        assert (outcome.stored, outcome.refusal) == (False, reason), setup.__name__
        for workspace in (ws, other_ws):
            assert await _stored_counts(workspace, e.provider_message_id) == (0, 0, 0)
            assert await rows(workspace, "SELECT id FROM messages") == []
        assert [t for t in queue.enqueued if t.task == INTAKE_TASK] == []
        refused = [kw for name, kw in recorder.lines if name == "member_forward_refused"]
        assert [kw["reason"] for kw in refused] == [reason.value], setup.__name__
        assert refused[0]["number"] == f"***{number[-4:]}"
        assert number not in json.dumps(recorder.lines, default=str)
        assert number[1:] not in json.dumps(recorder.lines, default=str)


# ---------------------------------------------------------------------------------------- AC8


async def test_ac8_tenant_isolation(
    client: httpx.AsyncClient,
    ws: Workspace,
    other_ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    number, user_id = await link(client, ws, owner_whatsapp)
    # The same person is also a member of another workspace.
    [(email,)] = await rows(ws, "SELECT u.email FROM users u WHERE u.id = :u", u=user_id)
    await ProvisioningService(other_ws.sessions).add_member(
        other_ws.tenant_id,
        email=email,
        full_name="Synthetic Owner",
        role=Role.ADMIN,
        auth_provider="fake",
        auth_subject=ws.owner_subject,
    )
    service = forward_service(ws, owner_whatsapp, queue, storage)
    start = clock.now()
    in_a = await service.receive(event(number, at=start, text="for A: EXP-0107"))
    assert (in_a.stored, in_a.tenant_id) == (True, ws.tenant_id)
    assert await rows(other_ws, "SELECT id FROM messages") == []
    # The member switches to B; 10 s later the next message lands only in B (a new thread there).
    await global_exec(
        ws,
        "UPDATE user_channels SET active_tenant_id = :t WHERE address = :a",
        t=other_ws.tenant_id,
        a=number,
    )
    in_b = await service.receive(event(number, at=start + timedelta(seconds=10), text="for B"))
    assert (in_b.stored, in_b.tenant_id) == (True, other_ws.tenant_id)
    assert in_b.thread_id != in_a.thread_id
    assert [r[0] for r in await rows(ws, "SELECT id FROM messages")] == [in_a.message_id]
    assert [r[0] for r in await rows(other_ws, "SELECT id FROM messages")] == [in_b.message_id]
    [(b_assigned,)] = await rows(
        other_ws, "SELECT assigned_to FROM message_threads WHERE id = :t", t=in_b.thread_id
    )
    assert b_assigned == user_id

    # A member of B can't open A's thread; A's list shows only A's member threads.
    b_member = await other_ws.add_member(Role.SALES)
    r = await client.get(f"{THREADS}/{in_a.thread_id}", headers=b_member)
    assert r.status_code == 404
    r = await client.get(f"{THREADS}/{in_a.thread_id}", headers=other_ws.headers())
    assert r.status_code == 404
    listed = (
        await client.get(THREADS, params={"channel": "whatsapp_member"}, headers=ws.headers())
    ).json()
    assert [t["id"] for t in listed["items"]] == [str(in_a.thread_id)]
    listed_b = (
        await client.get(THREADS, params={"channel": "whatsapp_member"}, headers=other_ws.headers())
    ).json()
    assert [t["id"] for t in listed_b["items"]] == [str(in_b.thread_id)]
