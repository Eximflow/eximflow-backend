from app.core.config import get_settings
from tests.integration.messages.test_inbox_actions_api import (
    FakeMessagingSender,
    MemoryRateLimiter,
    OutboxDispatcher,
    clock,
    timedelta,
)
from tests.integration.messages.test_messages_api import (
    API,
    body,
    buyer,
    send,
    shipment,
    thread,
    wa,
)
from tests.integration.owner_channel.test_owner_channel_api import owner_whatsapp as owner_whatsapp


async def test_owner_switch_scope(client, ws, monkeypatch):
    settings = get_settings()
    assert settings.owner_whatsapp_provider == "none"
    b = await buyer(client, ws)
    s = await shipment(client, ws, b.party)
    contacts = (await client.get(f"{API}/parties/{b.party}/contacts", headers=ws.headers())).json()
    num = next(c["whatsapp"] for c in contacts if c["id"] == b.whatsapp_contact)
    await thread(ws, party_id=b.party, channel="whatsapp", from_address=num)
    from app.core import channel_hold

    assert (await send(client, ws, wa(b, s))).status_code == 400
    for payload in [body(b, s), wa(b, s)]:
        monkeypatch.setattr(channel_hold, "WHATSAPP_ENABLED", payload["channel"] == "whatsapp")
        response = await send(client, ws, payload)
        assert response.status_code == 201
    monkeypatch.setattr(channel_hold, "WHATSAPP_ENABLED", False)
    sender = FakeMessagingSender()
    with clock.frozen_at(clock.now() + timedelta(minutes=2)):
        report = await OutboxDispatcher.on_sessions(
            ws.sessions, sender, MemoryRateLimiter()
        ).dispatch_tenant(ws.tenant_id)
    channels = sorted(m.channel.value for m in sender.delivered.values())
    assert report.sent == 1
    assert channels == ["email"], "Launch hold requires email only"


async def test_no_transport_or_inbound_calls():
    from types import SimpleNamespace

    import pytest

    from app.clients.channels.base import SendError
    from app.clients.channels.composio import ComposioMessagingSender
    from app.clients.owner_whatsapp.factory import build_owner_whatsapp
    from app.core.exceptions import BadRequestError
    from app.services.intake_service import IntakeService
    from app.services.integration_service import IntegrationService
    from app.services.owner_channel_delivery import OwnerWhatsAppSender
    from app.services.owner_channel_inbound import OwnerWhatsAppInbound
    from app.services.owner_channel_service import OwnerChannelService

    assert (
        build_owner_whatsapp(SimpleNamespace(owner_whatsapp_provider="fake", allows_fakes=True))
        is None
    )
    assert await OwnerWhatsAppInbound.receive(None, b"", {}) == "ignored"
    assert await OwnerChannelService.list_channels(None) == []
    for action in [IntegrationService.connect, IntegrationService.sync]:
        with pytest.raises(BadRequestError):
            await action(None, "whatsapp")
    for sender in (ComposioMessagingSender, OwnerWhatsAppSender):
        with pytest.raises(SendError) as caught:
            await sender.send(None, None, "whatsapp.send", {}, idempotency_key="held")
        assert not caught.value.retryable
    result = await IntakeService.ingest(
        None, None, SimpleNamespace(provider="whatsapp"), connection_id=None, account_id=None
    )
    assert result.message_id is None


async def test_owner_queue_and_webhook_hold(client, ws, monkeypatch, owner_whatsapp):
    from app.core import channel_hold
    from tests.integration.owner_channel import test_owner_channel_api as api

    monkeypatch.setattr(channel_hold, "WHATSAPP_ENABLED", True)
    phone = await api._linked(client, ws, owner_whatsapp, kinds=["approval_waiting"])
    await api._approval_waiting(ws)
    monkeypatch.setattr(channel_hold, "WHATSAPP_ENABLED", False)
    await api._dispatch(ws, owner_whatsapp)
    assert api._wa_sent(owner_whatsapp, phone) == []
    assert (await api._items(ws))[-1][1] == "failed"
    assert (
        await client.post(api.LINK, json={"phone": phone}, headers=ws.headers())
    ).status_code == 400
    assert (await client.post(api.HOOK, json={})).status_code == 400


async def test_owner_purser_skips_queued_turns():
    from app.services.owner_purser_service import (
        AnswerOutcome,
        OwnerPurserService,
        queue_voice_question,
    )

    assert await OwnerPurserService.answer_voice_note(None, None, None) == AnswerOutcome.OFF
    assert not await queue_voice_question(None, None, None)
