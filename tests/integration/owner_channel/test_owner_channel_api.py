"""Owner channel on WhatsApp (#124, ADR 0210 §7) on the real database: linking with a one-time code
through the outbox and the fake port, the code limits, alerts routed through the outbox per the
member's choices, quiet hours held by a timer in the member's time zone, the signed idempotent
webhook with media copied by its task, AI off, and isolation between workspaces."""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app.api.deps.base import get_object_storage, get_queue
from app.api.deps.owner_channel import get_owner_whatsapp_port
from app.clients.mailer.fake import FakeSystemMailer
from app.clients.mailer.sender import NotificationEmailSender
from app.clients.messaging.fake import FakeMessagingSender
from app.clients.owner_whatsapp.fake import FakeOwnerWhatsApp
from app.clients.queue.fake import FakeTaskQueue
from app.clients.ratelimit.fake import MemoryRateLimiter
from app.clients.storage.fake import FakeStorage
from app.core import clock
from app.core.config import get_settings
from app.core.constants import ActorType, Role
from app.core.owner_whatsapp_constants import (
    MEDIA_COPY_TASK,
    OWNER_WHATSAPP_SEND_KIND,
    QUIET_RELEASE_TIMER,
)
from app.core.record_constants import NOTIFICATION_EMAIL_KIND
from app.core.tenancy import TenantContext
from app.db.session import system_session, tenant_session
from app.repositories.activity import EventRepository
from app.repositories.owner_channel import UserChannelRepository
from app.services import notification_rules
from app.services.outbox_dispatcher import DispatchReport, OutboxDispatcher
from app.services.owner_channel_delivery import OwnerWhatsAppSender
from app.services.owner_channel_inbound import copy_media, inbound_key
from app.services.timer_dispatch_service import TimerDispatchService
from tests.integration.conftest import Workspace

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("whatsapp_feature_enabled")]

API = "/api/v1"
CHANNELS = f"{API}/me/channels"
LINK = f"{CHANNELS}/whatsapp"
VERIFY = f"{CHANNELS}/whatsapp/verify"
PREFS = f"{CHANNELS}/whatsapp/preferences"
HOOK = f"{API}/webhooks/owner-whatsapp"
SECRET = "synthetic-owner-whatsapp-secret"


@pytest.fixture
def owner_whatsapp(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeOwnerWhatsApp]:
    """The channel is on (fake provider) for one test."""
    monkeypatch.setenv("OWNER_WHATSAPP_PROVIDER", "fake")
    monkeypatch.setenv("OWNER_WHATSAPP_WEBHOOK_SECRET", SECRET)
    get_settings.cache_clear()
    notification_rules.install()
    yield FakeOwnerWhatsApp(secret=SECRET.encode())
    monkeypatch.undo()
    get_settings.cache_clear()


@pytest.fixture
def queue() -> FakeTaskQueue:
    return FakeTaskQueue()


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def app(
    app: FastAPI, owner_whatsapp: FakeOwnerWhatsApp, queue: FakeTaskQueue, storage: FakeStorage
) -> FastAPI:
    app.dependency_overrides[get_owner_whatsapp_port] = lambda: owner_whatsapp
    app.dependency_overrides[get_queue] = lambda: queue
    app.dependency_overrides[get_object_storage] = lambda: storage
    return app


def _phone() -> str:
    return "+9198" + "".join(secrets.choice("0123456789") for _ in range(8))


def _ctx(ws: Workspace, actor: ActorType = ActorType.SYSTEM) -> TenantContext:
    return TenantContext(tenant_id=ws.tenant_id, actor_type=actor)


async def _rows(ws: Workspace, sql: str, **params: Any) -> list[Any]:
    async with tenant_session(_ctx(ws), ws.sessions) as s:
        return list((await s.execute(text(sql), params)).all())


async def _items(ws: Workspace) -> list[Any]:
    return await _rows(
        ws,
        "SELECT payload, status, idempotency_key, approval_id, last_error FROM outbox"
        " WHERE kind = :k ORDER BY created_at, id",
        k=OWNER_WHATSAPP_SEND_KIND,
    )


async def _dispatch(ws: Workspace, fake: FakeOwnerWhatsApp) -> DispatchReport:
    return await OutboxDispatcher.on_sessions(
        ws.sessions,
        FakeMessagingSender(),
        MemoryRateLimiter(),
        actions={
            OWNER_WHATSAPP_SEND_KIND: OwnerWhatsAppSender(ws.sessions, fake, language="en"),
            NOTIFICATION_EMAIL_KIND: NotificationEmailSender(FakeSystemMailer()),
        },
    ).dispatch_tenant(ws.tenant_id)


async def _link(
    client: httpx.AsyncClient,
    ws: Workspace,
    fake: FakeOwnerWhatsApp,
    headers: dict[str, str] | None = None,
    phone: str | None = None,
) -> tuple[str, str]:
    """Ask for a code, deliver it through the outbox; returns (phone, code)."""
    phone = phone or _phone()
    r = await client.post(LINK, json={"phone": phone}, headers=headers or ws.headers())
    assert r.status_code == 202, r.text
    await _dispatch(ws, fake)
    sent = [m for m in fake.sent if m.to == phone and m.template == "link_code"]
    assert sent, fake.sent
    return phone, sent[-1].params[0]


async def _linked(
    client: httpx.AsyncClient,
    ws: Workspace,
    fake: FakeOwnerWhatsApp,
    *,
    kinds: list[str],
    headers: dict[str, str] | None = None,
    **prefs: Any,
) -> str:
    phone, code = await _link(client, ws, fake, headers)
    r = await client.post(VERIFY, json={"code": code}, headers=headers or ws.headers())
    assert r.status_code == 200, r.text
    r = await client.put(PREFS, json={"kinds": kinds, **prefs}, headers=headers or ws.headers())
    assert r.status_code == 200, r.text
    return phone


async def _approval_waiting(ws: Workspace, summary: str = "Send PI-0042 to Busan") -> uuid.UUID:
    """An approval waiting for deciders (the event `ApprovalService` writes), raised by AI."""
    approval_id = uuid.uuid4()
    ctx = _ctx(ws, ActorType.AI)
    async with tenant_session(ctx, ws.sessions) as s:
        await EventRepository(s).append(
            ctx,
            type="approval.created",
            subject_type="approval",
            subject_id=approval_id,
            payload={"status": "pending", "summary": summary},
        )
    return approval_id


def _wa_sent(fake: FakeOwnerWhatsApp, phone: str) -> list[Any]:
    return [m for m in fake.sent if m.to == phone and m.template != "link_code"]


# ---------------------------------------------------------------------------------------- AC1


async def test_ac1_linking_and_limits(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    assert (await client.get(CHANNELS, headers=ws.headers())).json() == []
    phone = _phone()
    r = await client.post(LINK, json={"phone": phone}, headers=ws.headers())
    assert r.status_code == 202, r.text
    expires = datetime.fromisoformat(r.json()["expires_at"])
    assert timedelta(minutes=9) < expires - clock.now() <= timedelta(minutes=10)
    # Only the hash is stored; the code goes out as the `link_code` template through the outbox.
    [item] = await _items(ws)
    assert item[0]["purpose"] == "link_code"
    assert item[3] is None  # internal: no approval
    async with system_session(ws.sessions) as s:
        stored = (
            await s.execute(
                text("SELECT verification_hash, verified_at FROM user_channels WHERE address = :a"),
                {"a": phone},
            )
        ).one()
    assert stored[1] is None
    report = await _dispatch(ws, owner_whatsapp)
    assert report.sent >= 1
    [sent] = [m for m in owner_whatsapp.sent if m.to == phone]
    assert sent.template == "link_code"
    code = sent.params[0]
    assert len(code) == 6
    assert code not in stored[0]
    listed = (await client.get(CHANNELS, headers=ws.headers())).json()
    assert listed[0]["verified"] is False
    assert listed[0]["address_masked"].endswith(phone[-4:])
    assert phone not in json.dumps(listed)

    # A wrong code is refused and counted (committed even though the request failed).
    wrong = "000000" if code != "000000" else "111111"
    r = await client.post(VERIFY, json={"code": wrong}, headers=ws.headers())
    assert r.status_code == 422, r.text
    assert r.json()["details"]["code"] == "link_code_invalid"
    assert r.json()["details"]["attempts_left"] == 4
    # The right code verifies it.
    r = await client.post(VERIFY, json={"code": code}, headers=ws.headers())
    assert r.status_code == 200, r.text
    assert r.json()["verified"] is True
    assert r.json()["prefs"]["kinds"] == []
    audit = await _rows(ws, "SELECT summary FROM audit_log WHERE subject_type = 'user_channel'")
    assert audit
    assert not [a for a in audit if phone in a[0]]

    # An expired code is refused.
    _, fresh = await _link(client, ws, owner_whatsapp, phone=phone)
    async with system_session(ws.sessions) as s:
        await s.execute(
            text(
                "UPDATE user_channels SET verification_expires_at = now() - interval '1 minute'"
                " WHERE address = :a AND revoked_at IS NULL"
            ),
            {"a": phone},
        )
    r = await client.post(VERIFY, json={"code": fresh}, headers=ws.headers())
    assert (r.status_code, r.json()["details"]["code"]) == (422, "link_code_expired")

    # Five wrong attempts, then 429 even for the right code.
    _, last = await _link(client, ws, owner_whatsapp, phone=phone)
    bad = "000000" if last != "000000" else "111111"
    for _ in range(5):
        r = await client.post(VERIFY, json={"code": bad}, headers=ws.headers())
        assert r.status_code == 422
    r = await client.post(VERIFY, json={"code": last}, headers=ws.headers())
    assert (r.status_code, r.json()["details"]["code"]) == (429, "link_code_attempts_exceeded")

    # Three codes so far this hour: the fourth and fifth are allowed, the sixth is 429.
    for _ in range(2):
        r = await client.post(LINK, json={"phone": phone}, headers=ws.headers())
        assert r.status_code == 202, r.text
    r = await client.post(LINK, json={"phone": phone}, headers=ws.headers())
    assert r.status_code == 429, r.text
    assert r.json()["details"]["code"] == "link_code_rate_limited"
    assert "retry-after" in {k.lower() for k in r.headers}


async def test_bad_numbers_and_codes_without_a_request_are_refused(
    client: httpx.AsyncClient, ws: Workspace
) -> None:
    for phone in ("9820012345", "+0123", "+91 98200 12345", ""):
        r = await client.post(LINK, json={"phone": phone}, headers=ws.headers())
        assert r.status_code == 422, phone
    r = await client.post(VERIFY, json={"code": "123456"}, headers=ws.headers())
    assert (r.status_code, r.json()["details"]["code"]) == (422, "link_code_invalid")
    r = await client.put(PREFS, json={"kinds": ["digest"]}, headers=ws.headers())
    assert (r.status_code, r.json()["details"]["code"]) == (409, "owner_whatsapp_not_linked")
    r = await client.post(LINK, json={"phone": _phone()})
    assert r.status_code == 401


async def test_a_number_change_suspends_and_unlinking_revokes(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    old = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    new, code = await _link(client, ws, owner_whatsapp)
    r = await client.post(VERIFY, json={"code": code}, headers=ws.headers())
    assert r.status_code == 200, r.text
    assert r.json()["suspended"] is True
    # Preferences belong to the membership, so they survive the change of number.
    assert r.json()["prefs"]["kinds"] == ["approval_waiting"]
    async with system_session(ws.sessions) as s:
        old_row = (
            await s.execute(
                text("SELECT revoked_at FROM user_channels WHERE address = :a"), {"a": old}
            )
        ).one()
    assert old_row[0] is not None
    r = await client.delete(LINK, headers=ws.headers())
    assert r.status_code == 204
    assert (await client.get(CHANNELS, headers=ws.headers())).json() == []
    assert (await client.delete(LINK, headers=ws.headers())).status_code == 204
    # An unlinked number gets nothing.
    await _approval_waiting(ws)
    await _dispatch(ws, owner_whatsapp)
    assert _wa_sent(owner_whatsapp, new) == []


async def test_a_number_linked_to_someone_else_is_refused(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=[])
    ops = await ws.add_member(Role.OPS)
    r = await client.post(LINK, json={"phone": phone}, headers=ops)
    assert (r.status_code, r.json()["details"]["code"]) == (409, "owner_whatsapp_number_taken")


# ---------------------------------------------------------------------------------------- AC2


async def test_ac2_alert_via_outbox(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    before = len(await _items(ws))
    approval = await _approval_waiting(ws)
    items = (await _items(ws))[before:]
    assert len(items) == 1
    payload, status, key, approval_id, _ = items[0]
    assert (status, approval_id) == ("pending", None)
    assert payload["alert_kind"] == "approval_waiting"
    assert payload["to"] == phone
    assert key.startswith(f"owner-whatsapp:approval_waiting:{approval}:")
    # The same event again (a replay) queues nothing new.
    async with tenant_session(_ctx(ws, ActorType.AI), ws.sessions) as s:
        await EventRepository(s).append(
            _ctx(ws, ActorType.AI),
            type="approval.created",
            subject_type="approval",
            subject_id=approval,
            payload={"status": "pending", "summary": "again"},
        )
    assert len(await _items(ws)) == before + 1
    await _dispatch(ws, owner_whatsapp)
    [sent] = _wa_sent(owner_whatsapp, phone)
    # Outside the 24-hour window (the member never wrote): the template.
    assert sent.template == "owner_alert"
    assert "Send PI-0042 to Busan" in " ".join(sent.params)
    assert (await _items(ws))[-1][1] == "sent"

    # Unselected: nothing.
    r = await client.put(PREFS, json={"kinds": ["digest"]}, headers=ws.headers())
    assert r.status_code == 200
    count = len(await _items(ws))
    await _approval_waiting(ws)
    assert len(await _items(ws)) == count


async def test_a_member_who_cannot_decide_gets_no_approval_alert(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    viewer = await ws.add_member(Role.VIEWER)
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"], headers=viewer)
    await _approval_waiting(ws)
    assert not [
        i for i in await _items(ws) if i[0].get("to") == phone and i[0]["purpose"] == "alert"
    ]


async def test_a_queued_alert_is_refused_after_the_member_changes_their_mind(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    await _approval_waiting(ws)
    r = await client.put(PREFS, json={"kinds": []}, headers=ws.headers())
    assert r.status_code == 200
    await _dispatch(ws, owner_whatsapp)
    assert _wa_sent(owner_whatsapp, phone) == []
    assert (await _items(ws))[-1][1] == "failed"


# ---------------------------------------------------------------------------------------- AC3


async def test_ac3_quiet_hours(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    zone = "Asia/Kolkata"
    local = clock.now().astimezone(ZoneInfo(zone))
    start = (local - timedelta(hours=1)).time().replace(second=0, microsecond=0)
    end = (local + timedelta(hours=2)).time().replace(second=0, microsecond=0)
    phone = await _linked(
        client,
        ws,
        owner_whatsapp,
        kinds=["approval_waiting"],
        quiet_hours_start=start.isoformat(),
        quiet_hours_end=end.isoformat(),
        timezone=zone,
    )
    before = len(await _items(ws))
    await _approval_waiting(ws)
    # Held: no outbox item yet, a timer due at the end of quiet hours in the member's zone.
    assert len(await _items(ws)) == before
    [timer] = await _rows(
        ws, "SELECT due_at, status FROM timers WHERE kind = :k", k=QUIET_RELEASE_TIMER
    )
    due = timer[0]
    assert timer[1] == "pending"
    assert due.astimezone(ZoneInfo(zone)).time().replace(second=0, microsecond=0) == end
    assert timedelta(hours=1, minutes=58) < due - clock.now() <= timedelta(hours=2)
    service = TimerDispatchService(ws.sessions)
    assert (await service.fire_due(_ctx(ws), now=due - timedelta(minutes=1))).fired == 0
    assert (await service.fire_due(_ctx(ws), now=due + timedelta(seconds=1))).fired == 1
    assert (await service.fire_due(_ctx(ws), now=due + timedelta(seconds=2))).fired == 0
    items = (await _items(ws))[before:]
    assert len(items) == 1
    await _dispatch(ws, owner_whatsapp)
    assert len(_wa_sent(owner_whatsapp, phone)) == 1


# ---------------------------------------------------------------------------------------- AC4


def _message(phone: str, message_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": message_id,
        "from": phone,
        "type": "text",
        "text": "please call the forwarder",
        "timestamp": clock.now().isoformat(),
        **extra,
    }


async def test_ac4_webhook_signature_idempotency_media(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    queue: FakeTaskQueue,
    storage: FakeStorage,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    body = json.dumps({"messages": [_message(phone, f"wamid.{uuid.uuid4().hex}")]}).encode()
    # Bad or missing signature: 401, nothing recorded.
    r = await client.post(HOOK, content=body, headers={"content-type": "application/json"})
    assert r.status_code == 401
    bad = {**owner_whatsapp.signed_headers(body), "x-fake-signature": "sha256=" + "0" * 64}
    assert (await client.post(HOOK, content=body, headers=bad)).status_code == 401
    # Signed: stored and acknowledged; the same message id again is a no-op.
    r = await client.post(HOOK, content=body, headers=owner_whatsapp.signed_headers(body))
    assert (r.status_code, r.json()) == (200, {"status": "processed"})
    r = await client.post(HOOK, content=body, headers=owner_whatsapp.signed_headers(body))
    assert (r.status_code, r.json()) == (200, {"status": "duplicate"})
    message_id = json.loads(body)["messages"][0]["id"]
    async with system_session(ws.sessions) as s:
        replay = (
            await s.execute(
                text(
                    "SELECT status, attempts FROM webhook_events"
                    " WHERE source = 'owner_whatsapp' AND event_id = :e"
                ),
                {"e": message_id},
            )
        ).all()
    assert [tuple(r) for r in replay] == [("processed", 2)]
    received = await _rows(
        ws, "SELECT payload FROM domain_events WHERE type = 'owner_channel.message_received'"
    )
    assert len(received) == 1
    assert received[0][0]["storage_key"] == inbound_key(message_id)
    assert inbound_key(message_id) in await storage.list_keys(_ctx(ws))
    # Member text is stored, never written into `messages` (that is #659's channel).
    assert await _rows(ws, "SELECT id FROM messages") == []

    # Media: queued for the copy task straight away; the task copies it once.
    media_id = f"media-{uuid.uuid4().hex[:8]}"
    owner_whatsapp.add_media(media_id, b"OggS-synthetic-voice", "audio/ogg")
    media_body = json.dumps(
        {
            "messages": [
                _message(
                    phone,
                    f"wamid.{uuid.uuid4().hex}",
                    type="media",
                    media={"id": media_id, "mime_type": "audio/ogg"},
                )
            ]
        }
    ).encode()
    r = await client.post(
        HOOK, content=media_body, headers=owner_whatsapp.signed_headers(media_body)
    )
    assert r.json() == {"status": "processed"}
    [task] = [t for t in queue.enqueued if t.task == MEDIA_COPY_TASK]
    assert task.ctx.tenant_id == ws.tenant_id
    key = str(task.payload["key"])
    args = {"media_id": str(task.payload["media_id"]), "key": key, "mime_type": "audio/ogg"}
    assert await copy_media(task.ctx, owner_whatsapp, storage, **args) == "copied"
    assert await storage.get(task.ctx, key) == b"OggS-synthetic-voice"
    assert await copy_media(task.ctx, owner_whatsapp, storage, **args) == "exists"

    # A number nobody linked: acknowledged and ignored.
    stranger = json.dumps({"messages": [_message(_phone(), f"wamid.{uuid.uuid4().hex}")]}).encode()
    r = await client.post(HOOK, content=stranger, headers=owner_whatsapp.signed_headers(stranger))
    assert r.json() == {"status": "ignored"}

    # The member wrote: the next alert goes as free text inside the 24-hour window.
    await _approval_waiting(ws, "Send CI-0007")
    await _dispatch(ws, owner_whatsapp)
    last = _wa_sent(owner_whatsapp, phone)[-1]
    assert last.template is None
    assert last.text is not None
    assert "Send CI-0007" in last.text


async def test_the_webhook_is_401_and_linking_409_while_the_channel_is_off(
    client: httpx.AsyncClient, app: FastAPI, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    app.dependency_overrides[get_owner_whatsapp_port] = lambda: None
    body = json.dumps({"messages": []}).encode()
    r = await client.post(HOOK, content=body, headers=owner_whatsapp.signed_headers(body))
    assert r.status_code == 401
    r = await client.post(LINK, json={"phone": _phone()}, headers=ws.headers())
    assert (r.status_code, r.json()["details"]["code"]) == (409, "owner_whatsapp_unavailable")


# ---------------------------------------------------------------------------------------- AC6


async def test_ac6_ai_off_alerts(
    client: httpx.AsyncClient,
    ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    off = await client.put("/api/v1/ai/features/all", json={"enabled": False}, headers=ws.headers())
    assert off.status_code == 200, off.text
    monkeypatch.setenv("AI_ENABLED", "false")
    get_settings.cache_clear()
    await _approval_waiting(ws)
    await _dispatch(ws, owner_whatsapp)
    assert len(_wa_sent(owner_whatsapp, phone)) == 1


# ---------------------------------------------------------------------------------------- AC7


async def test_ac7_isolation(
    client: httpx.AsyncClient,
    ws: Workspace,
    other_ws: Workspace,
    owner_whatsapp: FakeOwnerWhatsApp,
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    # The same person is also an admin of another workspace, where they chose nothing.
    [email] = await _rows(ws, "SELECT u.email FROM users u JOIN memberships m ON m.user_id = u.id")
    from app.services.provisioning_service import ProvisioningService

    await ProvisioningService(other_ws.sessions).add_member(
        other_ws.tenant_id,
        email=email[0],
        full_name="Synthetic Owner",
        role=Role.ADMIN,
        auth_provider="fake",
        auth_subject=ws.owner_subject,
    )
    there = other_ws.headers(ws.owner_subject)
    listed = (await client.get(CHANNELS, headers=there)).json()
    assert len(listed) == 1
    assert listed[0]["verified"] is True
    assert listed[0]["prefs"]["kinds"] == []  # prefs are per membership
    # The other workspace's approvals don't reach the number; its rows can't see ws's prefs.
    await _approval_waiting(other_ws)
    assert await _items(other_ws) == []
    assert await _rows(other_ws, "SELECT id FROM member_channel_prefs") == []
    assert len(await _rows(ws, "SELECT id FROM member_channel_prefs")) == 1
    # Choosing there is separate from here.
    r = await client.put(PREFS, json={"kinds": ["digest"]}, headers=there)
    assert r.status_code == 200
    assert (await client.get(CHANNELS, headers=ws.headers())).json()[0]["prefs"]["kinds"] == [
        "approval_waiting"
    ]
    await _approval_waiting(ws)
    await _dispatch(ws, owner_whatsapp)
    await _dispatch(other_ws, owner_whatsapp)
    assert len(_wa_sent(owner_whatsapp, phone)) == 1


async def test_a_purged_workspace_is_released_from_links(
    client: httpx.AsyncClient, ws: Workspace, owner_whatsapp: FakeOwnerWhatsApp
) -> None:
    phone = await _linked(client, ws, owner_whatsapp, kinds=[])
    async with system_session(ws.sessions) as s:
        released = await UserChannelRepository(s).release_tenant(ws.tenant_id)
        row = (
            await s.execute(
                text("SELECT active_tenant_id FROM user_channels WHERE address = :a"),
                {"a": phone},
            )
        ).one()
    assert released == 1
    assert row[0] is None
